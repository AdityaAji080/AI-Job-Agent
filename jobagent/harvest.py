"""Read every registered board and produce a ranked shortlist for the model.

Run directly to check boards without spending anything on the model:
    python -m jobagent.harvest                 # all boards in the registry
    python -m jobagent.harvest URL [URL ...]   # just these boards (not saved)
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import re
import sys
from dataclasses import dataclass, field

from . import config, filters
from .ats import ADAPTERS, Board, BoardError, Posting
from .ats.base import make_client
from .store import job_key


@dataclass
class Candidate:
    id: str
    board_key: str
    company: str
    title: str
    location: str
    market: str
    posted: str
    posted_note: str
    age_days: int | None
    url: str
    apply_url: str
    compensation: str
    description: str
    experience_hints: list[str]
    phd_hint: str
    looks_stale: bool
    applicants: int | None = None
    note: str = ""
    fit: int = 0
    fit_terms: list[str] = field(default_factory=list)
    crowded: str = ""  # why it draws many applicants (large employer, applicant count), or ""
    senior: str = ""  # why it is a senior role (title, years asked), or ""
    # Date this employer last had a job recorded (any time, tracker or archive), or "" for an
    # employer never recorded. New employers rank first so the tracker keeps widening.
    recorded_before: str = ""
    # The small model's score, 0-10, and its reasons, once scorer.apply has put them there.
    model_score: float | None = None
    model_view: dict = field(default_factory=dict)

    @property
    def new_employer(self) -> bool:
        return not self.recorded_before

    def summary(self) -> dict:
        """The compact view the model scans; get_posting returns the full text."""
        out = {"id": self.id, "company": self.company, "title": self.title,
               "location": self.location, "market": self.market}
        if self.posted:
            out["posted"] = f"{self.posted} ({self.age_days}d ago)"
            if self.age_days is not None and 0 <= self.age_days <= config.FRESH_DAYS:
                out["fresh"] = True
        elif self.posted_note:
            out["posted"] = self.posted_note
        if self.compensation:
            out["compensation"] = self.compensation
        if self.experience_hints:
            out["experience_mentions"] = self.experience_hints
        if self.phd_hint:
            out["phd_mention"] = self.phd_hint
        if self.fit_terms:
            out["matches_profile"] = self.fit_terms[:6]
        if self.model_score is not None:
            out["model_score"] = {"score": self.model_score, **self.model_view}
        if self.applicants is not None:
            out["applicants_so_far"] = self.applicants
        if self.note:
            out["note"] = self.note
        if self.crowded:
            out["crowded"] = self.crowded
        if self.senior:
            out["senior"] = self.senior
        if self.recorded_before:
            out["employer_recorded_before"] = self.recorded_before
        if self.board_key.startswith("mycareersfuture:"):
            out["apply_via"] = "employer's own posting needed; MyCareersFuture is citizens and PRs only"
        if not self.description:
            out["description"] = "none from the source; open the url to read it"
        return out


@dataclass
class BoardResult:
    board: Board
    ok: bool
    postings: int = 0
    candidates: list[Candidate] = field(default_factory=list)
    error: str = ""
    dropped: dict = field(default_factory=dict)  # reason -> count, after reading full postings
    # Technical titles the title filter ruled out, in a market of ours: (posting, word).
    title_drops: list = field(default_factory=list)


def too_old(age: int | None, posted_note: str = "") -> bool:
    """Posted (or reposted) more than MAX_POSTING_AGE_DAYS ago, by the board's own date or
    its rough age ("30+ days ago"). An undated posting is not too old here: the agent has
    to find its date before add_jobs will record it."""
    if age is not None:
        return age > config.MAX_POSTING_AGE_DAYS
    floor = filters.older_than_note(posted_note)
    return floor is not None and floor >= config.MAX_POSTING_AGE_DAYS


def to_candidate(p: Posting, board: Board) -> Candidate:
    text = p.description or ""
    age = filters.age_days(p.posted)
    stale = too_old(age, p.posted_note)
    fit, terms = filters.fit_score(p.title, text)
    return Candidate(
        id=p.id, board_key=board.key, company=p.company, title=p.title, location=p.location,
        market=filters.market_of(p.location, p.remote), posted=p.posted, posted_note=p.posted_note,
        age_days=age, url=p.url, apply_url=p.apply_url, compensation=p.compensation,
        description=text, experience_hints=filters.experience_hints(text),
        phd_hint=filters.phd_hint(text), looks_stale=stale,
        applicants=p.extra.get("applicants"), note=p.extra.get("note", ""),
        fit=fit, fit_terms=terms,
    )


def title_drops(postings: list[Posting]) -> list[tuple[Posting, str]]:
    """Postings in the person's markets whose title names a technical role but was ruled out,
    with the word that did it."""
    out = []
    for p in postings:
        word = filters.title_drop(p.title)
        if word and p.url and filters.market_of(p.location, p.remote) != "Other":
            out.append((p, word))
    return out


def prefilter(postings: list[Posting], known: set[str]) -> list[Posting]:
    keep = []
    for p in postings:
        if not p.url or job_key(p.url) in known:
            continue
        if not filters.title_ok(p.title):
            continue
        if filters.market_of(p.location, p.remote) == "Other":
            continue
        keep.append(p)
    return keep


async def harvest_board(client, board: Board, known: set[str], sem: asyncio.Semaphore) -> BoardResult:
    adapter = ADAPTERS.get(board.ats)
    if adapter is None:
        return BoardResult(board, ok=False, error=f"no adapter for '{board.ats}'")
    async with sem:
        try:
            postings = await adapter.fetch(client, board)
        except BoardError as exc:
            return BoardResult(board, ok=False, error=str(exc))
        except Exception as exc:  # a malformed payload shouldn't sink the whole run
            return BoardResult(board, ok=False, error=f"{type(exc).__name__}: {exc}"[:200])
    kept = prefilter(postings, known)

    async def enrich(p: Posting):
        if p.needs_detail and hasattr(adapter, "detail"):
            async with sem:
                try:
                    await adapter.detail(client, p)
                except Exception:
                    pass  # keep the posting; the model can open the URL itself
    await asyncio.gather(*(enrich(p) for p in kept))
    dropped = Counter(p.extra["drop"] for p in kept if p.extra.get("drop"))
    kept = [p for p in kept if not p.extra.get("closed") and not p.extra.get("drop")]
    candidates = [to_candidate(p, board) for p in kept]
    # The full posting can name a place the list didn't ("2 Locations"), so check again.
    elsewhere = sum(1 for c in candidates if c.market == "Other")
    if elsewhere:
        dropped["outside the markets, by the full posting"] += elsewhere
        candidates = [c for c in candidates if c.market != "Other"]
    # The age cut-off is mechanical (the board's own posting date past MAX_POSTING_AGE_DAYS),
    # so it is applied here rather than paid for in model turns.
    stale = sum(1 for c in candidates if c.looks_stale)
    if stale:
        dropped[f"stale: posted over {config.MAX_POSTING_AGE_DAYS} days ago"] += stale
        candidates = [c for c in candidates if not c.looks_stale]
    return BoardResult(board, ok=True, postings=len(postings),
                       candidates=candidates, dropped=dict(dropped), title_drops=title_drops(postings))


async def harvest(boards: list[Board], known: set[str]) -> list[BoardResult]:
    sem = asyncio.Semaphore(config.CONCURRENCY)
    async with make_client() as client:
        return await asyncio.gather(*(harvest_board(client, b, known, sem) for b in boards))


def _age(c: Candidate) -> int:
    return c.age_days if c.age_days is not None else 10_000


FRESH, RECENT, OLD = 0, 1, 2
_OLD_NOTE = re.compile(r"\d+\s*\+\s*days", re.I)  # Workday's "Posted 30+ Days Ago"


def freshness(c: Candidate) -> int:
    """FRESH (up to FRESH_DAYS old), RECENT, or OLD (past OLD_DAYS, or stale). A posting
    with no date counts as RECENT, unless its board says it is old ("30+ days ago")."""
    if c.looks_stale:
        return OLD
    if c.age_days is None:
        return OLD if _OLD_NOTE.search(c.posted_note or "") else RECENT
    if c.age_days <= config.FRESH_DAYS:
        return FRESH
    return RECENT if c.age_days <= config.OLD_DAYS else OLD


def _by_fit(group: list[Candidate]) -> list[Candidate]:
    return sorted(group, key=lambda c: (-(min(c.fit, 15) // 4), _age(c)))


def crowd_reason(postings_on_board: int | None, applicants: int | None) -> str:
    """Why a posting draws a crowd, or "" if it doesn't."""
    if applicants is not None and applicants >= config.CROWDED_APPLICANTS:
        return f"{applicants} applicants so far"
    if postings_on_board and postings_on_board >= config.LARGE_EMPLOYER_POSTINGS:
        return f"large employer ({postings_on_board} open roles)"
    return ""


