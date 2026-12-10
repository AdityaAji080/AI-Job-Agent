"""Add boards to the registry by hand.

    python -m jobagent.seed URL [URL ...] [--company NAME]   # any posting or board URL
    python -m jobagent.seed --from-tracker                   # every board behind jobs.csv
    python -m jobagent.seed --starter [FILE]                 # starter boards with jobs in your markets

--starter reads every board in example/boards.csv (or FILE: company,ats,slug) once and
adds those with at least one matching opening in MARKET_SHARES or SIDE_MARKETS right now.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from collections import Counter
from pathlib import Path

from . import config
from .ats import Board, unsupported_system
from .harvest import harvest
from .registry import Registry
from .store import read_jobs

STARTER = Path(__file__).resolve().parents[1] / "example" / "boards.csv"


def starter(path: Path = STARTER) -> int:
    problem = config.check_markets()
    if problem:
        print(problem, file=sys.stderr)
        return 2
    reg = Registry.load()
    with open(path, newline="", encoding="utf-8") as f:
        boards = [Board(ats=r["ats"], slug=r["slug"], company=r["company"]) for r in csv.DictReader(f)
                  if r.get("ats") and r.get("slug")]
    boards = [b for b in boards if b.key not in reg.entries]
    print(f"Reading {len(boards)} starter boards (a few minutes)...", flush=True)
    results = asyncio.run(harvest(boards, set()))
    wanted = [m for m in config.MARKET_TIERS if m not in ("Remote (unspecified)", "Unknown")]
    added, per_market, failed, why = [], Counter(), 0, Counter()
    for r in results:
        if not r.ok:
            failed += 1
            why[(r.error or "unknown error")[:80]] += 1
            continue
        markets = Counter(c.market for c in r.candidates if c.market in wanted)
        if markets:
            reg.add(r.board, r.board.company, source="starter")
            added.append(f"{r.board.company} ({', '.join(f'{m} {n}' for m, n in markets.most_common())})")
            per_market.update(markets.keys())
    reg.save()
    print(f"Added {len(added)} of {len(results)} starter boards; {failed} couldn't be read.")
    if why:
        print("Most common read errors: " + "; ".join(f"{e} ({n})" for e, n in why.most_common(3)))
    if results and failed == len(results):
        print("No board could be read: check this machine's network access to the job-board APIs "
              "(boards.greenhouse.io, api.lever.co, api.ashbyhq.com, ...).", file=sys.stderr)
        return 1
    print("Boards per market: " + (", ".join(f"{m} {per_market[m]}" for m in wanted) or "none"))
    for a in added:
        print("  +", a)
    thin = [m for m in wanted if per_market[m] < 5]
    if thin:
        print(f"Few or no starter boards for: {', '.join(thin)}. Seed more there "
              "(python -m jobagent.discover NAMES, or URLs here); the agent's discovery adds more each run.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("urls", nargs="*")
    ap.add_argument("--company", default="", help="company name (single URL only)")
    ap.add_argument("--from-tracker", action="store_true")
    ap.add_argument("--starter", nargs="?", const=str(STARTER), default=None, metavar="FILE",
                    help="add starter boards that have jobs in your markets")
    args = ap.parse_args()
    if args.starter:
        return starter(Path(args.starter))

    pairs = [(u, args.company) for u in args.urls]
    if args.from_tracker:
        pairs += [(j.get("url", ""), j.get("company", "")) for j in read_jobs()]

    reg = Registry.load()
    added, unsupported, other = [], {}, 0
    for url, company in pairs:
        entry, new = reg.add_url(url, company, source="seed")
        if entry and new:
            added.append(f"{entry.company} ({entry.ats}: {entry.slug})")
        elif entry is None:
            system = unsupported_system(url)
            if system:
                unsupported.setdefault(system, []).append(company or url)
            else:
                other += 1
    reg.save()
    print(f"Added {len(added)} board{'' if len(added) == 1 else 's'}:" if added else "No new boards.")
    for a in added:
        print("  +", a)
    for system, names in unsupported.items():
        print(f"Recognised but unsupported ({system}): {', '.join(sorted(set(names)))}")
    if other:
        print(f"{other} URLs weren't on a known job-board system (company sites, aggregators).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
