"""What gets replies: response rates of past applications, by market, seniority, posting
age and more.

    python -m jobagent.outcomes            # write data/reports/outcomes-<date>.md
    python -m jobagent.outcomes --print    # print it instead (keep out of public logs)

Reads every application marked applied: the open tracker (jobs.csv) and the archive
(archive/applied.csv). An application counts as

  replied  the employer answered (status rejected, assessment, interview or offer)
  positive the answer moved it forward (assessment, interview or offer)
  silent   no reply after the tracker's wait (status no_response)
  waiting  still inside that wait (status new or blank)

Reply rate is replied / (replied + silent): applications still waiting are left out, so
a recent batch doesn't drag the rate down before employers have had time to answer.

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
# Groups smaller than this are shown but never called out as standing out.
MIN_DECIDED = 8
# Below this many decided applications a group's rate isn't shown: one early reply in a
# fresh batch would read as 100%.
MIN_SHOWN = 5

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
    if s in OUTCOMES:
        return "replied"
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
    groups: dict[str, dict] = defaultdict(lambda: {"applied": 0, "replied": 0, "positive": 0,
                                                   "silent": 0, "waiting": 0})
    for r in rows:
        g = groups[key(r, packets)]
        g["applied"] += 1
        o = outcome(r)
        g[o] += 1
        if (r.get("status") or "").strip().lower() in POSITIVE:
            g["positive"] += 1
    return dict(groups)


def rate(g: dict, least: int = 1) -> float | None:
    decided = g["replied"] + g["silent"]
    return g["replied"] / decided if decided >= least else None


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{x:.0%}"


def report(home: Path | None = None, today: date | None = None) -> str:
    home = home or config.HOME
    today = today or date.today()
    rows = applications(home)
    packets = home / "data" / "packets"
    total = tally(rows, lambda r, _: "all", packets).get("all")
    lines = [f"# What gets replies ({today.isoformat()})", ""]
    if not total:
        return "\n".join(lines + ["No applications marked applied yet."]) + "\n"
    overall = rate(total)
    lines += [f"{total['applied']} applications: {total['replied']} replied "
              f"({total['positive']} moved forward), {total['silent']} silent, "
              f"{total['waiting']} still waiting. Reply rate {_pct(overall)} "
              "(replied out of replied + silent).", ""]
    notes, tables = [], []
    for title, key in DIMENSIONS.items():
        groups = tally(rows, key, packets)
        order = sorted(groups) if title == "Month recorded" else \
            sorted(groups, key=lambda k: -groups[k]["applied"])
        tables += [f"## {title}", "",
                   "| | Applied | Replied | Moved forward | Silent | Waiting | Reply rate |",
                   "|---|---:|---:|---:|---:|---:|---:|"]
        for name in order:
            g = groups[name]
            tables.append(f"| {name} | {g['applied']} | {g['replied']} | {g['positive']} | "
                          f"{g['silent']} | {g['waiting']} | {_pct(rate(g, MIN_SHOWN))} |")
        tables.append("")
        if title == "Month recorded" or overall is None:
            continue
        for name in order:
            g, r = groups[name], rate(groups[name])
            if r is None or g["replied"] + g["silent"] < MIN_DECIDED:
                continue
            if r == 0 or r <= overall / 2:
                notes.append(f"- {title}: **{name}** replies at {_pct(r)} against {_pct(overall)} "
                             f"overall ({g['replied']} of {g['replied'] + g['silent']}).")
            elif r >= overall * 1.5:
                notes.append(f"- {title}: **{name}** replies at {_pct(r)}, well above "
                             f"{_pct(overall)} overall ({g['replied']} of {g['replied'] + g['silent']}).")
    lines += ["## What stands out", ""]
    lines += notes or ["- Nothing yet: no group with enough decided applications differs much "
                       "from the overall rate."]
    lines += ["", f"Groups need {MIN_DECIDED} decided applications before they are called out. "
              f"Small counts are noisy: treat a difference of one or two replies as chance. A rate "
              f"shows as – until a group has {MIN_SHOWN} decided applications.", ""]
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