# Where a posting without a score (no text, or not reached in time) stands among scored
# ones: a strong keyword match is worth a look before the many weak scores, others are not.
UNSCORED_STRONG, UNSCORED = 1.5, 0.3
CROWDED_FACTOR = 0.7


def score_value(c: Candidate) -> float:
    score = c.model_score
    if score is None:
        score = UNSCORED_STRONG if c.fit >= config.STRONG_FIT else UNSCORED
    return round(score * (CROWDED_FACTOR if c.crowded else 1), 2)


def _by_score(c: Candidate) -> tuple:
    """Market, then old postings last, then the best score. Freshness, new employers and the
    keyword score settle ties. Seniority is already in the score."""
    tier = freshness(c)
    return (filters.market_rank(c.market), tier == OLD, -score_value(c), tier,
            not c.new_employer, -c.fit, _age(c))


def rank(candidates: list[Candidate], scored: bool = False) -> list[Candidate]:
    """With `scored`, best score first within each market (see _by_score). Otherwise:

    Market priority first, then freshness: fresh postings, then recent, then old.
    Among fresh postings, strong matches to the profile (STRONG_FIT) come before the rest.
    Within each of those groups, crowded postings (large employers, many applicants) come
    after the rest, senior ones after the others, and within those, employers already
    recorded on an earlier run come after new ones. The per-run caps on crowded and senior
    postings hold wherever they are listed.

    Fresh postings are ordered best fit to the profile first: they are all new, and
    an early application is worth most there. Recent ones alternate between the best fit
    and the freshest, so strong keyword matches come early without burying generic roles
    (a plain "AI Engineer") that the keywords don't describe. Old ones go best fit first.
    """
    if scored:
        return sorted(candidates, key=_by_score)
    groups: dict[tuple, list[Candidate]] = {}
    for c in candidates:
        tier = freshness(c)
        weak = tier == FRESH and c.fit < config.STRONG_FIT
        groups.setdefault((filters.market_rank(c.market), tier, weak, bool(c.crowded),
                           bool(c.senior), not c.new_employer), []).append(c)
    out: list[Candidate] = []
    for key in sorted(groups):
        group = groups[key]
        if key[1] != RECENT:
            out.extend(_by_fit(group))
            continue
        seen: set[str] = set()
        for pair in zip(_by_fit(group), sorted(group, key=_age)):
            for c in pair:
                if c.id not in seen:
                    seen.add(c.id)
                    out.append(c)
    return out


