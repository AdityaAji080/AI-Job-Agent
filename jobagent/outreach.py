"""Outreach drafts: for the day's best jobs, find a few people at the company and draft a
short note from you to each. Nothing is ever sent: the tracker sync saves each note as a
Gmail draft for you to read, edit and send yourself.

    python -m jobagent.outreach prepare [--max N]   # find people and draft notes (model + web search)
    python -m jobagent.outreach pending             # notes not yet in Gmail, as JSON (for the sync)
    python -m jobagent.outreach drafted in.json     # record [{"key", "draft_id"}] once saved in Gmail

A note goes to a published work email when the search found one on a public page. Every
other note is for LinkedIn: its Gmail draft has no recipient, the profile link at the top
and a short version that fits a connection request. Addresses are never guessed.

Files live in data/outreach/<job id>.json in the data repo. `pending` and `drafted` need
only the standard library, so the sync task can run them without installing anything.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from jobagent import config
from jobagent.tracker import job_id

MAX_JOBS = int(os.environ.get("MAX_OUTREACH", "4"))   # jobs per run; up to 2 people each
MAX_CONTACTS = 2
NOTE_MAX_WORDS = 100
SHORT_MAX_CHARS = 280     # a LinkedIn connection note allows 300
SEARCHES = 4
PENDING, DRAFTED = "pending", "drafted"
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)


def outreach_dir() -> Path:
    return config.DATA_DIR / "outreach"


def path_for(url: str) -> Path:
    return outreach_dir() / f"{job_id(url)}.json"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- choosing jobs

def candidates(rows: list[dict]) -> list[dict]:
    """Jobs worth a note: CV ready, not declined, no outreach file yet. Newest first."""
    out = []
    for r in rows:
        if not (r.get("cv") or "").endswith(".pdf"):
            continue
        if (r.get("applied") or "").strip().lower() in ("no", "n", "skip", "skipped", "pass"):
            continue
        if path_for(r["url"]).exists():
            continue
        out.append(r)
    return sorted(out, key=lambda r: r.get("date_added", ""), reverse=True)


# ---------------------------------------------------------------- the model step

PROMPT = """\
You help a job seeker reach people at a company where they are applying. Find up to \
{max_contacts} real people there and draft a short note from the candidate to each.

Who to look for, in this order: the hiring manager or lead of the team this role sits in; \
an engineer on that team; the recruiter for this role; an alumnus of the candidate's \
university (NTU Singapore) who works there. Use web search (at most {searches} searches): \
company team and blog pages, conference talks, papers, GitHub, public LinkedIn profiles.

Rules for people:
- Only people you found on a public page in this search, who appear to work at the company \
now. Give that page as `source_url`. If you find nobody suitable, return no contacts.
- `email`: only an address printed verbatim on a public page you found (give that page as \
`email_source_url`). Never guess or build an address from a name pattern. Otherwise "".
- `profile_url`: their LinkedIn or other public profile if you found it, else "".

Rules for the note (`body`), written as the candidate, first person:
- At most {max_words} words. Plain and specific: the exact role, one concrete reason this \
team or its work interests them, and one fact from the candidate's background that fits \
the role, stated as the profile states it.
- Never add a number, employer, skill or result the profile doesn't contain.
- End with a small ask: a 15-minute chat, or a pointer to the right person.
- No flattery, no "I hope this finds you well", no em dashes, no sign-off name (added later).
- `short`: the same note in at most {short_chars} characters, for a LinkedIn connection request.
- `subject`: at most 8 words, naming the role.

Finish with the result as one JSON object between <contacts> and </contacts> tags, and \
nothing after it: {{"contacts": [{{"name", "title", "why_them", "source_url", "profile_url", \
"email", "email_source_url", "subject", "body", "short"}}]}}, every field a string ("" if \
unknown). An empty list is a fine answer.

