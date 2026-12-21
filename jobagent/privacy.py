"""Check that none of your own details made it into this (public) code repo.

    python -m jobagent.privacy

Reads your name, email, phone numbers and profile links from the private profile
(JOBAGENT_HOME/profile: cv_source.yaml and answers.yaml) and looks for them in every
file git tracks here. Prints where each one was found, without the value itself, and
exits 1 if anything was. Run it before you push; with no private profile it says so
and exits 0.
"""
import re
import subprocess
import sys
from pathlib import Path

import yaml

from . import config

MIN_DIGITS = 7      # a phone number is matched on its digits; shorter runs are too common


def _load(path: Path) -> dict:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _strings(value) -> list:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def identifiers(profile_dir: Path) -> dict:
    """{label: [patterns]} for the details in the private profile that must stay private."""
    cv = _load(profile_dir / "cv_source.yaml")
    bank = _load(profile_dir / "answers.yaml")
    contact = cv.get("contact") or {}
    found = {}

    names = []
    if isinstance(cv.get("name"), str):
        names.append(cv["name"])
    bank_name = bank.get("name") or {}
    if isinstance(bank_name, dict):
        parts = [str(bank_name.get(k) or "").strip() for k in ("first", "last")]
        names += [" ".join(p for p in parts if p)] + [p for p in parts if p]
    names = [n.strip() for n in names if n and n.strip()]
    if names:
        found["name"] = [r"(?<![A-Za-z0-9])" + re.escape(n).replace(r"\ ", r"[\s_]+") + r"(?![A-Za-z0-9])" for n in dict.fromkeys(names)]

    phones = []
    for text in _strings(contact.get("phone")) + _strings(bank.get("phone")):
        for part in re.split(r"[,;/]|\bor\b", text):
            digits = re.sub(r"\D", "", part)
            if len(digits) >= MIN_DIGITS:
                phones.append(digits)
    if phones:
        # the number without its country code, with spaces, dashes, dots or brackets between
        found["phone"] = [r"\D{0,2}".join(d[-max(MIN_DIGITS, len(d) - 3):]) for d in dict.fromkeys(phones)]

    for key in ("email", "linkedin", "website"):
        values = _strings(contact.get(key)) + _strings((bank.get("links") or {}).get(key))
        values = [v.strip() for v in values if v and v.strip() and "example" not in v]
        if values:
            found[key] = [re.escape(re.sub(r"^https?://(www\.)?", "", v)) for v in dict.fromkeys(values)]
    return found


def scan(root: Path, patterns: dict) -> list:
    """[(path, line number, label)] for every tracked file line that holds one of them."""
    files = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True,
                           text=True, check=True).stdout.split("\0")
    compiled = {label: re.compile("|".join(ps), re.I) for label, ps in patterns.items() if ps}
    hits = []
    for name in filter(None, files):
        try:
            text = (root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            for label, rx in compiled.items():
                if rx.search(line):
                    hits.append((name, n, label))
    return hits


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    patterns = identifiers(config.PROFILE_DIR)
    if not patterns:
        print(f"No private profile found at {config.PROFILE_DIR}: nothing to check against.")
        return 0
    hits = scan(root, patterns)
    for name, n, label in hits:
        print(f"{name}:{n}: your {label}")
    if hits:
        print(f"{len(hits)} line(s) hold your own details. Move them to the private data repo.")
        return 1
    print(f"Clean: none of your {', '.join(patterns)} found in {root.name}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
