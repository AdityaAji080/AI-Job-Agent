"""Sync the tracker with the optional Job tracker page (a claude.ai artifact).

The page lets you work through jobs.csv in a browser: open the posting and the tailored
CV, then mark the job applied or skipped. Its database holds:

  snapshots/<hash>  the jobs in jobs.csv, plus every job archived as applied
                    (archive/applied.csv), so the Applied tab keeps the full history
                                                              (written by `snapshot`)
  marks/<job id>    {"applied": "yes" | "no" | "", "at"}       (written by the page)
  packets/<job id>  a job's application packet, for review     (written by `packets`)
  approvals/<job id> {"decision": "approve" | "by_hand", "answers", "packet_hash", "at"}
                                                              (written by the page)
  outcomes/<job id> employer replies found in email           (written by the sync task)
  meta/sync         last sync, Gmail checkpoint, task id      (written by the sync task)

A scheduled Claude task (see tracker/SYNC_TASK.md) runs these commands with the data repo
as JOBAGENT_HOME:

  python -m jobagent.tracker apply marks.json     # marks -> the `applied` column
  python -m jobagent.tracker outcomes out.json    # email outcomes -> the `status` column
  python -m jobagent.tracker applied              # applied jobs, for matching emails
  python -m jobagent.tracker snapshot snap.json   # the document the page shows
  python -m jobagent.tracker stale marks.json     # marks whose job has left jobs.csv
  python -m jobagent.tracker silent [days]        # no reply after N days (30) -> no_response
  python -m jobagent.tracker packets out.json     # application packets for the page's review
  python -m jobagent.tracker approvals in.json    # the page's approvals and edits -> packets
  python -m jobagent.tracker verify-links in.json # Workday "verify your account" links from Gmail

The search run archives marked jobs exactly as it does when you edit jobs.csv by hand.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from jobagent import config

OUTCOMES = ("rejected", "assessment", "interview", "offer")
# Set by `silent`, not by an email: an application with no reply after SILENT_DAYS days is
# counted as a rejection. A later email outcome still replaces it.
NO_RESPONSE = "no_response"
SILENT_DAYS = 30
_OPEN = ("", "new")
MARKS = ("yes", "no", "")


def job_id(url: str) -> str:
    """Stable id for a job: the first 12 hex digits of the SHA-1 of its URL."""
    return hashlib.sha1(url.strip().encode("utf-8")).hexdigest()[:12]


def _archive() -> Path:
    return config.DATA_DIR / "archive" / "applied.csv"


def _read(path: Path) -> tuple[list[str], list[dict]]:
    if not path.exists():
        return [], []
    with open(path, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames or []), list(reader)


def _write(path: Path, fields: list[str], rows: list[dict]) -> None:
    # csv's default \r\n line endings, as the rest of the pipeline writes them,
    # so a sync changes only the cells it edits.
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields)
    w.writeheader()
    w.writerows(rows)
    path.write_text(buf.getvalue(), encoding="utf-8", newline="")


def _load(path: str, key: str = "id") -> list[dict]:
    """The file's entries that have `key` (verify links have a url, everything else an id)."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [d for d in data if isinstance(d, dict) and d.get(key)]


def apply_marks(marks: list[dict]) -> list[dict]:
    """Write the page's marks into jobs.csv's `applied` column. Returns what changed."""
    want = {}
    for m in marks:
        v = str(m.get("applied") or "").strip().lower()
        if v in MARKS:
            want[m["id"]] = v
    fields, rows = _read(config.JOBS_CSV)
    changed = []
    for r in rows:
        v = want.get(job_id(r["url"]))
        if v is None or (r.get("applied") or "").strip().lower() == v:
            continue
        r["applied"] = v
        changed.append({"company": r["company"], "role": r["role"], "applied": v or "(cleared)"})
    if changed:
        _write(config.JOBS_CSV, fields, rows)
    return changed


