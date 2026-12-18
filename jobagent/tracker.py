"""Sync the tracker with the optional Job tracker page (a claude.ai artifact).

The page lets you work through jobs.csv in a browser: open the posting and the tailored
CV, then mark the job applied or skipped. Its database holds:

  snapshots/<hash>  the jobs in jobs.csv, plus every job archived as applied
                    (archive/applied.csv), so the Applied tab keeps the full history
                                                              (written by `snapshot`)
  marks/<job id>    {"applied": "yes" | "no" | "", "at"}       (written by the page)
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


def _load(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [d for d in data if isinstance(d, dict) and d.get("id")]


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


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        sys.exit(__doc__)
    cmd, arg = argv[0], (argv[1] if len(argv) > 1 else None)
    if cmd in ("apply", "outcomes", "stale", "snapshot") and not arg:
        sys.exit(f"{cmd} needs a file argument")
    if cmd == "apply":
        print(json.dumps({"changed": apply_marks(_load(arg))}, ensure_ascii=False, indent=1))
    elif cmd == "outcomes":
        print(json.dumps({"changed": apply_outcomes(_load(arg))}, ensure_ascii=False, indent=1))
    elif cmd == "stale":
        print(json.dumps(stale_marks(_load(arg))))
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
