"""One run: harvest every registered board, then have Claude judge, discover and record.

    python -m jobagent.agent              # full run
    python -m jobagent.agent --dry-run    # harvest only, print the pool, no model calls
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import json
import os
import sys
import time
from collections import Counter
from dataclasses import replace
from datetime import date

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ProcessError, ResultMessage,
                              TextBlock, create_sdk_mcp_server, query, tool)

from . import archive, config, filters, poollog, postings, scorer, store
from .ats import detect_board, unsupported_system
from .ats import mycareersfuture as mcf
from .ats.base import make_client
from .discover import probe, scan_careers_pages
from .harvest import Candidate, BoardResult, crowd_reason, harvest, harvest_board, rank
from .prompt import KICKOFF, discovery_kickoff_text
from .prompt import system_prompt as build_system_prompt
from .registry import Registry


class Run:
    """State shared by the tools during one run."""

    def __init__(self, registry: Registry):
        self.registry = registry
        self.pool: dict[str, Candidate] = {}
        self.decided: set[str] = set()
        self.recorded = 0
        self.skipped = Counter()
        self.recorded_by_market = Counter()
        self.recorded_by_company = Counter()
        self.by_role: dict[str, str] = {}
        self.registered: list[str] = []
        self.back: list[str] = []  # disabled boards that answered again this run
        self.retired: list[str] = []  # boards disabled this run for never paying off
        self.board_results: list[BoardResult] = []
        self.outages: set[str] = set()  # job systems most of whose boards failed at once
        self.probed = 0
        self.scanned = 0  # careers pages opened by scan_careers_pages
        self.started = time.monotonic()
        self.session_ends = config.MAX_RUN_MINUTES  # minutes into the run
        self.logged = False  # runs.csv has this run's row
        self.pool_path = None  # where this run's pool is saved, once it is
        self.listed: set[str] = set()  # candidates the agent has been shown
        self.read: set[str] = set()  # and those whose full posting it opened
        self.opening: list[str] = []  # candidate ids in the order the agent was first offered them
        self.harvest_text = ""  # snapshot of the harvest, taken before the model starts
        # Companies recorded recently are held back so others get the slots.
        self.cooling = store.recently_recorded(config.COMPANY_COOLDOWN_DAYS)
        self.held_back = Counter()  # company -> candidates left out because of the cooldown
        # Every employer ever recorded, with its latest date: new employers are ranked first.
        self.history = store.employer_history()
        self._history_cache: dict[str, str] = {}
        self.recorded_crowded = 0
        self.recorded_senior = 0
        # company name -> open roles on the company's own board, from the registry's last check.
        self.board_sizes: dict[str, int] = {}
        for e in registry.entries.values():
            if e.ats != "mycareersfuture":
                self._note_size(e.company, int(e.postings or 0))

    def minutes(self) -> float:
        """Minutes since the run began."""
        return (time.monotonic() - self.started) / 60

    def minutes_left(self) -> float:
        return config.MAX_RUN_MINUTES - self.minutes()

    def wrapping_up(self) -> bool:
        """Close enough to the end of this session's time that no more searching should start."""
        return self.session_ends - self.minutes() < WRAP_UP_MINUTES

    def _outages(self, results: list[BoardResult]) -> set[str]:
        """Job systems more than half of whose working boards failed in this batch."""
        tried, failed = Counter(), Counter()
        for r in results:
            e = self.registry.entries.get(r.board.key)
            if e and e.enabled == "yes":  # boards being retried are expected to fail
                tried[r.board.ats] += 1
                failed[r.board.ats] += not r.ok
        return {a for a, n in tried.items() if n >= config.OUTAGE_MIN_BOARDS and failed[a] * 2 > n}

    def _note_size(self, company: str, postings: int) -> None:
        if store.company_key(company):
            self.board_sizes[company] = max(postings, self.board_sizes.get(company, 0))

    def crowd(self, company: str, applicants: int | None = None) -> str:
        """Why a posting at this company draws a crowd, or ""."""
        size = max((n for name, n in self.board_sizes.items() if store.same_employer(name, company)),
                   default=None)
        return crowd_reason(size, applicants)

    def last_recorded(self, company: str) -> str:
        """The latest date this employer had a job recorded, ever, or "" if never."""
        if company not in self._history_cache:
            self._history_cache[company] = max(
                (when for name, when in self.history.items() if store.same_employer(name, company)),
                default="")
        return self._history_cache[company]

    def cooling_since(self, company: str) -> str:
        """The date this employer last had a job recorded, if inside the cooldown, else ""."""
        return max((when for name, when in self.cooling.items() if store.same_employer(name, company)),
                   default="")

    def absorb(self, results: list[BoardResult]) -> None:
        """Add harvested candidates, keeping one copy of a job listed in several places.

        A role on both a company's own board and MyCareersFuture is kept as the board
        version (fuller detail); a role already in the tracker is dropped.
        """
        tracked = store.tracked_role_keys()
        for r in results:  # board sizes first, so a MyCareersFuture ad knows its employer's
            if r.ok and r.board.ats != "mycareersfuture":
                for c in r.candidates[:1]:
                    self._note_size(c.company, r.postings)
                self._note_size(r.board.company, r.postings)
        outages = self._outages(results)
        self.outages |= outages
        for r in results:
            self.board_results.append(r)
            self.registry.record_check(r.board.key, ok=r.ok, status=r.error,
                                       postings=r.postings, candidates=len(r.candidates),
                                       outage=r.board.ats in outages)
            if r.ok and self.registry.retire_if_unproductive(
                    r.board.key, recorded_elsewhere=bool(self.last_recorded(r.board.company))):
                self.retired.append(r.board.company or r.board.slug)
            for c in r.candidates:
                rk = store.role_key(c.company, c.title) + "|" + c.market
                if rk in tracked or c.id in self.pool:
                    continue
                if self.cooling_since(c.company):
                    self.held_back[c.company] += 1
                    continue
                other = self.by_role.get(rk)
                if other and other in self.pool:
                    if self.pool[other].board_key.startswith("mycareersfuture") and \
                            not c.board_key.startswith("mycareersfuture"):
                        del self.pool[other]
                    else:
                        continue
                c.recorded_before = self.last_recorded(c.company)
                self.pool[c.id] = c
                self.by_role[rk] = c.id
        # Tag after every board is in: a board read later (or registered mid-run) can make
        # an earlier MyCareersFuture ad from the same employer crowded.
        for c in self.pool.values():
            c.crowded = self.crowd(c.company, c.applicants)
            c.senior = filters.senior_reason(c.title, filters.experience_range(c.experience_hints))

    def open_candidates(self, market: str = "") -> list[Candidate]:
        """Undecided candidates, best first: one market's, every side market's ("side"), or all."""
        wanted = {m.lower() for m in config.SIDE_MARKETS} if market.lower() == SIDE else {market.lower()}
        return self.rank([c for c in self.pool.values() if c.id not in self.decided
                          and (not market or c.market.lower() in wanted)])

    def rank(self, candidates: list[Candidate]) -> list[Candidate]:
        """By the small model's score once this run has any (scorer.apply), else the usual order."""
        return rank(candidates, scored=any(c.model_score is not None for c in self.pool.values()))

    def market_counts(self) -> Counter:
        return Counter(c.market for c in self.open_candidates())


