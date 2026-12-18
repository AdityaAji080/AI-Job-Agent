"""python -m jobagent.apply prepare [--max N] [--no-model]

Reads the application form of each job whose CV is ready and writes a packet of proposed
answers to data/packets/. Needs ANTHROPIC_API_KEY unless --no-model is given (then every
question the answer bank can't settle is left open for you).
"""
from __future__ import annotations

import argparse
import sys

from . import packet


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m jobagent.apply")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="write packets for jobs whose CV is ready")
    p.add_argument("--max", type=int, default=20)
    p.add_argument("--no-model", action="store_true", help="rules only, no model call")
    args = ap.parse_args(argv)
    if args.cmd == "prepare":
        client = None
        if not args.no_model:
            import anthropic
            client = anthropic.Anthropic()
        counts = packet.prepare(client, max_jobs=args.max)
        print(f"Packets: {counts[packet.REVIEW]} ready for review, {counts[packet.NEEDS_YOU]} need you, "
              f"{counts[packet.BY_HAND]} by hand. Model cost about ${counts['usd']:.2f}.")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
