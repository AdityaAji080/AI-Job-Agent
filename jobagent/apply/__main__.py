"""python -m jobagent.apply prepare [--max N] [--no-model]
python -m jobagent.apply run [--submit] [--max N] [--job ID ...] [--show] [--wait MIN]
python -m jobagent.apply letters-wanted   # posting URLs whose form requires a letter none was written for
python -m jobagent.apply workday-password # save the Workday password on this PC (see workday.py)

Reads the application form of each job whose CV is ready and writes a packet of proposed
answers to data/packets/. Needs ANTHROPIC_API_KEY unless --no-model is given (then every
question the answer bank can't settle is left open for you).

`run` fills approved packets into the real forms in a browser (see runner.py). Without
--submit it is a dry run: forms are filled, read back and photographed, never sent.
--show opens a visible browser; with --wait, a job that stops (captcha, a field that
didn't take) stays open that many minutes for you to finish.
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
    r = sub.add_parser("run", help="fill approved packets into the forms (dry run unless --submit)")
    r.add_argument("--submit", action="store_true", help="send the applications that pass every check")
    r.add_argument("--max", type=int, default=10)
    r.add_argument("--job", action="append", help="only this job id (repeatable)")
    r.add_argument("--show", action="store_true", help="visible browser window")
    r.add_argument("--wait", type=int, default=0, help="minutes to leave a stopped form open for you (with --show)")
    r.add_argument("--profile", help="browser profile folder to keep between runs")
    r.add_argument("--keep-html", action="store_true", help="also save each filled page's HTML (for fixing the runner)")
    r.add_argument("--dry-run-only", action="store_true", help="refuse --submit (for automation that must never send)")
    sub.add_parser("workday-password", help="save the one Workday password in this PC's credential store")
    sub.add_parser("letters-wanted", help="URLs of jobs whose form requires a cover letter none was written for")
    args = ap.parse_args(argv)
    if args.cmd == "workday-password":
        from .. import config
        from ..cv.content import load_source
        from . import workday
        email = (load_source(config.CV_SOURCE_PATH).get("contact") or {}).get("email", "")
        if not email:
            sys.exit("No email in cv_source.yaml's contact block.")
        workday.save_password(email)
        return
    if args.cmd == "letters-wanted":
        print(" ".join(packet.letters_wanted()))
        return
    if args.cmd == "run":
        from pathlib import Path

        if args.dry_run_only and args.submit:
            sys.exit("--dry-run-only: refusing to submit")
        from . import runner
        counts = runner.run(submit=args.submit, max_jobs=args.max, only=args.job, headless=not args.show,
                            wait_for_you=args.wait * 60, profile_dir=Path(args.profile) if args.profile else None,
                            keep_html=args.keep_html)
        sys.exit(0 if not counts.get(runner.FAILED) else 1)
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
