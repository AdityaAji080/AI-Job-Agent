"""What moves forward: how past applications ended, by market, seniority, posting age and
more.

    python -m jobagent.outcomes            # write data/reports/outcomes-<date>.md
    python -m jobagent.outcomes --print    # print it instead (keep out of public logs)

Reads every application marked applied: the open tracker (jobs.csv) and the archive
(archive/applied.csv). An application counts as

  positive the employer moved it forward (status assessment, interview or offer)
  rejected the employer turned it down
  silent   no reply after the tracker's wait (status no_response)
  waiting  still inside that wait (status new or blank)

A rejection is never counted as a good sign: it says the application was read, not that it
suited. The rate is positive / applied, waiting ones included. Leaving those out would flatter
a recent batch, since rejections and invitations arrive before silence can be counted.

The report names no employers; it is still personal data and belongs in the private data
repo, never in public Actions logs.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

from jobagent import config, filters
from jobagent.archive import APPLIED
from jobagent.tracker import NO_RESPONSE, OUTCOMES, job_id

POSITIVE = ("assessment", "interview", "offer")
# Fewer positive replies than this in all, and no group is called out: with one or two, any
# difference between groups is chance.
MIN_POSITIVES = 5
# A group is called out for having none only when this many were expected of it.
MIN_EXPECTED = 3

_FAMILIES = [
    ("Research", re.compile(r"research|scientist", re.I)),
    ("Solutions / forward deployed", re.compile(r"solutions?|forward|deploy|customer|field|sales", re.I)),
    ("Embedded / robotics", re.compile(r"embedded|firmware|robot|perception|autonom|mechatron|"
                                      r"real[- ]time|hardware|controls?\b", re.I)),
    ("ML / AI", re.compile(r"\bml\b|machine learning|\bai\b|\bllm|genai|computer vision|"
                           r"\bcv\b|algorithm|deep learning|nlp|agentic", re.I)),
    ("Data", re.compile(r"\bdata\b|analytics", re.I)),
    ("Software", re.compile(r"software|developer|backend|back-end|full[- ]?stack|platform|"
                            r"infrastructure|devops|sre|engineer", re.I)),
]


def family(role: str) -> str:
    for name, rx in _FAMILIES:
        if rx.search(role or ""):
            return name
    return "Other"


def _date(s: str) -> date | None:
    try:
        return date.fromisoformat((s or "").strip()[:10])
    except ValueError:
        return None


def age_band(row: dict) -> str:
    """Days between the posting date and the day the job was recorded."""
    added, posted = _date(row.get("date_added", "")), _date(row.get("posted", ""))
    if not (added and posted):
        return "unknown"
    days = (added - posted).days
    if days <= 7:
        return "0–7 days"
    if days <= 15:
        return "8–15 days"
    if days <= 30:
        return "16–30 days"
    return "31+ days"


def letter(row: dict) -> str:
    v = (row.get("cover_letter") or "").strip().lower()
    return "letter sent" if v and not v.startswith("not") else "no letter"


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _route(row: dict, packets: Path) -> str:
    p = packets / f"{job_id(row.get('url', ''))}.json"
    try:
        status = json.loads(p.read_text(encoding="utf-8")).get("status")
    except (OSError, ValueError):
        return "by hand"
    return "auto-applied" if status == "submitted" else "by hand"


def applications(home: Path | None = None) -> list[dict]:
    """Every application marked applied, open tracker and archive, newest last."""
    data = (home or config.HOME) / "data"
    rows = _read(data / "archive" / "applied.csv")
    rows += [r for r in _read(data / "jobs.csv")
             if (r.get("applied") or "").strip().lower() in APPLIED]
    seen, out = set(), []
    for r in rows:
        key = r.get("url", "")
        if key and key not in seen:
            seen.add(key)
            out.append(r)
    return out


def outcome(row: dict) -> str:
    s = (row.get("status") or "").strip().lower()
    if s in POSITIVE:
        return "positive"
    if s in OUTCOMES:
        return "rejected"
    if s == NO_RESPONSE:
        return "silent"
    return "waiting"


DIMENSIONS = {
    "Market": lambda r, _: (r.get("market") or "unknown").strip() or "unknown",
    "Seniority": lambda r, _: "senior" if filters.senior_reason(r.get("role", ""),
                                                                r.get("experience", "")) else "not senior",
    "Role type": lambda r, _: family(r.get("role", "")),
    "Posting age when recorded": lambda r, _: age_band(r),
    "Cover letter": lambda r, _: letter(r),
    "How it was sent": lambda r, packets: _route(r, packets),
    "Month recorded": lambda r, _: (r.get("date_added") or "unknown")[:7],
}


def tally(rows: list[dict], key, packets: Path) -> dict[str, dict]:
    groups: dict[str, dict] = defaultdict(lambda: {"applied": 0, "positive": 0, "rejected": 0,
                                                   "silent": 0, "waiting": 0})
    for r in rows:
        g = groups[key(r, packets)]
        g["applied"] += 1
        g[outcome(r)] += 1
    return dict(groups)


def rate(g: dict) -> float:
    return g["positive"] / g["applied"] if g["applied"] else 0.0


def _share(g: dict) -> str:
    """"3 of 40 (8%)": the count always goes with the percentage."""
    pct = rate(g)
    return f"{g['positive']} of {g['applied']} ({pct:.0%})" if pct == 0 or pct >= 0.01 \
        else f"{g['positive']} of {g['applied']} (under 1%)"


def report(home: Path | None = None, today: date | None = None) -> str:
    home = home or config.HOME
    today = today or date.today()
    rows = applications(home)
    packets = home / "data" / "packets"
    total = tally(rows, lambda r, _: "all", packets).get("all")
    lines = [f"# What moves forward ({today.isoformat()})", ""]
    if not total:
        return "\n".join(lines + ["No applications marked applied yet."]) + "\n"
    overall = rate(total)
    lines += [f"{total['applied']} applications: {total['positive']} moved forward (assessment, "
              f"interview or offer), {total['rejected']} rejected, {total['silent']} silent, "
              f"{total['waiting']} still waiting. Moved forward: {_share(total)}.", ""]
    notes, tables = [], []
    for title, key in DIMENSIONS.items():
        groups = tally(rows, key, packets)
        order = sorted(groups) if title == "Month recorded" else \
            sorted(groups, key=lambda k: -groups[k]["applied"])
        tables += [f"## {title}", "",
                   "| | Applied | Moved forward | Rejected | Silent | Waiting |",
                   "|---|---:|---:|---:|---:|---:|"]
        for name in order:
            g = groups[name]
            tables.append(f"| {name} | {g['applied']} | {g['positive']} | {g['rejected']} | "
                          f"{g['silent']} | {g['waiting']} |")
        tables.append("")
        if title == "Month recorded" or total["positive"] < MIN_POSITIVES:
            continue
        for name in order:
            g = groups[name]
            expected = overall * g["applied"]
            if g["positive"] == 0 and expected >= MIN_EXPECTED:
                notes.append(f"- {title}: **{name}** has {_share(g)} moved forward, where the "
                             f"overall rate would give about {expected:.0f}.")
            elif g["positive"] >= MIN_EXPECTED and rate(g) >= 2 * overall:
                notes.append(f"- {title}: **{name}** has {_share(g)} moved forward, against "
                             f"{overall:.0%} overall.")
    lines += ["## What stands out", ""]
    if notes:
        lines += notes
    elif total["positive"] < MIN_POSITIVES:
        lines.append(f"- Nothing can be said yet: {total['positive']} of {total['applied']} moved "
                     f"forward, and it takes at least {MIN_POSITIVES} before groups can be compared. "
                     "Don't change the settings on this report alone.")
    else:
        lines.append("- No group differs much from the overall rate.")
    lines += ["", "Small counts are noisy: treat a difference of one or two as chance.", ""]
    return "\n".join(lines + tables)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--print", action="store_true", help="print the report instead of writing it")
    args = ap.parse_args(argv)
    text = report()
    if args.print:
        print(text)
        return
    out = config.HOME / "data" / "reports" / f"outcomes-{date.today().isoformat()}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    (out.parent / "outcomes-latest.md").write_text(text, encoding="utf-8")
    print(f"Wrote {out.relative_to(config.HOME)}")


if __name__ == "__main__":
    main()
