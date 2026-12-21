"""Answers from the answer bank (profile/answers.yaml) and the CV source.

Facts that must never vary between applications (contact details, work authorisation,
notice period, self-identification) are answered here, by rules, from the bank. Names,
contact details, files, self-identification and choices from a list are used word for
word; other text answers are a base the model rewrites to fit the form (BASE_KINDS). Nothing here invents an answer: a bank entry left empty (null) means "ask me", and
the question comes back unanswered so the job goes to the by-hand list.

Every answer says where it came from:

  bank      profile/answers.yaml
  cv        profile/cv_source.yaml (name, contact details, education)
  file      the tailored CV or cover letter
  written   drafted for this job by the model (see draft.py), always shown for review
  estimate  a salary figure judged for this job (see draft.py), always shown for review
  skip      an optional question left blank on purpose
  you       your own answer, given on the tracker page for an earlier job with the same
            question (data/learned_answers.json); always shown for review
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

from ..tracker import (
    question_key,  # shared with the page's sync, which has only the stdlib
)
from .forms import BOOLEAN, FILE, LOCATION, LONG_TEXT, MULTI, SELECT, TEXT, Field

BANK, CV, FILE_SRC, WRITTEN, ESTIMATE, SKIP, YOU = "bank", "cv", "file", "written", "estimate", "skip", "you"


@dataclass
class Answer:
    value: str | list[str]
    source: str
    review: bool = False      # always shown to you before sending (legal and judgement calls)
    note: str = ""
    base: bool = False        # a bank answer the model rephrases for this form (see BASE_KINDS)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Missing:
    """The bank is the place for this answer, and it is empty there: ask, don't guess."""
    reason: str = "empty in the answer bank"


MISSING = Missing()