SIDE = "side"  # get_candidates' name for all the side markets in one list

# Before the time limit, minutes in which the search tools only ask for the summary.
WRAP_UP_MINUTES = 5
TIME_UP = ("This run is almost out of time, so no more searching. Record or skip what you have "
           "already read, then write the summary and stop.")

# Shorter than this is a summary or a fragment, not a posting a CV can be tailored from.
MIN_POSTING_TEXT = 300


def background_text() -> str:
    """The candidate's background as the agent reads it.

    Built from profile/cv_source.yaml when it exists, the same file every tailored CV comes
    from, so the agent judges against everything the CVs can draw on and nothing goes out
    of date in a second copy. Contact details are left out: the agent has no use for them.
    """
    import yaml
    src = yaml.safe_load(config.CV_SOURCE_PATH.read_text(encoding="utf-8")) or {}
    out = [src.get("name", ""), src.get("headline", ""), ""]
    if src.get("summary"):
        out += ["Summary: " + " ".join(str(src["summary"]).split()), ""]
    for group in src.get("skills") or []:
        out.append(f"{group.get('label', 'Skills')}: {', '.join(map(str, group.get('items') or []))}")
    for title, section in (("Experience", "experience"), ("Projects", "projects")):
        entries = src.get(section) or []
        if entries:
            out += ["", title]
        for e in entries:
            head = " | ".join(str(x) for x in (e.get("title"), e.get("org") or e.get("venue"),
                                               e.get("location"), e.get("dates")) if x)
            out.append(f"- {head}")
            out += [f"  - {' '.join(str(b.get('text', '')).split())}" for b in e.get("bullets") or []]
    if src.get("education"):
        out += ["", "Education"]
    for ed in src.get("education") or []:
        line = " | ".join(str(x) for x in (ed.get("degree"), ed.get("school"), ed.get("location"),
                                           ed.get("dates")) if x)
        if ed.get("coursework"):
            line += f". Coursework: {', '.join(ed['coursework'])}"
        out.append(f"- {line}")
    return "\n".join(out).strip()


def kickoff_start() -> str:
    """Where the run begins: the first market in priority order, the same order the
    system prompt gives."""
    return f"Begin with {filters.MARKET_ORDER[0]}."


def text_result(payload) -> dict:
    body = payload if isinstance(payload, str) else json.dumps(payload, indent=1, ensure_ascii=False)
    return {"content": [{"type": "text", "text": body}]}


ADD_JOBS_SCHEMA = {
    "type": "object",
    "properties": {"jobs": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "candidate_id": {"type": "string",
                             "description": "The pool id, when the job came from get_candidates or "
                                            "register_board. Missing fields are filled from the pool."},
            "company": {"type": "string"},
            "role": {"type": "string", "description": "Exact job title as posted"},
            "location": {"type": "string", "description": "City, or 'Remote'"},
            "posted": {"type": "string", "description":
                       "Date the employer's own listing says it was posted or last reposted, as "
                       "YYYY-MM-DD (resolve 'posted 3 days ago' against today). Never guess and "
                       "never take it from an aggregator. Jobs with no date, or posted more than "
                       f"{config.MAX_POSTING_AGE_DAYS} days ago, are refused. For a pool candidate "
                       "the board's own date is used when it has one."},
            "deadline_or_start": {"type": "string", "description": "Labelled, e.g. 'deadline 2026-11-30' "
                                                                   "or 'starts Jan 2027'. Empty if neither."},
            "compensation": {"type": "string", "description": "Salary range if stated, else empty"},
            "experience": {"type": "string", "description": "Stated experience requirement in short form, "
                                                            "e.g. '5–10 yrs', '3+ yrs preferred'. Empty if "
                                                            "not stated. For pool candidates it is filled "
                                                            "from the posting if you leave it empty."},
            "url": {"type": "string", "description": "Direct link to the posting; only URLs you opened "
                                                     "or that came from the pool"},
            "why": {"type": "string", "description": "One sentence on why this fits, naming any gap"},
            "missing_must_haves": {"type": "array", "items": {"type": "string"}, "description":
                                   "What rules the job out: a core skill (what the job is mainly "
                                   "about), spoken language or licence the background doesn't show, "
                                   "e.g. ['Java'] for a Java developer job. Other gaps go in `why`. "
                                   "Read the full posting first. [] if none."},
            "posting_text": {"type": "string", "description":
                             "Only for a job without candidate_id (or a pool candidate that had no "
                             "description): the posting as you read it, copied rather than "
                             "summarised: responsibilities, requirements, and anything it says "
                             "about a cover letter. The CV for this job is tailored from it."},
        },
        "required": ["why"] + (["missing_must_haves"] if config.SKIP_MISSING_MUST_HAVES else []),
    }}},
    "required": ["jobs"],
}