def apply_outcomes(outcomes: list[dict]) -> list[dict]:
    """Write email outcomes into the `status` column of jobs.csv or archive/applied.csv."""
    want = {o["id"]: o["status"] for o in outcomes if o.get("status") in OUTCOMES}
    changed = []
    for path in (config.JOBS_CSV, _archive()):
        fields, rows = _read(path)
        hit = False
        for r in rows:
            st = want.get(job_id(r["url"]))
            if st and r.get("status") != st:
                r["status"] = st
                hit = True
                changed.append({"company": r["company"], "role": r["role"], "status": st,
                                "file": str(path.relative_to(config.HOME)) if path.is_relative_to(config.HOME) else str(path)})
        if hit:
            _write(path, fields, rows)
    return changed


def mark_silent(days: int = SILENT_DAYS, today: date | None = None) -> list[dict]:
    """Archived applications with no reply after `days` days get status no_response.

    The clock starts on the date the job was archived as applied (the day after it was
    marked, at the latest). Rows with any outcome already recorded are left alone.
    """
    today = today or date.today()
    path = _archive()
    fields, rows = _read(path)
    changed = []
    for r in rows:
        if (r.get("status") or "").strip().lower() not in _OPEN:
            continue
        try:
            since = date.fromisoformat((r.get("archived") or "").strip())
        except ValueError:
            continue
        if (today - since).days >= days:
            r["status"] = NO_RESPONSE
            changed.append({"id": job_id(r["url"]), "company": r["company"], "role": r["role"],
                            "applied_on": since.isoformat()})
    if changed:
        _write(path, fields, rows)
    return changed


# ---------------------------------------------------------------- application packets
# Packets are written by `python -m jobagent.apply prepare` to data/packets/<job id>.json.
# The page shows them for review; your approvals and edits come back through `approvals`.

PACKET_OPTIONS_MAX = 400      # options per question kept for the page (currency lists run ~180)


def _packets_dir() -> Path:
    return config.DATA_DIR / "packets"


