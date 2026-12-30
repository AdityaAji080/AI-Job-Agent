"""What each run chose from, saved so the choice can be checked and improved later.

    data/pool/<date>.csv.gz        every candidate in the run: score, position, what happened
    data/pool/title-drops.csv.gz   technical titles the title filter ruled out (latest run)
    data/must_have_skips.csv       the requirement behind each missing must-have skip

About 100 KB a day. Employers' postings only, no personal data, but it shows what the person
is looking for, so it stays in the private data repository.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import os
import re
from datetime import date
from pathlib import Path

from . import config, scorer, store
from .harvest import freshness

POOL_COLUMNS = ["key", "company", "title", "market", "location", "posted", "age_days", "source",
                "position", "fit", "fit_terms", "model_score", "freshness", "crowded", "senior", "new_employer",
                "has_text", "looked_at", "decision", "url", "version"]
MUST_HAVE_COLUMNS = ["date", "company", "role", "market", "missing", "quote", "quote_in_posting",
                     "source", "url", "version"]
_FRESHNESS = {0: "fresh", 1: "recent", 2: "old"}
# Settings that change which jobs are picked, for version().
_SETTINGS = ("MODEL", "MARKET_SHARES", "SIDE_MARKETS", "MAX_NEW_JOBS", "MAX_PER_COMPANY",
             "COMPANY_COOLDOWN_DAYS", "MAX_CROWDED_PER_RUN", "MAX_SENIOR_PER_RUN", "SENIOR_MIN_YEARS",
             "SKIP_MISSING_MUST_HAVES", "STRONG_FIT", "MAX_POSTING_AGE_DAYS", "LARGE_EMPLOYER_POSTINGS",
             "CROWDED_APPLICANTS", "FRESH_DAYS", "OLD_DAYS")


def version() -> str:
    """A short name for the code, criteria, keywords and settings a run used. Runs with the
    same name chose by the same rules, so results before and after a change can be told apart."""
    h = hashlib.sha1()
    for path in (config.CRITERIA_PATH, config.FIT_KEYWORDS_PATH):
        h.update(path.read_bytes() if path.exists() else b"")
    h.update(repr([(n, getattr(config, n, None)) for n in _SETTINGS]
                  + [scorer.chooses()]).encode())
    code = os.environ.get("GITHUB_SHA", "")[:7] or "local"
    return f"{code}-{h.hexdigest()[:6]}"


def _write_gz(path: Path, columns: list[str], rows: list[dict]) -> None:
    """Swapped in whole; the same rows always give the same bytes, so git sees no change."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = io.StringIO(newline="")
    w = csv.DictWriter(text, fieldnames=columns, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(gzip.compress(text.getvalue().encode("utf-8"), mtime=0))
    tmp.replace(path)


def read_gz(path: Path) -> list[dict]:
    with gzip.open(path, "rt", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save_pool(run, today: date | None = None) -> Path:
    """The run's whole pool, in the order it was first offered. Written before judging and
    again after each session; a second run on one day adds a file of its own."""
    if not run.pool_path:
        run.pool_path = _free(config.POOL_DIR / f"{(today or date.today()).isoformat()}.csv.gz")
    decisions = {s["key"]: s.get("decision", "") for s in store.read_seen()}
    place = {cid: n for n, cid in enumerate(run.opening, start=1)}
    v = version()
    scores = scorer.read_scores()  # empty unless pool scoring is on
    rows = []
    for c in sorted(run.pool.values(), key=lambda c: (place.get(c.id, 10**6), c.id)):
        key = store.job_key(c.url)
        rows.append({
            "key": key, "company": c.company, "title": c.title, "market": c.market,
            "location": c.location[:120], "posted": c.posted or c.posted_note, "age_days": c.age_days,
            "source": c.board_key.split(":", 1)[0], "position": place.get(c.id, "found during the run"),
            "fit": c.fit, "fit_terms": "; ".join(c.fit_terms),
            "model_score": scores.get(key, {}).get("score", ""), "freshness": _FRESHNESS[freshness(c)],
            "crowded": c.crowded, "senior": c.senior, "new_employer": "yes" if c.new_employer else "",
            "has_text": "yes" if c.description else "", "looked_at":
            "read" if c.id in run.read else "listed" if c.id in run.listed else "",
            "decision": decisions.get(key, ""), "url": c.url, "version": v})
    _write_gz(run.pool_path, POOL_COLUMNS, rows)
    return run.pool_path


def _free(path: Path) -> Path:
    n, out = 2, path
    while out.exists():
        out = path.with_name(path.name.replace(".csv.gz", f"-{n}.csv.gz"))
        n += 1
    return out


def save_title_drops(results) -> None:
    rows = [{"title": p.title, "ruled_out_by": word, "company": p.company, "location": p.location[:120],
             "url": p.url} for r in results for p, word in r.title_drops]
    rows.sort(key=lambda r: (r["ruled_out_by"], r["title"], r["url"]))
    _write_gz(config.POOL_DIR / "title-drops.csv.gz",
              ["title", "ruled_out_by", "company", "location", "url"], rows)


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9+#]+", " ", (text or "").lower()).strip()


def log_must_have(*, url: str, company: str, role: str, market: str, missing: list[str],
                  source: str, quote: str = "", text: str = "") -> None:
    """One row per job. A job refused by add_jobs and then skipped keeps one row, the later
    one when it brings the posting's own words. `quote_in_posting` says whether those words
    are really there ("" when the text isn't available), so an invented one stands out."""
    path = config.MUST_HAVE_CSV
    rows = store._read(path)
    key = store.job_key(url)
    old = next((r for r in rows if store.job_key(r.get("url", "")) == key), None)
    quote = " ".join(quote.split())[:400]
    if old and not quote:
        return
    found = ""
    if quote and text:
        found = "yes" if _plain(quote) in _plain(text) else "no"
    row = {"date": date.today().isoformat(), "company": company, "role": role, "market": market,
           "missing": "; ".join(missing)[:300], "quote": quote, "quote_in_posting": found,
           "source": source, "url": url, "version": version()}
    rows = [r for r in rows if r is not old] + [row]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=MUST_HAVE_COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)