MISSING_QUOTE = ("Only for a missing must-have: the posting's own words that require it, copied "
                 "exactly, at most one sentence")

SKIP_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"candidate_id": {"type": "string"},
                       "reason": {"type": "string", "description": "Which skip-list criterion, briefly"},
                       "missing_must_haves": {"type": "array", "items": {"type": "string"},
                                              "description": "Only when skipping for a missing "
                                                             "must-have: each one, e.g. ['Go']"},
                       "requirement_quote": {"type": "string", "description": MISSING_QUOTE}},
        "required": ["candidate_id", "reason"],
    }}},
    "required": ["items"],
}


def build_tools(run: Run):
    @tool("get_candidates", "List undecided candidates from the harvested pool for one market, best "
          f"first. Markets: {', '.join(filters.MARKET_ORDER)}"
          + (f", or '{SIDE}' for {', '.join(config.SIDE_MARKETS)} in one list. "
             if len(config.SIDE_MARKETS) > 1 else ". ") +
          "Optionally only those from one source (e.g. 'mycareersfuture').",
          {"type": "object", "properties": {
              "market": {"type": "string"},
              "source": {"type": "string", "description": "Optional: an adapter name, e.g. 'mycareersfuture'"},
              "offset": {"type": "integer", "default": 0},
              "limit": {"type": "integer", "default": 15}},
           "required": ["market"]})
    async def get_candidates(args):
        if run.wrapping_up():
            return text_result(TIME_UP)
        items = run.open_candidates(args["market"])
        if args.get("source"):
            items = [c for c in items if c.board_key.startswith(args["source"].lower() + ":")]
        off, lim = int(args.get("offset") or 0), min(int(args.get("limit") or 15), 30)
        run.listed.update(c.id for c in items[off: off + lim])
        return text_result({"market": args["market"], "total_open": len(items), "offset": off,
                            "candidates": [c.summary() for c in items[off: off + lim]],
                            "other_markets_open": dict(run.market_counts())})

    @tool("get_posting", "Full text of a pool candidate's posting.",
          {"type": "object", "properties": {"candidate_id": {"type": "string"}},
           "required": ["candidate_id"]})
    async def get_posting(args):
        c = run.pool.get(args["candidate_id"])
        if not c:
            return text_result("No such candidate id.")
        run.read.add(c.id)
        return text_result({"id": c.id, "company": c.company, "title": c.title,
                            "location": c.location, "posted": c.posted or c.posted_note,
                            "compensation": c.compensation, "url": c.url, "apply_url": c.apply_url,
                            "description": c.description[: config.DESCRIPTION_CHARS]
                            or "(The board API gave no description. Open the url with WebFetch.)"})

    @tool("add_jobs", "Record jobs that fit in the tracker. Duplicates are rejected automatically. "
          "Refuses anything past this run's limit"
          + "".join(f", {m} jobs past {n}" for m, n in config.SIDE_MARKETS.items())
          + f", and more than {config.MAX_PER_COMPANY} from one company.", ADD_JOBS_SCHEMA)
    async def add_jobs(args):
        room = config.MAX_NEW_JOBS - run.recorded
        side_room = {m: n - run.recorded_by_market[m] for m, n in config.SIDE_MARKETS.items()}
        company_used = Counter(run.recorded_by_company)
        market_used = Counter(run.recorded_by_market)
        slots = config.market_slots()
        batch_ids = {j.get("candidate_id") for j in args.get("jobs") or []}

        crowded_used = run.recorded_crowded
        senior_used = run.recorded_senior

        def judged(market: str) -> int:
            return run.skipped[market] + run.recorded_by_market[market]

        def still_waiting(market: str) -> bool:
            """The market has had less than a fair look (MARKET_RELEASE_AFTER judged) and has
            open candidates this run could still record: not in this call, not from a
            company that has used up its slots, and not crowded or senior once those are
            used up (they wait for a later run)."""
            if judged(market) >= config.MARKET_RELEASE_AFTER:
                return False
            return any(c2.id not in batch_ids
                       and sum(n for k, n in company_used.items()
                               if store.same_employer(k, c2.company)) < config.MAX_PER_COMPANY
                       and not (c2.crowded and crowded_used >= config.MAX_CROWDED_PER_RUN)
                       and not (c2.senior and senior_used >= config.MAX_SENIOR_PER_RUN)
                       for c2 in run.open_candidates(market))
        jobs, refused, no_text = [], [], []
        for job in args.get("jobs") or []:
            cid = job.pop("candidate_id", "") or ""
            given_text = (job.pop("posting_text", "") or "").strip()
            missing = job.pop("missing_must_haves", None)
            c = run.pool.get(cid)
            if c:
                defaults = {"company": c.company, "role": c.title, "location": c.location,
                            "posted": c.posted, "compensation": c.compensation, "url": c.url,
                            "experience": filters.experience_range(c.experience_hints)}
                for k, v in defaults.items():
                    if not job.get(k):
                        job[k] = v
                job["market"] = c.market
            else:
                job["market"] = filters.market_of(job.get("location", ""))
            if not job.get("url") or not job.get("company") or not job.get("role"):
                refused.append({"role": job.get("role"), "reason": "need company, role and url "
                                                                   "(or a valid candidate_id)"})
                continue
            if c and c.posted:
                job["posted"] = c.posted  # the board's own date, not a reading of the page
            age = filters.posting_age(job.get("posted", ""))
            if age is None:
                refused.append({"role": job.get("role"), "reason":
                                "no posting date. Open the employer's own listing and pass the date "
                                "it was posted or reposted as YYYY-MM-DD in `posted`. A job whose "
                                "date can't be found is not recorded: skip it as 'no posting date'"})
                continue
            if age > config.MAX_POSTING_AGE_DAYS:
                refused.append({"role": job.get("role"), "reason":
                                f"posted {age} days ago ({job['posted']}); only jobs posted or reposted "
                                f"in the last {config.MAX_POSTING_AGE_DAYS} days are recorded. Skip it "
                                "as stale"})
                continue
            if config.SKIP_MISSING_MUST_HAVES:
                if not isinstance(missing, list):
                    refused.append({"role": job.get("role"), "reason":
                                    "pass `missing_must_haves`: read the posting's requirements and list "
                                    "each core skill, language or licence the background doesn't "
                                    "show, or [] if none"})
                    continue
                missing = [str(m).strip() for m in missing if str(m).strip()]
                if missing:
                    poollog.log_must_have(url=job["url"], company=job["company"], role=job["role"],
                                          market=job["market"], missing=missing, source="add_jobs",
                                          text=c.description if c else given_text)
                    refused.append({"role": job.get("role"), "reason":
                                    f"missing must-haves: {', '.join(missing)}. Skip it with the reason "
                                    f"'missing must-have: {', '.join(missing)}', and pass "
                                    "`missing_must_haves` and `requirement_quote`"})
                    continue
            if mcf.is_listing(job["url"]):
                refused.append({"role": job.get("role"), "reason": mcf.NOT_A_ROUTE})
                continue
            if len(jobs) >= room:
                refused.append({"role": job.get("role"), "reason": "run limit reached"})
                continue
            if job["market"] in side_room and side_room[job["market"]] <= 0:
                refused.append({"role": job.get("role"),
                                "reason": f"{job['market']} cap ({config.SIDE_MARKETS[job['market']]}) "
                                          "reached for this run"})
                continue
            if job["market"] == "Other":
                refused.append({"role": job.get("role"),
                                "reason": "outside this person's markets: " + ", ".join(config.MARKET_TIERS)})
                continue
            market = job["market"]
            if market in slots and market_used[market] >= slots[market]:
                # Over its share: only once every market still under its share is done.
                waiting = [m for m in slots if m != market and market_used[m] < slots[m]
                           and still_waiting(m)]
                if waiting:
                    more = ", ".join(f"{m} {config.MARKET_RELEASE_AFTER - judged(m)}" for m in waiting)
                    refused.append({"role": job.get("role"),
                                    "reason": f"{market} has its share ({slots[market]}) while "
                                              f"{' and '.join(waiting)} still has candidates; judge "
                                              f"{waiting[0]} next and leave this one undecided. Its "
                                              f"spare slots open up after more judged there "
                                              f"(still to judge: {more})"})
                    continue
            company = store.company_key(job["company"])
            since = run.cooling_since(job["company"])
            if since:
                refused.append({"role": job.get("role"),
                                "reason": f"{job['company']} had a job recorded on {since}; "
                                          f"companies are held back for {config.COMPANY_COOLDOWN_DAYS} "
                                          "days so others get the slots. Leave it for a later run"})
                continue
            crowded = (c.crowded if c else "") or run.crowd(job["company"])
            if crowded and crowded_used >= config.MAX_CROWDED_PER_RUN:
                refused.append({"role": job.get("role"),
                                "reason": f"crowded posting ({crowded}), and this run already has "
                                          f"{config.MAX_CROWDED_PER_RUN}. Leave it undecided and "
                                          "look for a less contested employer"})
                continue
            senior = filters.senior_reason(job.get("role", ""), job.get("experience", "")) \
                or (c.senior if c else "")
            if senior and senior_used >= config.MAX_SENIOR_PER_RUN:
                refused.append({"role": job.get("role"),
                                "reason": f"senior role ({senior}), and this run already has "
                                          f"{config.MAX_SENIOR_PER_RUN}. Leave it undecided and "
                                          "prefer a role at an earlier career stage"})
                continue
            if sum(n for k, n in company_used.items()
                   if store.same_employer(k, company)) >= config.MAX_PER_COMPANY:
                refused.append({"role": job.get("role"),
                                "reason": f"{job['company']} already has {config.MAX_PER_COMPANY} this run; "
                                          "leave its other roles undecided for a later run"})
                continue
            if market in side_room:
                side_room[market] -= 1
            if crowded:
                crowded_used += 1
            job["_crowded"] = bool(crowded)
            if senior:
                senior_used += 1
            job["_senior"] = bool(senior)
            company_used[company] += 1
            market_used[job["market"]] += 1
            job["_company"] = company
            job["_board"] = c.board_key if c else ""
            jobs.append(job)
            if c:
                run.decided.add(cid)  # only once accepted; refused ones stay for next run
            # Keep the text the decision was made on; tailoring reads it later. The board's
            # own text when there is one, else what the agent read on the page.
            if c and c.description:
                postings.save(url=job["url"], company=job["company"], role=job["role"],
                              text=c.description, source=c.board_key)
            elif len(given_text) >= MIN_POSTING_TEXT:
                postings.save(url=job["url"], company=job["company"], role=job["role"],
                              text=given_text, source="agent")
            else:
                no_text.append(job["role"])
        result = store.append_jobs(jobs)
        added_urls = {store.job_key(j["url"]) for j in store.read_jobs()[-result["added"]:]} \
            if result["added"] else set()
        for job in jobs:
            if store.job_key(job["url"]) in added_urls:
                run.recorded_by_market[job["market"]] += 1
                run.recorded_by_company[job["_company"]] += 1
                run.recorded_crowded += job["_crowded"]
                run.recorded_senior += job["_senior"]
                if job["_board"]:
                    run.registry.record_recorded(job["_board"])
        run.recorded += result["added"]
        if result["added"]:
            run.registry.save()
        result["rejected"] = result["rejected"] + refused
        if no_text:
            result["note"] = (f"No posting_text for: {', '.join(no_text)}. The CV step will try to "
                              "read the page itself; if it can't, no CV is made. Pass posting_text "
                              "next time.")
        result["recorded_this_run"] = run.recorded
        result["remaining_slots"] = max(0, config.MAX_NEW_JOBS - run.recorded)
        for m, n in config.SIDE_MARKETS.items():
            result.setdefault("remaining_side_market_slots", {})[m] = max(
                0, min(result["remaining_slots"], n - run.recorded_by_market[m]))
        return text_result(result)

    @tool("skip_candidates", "Mark pool candidates as judged and not a fit, with the reason. "
          "They won't be shown again on later runs.", SKIP_SCHEMA)
    async def skip_candidates(args):
        rows = []
        for item in args.get("items") or []:
            c = run.pool.get(item.get("candidate_id", ""))
            if not c:
                continue
            run.decided.add(c.id)
            run.skipped[c.market] += 1
            rows.append({"url": c.url, "decision": "skipped", "reason": item.get("reason", ""),
                         "company": c.company, "role": c.title})
            missing = [str(m).strip() for m in item.get("missing_must_haves") or [] if str(m).strip()]
            if missing or "must-have" in rows[-1]["reason"].lower():
                poollog.log_must_have(url=c.url, company=c.company, role=c.title, market=c.market,
                                      missing=missing or [rows[-1]["reason"]], source="skip_candidates",
                                      quote=item.get("requirement_quote") or "", text=c.description)
        n = store.mark_seen(rows)
        return text_result({"skipped": n})

    @tool("register_board", "Add a company's job board to the registry from any URL on it (a posting "
          "or the board itself), harvest it now, and return its new candidates. Works for "
          "Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee and Workday.",
          {"type": "object", "properties": {
              "url": {"type": "string"},
              "company": {"type": "string", "description": "Company name as you'd want it shown"}},
           "required": ["url", "company"]})
    async def register_board(args):
        if run.wrapping_up():
            return text_result(TIME_UP)
        url, company = args["url"], args.get("company", "")
        board = detect_board(url, company)
        if board is None:
            system = unsupported_system(url)
            return text_result(f"Not a supported job board{f' ({system})' if system else ''}. "
                               "Treat roles there with Step 3 (open search and verification).")
        entry, new = run.registry.add(board, company, source="discovered")
        if not new and any(r.board.key == entry.key for r in run.board_results):
            open_here = [c for c in run.open_candidates() if c.board_key == entry.key]
            return text_result({"status": "already registered and harvested this run",
                                "open_candidates": [c.summary() for c in open_here[:15]]})
        async with make_client() as client:
            result = await harvest_board(client, entry.board, store.known_keys(), asyncio.Semaphore(4))
        run.absorb([result])
        run.registry.save()  # now, not at the end: a run that is killed must not lose the board
        if not result.ok:
            return text_result(f"Registered, but the board could not be read: {result.error}")
        run.registered.append(f"{entry.company} ({entry.ats})")
        # Only what made it into the pool: absorb() leaves out companies on hold-back, roles
        # already tracked and duplicates, and add_jobs would refuse those anyway.
        found = [c for c in result.candidates if c.id in run.pool and c.id not in run.decided]
        # In a thread: the session's other work goes on while the board's postings are scored.
        await asyncio.to_thread(scorer.daily, found, min(1.0, run.session_ends - run.minutes()))
        found = run.rank(found)
        left_out = len(result.candidates) - len(found)
        notes = []
        if left_out:
            notes.append(f"{left_out} more left out (company on hold-back, already tracked, "
                         "or the same role listed elsewhere).")
        if len(found) > 20:
            notes.append("More via get_candidates.")
        return text_result({"status": "registered" if new else "re-harvested",
                            "board": entry.key, "postings_on_board": result.postings,
                            "new_candidates": len(found),
                            "candidates": [c.summary() for c in found[:20]],
                            "note": " ".join(notes)})

    @tool("find_boards", "Given company names, check Greenhouse, Lever, Ashby, SmartRecruiters, Workable "
          "and Recruitee for a job board with open postings, by trying likely slugs. Returns each hit's "
          "board_url, posting count and sample titles and locations. Nothing is registered: check the "
          "sample looks like that company, then pass board_url to register_board. Up to 15 names a call.",
          {"type": "object", "properties": {"companies": {"type": "array", "items": {"type": "string"}}},
           "required": ["companies"]})
    async def find_boards(args):
        if run.wrapping_up():
            return text_result(TIME_UP)
        names = [n for n in (args.get("companies") or []) if n.strip()][:15]
        result = await probe(names, known_keys=set(run.registry.entries))
        run.probed += len(names)
        return text_result(result)

    @tool("scan_careers_pages", "Open companies' own careers pages and list the job boards each one "
          "links to or embeds (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee, Workday), "
          "plus other hiring systems it uses and, when it shows no board, its links onward to the job "
          "list. Pass the careers page URLs (up to 15) you found with WebSearch; pass a board_url it "
          "returns to register_board. Faster and more reliable than WebFetch for this: a summarised "
          "page loses the board address.",
          {"type": "object", "properties": {"urls": {"type": "array", "items": {"type": "string"}}},
           "required": ["urls"]})
    async def scan_careers_pages_tool(args):
        if run.wrapping_up():
            return text_result(TIME_UP)
        urls = [u.strip() for u in (args.get("urls") or []) if u and u.strip()][:15]
        result = await scan_careers_pages(urls, known_keys=set(run.registry.entries))
        run.scanned += len(urls)
        return text_result(result)

    @tool("is_known", "Check whether posting URLs are already tracked or already judged.",
          {"type": "object", "properties": {"urls": {"type": "array", "items": {"type": "string"}}},
           "required": ["urls"]})
    async def is_known(args):
        known = store.known_keys()
        return text_result({u: bool(store.key_aliases(store.job_key(u)) & known)
                            for u in args.get("urls") or []})

    return [get_candidates, get_posting, add_jobs, skip_candidates, register_board, find_boards,
            scan_careers_pages_tool, is_known]