<candidate_profile>
{source}
</candidate_profile>
"""

FIELDS = ("name", "title", "why_them", "source_url", "profile_url", "email",
          "email_source_url", "subject", "body", "short")
_CONTACTS = re.compile(r"<contacts>\s*(\{.*?\})\s*</contacts>", re.S)


def parse(text: str) -> list[dict]:
    """The contacts in a reply's <contacts> JSON. Web search answers carry citations, which
    structured outputs don't allow, so the JSON comes back tagged in plain text."""
    m = None
    for m in _CONTACTS.finditer(text or ""):
        pass
    if not m:
        raise ValueError("no <contacts> block in the reply")
    data = json.loads(m.group(1))
    out = []
    for c in data.get("contacts") or []:
        if isinstance(c, dict):
            out.append({k: str(c.get(k) or "").strip() for k in FIELDS})
    return out


def request(source: dict, job: dict, posting_text: str, notes: str) -> dict:
    from .cv import llm
    system = PROMPT.format(max_contacts=MAX_CONTACTS, searches=SEARCHES, max_words=NOTE_MAX_WORDS,
                           short_chars=SHORT_MAX_CHARS, source=llm.source_text(source))
    parts = [f"<job>\nCompany: {job.get('company', '')}\nRole: {job.get('role', '')}\n"
             f"Location: {job.get('location', '')}\nURL: {job.get('url', '')}\n"
             f"Why it fits (the search agent's note): {job.get('why', '')}\n\n"
             f"{posting_text[:6000]}\n</job>"]
    if notes:
        parts.append(f"<company_research>\n{notes}\n</company_research>")
    return {
        "model": llm.REVIEW_MODEL, "max_tokens": 4000,
        "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        "tools": [{**llm.WEB_SEARCH, "max_uses": SEARCHES}],
        "messages": [{"role": "user", "content": "\n\n".join(parts)}],
    }


def check(contact: dict, allowed_numbers: set[str]) -> list[str]:
    """Why a drafted contact can't be used, or []."""
    from .cv.content import numbers
    problems = []
    if not contact.get("name", "").strip() or not contact.get("source_url", "").startswith("http"):
        problems.append("no name or no public source page")
    if len(contact.get("body", "").split()) > NOTE_MAX_WORDS:
        problems.append("note too long")
    if len(contact.get("short", "")) > SHORT_MAX_CHARS + 20:
        problems.append("short note too long")
    extra = numbers(contact.get("body", "") + " " + contact.get("short", "")
                    + " " + contact.get("subject", "")) - allowed_numbers
    if extra:
        problems.append("numbers not in the profile or posting: " + ", ".join(sorted(extra)))
    return problems


def tidy(contact: dict) -> dict:
    """Drop an email that isn't a plain address or has no public source; pick the channel."""
    email = contact.get("email", "").strip()
    if not (_EMAIL.match(email) and contact.get("email_source_url", "").startswith("http")):
        contact["email"], contact["email_source_url"] = "", ""
    contact["channel"] = "email" if contact["email"] else "linkedin"
    contact["status"] = PENDING
    return contact


def prepare(client, max_jobs: int = MAX_JOBS, log=print) -> dict:
    """Write outreach files for up to max_jobs jobs. Logs counts only: Actions logs are public."""
    from . import postings, store
    from .cv import llm, tailor
    from .cv.content import load_source, numbers
    source = load_source(config.CV_SOURCE_PATH)
    source_numbers = numbers(llm.source_text(source))
    jobs = candidates(store.read_jobs())[:max_jobs]
    usage, counts = [], {"jobs": 0, "notes": 0, "dropped": 0, "failed": 0}
    for job in jobs:
        saved = postings.load(job["url"]) or {}
        text = saved.get("text", "")
        notes = tailor.cached_notes(job["company"]) or ""
        try:
            replies, u = llm.send(client, request(source, job, text, notes))
            usage += u
            if llm.field(replies[-1], "stop_reason") in ("max_tokens", "refusal"):
                raise ValueError(llm.field(replies[-1], "stop_reason"))
            contacts = parse(llm.text_of(replies[-1]))
        except Exception as e:  # a failed job is retried on the next run
            counts["failed"] += 1
            log(f"  outreach failed for one job ({type(e).__name__}); will retry")
            continue
        allowed = (source_numbers | numbers(text) | numbers(notes) | numbers(job.get("role", ""))
                   | {"15"})  # the "15-minute chat" ask
        kept = []
        for c in contacts[:MAX_CONTACTS]:
            problems = check(c, allowed)
            if problems:
                counts["dropped"] += 1
                continue
            kept.append(tidy(c))
        _save(path_for(job["url"]), {
            "id": job_id(job["url"]), "company": job["company"], "role": job["role"],
            "url": job["url"], "cv": job.get("cv", ""), "prepared_at": date.today().isoformat(),
            "contacts": kept})
        counts["jobs"] += 1
        counts["notes"] += len(kept)
    counts["usd"] = round(llm.cost(usage), 3)
    log(f"Outreach: {counts['notes']} notes for {counts['jobs']} jobs "
        f"({counts['dropped']} dropped by checks, {counts['failed']} failed), ~${counts['usd']}")
    return counts


