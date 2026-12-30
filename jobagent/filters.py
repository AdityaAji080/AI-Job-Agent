"""Cheap, deterministic filtering done before the model sees anything.

The goal is to drop obvious non-matches (wrong country, sales roles, internships)
without ever dropping something the model might want. When in doubt, keep.
"""
from __future__ import annotations

import re
from datetime import date, datetime

from . import config

# Display and work order: by tier, then as listed within a tier.
MARKET_ORDER = sorted(config.MARKET_TIERS, key=lambda m: (config.MARKET_TIERS[m],
                                                          list(config.MARKET_TIERS).index(m)))


_PATTERNS = dict(config.COUNTRIES)
# The person's markets first, in priority order, then every other country.
_OURS = [m for m in MARKET_ORDER if m in _PATTERNS]
_REST = [m for m in config.COUNTRY_NAMES if m not in config.MARKET_TIERS]
_BY_CODE = {code: name for name, code in config.ISO_CODES.items()}


def _ours(country: str) -> str:
    """A country as the run sees it: one of the person's markets, or Other."""
    return country if country in config.MARKET_TIERS else "Other"


_STATE_AFTER = re.compile(r"\s*,\s*([a-z]{2})\b", re.I)
_PROVINCES = {"on", "bc", "ab", "qc", "ns", "mb", "sk", "nb", "nl", "pe"}
_STATES = set(config.US_STATE_CODE.pattern.split("(", 1)[1].split(")", 1)[0].split("|"))


def _names_place_in(country: str, loc: str) -> bool:
    """True if the location names a place in this country. "Dublin, CA" and "Manchester, NH"
    name places in the US, not Ireland or England: a US state code right after the name
    counts against it, unless it is the country's own code ("Bengaluru, IN", "Berlin, DE").
    A Canadian province code does the same ("London, ON")."""
    for m in _PATTERNS[country].finditer(loc):
        after = _STATE_AFTER.match(loc, m.end())
        code = after.group(1).lower() if after else ""
        if code in _PROVINCES and country != "Canada":   # "London, ON" is in Canada
            continue
        if (country == "United States" or code not in _STATES
                or config.ISO_CODES.get(country) == code):
            return True
    return False


_COSTA_RICA = re.compile(r"costa rica", re.I)
_SAN_JOSE = re.compile(r"san jos[eé]", re.I)


def market_of(location: str, remote: bool | None = None) -> str:
    """The person's highest-priority market a location string mentions, "Other" for a
    place outside their markets, else "Remote (unspecified)" or "Unknown"."""
    loc = location or ""
    if _COSTA_RICA.search(loc):  # its San Jose is not the one in California
        loc = _SAN_JOSE.sub("", loc)
    for name in _OURS:
        if _names_place_in(name, loc):
            return name
    code = config.US_STATE_CODE.search(loc)
    if code:
        foreign = (code.group(1).lower() in config.COUNTRY_LIKE_STATE_CODES
                   and any(p.search(loc) for n, p in config.COUNTRIES if n != "United States"))
        return "Other" if foreign else _ours("United States")
    for name in _REST:
        if _PATTERNS[name].search(loc):
            return _ours(name)
    bare = _BY_CODE.get(loc.strip().lower())  # "DE", "NL"
    if bare:
        return _ours(bare)
    if config.OTHER_PLACES.search(loc):
        return "Other"
    is_remote = bool(remote or config.REMOTE.search(loc))
    regions = [countries for rx, countries in config.REGIONS if rx.search(loc)]
    if regions and not any(m in config.MARKET_TIERS for countries in regions for m in countries):
        return "Other"
    return "Remote (unspecified)" if is_remote or regions else "Unknown"


def market_rank(market: str) -> int:
    """Priority tier; markets with equal shares rank equally."""
    return config.MARKET_TIERS.get(market, max(config.MARKET_TIERS.values()) + 1)


def title_drop(title: str) -> str:
    """The word that rules out a title naming a technical role, or "" if it stays or never
    named one. For checking what the title filter throws away."""
    t = title or ""
    if title_ok(t) or not config.TITLE_INCLUDE.search(t):
        return ""
    m = config.TITLE_EXCLUDE.search(t) or config.TITLE_EXCLUDE_UNLESS_ENGINEERING.search(t)
    return m.group(0).lower() if m else ""


def title_ok(title: str) -> bool:
    t = title or ""
    if not config.TITLE_INCLUDE.search(t) or config.TITLE_EXCLUDE.search(t):
        return False
    return not config.TITLE_EXCLUDE_UNLESS_ENGINEERING.search(t) or bool(config.ENGINEERING_ROLE.search(t))


_YEARS = re.compile(
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*(\d{1,2})\s*\+?)?\s*(?:years?|yrs?)", re.I)
_FIT_RULES: list[tuple[int, re.Pattern]] | None = None


def fit_rules() -> list[tuple[int, re.Pattern]]:
    """Read profile/fit_keywords.txt once: lines of '<weight> <regex>', '#' for comments."""
    global _FIT_RULES
    if _FIT_RULES is None:
        _FIT_RULES = []
        path = config.FIT_KEYWORDS_PATH
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                weight, _, pattern = line.partition(" ")
                try:
                    _FIT_RULES.append((int(weight), re.compile(pattern.strip(), re.I)))
                except (ValueError, re.error):
                    continue  # a bad line shouldn't stop a run
    return _FIT_RULES