def _packet_hash(packet: dict) -> str:
    return hashlib.sha1(json.dumps(packet, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _load_packet(jid: str) -> dict | None:
    path = _packets_dir() / f"{jid}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def packets_for_page() -> list[dict]:
    """A compact copy of each open job's packet: what the page shows and edits."""
    open_ids = {job_id(r["url"]) for r in _read(config.JOBS_CSV)[1] if not (r.get("applied") or "").strip()}
    out = []
    for jid in sorted(open_ids):
        p = _load_packet(jid)
        if not p:
            continue
        fields = []
        for f in p.get("fields") or []:
            fields.append({
                "key": f.get("key"), "label": f.get("label", ""), "kind": f.get("kind", "text"),
                "required": bool(f.get("required")), "group": f.get("group", "application"),
                "options": (f.get("options") or [])[:PACKET_OPTIONS_MAX],
                "help": (f.get("description") or "")[:400],
                "answer": f.get("answer"), "why_open": f.get("why_open", ""),
            })
        out.append({"id": jid, "hash": _packet_hash(p), "company": p.get("company", ""), "role": p.get("role", ""),
                    "status": p.get("status", ""), "portal": p.get("portal", ""), "apply_url": p.get("apply_url", ""),
                    "captcha": bool(p.get("captcha")), "problems": p.get("problems") or [],
                    "open": p.get("open") or [], "fields": fields,
                    "prepared_at": p.get("prepared_at", ""), "approved_at": p.get("approved_at", "")})
    return out


def _applied_before(a: dict, p: dict) -> bool:
    """This very review is already in the packet (Apply now hands the page's reviews to the
    PC, which applies them before the next sync sees them)."""
    at = a.get("at")
    if not at:
        return False
    if a.get("decision") == "approve":
        return p.get("approved_at") == at
    if a.get("decision") == "by_hand":
        return p.get("status") == "by_hand" and p.get("decided_at") == at
    return False


def apply_approvals(approvals: list[dict]) -> dict:
    """Write the page's decisions into the packets.

    approve: your edits replace the proposed answers (source "you"); the packet becomes
    "approved" when every required question has an answer, else it stays "needs_you".
    by_hand: the packet is set aside for you to apply yourself.
    An approval made on an older version of a packet (rebuilt since) is not applied.
    A review Apply now already applied on your PC is listed under "already", not "stale".
    Returns {"applied": [...], "already": [...], "stale": [...], "done": [ids to delete from the page db]}.
    """
    applied, stale, done, already = [], [], [], []
    learned = _load_learned()
    for a in approvals:
        jid = a["id"]
        done.append(jid)
        p = _load_packet(jid)
        if p is None:
            stale.append({"id": jid, "why": "no packet"})
            continue
        if _applied_before(a, p):
            # Apply now on your PC took this review with it and applied it there already
            already.append({"id": jid, "company": p.get("company", ""), "status": p.get("status", "")})
            continue
        if p.get("status") == "submitted":
            stale.append({"id": jid, "company": p.get("company", ""), "why": "already sent"})
            continue
        if a.get("packet_hash") != _packet_hash(p):
            # rebuilt after you reviewed it: your review applies to the version you saw, as
            # long as that version asked the same questions
            prev = p.get("previous_fields") or []
            same = {f.get("key") for f in prev} == {f.get("key") for f in p.get("fields") or []}
            if a.get("packet_hash") != p.get("previous_hash") or not prev or not same:
                stale.append({"id": jid, "company": p.get("company", ""), "why": "packet changed since review"})
                continue
            p["fields"] = prev
        p.pop("previous_fields", None)
        p.pop("previous_hash", None)
        decision = a.get("decision")
        when = a.get("at") or datetime.now(timezone.utc).isoformat(timespec="seconds")
        if decision == "by_hand":
            p["status"] = "by_hand"
            p["decided_at"] = when
            p["problems"] = [*(p.get("problems") or []), "you chose to apply by hand"]
        elif decision == "approve":
            edits = a.get("answers") or {}
            for f in p.get("fields") or []:
                if f.get("key") in edits:
                    value = edits[f["key"]]
                    if isinstance(value, list):
                        value = [str(v) for v in value]
                    else:
                        value = str(value).strip()
                    _learn(learned, f, value, p.get("company", ""), when)
                    f["answer"] = {"value": value, "source": "you", "review": False, "note": ""} if value else None
                    f.pop("why_open", None)
            still_open = [{"key": f["key"], "label": f.get("label", ""), "why": "no answer"}
                          for f in p.get("fields") or [] if f.get("required") and not (f.get("answer") or {}).get("value")]
            p["open"] = still_open
            p["status"] = "needs_you" if still_open else "approved"
            if not still_open:
                p["approved_at"] = when
        else:
            stale.append({"id": jid, "why": f"unknown decision {decision!r}"})
            continue
        (_packets_dir() / f"{jid}.json").write_text(json.dumps(p, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        applied.append({"id": jid, "company": p.get("company", ""), "status": p["status"]})
    if learned:
        _learned_path().write_text(json.dumps(learned, indent=1, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    return {"applied": applied, "already": already, "stale": stale, "done": done}


# Answers you give on the page are kept for the same question on later forms, except
# where the bank or CV already decides (those you change in the bank) and per-job ones.
_PER_JOB_SOURCES = ("bank", "cv", "file", "estimate", "skip")


def question_key(label: str) -> str:
    """How a question is recognised again on another form (shared with apply.answers)."""
    return re.sub(r"[^a-z0-9]+", " ", str(label).lower()).strip()


def _learned_path() -> Path:
    return config.DATA_DIR / "learned_answers.json"


def _load_learned() -> dict:
    try:
        return json.loads(_learned_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _learn(learned: dict, field: dict, value, company: str, when: str) -> None:
    old = field.get("answer") or {}
    if field.get("group") == "eeo" or field.get("kind") == "file" or old.get("source") in _PER_JOB_SOURCES:
        return
    if re.search(r"salary|compensation|\bctc\b|\bwhy\b|cover letter|tell us", field.get("label", ""), re.I):
        return  # judged or written for each job
    if value in (None, "", []):
        return
    learned[question_key(field.get("label", ""))] = {
        "label": field.get("label", ""), "kind": field.get("kind", ""), "value": value,
        "company": company, "at": when}


def applied_jobs() -> list[dict]:
    """Every job applied to, archived or still in jobs.csv, for matching employer emails."""
    out = []
    for r in _read(_archive())[1]:
        out.append({"id": job_id(r["url"]), "company": r["company"], "role": r["role"],
                    "applied_on": r.get("archived", ""), "status": r.get("status", "")})
    for r in _read(config.JOBS_CSV)[1]:
        if (r.get("applied") or "").strip().lower() == "yes":
            out.append({"id": job_id(r["url"]), "company": r["company"], "role": r["role"],
                        "applied_on": r.get("date_added", ""), "status": r.get("status", "")})
    return out


def stale_marks(marks: list[dict]) -> list[str]:
    live = {job_id(r["url"]) for r in _read(config.JOBS_CSV)[1]}
    return sorted(m["id"] for m in marks if m["id"] not in live)


def data_repo() -> str:
    """owner/name of the data repo: DATA_REPO, else the git remote of JOBAGENT_HOME."""
    repo = os.environ.get("DATA_REPO", "").strip()
    if not repo:
        try:
            url = subprocess.check_output(["git", "-C", str(config.HOME), "remote", "get-url", "origin"],
                                          text=True, stderr=subprocess.DEVNULL).strip()
            m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
            repo = m.group(1) if m else ""
        except (OSError, subprocess.CalledProcessError):
            repo = ""
    return repo


def _last_commit() -> dict:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(config.HOME), "log", "-1", "--format=%h|%cI|%s", "--", "data/jobs.csv"],
            text=True, stderr=subprocess.DEVNULL).strip()
        h, when, subj = out.split("|", 2)
        return {"commit": h, "commit_at": when, "commit_msg": subj}
    except (OSError, ValueError, subprocess.CalledProcessError):
        return {}


def snapshot() -> dict:
    """The document the page shows. Its hash changes only when what it shows changes."""
    _, rows = _read(config.JOBS_CSV)
    jobs = []
    for r in rows:
        cv = (r.get("cv") or "").strip()
        cl = (r.get("cover_letter") or "").strip()
        jobs.append({
            "id": job_id(r["url"]), "date_added": r.get("date_added", ""),
            "company": r.get("company", ""), "role": r.get("role", ""),
            "location": r.get("location", ""), "market": r.get("market", ""),
            "posted": r.get("posted", ""), "deadline": r.get("deadline_or_start", ""),
            "pay": r.get("compensation", ""), "exp": r.get("experience", ""),
            "url": r.get("url", ""), "why": r.get("why", ""),
            "applied": (r.get("applied") or "").strip().lower(),
            "cv": cv if cv.endswith(".pdf") else "",
            "letter": cl if cl.endswith(".pdf") else "",
        })
    history = archived_applied({j["id"] for j in jobs})
    body = {"repo": data_repo(), "daily_goal": int(os.environ.get("TRACKER_DAILY_GOAL", "6")),
            "jobs": jobs + history}
    digest = hashlib.sha1(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return {"hash": digest, "synced_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **_last_commit(), "count": len(jobs), "archived": len(history), **body}


def archived_applied(skip: set[str] = frozenset()) -> list[dict]:
    """Jobs the search run archived as applied, for the page's Applied tab.

    The fit note is left out: it is long, no longer needed once applied, and a snapshot
    must stay under the database's 256 KiB document limit as the history grows.
    """
    out = []
    for r in _read(_archive())[1]:
        jid = job_id(r["url"])
        if jid in skip:
            continue
        cv = (r.get("cv") or "").strip()
        cl = (r.get("cover_letter") or "").strip()
        out.append({
            "id": jid, "date_added": r.get("date_added", ""),
            "company": r.get("company", ""), "role": r.get("role", ""),
            "location": r.get("location", ""), "market": r.get("market", ""),
            "posted": r.get("posted", ""), "url": r.get("url", ""),
            "applied": "yes", "archived": r.get("archived", ""),
            "status": (r.get("status") or "").strip().lower(),
            "cv": cv if cv.endswith(".pdf") else "",
            "letter": cl if cl.endswith(".pdf") else "",
        })
    return out


# ---------------------------------------------------------------- Workday verify links

# Workday's "Verify your candidate account" emails (from <tenant>@otp.workday.com) carry a
# link like https://<tenant>.wd3.myworkdayjobs.com/<site>/activate/<token>. The sync task
# finds them in Gmail; the runner on your PC opens the link before it signs in again.
VERIFY_LINK = re.compile(r"^https://[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com/[^\s?#]*/activate/[A-Za-z0-9]+/?(\?[^\s#]*)?$")
VERIFY_HOURS = 24      # Workday: "The link will expire after 24 hours."


def verify_links_path() -> Path:
    return config.DATA_DIR / "workday_verify.json"


def fresh_link(when: str) -> bool:
    """Sent within the last 24 hours (Workday's links expire then)."""
    try:
        sent = datetime.fromisoformat(when.replace("Z", "+00:00"))
    except ValueError:
        return False
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - sent).total_seconds() < VERIFY_HOURS * 3600


def add_verify_links(links: list[dict]) -> dict:
    """Keep the newest activation link per Workday site, for sites the runner made an
    account on that isn't verified yet. Anything that isn't a Workday activation link is
    dropped. Returns {"added": [sites], "ignored": n}."""
    try:
        accounts = json.loads((config.DATA_DIR / "workday_accounts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        accounts = {}
    path = verify_links_path()
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = {}
    added, ignored = [], 0
    for item in links:
        url = str(item.get("url", "")).strip().rstrip(".,)>]")
        if not VERIFY_LINK.match(url):
            ignored += 1
            continue
        site = url.split("/")[2].lower()
        if site not in accounts or accounts[site].get("verified"):
            ignored += 1
            continue
        when = str(item.get("date", ""))
        if not fresh_link(when):
            ignored += 1
            continue
        old = stored.get(site)
        if old and old.get("url") == url:
            continue
        if old and not old.get("used") and old.get("date", "") > when:
            continue
        stored[site] = {"url": url, "date": when, "used": ""}
        added.append(site)
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stored, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return {"added": added, "ignored": ignored}


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        sys.exit(__doc__)
    cmd, arg = argv[0], (argv[1] if len(argv) > 1 else None)
    if cmd in ("apply", "outcomes", "stale", "snapshot", "packets", "approvals", "verify-links") and not arg:
        sys.exit(f"{cmd} needs a file argument")
    if cmd == "apply":
        print(json.dumps({"changed": apply_marks(_load(arg))}, ensure_ascii=False, indent=1))
    elif cmd == "outcomes":
        print(json.dumps({"changed": apply_outcomes(_load(arg))}, ensure_ascii=False, indent=1))
    elif cmd == "stale":
        print(json.dumps(stale_marks(_load(arg))))
    elif cmd == "packets":
        docs = packets_for_page()
        Path(arg).write_text(json.dumps(docs, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"packets": len(docs), "ids": {d["id"]: d["hash"] for d in docs}}))
    elif cmd == "approvals":
        print(json.dumps(apply_approvals(_load(arg)), ensure_ascii=False, indent=1))
    elif cmd == "verify-links":
        print(json.dumps(add_verify_links(_load(arg, "url")), ensure_ascii=False))
    elif cmd == "silent":
        days = int(arg) if arg else SILENT_DAYS
        print(json.dumps({"changed": mark_silent(days)}, ensure_ascii=False, indent=1))
    elif cmd == "applied":
        for j in applied_jobs():
            print("|".join([j["id"], j["company"], j["role"], j["applied_on"], j["status"]]))
    elif cmd == "snapshot":
        doc = snapshot()
        Path(arg).write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"hash": doc["hash"], "count": doc["count"], "archived": doc["archived"], "repo": doc["repo"],
                          "bytes": len(json.dumps(doc, ensure_ascii=False).encode())}))
    else:
        sys.exit(f"unknown command {cmd!r}\n\n{__doc__}")


if __name__ == "__main__":
    main()