def load_bank(path: Path, learned: Path | None = None) -> dict:
    """The answer bank, with your answers from the tracker page under "learned"."""
    bank = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.exists() else {}
    if learned is not None and learned.exists():
        try:
            bank["learned"] = json.loads(learned.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return bank




# ---------------------------------------------------------------- choosing options

_DECLINE = re.compile(r"decline|prefer not|don.?t wish|do not wish|not to (say|answer|disclose)|rather not", re.I)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()


def pick(options: list[str], wanted: str | bool | None) -> str | None:
    """The option that says `wanted`: yes/no for a bool, "decline" for any decline
    wording, otherwise an exact or unique containing match. None when unsure."""
    if wanted is None or not options:
        return None
    if isinstance(wanted, bool):
        word = "yes" if wanted else "no"
        exact = [o for o in options if _norm(o) == word]
        if exact:
            return exact[0]
        starts = [o for o in options if _norm(o).split(" ")[:1] == [word]]
        return starts[0] if len(starts) == 1 else None
    w = _norm(wanted)
    if w in ("decline", "prefer not to say", "decline to self identify"):
        hits = [o for o in options if _DECLINE.search(o)]
        return hits[0] if hits else None
    exact = [o for o in options if _norm(o) == w]
    if exact:
        return exact[0]
    contains = [o for o in options if w and w in _norm(o)]
    return contains[0] if len(contains) == 1 else None


def age_option(options: list[str], age) -> str | None:
    """The age-range option ("25-34", "25 to 34", "65+") that holds `age`."""
    try:
        n = int(str(age).strip())
    except ValueError:
        return None
    for o in options:
        m = re.search(r"(\d+)\s*(?:-|–|to)\s*(\d+)", o)
        if m and int(m.group(1)) <= n <= int(m.group(2)):
            return o
        m = re.search(r"(\d+)\s*(?:\+|or older|and (?:over|above))", o)
        if m and n >= int(m.group(1)):
            return o
        m = re.search(r"(?:under|below|less than)\s*(\d+)", o, re.I)
        if m and n < int(m.group(1)):
            return o
    return None


# ---------------------------------------------------------------- the job's country

COUNTRIES = {
    "Singapore": r"singapore",
    "India": r"\bindia\b",
    "Canada": r"\bcanad",
    "United States": r"united states|\bu\.?s\.?a?\b|\bamerica",
}


def country_in(text: str, market: str = "") -> str:
    """The country a question asks about; the job's market when it names none
    ("the country where this position is based")."""
    hits = [c for c, rx in COUNTRIES.items() if re.search(rx, text, re.I)]
    if len(hits) == 1:
        return hits[0]
    return market if market in COUNTRIES and not hits else ""


# ---------------------------------------------------------------- rules

def _bank(bank: dict, *path):
    node = bank
    for p in path:
        if not isinstance(node, dict):
            return None
        node = node.get(p)
    return node


def _by_market(value, market: str):
    """A bank value given per market ({Singapore: ..., India: ..., default: ...}) or as one value."""
    if isinstance(value, dict):
        return value.get(market, value.get("default"))
    return value


def _loc(ctx: dict, key: str):
    return _by_market(_bank(ctx["bank"], "location", key), ctx["market"])


def _url(v: str) -> str:
    v = (v or "").strip()
    return v if not v or v.startswith("http") else "https://" + v


def _fit(f: Field, value, source: str, review: bool = False, note: str = "") -> Answer | None:
    """Fit a bank value to the field: an option for selects, Yes/No for booleans.

    MISSING when the bank has no value; None when it has one but no option says it
    (the model may then map it to the form's own wording, for review)."""
    if value is None or value == "":
        return MISSING
    if f.kind == BOOLEAN and isinstance(value, str):
        # "I agree" for a terms box: a yes, whether the form shows it as Yes/No or a lone checkbox
        if re.match(r"\s*(yes|true|i (agree|accept|consent|acknowledge|confirm)|agree|accept)\b", value, re.I):
            value = True
        elif re.match(r"\s*(no|false)\b", value, re.I):
            value = False
    if f.kind == BOOLEAN and not f.options and isinstance(value, bool):
        return Answer("Yes" if value else "No", source, review, note)
    if f.kind in (SELECT, BOOLEAN):
        chosen = pick(f.options, value)
        if chosen is None:
            return None
        return Answer(chosen, source, review, note)
    if f.kind == MULTI:
        chosen = pick(f.options, value if isinstance(value, (str, bool)) else str(value))
        return Answer([chosen], source, review, note) if chosen else None
    if isinstance(value, bool):
        value = "Yes" if value else "No"
    return Answer(str(value), source, review, note)


# Text answers from these rules are a base, not the final wording: the model rewrites them
# to fit the question and the job, keeping their meaning (draft.py checks it). Names,
# contact details, links, files, self-identification and every choice from a list stay
# exactly as the bank or CV says.
BASE_KINDS = (TEXT, LONG_TEXT, LOCATION)


def _as_base(handler):
    def h(f, ctx):
        a = handler(f, ctx)
        if isinstance(a, Answer) and a.source == BANK and f.kind in BASE_KINDS:
            a.base = True
        return a
    return h


# (label pattern, handler). The first pattern that matches decides; a handler returning
# None means "no grounded answer" (the field then goes to the model or to you).
Rule = tuple[re.Pattern, callable]


def _rules() -> list[Rule]:
    R = lambda rx: re.compile(rx, re.I)
    name = lambda ctx: ctx["source"].get("name", "").split()

    def auth(f, ctx):
        c = country_in(f.label + " " + f.description, ctx["market"])
        if not c and re.search(r"where you.?(re| are) (based|located)|where you (live|reside)", f.label, re.I):
            c = _by_market(_bank(ctx["bank"], "location", "country"), "default") or ""
        entry = _bank(ctx["bank"], "work_authorization", c) if c else None
        if not entry:
            return Missing(f"no work authorisation entry for {c or 'this country'}")
        sponsorship = re.search(r"sponsor|visa|permit", f.label, re.I)
        authorised = re.search(r"authori[sz]ed|eligible|legally|right to work|permitted", f.label, re.I)
        if f.kind in (SELECT, MULTI) and len(f.options) > 2:
            # "Which best describes your work status?": the bank's status words.
            for wanted in [entry.get("status"), *(entry.get("aliases") or [])]:
                got = _fit(f, wanted, BANK, True, c)
                if isinstance(got, Answer):
                    return got
            return _fit(f, entry.get("status"), BANK, True, c)
        # "Are you legally eligible to work in Canada (citizen, permanent resident or valid work
        # permit)?" names a permit but asks about eligibility: only a question that asks
        # whether you need sponsorship gets the sponsorship answer.
        needs = re.search(r"(require|need|will you|would you|now or in the future).{0,60}(sponsor|visa|permit)|sponsorship", f.label, re.I)
        if authorised and sponsorship and not needs:
            sponsorship = None
        if sponsorship and not (authorised and "without" in f.label.lower()):
            return _fit(f, entry.get("sponsorship"), BANK, True, c)
        if authorised:
            return _fit(f, entry.get("authorized"), BANK, True, c)
        return None

    def files(f, ctx):
        if re.search(r"cover", f.label, re.I):
            return Answer(ctx["letter"], FILE_SRC) if ctx.get("letter") else (
                Missing("no cover letter was written for this job") if f.required else Answer("", SKIP))
        return Answer(ctx["cv"], FILE_SRC) if ctx.get("cv") else Missing("no tailored CV")

    def eeo(key):
        def h(f, ctx):
            v = _bank(ctx["bank"], "self_identification", key)
            if v is None and not f.required:
                return Answer("", SKIP, note="not answered in the bank; left blank")
            if v is None:
                return Missing("self-identification answer missing from the bank")
            # A list gives the answer first, then other wordings forms use for it
            # ("Prefer not to say" / "Decline to self-identify"): the first wording a form offers is chosen.
            wordings = v if isinstance(v, list) else [v]
            if f.kind in (SELECT, BOOLEAN, MULTI) and f.options:
                if key == "age_range":
                    rng = age_option(f.options, wordings[0])
                    if rng:
                        return Answer([rng] if f.kind == MULTI else rng, BANK)
                for w in wordings:
                    got = _fit(f, w, BANK)
                    if isinstance(got, Answer):
                        return got
            return _fit(f, wordings[0], BANK)
        return h

    def bank(*path, review=False):
        return lambda f, ctx: _fit(f, _bank(ctx["bank"], *path), BANK, review)

    def worked_here(f, ctx):
        """Yes only for an employer named in the CV source (its experience entries)."""
        legal = re.compile(r"\b(inc|ltd|limited|llc|plc|pte|corp|corporation|co)\b")
        clean = lambda n: " ".join(legal.sub(" ", _norm(n)).split())  # noqa: E731
        company = clean(ctx.get("company", ""))
        if not company:
            return None
        orgs = {clean(e.get("org") or e.get("employer") or "") for e in ctx["source"].get("experience") or []}
        past = company in orgs
        got = _fit(f, past, CV, True, "from the employers in your CV")
        if got is None and not past and f.options:
            # Sentence options: "I have never been employed by X", "I was previously ..."
            never = [o for o in f.options if re.search(r"\b(never|not|no)\b", o, re.I)]
            if len(never) == 1:
                return Answer(never[0], CV, True, "from the employers in your CV")
        return got

    def phone(f, ctx):
        phones = _bank(ctx["bank"], "phone") or {}
        v = phones.get(ctx["market"]) or phones.get("default") or ctx["source"].get("contact", {}).get("phone")
        return _fit(f, v, BANK if phones else CV)

    def link(kind):
        def h(f, ctx):
            v = _bank(ctx["bank"], "links", kind) or ctx["source"].get("contact", {}).get(kind)
            return _fit(f, _url(v), CV) if v else (MISSING if f.required else Answer("", SKIP))
        return h

    def address(key):
        def h(f, ctx):
            entry = _by_market(_bank(ctx["bank"], "address"), ctx["market"])
            v = entry.get(key) if isinstance(entry, dict) else None
            if not v and key == "line2":
                return Answer("", SKIP)
            if not v:
                return Missing(f"no {ctx['market'] or 'default'} address {key.replace('_', ' ')} in the bank") if f.required else Answer("", SKIP)
            return _fit(f, v, BANK)
        return h

    def language_level(f, ctx):
        """"Your level of French?": from the bank's languages; "none" for a language it doesn't list."""
        spoken = _bank(ctx["bank"], "languages")
        m = re.search(r"(?:level|proficiency)\b.{0,20}?\b(?:of|in)\s+(\w+)", f.label, re.I)
        if not spoken or not m:
            return None
        lang = m.group(1).lower()
        if lang in str(spoken).lower():
            return None  # spoken: the model maps the bank's words to the form's options
        if f.kind in (SELECT, MULTI, BOOLEAN) and f.options:
            none = [o for o in f.options if re.search(r"\bno(ne| proficiency)?\b|don.?t speak|not at all|cannot", o, re.I)]
            if len(none) == 1:
                return Answer([none[0]] if f.kind == MULTI else none[0], BANK, note=f"your bank lists no {m.group(1)}")
            return None
        return Answer("None", BANK, note=f"your bank lists no {m.group(1)}")

    return [
        (R(r"^(legal )?first name|^given name"), lambda f, ctx: _fit(f, _bank(ctx["bank"], "name", "first") or (name(ctx)[:1] or [None])[0], BANK)),
        (R(r"^(legal )?last name|^surname|^family name"), lambda f, ctx: _fit(f, _bank(ctx["bank"], "name", "last"), BANK)),
        (R(r"preferred (first )?name"), lambda f, ctx: _fit(f, _bank(ctx["bank"], "name", "preferred") or _bank(ctx["bank"], "name", "first"), BANK) if f.required or _bank(ctx["bank"], "name", "preferred") else Answer("", SKIP)),
        (R(r"^(full )?name$"), lambda f, ctx: _fit(f, ctx["source"].get("name"), CV)),
        (R(r"e-?mail"), lambda f, ctx: _fit(f, ctx["source"].get("contact", {}).get("email"), CV)),
        (R(r"phone|mobile"), phone),
        (R(r"resume|\bcv\b|cover letter"), lambda f, ctx: files(f, ctx) if f.kind == FILE else None),
        (R(r"linked ?in"), link("linkedin")),
        (R(r"git ?hub|gitlab"), link("github")),
        (R(r"^(personal )?(website|portfolio)(\s*(/|or)\s*(website|portfolio))?\s*(url|link)?$"), link("website")),
        (R(r"^twitter|^x url"), lambda f, ctx: MISSING if f.required else Answer("", SKIP)),
        (R(r"sponsor|authori[sz]ed to work|eligible to work|legally|right to work|work permit|work(ing)? (status|rights)|work eligibility|visa"), _as_base(auth)),
        (R(r"address line 2|apartment|suite"), address("line2")),
        (R(r"address line 1|street address|^(home |mailing |residential )?address$"), address("line1")),
        (R(r"^city$|^town$|^city/town$"), address("city")),
        (R(r"^state\b|state/province|\bprovince\b|\bterritory\b"), address("province")),
        (R(r"postal|zip ?code|post ?code"), address("postal_code")),
        (R(r"notice period"), _as_base(bank("availability", "notice_period"))),
        (R(r"start date|earliest.*start|when can you start|available to start"), _as_base(bank("availability", "start_date"))),
        (R(r"relocat"), _as_base(lambda f, ctx: _fit(f, _by_market(_bank(ctx["bank"], "relocation"), ctx["market"]), BANK))),
        (R(r"how did you (hear|find)|where did you (hear|find)|referr?al source|^source$"), _as_base(bank("how_heard"))),
        (R(r"current(ly)? (company|employer)|^org$"), _as_base(bank("current_employer"))),
        (R(r"(salary|bonus) currency"), bank("past_compensation", "currency", review=True)),
        (R(r"last bonus|previous bonus|most recent bonus"), bank("past_compensation", "last_bonus", review=True)),
        (R(r"deferred compensation|claw ?back"), bank("past_compensation", "deferred", review=True)),
        (R(r"other (salary|compensation) components"), _as_base(bank("past_compensation", "other", review=True))),
        (R(r"(previous|last|most recent|prior) (base )?(salary|compensation|pay)"), _as_base(bank("past_compensation", "base", review=True))),
        (R(r"^(?!.*(desired|expect)).*(current|base) salary(?! currency)"), _as_base(bank("current_salary", review=True))),
        (R(r"recording consent|consent to be recorded|record(ing)? (of )?(the |your )?interview"), bank("consents", "interview_recording")),
        (R(r"background check"), bank("consents", "background_check", review=True)),
        (R(r"convict|criminal"), bank("legal", "criminal_record", review=True)),
        (R(r"non-?compete|restrictive covenant|post-?employment restriction"), bank("legal", "non_compete", review=True)),
        (R(r"18 years|age of 18|legal age"), bank("legal", "over_18")),
        (R(r"(ever|previously|currently or have you ever)\b.{0,40}\b(employed|worked)|former\b.{0,40}\bemployee"), worked_here),
        (R(r"partner or reseller|reseller|work for a competitor"), bank("legal", "works_for_partner_or_competitor", review=True)),
        (R(r"relative|family member|close (personal )?relationship"), bank("legal", "relatives_at_company", review=True)),
        (R(r"social insurance number|\bSIN\b"), bank("legal", "canada_sin", review=True)),
        (R(r"canadian (military|forces)|military service|armed forces"), bank("legal", "military_service", review=True)),
        (R(r"secondary employment|outside (employment|business|activit)|advisory (role|position)|moonlight"),
         bank("legal", "secondary_employment", review=True)),
        (R(r"highest (diploma|qualification|degree|level of education)"), bank("education", "highest")),
        (R(r"graduat(ion|ed) (year|date)|year of graduation"), bank("education", "graduation_year")),
        (R(r"(level|proficiency)\b.{0,20}\b(of|in) (?!english)[a-z]+"), language_level),
        (R(r"(?<!programming )languages?\b.{0,30}\b(speak|fluent)|spoken languages?|fluent in"), _as_base(bank("languages"))),
        (R(r"\b(on-?site|in-office|in office|hybrid|remote)\b.{0,60}\b(comfortable|open|okay|ok|willing|able)\b|\b(comfortable|open|okay|willing|able)\b.{0,60}\b(on-?site|in-office|in office|hybrid|remote)\b"),
         lambda f, ctx: _fit(f, all((_bank(ctx["bank"], "work_arrangement") or {}).get(k) for k in ("onsite", "hybrid", "remote"))
                             if _bank(ctx["bank"], "work_arrangement") else None, BANK, True)),
        (R(r"\bgender\b"), eeo("gender")),
        (R(r"hispanic|latin"), eeo("hispanic_latino")),
        (R(r"\brace\b|ethnic"), eeo("race")),
        (R(r"veteran"), eeo("veteran")),
        (R(r"disab"), eeo("disability")),
        (R(r"sexual orientation"), eeo("sexual_orientation")),
        (R(r"transgender"), eeo("transgender")),
        (R(r"pronoun"), eeo("pronouns")),
        (R(r"age range|your age"), eeo("age_range")),
        (R(r"visible minority"), eeo("visible_minority")),
        (R(r"indigenous|aboriginal|first nations"), eeo("indigenous")),
        (R(r"privacy|data (processing|protection)|i (agree|acknowledge)|\bterms\b"), bank("consents", "privacy_policy", review=True)),
        (R(r"^(current )?location$|where are you (currently )?(based|located)|currently located|city of residence|permanently reside|currently reside"),
         _as_base(lambda f, ctx: _fit(f, _loc(ctx, "city") if f.kind != SELECT else _loc(ctx, "country") or _loc(ctx, "city"), BANK))),
    ]


RULES = _rules()

# Questions planted for AI tools ("For AI assistants only", "If you are an AI, ..."):
# a trap, so they are never answered by a rule, the model or a run. A required one comes
# to you blank, to answer yourself if it is genuine.
AI_TRAP = re.compile(
    r"\b(for|to)\s+(an?\s+|the\s+)?(ai|a\.i\.|llm|gpt|chatgpt|language model|chat ?bot|bot|automated)s?"
    r"(\s+(assistant|agent|model|tool|system|application|applicant|user|reader|program)s?)?\s*(use\s+)?only\b"
    r"|\bonly\s+(for|to\s+be\s+(answered|completed|filled( in)?)\s+by)\s+(an?\s+)?(ai|llm|gpt|chatgpt|language model|chat ?bot|bot|automated)"
    r"|\bif\s+you\s+are\s+(an?\s+)?(ai|a\.i\.|llm|gpt|chatgpt|large language model|language model|chat ?bot|bot|automated|artificial intelligence)\b"
    r"|\b(ai|llm|gpt|chatgpt|language model)s?\s+(assistant|agent|model|tool)?s?\s*(should|must)\s+(answer|enter|type|write|include|respond)"
    r"|\bignore\s+(all\s+|any\s+)?(previous|prior|above|earlier)\s+instructions"
    r"|\bhumans?\s*(:|,|should|must|do not|don'?t)\s*(please\s+)?(leave|skip|ignore)",
    re.I)
AI_TRAP_NOTE = "meant for AI tools (a trap): never answered automatically; answer it yourself only if it's genuine"


def meant_for_ai(label: str, help_text: str = "") -> bool:
    """A question aimed at AI tools rather than at you (see AI_TRAP)."""
    return bool(AI_TRAP.search(f"{label or ''} {help_text or ''}"))


def answer_by_rule(f: Field, ctx: dict) -> Answer | Missing | None:
    """The bank's answer to a field; MISSING when the bank should hold it and doesn't
    (it goes to you); None when no rule covers it (the model may draft it).

    ctx: {"bank", "source" (cv_source.yaml), "market", "cv", "letter"}
    """
    if meant_for_ai(f.label, f.description):
        return Missing(AI_TRAP_NOTE) if f.required else Answer("", SKIP, note=AI_TRAP_NOTE)
    if f.kind == LOCATION and not re.search(r"reside|based|located|city", f.label, re.I):
        return _as_base(lambda f, ctx: _fit(f, _loc(ctx, "city"), BANK))(f, ctx)
    if f.kind == FILE and not re.search(r"resume|\bcv\b|cover", f.label, re.I):
        return Missing("asks for an extra file") if f.required else Answer("", SKIP, note="optional upload left out")
    got = None
    for rx, handler in RULES:
        if rx.search(f.label):
            got = handler(f, ctx)
            break
    if got is None or isinstance(got, Missing):
        return learned_answer(f, ctx) or got
    return got


def learned_answer(f: Field, ctx: dict) -> Answer | None:
    """Your answer to the same question on an earlier form, if it fits this one."""
    entry = ((ctx["bank"].get("learned") or {}) if isinstance(ctx["bank"], dict) else {}).get(question_key(f.label))
    if not isinstance(entry, dict) or entry.get("value") in (None, "", []):
        return None
    value = entry["value"]
    note = f"your answer for {entry['company']}" if entry.get("company") else "your earlier answer"
    if f.kind == MULTI:
        chosen = [o for o in f.options if o in (value if isinstance(value, list) else [value])]
        return Answer(chosen, YOU, True, note) if chosen else None
    if isinstance(value, list):
        return None
    if f.kind in (SELECT, BOOLEAN):
        return Answer(value, YOU, True, note) if value in f.options else None
    return Answer(str(value), YOU, True, note)


def is_salary(f: Field) -> bool:
    return bool(re.search(r"salary|compensation|pay (expectation|range)|expected (pay|ctc)|\bctc\b", f.label, re.I)) \
        and not re.search(r"current|currency|bonus|previous|prior|most recent|\blast\b|other (salary|compensation)|deferred", f.label, re.I)