def fit_score(title: str, description: str) -> tuple[int, list[str]]:
    """How well a posting matches the profile's keywords. A title hit counts three times
    a description hit; each rule counts once. Returns (score, matched terms)."""
    score, terms = 0, []
    for weight, rx in fit_rules():
        m = rx.search(title or "")
        if m:
            score += 3 * weight
        else:
            m = rx.search(description or "")
            if m:
                score += weight
        if m:
            terms.append(m.group(0).lower())
    return score, terms


def experience_range(hints: list[str]) -> str:
    """Short form of the first stated requirement, e.g. '5–10 yrs' or '3+ yrs'. For the tracker column."""
    for hint in hints:
        m = _YEARS.search(hint)
        if m:
            lo, hi = m.group(1), m.group(2)
            return f"{lo}–{hi} yrs" if hi else f"{lo}+ yrs"
    return ""


_SENIOR_TITLE = re.compile(r"\b(senior|sr\.?|staff|lead|principal|distinguished)\b", re.I)
_MIN_YEARS = re.compile(r"(\d{1,2})")


def senior_reason(title: str, experience: str = "") -> str:
    """Why a role is senior (a Senior/Staff/Lead/Principal title, or a stated requirement of
    SENIOR_MIN_YEARS years or more; `experience` is the short form, e.g. '5–10 yrs'), or ""."""
    m = _SENIOR_TITLE.search(title or "")
    if m:
        return f"senior title ({m.group(1)})"
    y = _MIN_YEARS.search(experience or "")
    if y and int(y.group(1)) >= config.SENIOR_MIN_YEARS:
        return f"asks for {experience.strip()}"
    return ""


_PHD = re.compile(r"\bph\.?\s?d\b|doctoral|doctorate", re.I)


_SENTENCE = re.compile(r"[^.;!?\n]+")
_EXPERIENCE_WORDS = re.compile(r"experience|industry|professional|working|track record", re.I)


def experience_hints(text: str, limit: int = 3) -> list[str]:
    """The sentences that state an 'N years ... experience' requirement."""
    hints = []
    for sentence in _SENTENCE.findall(text or ""):
        if _YEARS.search(sentence) and _EXPERIENCE_WORDS.search(sentence):
            snippet = " ".join(sentence.split())[:220]
            if snippet not in hints:
                hints.append(snippet)
        if len(hints) >= limit:
            break
    return hints


def phd_hint(text: str) -> str:
    m = _PHD.search(text or "")
    if not m:
        return ""
    return " ".join(text[max(0, m.start() - 80): m.end() + 80].split())


def age_days(posted: str, today: date | None = None) -> int | None:
    try:
        return ((today or date.today()) - date.fromisoformat(posted)).days
    except (TypeError, ValueError):
        return None


_DATE_FORMATS = ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%b %d %Y",
                 "%B %d %Y", "%d/%m/%Y", "%Y/%m/%d")
_ISO_PREFIX = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})")
_OLDER_THAN = re.compile(r"(\d+)\s*\+\s*days?", re.I)  # Workday's "Posted 30+ Days Ago"


def parse_posted(text: str) -> date | None:
    """A posting date as written on a listing ("2026-12-03", "3 Dec 2026", "Dec 3, 2026"),
    or None when it isn't a full date. Relative dates are not parsed here: the agent
    resolves them against today's date before passing them on."""
    t = " ".join((text or "").replace(".", "").split())
    if not t:
        return None
    m = _ISO_PREFIX.match(t)
    if m:
        t = m.group(1)
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    return None


def posting_age(posted: str, today: date | None = None) -> int | None:
    """Days since the listing was posted (0 for a date in the future), or None if unknown."""
    d = parse_posted(posted)
    if d is None:
        return None
    return max(0, ((today or date.today()) - d).days)


def older_than_note(note: str) -> int | None:
    """The lower bound a board gives instead of a date ("30+ days ago" -> 30), or None."""
    m = _OLDER_THAN.search(note or "")
    return int(m.group(1)) if m else None


_FUTURE_YEAR = re.compile(r"\b(20\d\d)\b")
_TIMING_WORDS = re.compile(
    r"start|intake|join(ing)?\b|deadline|apply by|applications? close|cohort|class of|"
    r"graduat|batch|programme|program\b|commenc|onboard", re.I)


def mentions_future_date(text: str, today: date | None = None) -> bool:
    """True if a sentence about timing (start, intake, deadline, cohort) names this year or later.

    A bare year is not enough: company boilerplate ("Forbes AI 50, 2026", "© 2026")
    would otherwise make every old evergreen posting look current.
    """
    year = (today or date.today()).year
    for sentence in _SENTENCE.findall(text or ""):
        if _TIMING_WORDS.search(sentence) and any(int(y) >= year for y in _FUTURE_YEAR.findall(sentence)):
            return True
    return False