def _main() -> int:
    from .registry import Registry
    from .ats import detect_board
    from .store import known_keys

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("urls", nargs="*", help="board or posting URLs to check instead of the registry")
    ap.add_argument("--show", type=int, default=5, help="candidates to print per board")
    args = ap.parse_args()
    problem = config.check_markets()
    if problem:
        print(problem, file=sys.stderr)
        return 2

    if args.urls:
        boards = [b for b in (detect_board(u) for u in args.urls) if b]
        if len(boards) < len(args.urls):
            print("Some URLs aren't on a supported job board and were ignored.", file=sys.stderr)
        known = set()
    else:
        boards = [e.board for e in Registry.load().active()]
        known = known_keys()
    if not boards:
        print("No boards to check.")
        return 1

    results = asyncio.run(harvest(boards, known))
    failed = 0
    for r in results:
        if r.ok:
            print(f"OK    {r.board.key:<55} {r.postings:>4} postings, {len(r.candidates):>3} candidates")
            for c in rank(r.candidates)[: args.show]:
                print(f"        - [{c.market}] {c.title} | {c.location} | {c.posted or c.posted_note or 'undated'}"
                      f"{' | desc ' + str(len(c.description)) + ' chars' if c.description else ' | NO DESCRIPTION'}")
        else:
            failed += 1
            print(f"FAIL  {r.board.key:<55} {r.error}")
    total = sum(len(r.candidates) for r in results)
    print(f"\n{len(results) - failed}/{len(results)} boards read, {total} candidates.")
    return 0 if failed < len(results) else 1


if __name__ == "__main__":
    sys.exit(_main())
