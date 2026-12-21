"""Application packets: every question of a job's form with its proposed answer.

A packet is written to data/packets/<job id>.json in the private data repo, one per job
in jobs.csv that is not yet applied to and whose CV is ready. Its `status` says what
happens next:

  review       every required question is answered; you approve it on the tracker page
  needs_you    some required question has no grounded answer (listed under `open`)
  by_hand      the portal isn't covered, or its form couldn't be read (see `problems`)

Nothing in a packet is ever sent without your approval.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .. import config, postings, store, tracker
from ..ats.base import make_client
from ..registry import Registry
from . import draft, workday
from .answers import AI_TRAP_NOTE, SKIP, Answer, Missing, answer_by_rule, load_bank, meant_for_ai
from .forms import Field, Form, FormError, locate, read_form

REVIEW, NEEDS_YOU, BY_HAND = "review", "needs_you", "by_hand"
APPROVED = "approved"      # set from the tracker page (tracker.apply_approvals); the runner's queue
VERSION = 1


def packets_dir() -> Path:
    return config.DATA_DIR / "packets"


def bank_path() -> Path:
    return config.PROFILE_DIR / "answers.yaml"


def learned_path() -> Path:
    """Your answers from the tracker page, kept for the same question on later forms."""
    return config.DATA_DIR / "learned_answers.json"


def path_for(url: str) -> Path:
    return packets_dir() / f"{tracker.job_id(url)}.json"


def _greenhouse_boards() -> dict[str, str]:
    return {e.company.lower(): e.slug for e in Registry.load().entries.values()
            if e.ats == "greenhouse" and e.company}


# Raise when the way answers are drafted changes, so packets not yet approved are rebuilt.
ANSWERS_VERSION = 7         # 7: optional questions not covered by the bank are left blank


def bank_hash(bank: dict) -> str:
    """The bank and the answering version a packet was built with."""
    key = {"bank": bank or {}, "version": ANSWERS_VERSION}
    return hashlib.sha1(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _stale(path: Path, current_bank: str, job: dict | None = None) -> bool:
    """A packet not yet approved (waiting on you or for review) is rebuilt once the
    answer bank (or ANSWERS_VERSION) changes, or the job's CV or cover letter does (a
    letter written later because the form asks for one). Approved and by-hand packets
    keep your decisions."""
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if old.get("status") == BY_HAND:
        return _workday_stale(old)
    if old.get("status") not in (NEEDS_YOU, REVIEW):
        return False
    if old.get("bank") != current_bank:
        return True
    files = old.get("files") or {}
    return bool(job) and (files.get("cv", "") != job.get("cv", "")
                          or files.get("cover_letter", "") != job.get("cover_letter", ""))


def _workday_stale(old: dict) -> bool:
    """A by-hand Workday packet is rebuilt once the runner has read its questions (or read
    new ones), and one made before Workday was covered is rebuilt as a Workday packet."""
    url = old.get("url", "")
    if not workday.is_workday(url) or not config.experimental("workday"):
        return False
    saved = workday.load_saved(old.get("id", ""))
    if old.get("portal") != workday.PORTAL:
        return any(str(x).startswith("portal not covered") for x in old.get("problems") or [])
    return bool(saved and saved.get("fields") and saved.get("read_at") != old.get("form_read_at"))


def candidates(rows: list[dict], current_bank: str = "") -> list[dict]:
    """Jobs to prepare: not applied or skipped, CV ready, and no packet yet (or one
    not yet approved, built from an older bank)."""
    out = []
    for r in rows:
        if (r.get("applied") or "").strip():
            continue
        if not (r.get("cv") or "").endswith(".pdf"):
            continue
        path = path_for(r["url"])
        if path.exists() and not _stale(path, current_bank, r):
            continue
        out.append(r)
    return out


def build(job: dict, form: Form | None, answers: dict[str, Answer | tuple], problems: list[str],
          bank: str = "") -> dict:
    """The packet document for one job."""
    fields, open_qs = [], []
    for f in form.fields if form else []:
        got = answers.get(f.key)
        entry = f.to_dict()
        if isinstance(got, Answer):
            entry["answer"] = got.to_dict()
        else:
            reason = got[1] if isinstance(got, tuple) else "no answer"
            entry["answer"] = None
            entry["why_open"] = reason
            if f.required:
                open_qs.append({"key": f.key, "label": f.label, "why": reason})
        fields.append(entry)
    if form is None or problems:
        status = BY_HAND
    elif open_qs:
        status = NEEDS_YOU
    else:
        status = REVIEW
    return {
        "version": VERSION, "id": tracker.job_id(job["url"]),
        "company": job.get("company", ""), "role": job.get("role", ""), "market": job.get("market", ""),
        "url": job["url"], "portal": form.portal if form else "", "apply_url": form.apply_url if form else "",
        "captcha": bool(form and form.captcha),
        "files": {"cv": job.get("cv", ""), "cover_letter": job.get("cover_letter", "")},
        "status": status, "open": open_qs, "problems": problems, "fields": fields,
        "bank": bank, "prepared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


_NONE = re.compile(r"\s*(none|n/?a|not applicable|nil|-+)\b", re.I)


def _says_none(value) -> bool:
    """A bank answer that amounts to "nothing" ("None (recent graduate)", "Not applicable")."""
    return isinstance(value, str) and bool(_NONE.match(value))


def answer_form(form: Form, job: dict, source: dict, bank: dict, client=None) -> tuple[dict, list[dict]]:
    """Rules first; the model only for what the rules leave open."""
    ctx = {"bank": bank, "source": source, "market": job.get("market", ""), "company": job.get("company", ""),
           "cv": job.get("cv", ""), "letter": (job.get("cover_letter") or "") if
           str(job.get("cover_letter", "")).endswith(".pdf") else ""}
    answers: dict[str, Answer | tuple] = {}
    rest: list[Field] = []
    bases: dict[str, Answer] = {}
    wd = form.portal == workday.PORTAL
    had = workday.prefilled(tracker.job_id(job["url"])) if wd else {}
    ctx["had"] = had
    for f in form.fields:
        if meant_for_ai(f.label, f.description):
            # a trap for AI tools: no rule, page value or model answers it
            answers[f.key] = (None, AI_TRAP_NOTE) if f.required else Answer("", SKIP, note=AI_TRAP_NOTE)
            continue
        a = (workday.workday_answer(f, ctx) if wd else None) or answer_by_rule(f, ctx)
        if wd and (a is None or isinstance(a, Missing)) and f.key in had:
            # what Workday itself filled in from your CV or account (your work history)
            a = Answer(had[f.key], "page", note="as Workday filled it in from your CV or account")
        if isinstance(a, Answer) and not f.required and _says_none(a.value):
            # an optional question your bank answers with "none" / "not applicable": blank says it better
            answers[f.key] = Answer("", SKIP, note=f"optional; your bank has none ({str(a.value)[:60]})")
        elif isinstance(a, Answer) and a.base and not f.required:
            answers[f.key] = replace(a, base=False)    # optional: your bank's own words, never reworded
        elif isinstance(a, Answer) and a.base and client is not None:
            bases[f.key] = a          # reworded by the model; kept as is if that fails
            rest.append(f)
        elif isinstance(a, Missing):
            answers[f.key] = (None, a.reason) if f.required else Answer("", SKIP, note=a.reason)
        elif a is not None:
            answers[f.key] = a
        elif f.group == "eeo":
            # Self-identification is the bank's alone, never the model's.
            answers[f.key] = Answer("", SKIP, note="not in the bank") if not f.required \
                else (None, "self-identification answer missing from the bank")
        elif f.required:
            rest.append(f)
        else:
            # Optional and not covered by your bank or CV ("Additional information", an
            # optional salary or cover-letter box): left blank, never written by the model.
            answers[f.key] = Answer("", SKIP, note="optional; left blank")
    usage: list[dict] = []
    if rest:
        if client is None:
            for f in rest:
                answers[f.key] = (None, "needs a written answer (model not run)")
        else:
            saved = postings.load(job["url"]) or {"text": ""}
            posting = {"url": job["url"], "company": job.get("company", ""), "role": job.get("role", ""),
                       "market": job.get("market", ""), "text": saved["text"]}
            drafted, usage = draft.answer(client, source, bank, posting, rest,
                                          {k: str(a.value) for k, a in bases.items()})
            for f in rest:
                got = drafted.get(f.key)
                if f.key in bases and not (isinstance(got, tuple) and isinstance(got[0], Answer)):
                    answers[f.key] = bases[f.key]     # the bank's own words
                    continue
                if isinstance(got, tuple) and got[0] is not None:
                    got = got[0]
                elif isinstance(got, tuple):
                    got = (None, got[1])
                # A blank optional long answer is fine: leave it out rather than ask.
                if not isinstance(got, Answer) and not f.required:
                    got = Answer("", SKIP, note=got[1] if isinstance(got, tuple) else "")
                answers[f.key] = got
    return answers, usage


async def _read_forms(jobs: list[dict]) -> dict[str, Form | str]:
    boards = _greenhouse_boards()
    out: dict[str, Form | str] = {}
    async with make_client() as http:
        async def one(job):
            if workday.is_workday(job["url"]) and config.experimental("workday"):
                # Experimental (STABILITY.md); switched off, a Workday job is by hand.
                # Workday shows its questions only after sign-in: the runner reads them on your PC
                jid = tracker.job_id(job["url"])
                out[job["url"]] = workday.load_form(jid, job["url"]) or workday.NOT_READ
                return
            t = locate(job["url"], boards, job.get("company", ""))
            if t is None:
                out[job["url"]] = "portal not covered: apply by hand"
                return
            try:
                out[job["url"]] = await read_form(http, t)
            except FormError as e:
                out[job["url"]] = str(e)
        await asyncio.gather(*(one(j) for j in jobs))
    return out


def _keep_previous(packet: dict) -> None:
    """A packet rebuilt while you may be reviewing it on the page keeps the version you
    saw (its hash and answers), so an approval made on that version still applies
    (tracker.apply_approvals) instead of being dropped."""
    path = packets_dir() / f"{packet['id']}.json"
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if old.get("status") in (REVIEW, NEEDS_YOU) and old.get("fields"):
        packet["previous_hash"] = tracker._packet_hash(old)
        packet["previous_fields"] = old["fields"]


def save(packet: dict) -> Path:
    path = packets_dir() / f"{packet['id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(packet, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def prepare(client=None, max_jobs: int = 20, log=print) -> dict:
    """Write packets for jobs that need one. Returns counts by status.

    Logs name only companies and counts: Actions logs of a public repo are public.
    """
    from ..cv.content import load_source
    source = load_source(config.CV_SOURCE_PATH)
    bank = load_bank(bank_path(), learned_path())
    if not bank:
        log(f"No answer bank at {bank_path().relative_to(config.HOME)}: every bank question will be left open.")
    current = bank_hash(bank)
    jobs = candidates(store.read_jobs(), current)[:max_jobs]
    forms = asyncio.run(_read_forms(jobs)) if jobs else {}
    counts = {REVIEW: 0, NEEDS_YOU: 0, BY_HAND: 0}
    usage: list[dict] = []
    for job in jobs:
        form = forms.get(job["url"])
        if isinstance(form, Form):
            try:
                answers, u = answer_form(form, job, source, bank, client)
                usage += u
                packet = build(job, form, answers, [], current)
                if form.portal == workday.PORTAL:
                    packet["form_read_at"] = (workday.load_saved(packet["id"]) or {}).get("read_at", "")
            except Exception as e:  # a model failure leaves the job for the next run
                log(f"  {job.get('company')}: answers not drafted ({type(e).__name__}); will retry")
                continue
        elif form and form.startswith("portal not covered"):
            packet = build(job, None, {}, [form], current)
        elif form == workday.NOT_READ:
            packet = build(job, None, {}, [form], current)
            packet["portal"], packet["apply_url"] = workday.PORTAL, workday.job_url(job["url"])
        else:
            # Network trouble or a closed posting: try again on the next run.
            log(f"  {job.get('company')}: form not read ({(form or '')[:80]}); will retry")
            continue
        _keep_previous(packet)
        save(packet)
        counts[packet["status"]] += 1
        log(f"  {job.get('company')}: {packet['status']}")
    from ..cv import llm
    counts["usd"] = round(llm.cost(usage), 3)
    return counts


LETTER_MISSING = "no cover letter was written for this job"


def letters_wanted() -> list[str]:
    """Posting URLs of packets waiting on you only because the form requires a cover letter
    and the posting didn't ask for one, so none was written (the tailor workflow writes
    them with --letter, then the packets are rebuilt)."""
    out = []
    for path in sorted(packets_dir().glob("*.json")):
        try:
            p = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        letter = str((p.get("files") or {}).get("cover_letter", ""))
        if p.get("status") != NEEDS_YOU or not (letter == "" or letter.startswith("not needed")):
            continue        # a letter exists, or writing one failed: don't ask again
        if any(LETTER_MISSING in (o.get("why") or "") for o in p.get("open") or []):
            url = p.get("url", "")
            if url.startswith("https://") and " " not in url:
                out.append(url)
    return out