def harvest_summary(run: Run) -> str:
    ok = [r for r in run.board_results if r.ok]
    failed = [r for r in run.board_results if not r.ok]
    lines = [f"- Boards read: {len(ok)} of {len(run.board_results)}; "
             f"{sum(r.postings for r in ok)} postings scanned; {len(run.pool)} candidates in the pool."]
    counts = run.market_counts()
    lines.append("- Pool by market: " + (", ".join(f"{m} {counts[m]}" for m in filters.MARKET_ORDER
                                                    if counts.get(m)) or "empty"))
    stale = 0
    for r in ok:
        for reason, n in r.dropped.items():
            if reason.startswith("stale"):
                stale += n
                continue
            lines.append(f"- Dropped from {r.board.company or r.board.slug}: {n} ({reason}).")
    if stale:
        lines.append(f"- Dropped as stale (posted or reposted over {config.MAX_POSTING_AGE_DAYS} days "
                     f"ago on the employer's own board): {stale}.")
    if run.held_back:
        lines.append(f"- Held back (a job recorded in the last {config.COMPANY_COOLDOWN_DAYS} days): "
                     f"{sum(run.held_back.values())} candidates from "
                     + ", ".join(sorted(run.held_back)) + ".")
    crowded = sum(1 for c in run.open_candidates() if c.crowded)
    if crowded:
        lines.append(f"- Crowded candidates (large employers or many applicants): {crowded}; "
                     f"at most {config.MAX_CROWDED_PER_RUN} can be recorded this run.")
    senior = sum(1 for c in run.open_candidates() if c.senior)
    if senior:
        lines.append(f"- Senior candidates (senior title or {config.SENIOR_MIN_YEARS}+ years asked): "
                     f"{senior}; at most {config.MAX_SENIOR_PER_RUN} can be recorded this run.")
    if run.retired:
        lines.append(f"- Boards retired (over {config.BOARD_RETIRE_AFTER} candidates, none ever recorded; "
                     "re-enable in boards.csv): " + ", ".join(run.retired) + ". Their candidates are "
                     "still in this run's pool.")
    for r in failed:
        lines.append(f"- Board failed: {r.board.company or r.board.slug} ({r.board.ats}): {r.error}")
    if run.outages:
        lines.append(f"- Most boards on {', '.join(sorted(run.outages))} failed together, so it is "
                     "treated as an outage: no board is disabled for it.")
    if run.back:
        lines.append("- Boards switched back on (they answer again): " + ", ".join(run.back) + ".")
    if not run.board_results:
        lines.append("- The registry is empty, so the pool is empty: each market is discovery only.")
    return "\n".join(lines)