# ---------------------------------------------------------------- Gmail drafts (sync task)

def _signature(home: Path) -> str:
    """The name to sign with, from the CV source's `name:` line (no YAML parser needed)."""
    try:
        for line in (home / "profile" / "cv_source.yaml").read_text(encoding="utf-8").splitlines():
            if line.startswith("name:"):
                return line.split(":", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def draft_for(item: dict, contact: dict, n: int, home: Path) -> dict:
    """What the sync task passes to Gmail's create_draft, plus the key to report back."""
    name = _signature(home)
    sign = f"\n\n{name}" if name else ""
    out = {"key": f"{item['id']}:{n}", "company": item["company"]}
    if contact["channel"] == "email":
        out.update(to=[contact["email"]], subject=contact["subject"], body=contact["body"] + sign)
        cv = home / "data" / item.get("cv", "") if item.get("cv") else None
        if cv and cv.is_file():
            out["attachment"] = {"filename": cv.name, "path": str(cv.resolve()),
                                 "sha256": _sha256(cv)}
        return out
    lines = [f"Send on LinkedIn to {contact['name']} ({contact['title']})",
             f"Profile: {contact.get('profile_url') or contact['source_url']}",
             f"Found on: {contact['source_url']}",
             f"Why them: {contact['why_them']}",
             f"Job: {item['role']}, {item['url']}", "",
             "Connection note (fits LinkedIn's 300 characters):", contact["short"], "",
             "Longer message, once connected:", contact["body"] + sign]
    out.update(to=[], subject=f"[LinkedIn] {contact['name']}, {item['company']}: {item['role']}",
               body="\n".join(lines))
    return out


def pending(home: Path | None = None) -> list[dict]:
    home = home or config.HOME
    out = []
    folder = home / "data" / "outreach"
    for path in sorted(folder.glob("*.json")) if folder.exists() else []:
        item = _load(path)
        for n, c in enumerate(item.get("contacts") or []):
            if c.get("status") == PENDING:
                out.append(draft_for(item, c, n, home))
    return out


def drafted(done: list[dict], home: Path | None = None) -> int:
    """Mark notes saved as Gmail drafts. done: [{"key": "<job id>:<n>", "draft_id"}]."""
    home = home or config.HOME
    changed = 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    by_job: dict[str, list[dict]] = {}
    for d in done:
        jid, _, n = str(d.get("key", "")).partition(":")
        by_job.setdefault(jid, []).append({"n": n, "draft_id": d.get("draft_id", "")})
    for jid, marks in by_job.items():
        path = home / "data" / "outreach" / f"{jid}.json"
        if not path.exists():
            continue
        item = _load(path)
        contacts = item.get("contacts") or []
        for m in marks:
            if m["n"].isdigit() and int(m["n"]) < len(contacts) \
                    and contacts[int(m["n"])].get("status") == PENDING:
                contacts[int(m["n"])].update(status=DRAFTED, draft_id=m["draft_id"], drafted_at=now)
                changed += 1
        _save(path, item)
    return changed


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--max", type=int, default=MAX_JOBS)
    sub.add_parser("pending")
    d = sub.add_parser("drafted")
    d.add_argument("file")
    args = ap.parse_args(argv)
    if args.cmd == "prepare":
        import anthropic
        prepare(anthropic.Anthropic(), args.max)
    elif args.cmd == "pending":
        json.dump(pending(), sys.stdout, indent=1, ensure_ascii=False)
        print()
    else:
        done = json.loads(Path(args.file).read_text(encoding="utf-8"))
        print(json.dumps({"drafted": drafted(done)}))


if __name__ == "__main__":
    main()
