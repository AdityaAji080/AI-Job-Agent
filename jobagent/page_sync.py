"""Sync the tracker page straight from your PC, without a Claude task.

  python -m jobagent.page_sync in.json out.json

The page's Sync button, in its desktop app, runs this through runner/sync-tracker.ps1 in the
clone of your data repo (JOBAGENT_HOME). It pulls, writes the page's marks and reviews into
the files, commits, pushes, and leaves what the page should show in out.json. The page then
updates its own database. Standard library only.

in.json   {"marks": [...], "approvals": [...]}          (the page's documents, as in tracker.py)
out.json  {"pushed", "reviewed", "again", "snapshot", "packets", "approvals_done", "marks_stale"}
          or {"error": "..."}

Email replies, verify links, no_response and outreach drafts stay with the scheduled task
(tracker/SYNC_TASK.md): they need Gmail.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from jobagent import config, tracker

TRIES = 3
# What the runner and this sync write; a run that was cut short may have left some uncommitted.
PATHS = ("data/runs", "data/packets", "data/jobs.csv", "data/forms", "data/workday_accounts.json",
         "data/workday_verify.json", "data/learned_answers.json")


class SyncError(Exception):
    """Something to tell the person, in words."""


def git(*args: str, ok: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", str(config.HOME), *args], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if ok and r.returncode:
        raise SyncError(f"git {args[0]} failed: " + ((r.stderr or r.stdout).strip().splitlines() or ["no message"])[-1])
    return r


def commit(message: str) -> bool:
    """Commit whatever changed in PATHS; False when nothing did."""
    there = [p for p in PATHS if (config.HOME / p).exists()]
    git("add", "--", *there)
    if git("diff", "--cached", "--quiet", ok=False).returncode == 0:
        return False
    git("commit", "--quiet", "-m", message)
    return True


def pull() -> None:
    r = git("pull", "--rebase", "--quiet", ok=False)
    if r.returncode:
        git("rebase", "--abort", ok=False)      # leave the clone as it was
        raise SyncError("couldn't bring in the latest from GitHub: "
                        + ((r.stderr or r.stdout).strip().splitlines() or ["no message"])[-1])


def sync(marks: list[dict], approvals: list[dict]) -> dict:
    commit("Applications on this PC (saved by a tracker sync)")     # results of a run that was cut short
    for attempt in range(1, TRIES + 1):
        pull()
        before = git("rev-parse", "HEAD").stdout.strip()
        changed = tracker.apply_marks(marks)
        reviews = tracker.apply_approvals(approvals)
        commit(f"Tracker sync: {len(changed)} marks, {len(reviews['applied'])} reviews (this PC)")
        if git("rev-list", "--count", "@{upstream}..HEAD").stdout.strip() == "0":
            break                               # nothing to send
        r = git("push", "--quiet", ok=False)
        if r.returncode == 0:
            break
        # Usually someone else pushed meanwhile. Drop only this sync's commit and redo it on theirs.
        git("reset", "--keep", before)
        if attempt == TRIES:
            raise SyncError("couldn't push to GitHub: " + ((r.stderr or "").strip().splitlines() or ["no message"])[-1])
    sent = [s for s in reviews["stale"] if s.get("why") == "already sent"]
    return {
        "pushed": len(changed),
        "reviewed": len(reviews["applied"]),
        "again": [s.get("company") or s["id"] for s in reviews["stale"] if s not in sent],
        "snapshot": tracker.snapshot(),
        "packets": tracker.packets_for_page(),
        "approvals_done": reviews["done"],
        "marks_stale": tracker.stale_marks(marks),
    }


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        sys.exit(__doc__)
    try:
        given = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
        rows = {k: [d for d in given.get(k) or [] if isinstance(d, dict) and d.get("id")] for k in ("marks", "approvals")}
        out = sync(rows["marks"], rows["approvals"])
    except SyncError as e:
        out = {"error": str(e)}
    Path(argv[1]).write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return 1 if "error" in out else 0


if __name__ == "__main__":
    sys.exit(main())