def replace_last_run_row(row: dict) -> None:
    """Rewrite the row this run already wrote with its final figures."""
    with open(config.RUNS_CSV, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields, rows = reader.fieldnames or list(row), list(reader)
    rows[-1:] = [row]
    tmp = config.RUNS_CSV.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(config.RUNS_CSV)


def append_run_row(row: dict) -> None:
    """Add a row to runs.csv under the right headings.

    A file written by an older version has fewer columns in its header. Rows appended to it
    with the current columns used to land one column off (the `probed` count under
    `cost_usd`, the cost under `turns`), so such a file is rewritten once with the current
    header: rows as long as the old header are read by it, rows as long as the current
    columns by those.
    """
    path = config.RUNS_CSV
    fields = list(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.stat().st_size == 0:
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerow(row)
        return
    with open(path, newline="", encoding="utf-8") as f:
        lines = list(csv.reader(f))
    header, body = lines[0], [r for r in lines[1:] if r]
    if header == fields:
        with open(path, "a", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=fields).writerow(row)
        return
    columns = fields + [c for c in header if c and c not in fields]
    rows = []
    for r in body:
        names = fields if len(r) == len(fields) and len(r) != len(header) else header
        rows.append(dict(zip(names, r)))
    tmp = path.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows + [row])
    tmp.replace(path)


def log_run(run: Run, results: list[ResultMessage], final_text: str, unfinished: str = "") -> None:
    """One runs.csv row for the whole run; cost and turns add up both sessions.

    Called with `unfinished` (what is about to start) before each long step, so a run that is
    killed still leaves its row; the next call replaces that row.
    """
    discovery = results[1] if len(results) > 1 else None
    ended = [r.subtype if r else "stopped" for r in results]
    results = [r for r in results if r]
    cost = sum(r.total_cost_usd or 0 for r in results)
    row = {
        "date": date.today().isoformat(),
        "boards": len(run.board_results),
        "boards_failed": sum(1 for r in run.board_results if not r.ok),
        "postings": sum(r.postings for r in run.board_results),
        "pool": len(run.pool),
        "recorded": run.recorded,
        "skipped": sum(run.skipped.values()),
        "registered": len(run.registered),
        "probed": run.probed,
        "cost_usd": f"{cost:.2f}" if results else "",
        "turns": sum(r.num_turns or 0 for r in results) if results else "",
        "outcome": " + ".join(ended + ([f"cut off during {unfinished}"] if unfinished else []))
                   or "no result",
        "summary": " ".join(final_text.split())[:500],
        "discovery_cost_usd": f"{discovery.total_cost_usd or 0:.2f}" if discovery else "",
        "pages_scanned": run.scanned,
        "minutes": f"{run.minutes():.0f}",
        "version": poollog.version(),
    }
    (replace_last_run_row if run.logged else append_run_row)(row)
    run.logged = True
    if unfinished:
        return

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(f"## Job agent run, {row['date']}\n\n")
            f.write(f"Recorded **{run.recorded}**, skipped {row['skipped']}, "
                    f"registered {row['registered']} new boards. "
                    f"Cost ${row['cost_usd'] or '?'} over {row['turns']} turns ({row['outcome']}).\n\n")
            if run.recorded_by_market:
                f.write("By market: " + ", ".join(f"{m} {n}" for m, n in run.recorded_by_market.items()) + "\n\n")
            f.write("### Harvest (before the agent started)\n\n" + run.harvest_text + "\n\n")
            left = run.market_counts()
            f.write("Left undecided for later runs: " + (", ".join(
                f"{m} {left[m]}" for m in filters.MARKET_ORDER if left.get(m)) or "none") + "\n\n")
            f.write(f"Companies probed for boards: {run.probed}. Careers pages scanned: {run.scanned}.\n\n")
            if final_text:
                f.write("### Agent summary\n\n" + final_text + "\n")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="harvest and print the pool; no model calls")
    args = ap.parse_args()

    if not config.CRITERIA_PATH.exists() or not config.CV_SOURCE_PATH.exists():
        print(f"Missing {config.CRITERIA_PATH} or {config.CV_SOURCE_PATH}. "
              "Set JOBAGENT_HOME to your private folder.", file=sys.stderr)
        return 2
    problem = config.check_markets()
    if not problem and not args.dry_run and not (os.environ.get("ANTHROPIC_API_KEY")
                                                 or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")):
        problem = ("ANTHROPIC_API_KEY is not set. In GitHub Actions it comes from the repository "
                   "secret of that name; locally, export it first (or use --dry-run).")
    if problem:
        print(problem, file=sys.stderr)
        return 2

    if not args.dry_run:
        # Jobs marked applied (yes or no) leave the tracker for data/archive/ before
        # anything else, so the CV tailoring that follows never works on them.
        archived, declined = archive.archive_marked()
        for row in archived:
            print(f"Archived (applied): {row.get('company')}: {row.get('role')}", flush=True)
        for row in declined:
            print(f"Removed (not applying): {row.get('company')}: {row.get('role')}", flush=True)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if (archived or declined) and summary_path:
            with open(summary_path, "a", encoding="utf-8") as f:
                f.write(f"Archived {len(archived)} job(s) marked applied; removed {len(declined)} "
                        "marked not applying.\n\n")

    registry = Registry.load()
    run = Run(registry)
    retried = registry.due_for_retry()
    run.absorb(await harvest([e.board for e in registry.active() + retried], store.known_keys()))
    run.back = sorted(e.company for e in retried if e.enabled == "yes")
    run.harvest_text = harvest_summary(run)
    print(run.harvest_text, flush=True)

    if args.dry_run:
        no_desc = sum(1 for c in run.pool.values() if not c.description)
        print(f"- Without a description: {no_desc}.")
        for c in run.open_candidates()[:60]:
            flags = ("" if c.description else " | NO DESCRIPTION") + (" | NEW EMPLOYER" if c.new_employer else "")
            print(f"  [{c.market}] {c.company}: {c.title} | {c.location} | "
                  f"{c.posted or c.posted_note or 'undated'}{flags}")
        return 0

    registry.save()  # keep board health even if the model step fails
    scorer.daily(run.open_candidates())
    run.opening = [c.id for c in run.open_candidates()]
    poollog.save_title_drops(run.board_results)
    poollog.save_pool(run)
    log_run(run, [], "", unfinished="judging")
    system_prompt = build_system_prompt(
        today=date.today().isoformat(), resume=background_text(),
        criteria=config.CRITERIA_PATH.read_text(encoding="utf-8"),
        scored=any(c.model_score is not None for c in run.pool.values()))

    server = create_sdk_mcp_server(name="jobs", version="2.0.0", tools=build_tools(run))
    tool_names = [f"mcp__jobs__{n}" for n in ("get_candidates", "get_posting", "add_jobs",
                                              "skip_candidates", "register_board", "find_boards",
                                              "scan_careers_pages", "is_known")]
    options = ClaudeAgentOptions(
        system_prompt=system_prompt,
        mcp_servers={"jobs": server},
        tools=tool_names + ["WebSearch", "WebFetch"],
        allowed_tools=tool_names + ["WebSearch", "WebFetch"],
        permission_mode="dontAsk",
        model=config.MODEL,
        setting_sources=[],
        strict_mcp_config=True,
        max_budget_usd=config.MAX_BUDGET_USD,
    )

    final_text, results = "", []
    try:
        judging_budget = config.MAX_BUDGET_USD * (1 - max(0.0, min(config.DISCOVERY_RESERVE, 0.9)))
        kickoff = KICKOFF.format(harvest_summary=run.harvest_text, start=kickoff_start())
        # When discovery has a budget it is also left enough time to be worth starting.
        reserve = 2 * WRAP_UP_MINUTES if discovery_budget(judging_budget) >= config.DISCOVERY_MIN_USD else 0
        run.session_ends = config.MAX_RUN_MINUTES - reserve
        text, result = await _session(kickoff, replace(options, max_budget_usd=judging_budget),
                                      minutes=run.minutes_left() - reserve)
        run.session_ends = config.MAX_RUN_MINUTES
        final_text, results = text, [result]
        registry.save()
        poollog.save_pool(run)
        spent = (result.total_cost_usd or 0) if result else judging_budget
        left = discovery_budget(spent)
        if left >= config.DISCOVERY_MIN_USD and not run.wrapping_up():
            log_run(run, results, final_text, unfinished="discovery")
            print(f"\n--- Discovery session (${left:.2f}) ---", flush=True)
            text, result = await _session(discovery_kickoff(run, left), replace(options, max_budget_usd=left),
                                          minutes=run.minutes_left())
            results.append(result)
            if text:
                final_text = f"{final_text}\n\nDiscovery session: {text}"
    finally:
        registry.save()
        log_run(run, results, final_text)
        poollog.save_pool(run)
    return 0


def discovery_budget(judging_spent: float) -> float:
    """The discovery session's budget: what judging left of MAX_BUDGET_USD (when a reserve is
    kept), plus DISCOVERY_EXTRA_USD on top. Under DISCOVERY_MIN_USD, no session runs."""
    left = max(0.0, config.MAX_BUDGET_USD - judging_spent) if config.DISCOVERY_RESERVE > 0 else 0.0
    return round(left + max(0.0, config.DISCOVERY_EXTRA_USD), 2)


# Result subtypes that mean a session ran out of budget or turns, not that it broke.
LIMIT_SUBTYPES = {"error_max_budget_usd", "error_max_turns"}


async def _session(prompt: str, options: ClaudeAgentOptions,
                   minutes: float | None = None) -> tuple[str, ResultMessage | None]:
    """One agent session; returns its last text and its result message.

    Reaching the budget or turn limit is a normal end, not a failure: the CLI reports it
    as an error result and exits 1, and newer SDKs then raise ResultError. Everything the
    session recorded is already saved, so that exception is swallowed and the result kept.
    Running past `minutes` ends the session the same way, without a result (its cost is lost).
    """
    final_text, result = "", None
    try:
        async with asyncio.timeout(None if minutes is None else max(1.0, minutes * 60)), \
                contextlib.aclosing(query(prompt=prompt, options=options)) as messages:
            async for msg in messages:
                if isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        if isinstance(block, TextBlock) and block.text.strip():
                            print(block.text, flush=True)
                            final_text = block.text
                elif isinstance(msg, ResultMessage):
                    result = msg
                    print(f"\nCost: ${msg.total_cost_usd or 0:.2f}  Turns: {msg.num_turns}  ({msg.subtype})")
    except TimeoutError:
        print("Session stopped: the run is out of time. What it recorded is saved.", flush=True)
    except ProcessError:
        if result is None or result.subtype not in LIMIT_SUBTYPES:
            raise
        print(f"Session stopped at its limit ({result.subtype}); continuing.", flush=True)
    return final_text, result


def discovery_kickoff(run: Run, budget: float = 0.0) -> str:
    """Start of the discovery session: what the judging session left behind."""
    markets = Counter()
    for e in run.registry.active():
        if e.ats != "mycareersfuture":
            markets.update({c.market for c in run.pool.values() if c.board_key == e.key} or {"no open candidates"})
    return discovery_kickoff_text(
        recorded=run.recorded, registered=", ".join(run.registered) or "none",
        registry_markets=", ".join(f"{m} {markets[m]}" for m in filters.MARKET_ORDER + ["no open candidates"]
                                   if markets.get(m)) or "unknown",
        board_counts=dict(markets), budget=budget,
        recent_employers=list(store.recent_employer_names(RECENT_EMPLOYER_DAYS)),
        recent_days=RECENT_EMPLOYER_DAYS)


# Employers recorded this recently are listed in the discovery kickoff so it looks elsewhere.
RECENT_EMPLOYER_DAYS = 60


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
