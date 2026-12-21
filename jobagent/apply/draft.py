"""The questions the answer bank can't settle, answered by the model in one request per job.

The model sees the questions, the posting, the CV source and the answer bank, and must
answer only from them. A question it can't ground comes back empty and goes to you.
Its answers are checked here before they reach a packet:

  - a choice must be one of the form's own options, word for word;
  - a written answer may use only numbers that appear in the CV source or the bank;
  - a salary figure is labelled an estimate and always shown to you.
"""
from __future__ import annotations

import json
import re

import yaml

from ..cv import content, llm
from .answers import ESTIMATE, WRITTEN, Answer, is_salary
from .forms import BOOLEAN, MULTI, SELECT, TEXT, Field

MODEL = llm.REVIEW_MODEL
MAX_TOKENS = 6000
ANSWER_WORDS = 100
WHY_WORDS = 70       # "Why this company / role?"

SCHEMA = llm._obj({"answers": {"type": "array", "items": llm._obj({
    "key": llm._STR,
    "answer": {"type": "string", "description": "The answer; for a choice, one option copied exactly. "
                                                "Empty when it can't be answered from the material."},
    "choices": {"type": "array", "items": llm._STR,
                "description": "For a multi-select only: the options chosen, copied exactly"},
    "grounded_in": {"type": "string", "enum": ["cv", "bank", "posting", "estimate", "none"]},
    "note": {"type": "string", "description": "One short line: what the answer rests on, or why it is empty"},
})}})

SYSTEM = """You fill in job application questions for one candidate. A person reviews every \
answer before anything is sent, and anything you can't support goes back to them, so an \
empty answer is always better than a guess.

Rules:
- Use only facts in <cv_source> and <answer_bank>, and what the posting says about the job. \
Never invent employers, dates, numbers, skills, languages, people or personal circumstances.
- For a choice question (options listed), answer with one option copied exactly; for a \
multi-select, list the chosen options in `choices`.
- Yes/no questions about legal status, sponsorship, background, convictions or contracts: \
answer only if the answer bank states it; otherwise leave it empty.
- Free-text questions ("Why this company?", "Tell us about a project"): first person, plain, \
at most {words} words ({why} for "why this company / role" questions) unless the question asks \
for less; a question of type "text" (a one-line box) takes at most 250 characters. Use the CV \
source's own facts and numbers only. Write them the way the candidate would, briefly:
  - Answer the question in the first sentence, then back it with one concrete example. One \
example done well beats a list of achievements; never recite the CV.
  - Make it about this job: name what the posting asks for that the example shows. A "why us" \
answer names something specific from the posting, not praise any company would get.
  - Write fresh sentences; don't paste CV bullets. Within one form, use a different example \
for each question where the CV allows, and never repeat a sentence or the same figures.
  - No filler or stock phrases: no "I am passionate about", "I am excited", "I would love", \
"thrilled", "leverage", "synergy", "fast-paced", "cutting-edge", "in today's world", "I believe \
I would be a great fit". No em dashes, no lists, no closing summary sentence.
- Salary expectation: when the posting states a range, give a figure inside it, near the \
middle; otherwise a reasonable figure for this role, level and city in the local currency \
and period the question implies. Mark it grounded_in "estimate" and say the basis in `note`.
- A question may carry `bank_answer`: the candidate's own answer to it. Use it as the base: keep its meaning and every fact in it exactly (a "Yes" stays yes, a country stays that country, "Immediately" stays immediately), and phrase it to fit the question and the job, briefly. Add no fact it doesn't contain (no city it doesn't name, no dates, no reasons). Mark it grounded_in "bank".
- Experience and skill questions ("Have you worked with X?", "Do you have experience in X?", \
"How many years of X?", "Which of these have you used?", "Pick the languages you know"): \
answer from the CV source. Where it shows the experience, say so with its facts. Where it \
doesn't, answer honestly rather than leaving it empty: "No" for yes/no, the lowest option \
for a duration or level ("0", "Less than 1 year", "None"), only what the CV shows in a \
multi-select, and in free text one or two sentences that say plainly it isn't experience \
the candidate has and name the closest related work in the CV. Mark these grounded_in "cv" \
and put "Not in your CV: change it if you have this experience." in `note` when the CV \
doesn't show it.
- If a question asks about something the CV can't speak to (a certification, a personal \
preference or opinion, whether they use a product, their own hobbies or finances), leave \
the answer empty with grounded_in "none".

<cv_source>
{source}
</cv_source>

<answer_bank>
{bank}
</answer_bank>"""


def _field_block(f: Field, base: str = "") -> dict:
    d = {"key": f.key, "question": f.label, "type": f.kind, "required": f.required}
    if base:
        d["bank_answer"] = base
    if f.options:
        d["options"] = f.options
    if f.description:
        d["help"] = f.description[:600]
    return d


def request(source: dict, bank: dict, posting: dict, fields: list[Field], bases: dict | None = None) -> dict:
    system = SYSTEM.format(words=ANSWER_WORDS, why=WHY_WORDS, source=llm.source_text(source),
                           bank=yaml.safe_dump(_bank_for_model(bank), sort_keys=False, allow_unicode=True))
    user = (llm._posting_block(posting) + "\n\n<questions>\n"
            + json.dumps([_field_block(f, (bases or {}).get(f.key, "")) for f in fields], indent=1, ensure_ascii=False)
            + "\n</questions>\n\nAnswer every question by its key.")
    return {"model": MODEL, "max_tokens": MAX_TOKENS,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": user}],
            "output_config": llm._json_output(SCHEMA)}


def _bank_for_model(bank: dict) -> dict:
    """Self-identification answers never go to the model: rules handle them exactly.
    Learned answers are matched by rule too (answers.learned_answer)."""
    return {k: v for k, v in (bank or {}).items() if k not in ("self_identification", "learned")}


TEXT_CHARS = 250      # a one-line box: Greenhouse's take 255 characters

_YES_NO = re.compile(r"^\W*(yes|no)\b", re.I)


def check(f: Field, item: dict, allowed_numbers: set[str], base: str = "") -> tuple[Answer | None, str]:
    """A model answer as an Answer, or (None, why it was refused)."""
    grounded = item.get("grounded_in") or "none"
    note = (item.get("note") or "").strip()
    if base:
        value = (item.get("answer") or "").strip()
        if not value:
            return None, "the model left the bank answer out"
        want = _YES_NO.match(base)
        got = _YES_NO.match(value)
        if want and (not got or got.group(1).lower() != want.group(1).lower()):
            return None, f"rewording changed the bank's {want.group(1)!r}"
        extra = sorted(content.numbers(value) - allowed_numbers)
        if extra:
            return None, f"numbers not in the CV source or answer bank: {', '.join(extra)}"
        if f.kind == TEXT and len(value) > TEXT_CHARS:
            return None, f"answer runs {len(value)} characters; a one-line box takes {TEXT_CHARS}"
        if len(value.split()) > max(40, 3 * len(base.split())):
            return None, "rewording runs much longer than the bank answer"
        return Answer(value, WRITTEN, True, f"from your bank answer: {base}"), ""
    if grounded == "none":
        return None, note or "no grounded answer"
    if f.kind == MULTI:
        chosen = [c for c in item.get("choices") or [] if c]
        bad = [c for c in chosen if c not in f.options]
        if not chosen or bad:
            return None, f"choices not among the options: {bad or chosen}"
        return Answer(chosen, WRITTEN, True, note), ""
    value = (item.get("answer") or "").strip()
    if not value:
        return None, note or "empty answer"
    if f.kind in (SELECT, BOOLEAN) and value not in f.options:
        return None, f"{value!r} is not one of the options"
    if is_salary(f) or grounded == "estimate":
        if not is_salary(f):
            return None, "only salary questions may be estimated"
        return Answer(value, ESTIMATE, True, note or "estimate"), ""
    if f.kind == TEXT and len(value) > TEXT_CHARS:
        return None, f"answer runs {len(value)} characters; a one-line box takes {TEXT_CHARS}"
    if f.kind not in (SELECT, BOOLEAN):
        if len(value.split()) > ANSWER_WORDS * 1.2:
            return None, f"answer runs {len(value.split())} words"
        extra = sorted(content.numbers(value) - allowed_numbers)
        if extra:
            return None, f"numbers not in the CV source or answer bank: {', '.join(extra)}"
    return Answer(value, WRITTEN, True, note), ""


def allowed_numbers(source: dict, bank: dict, posting: dict) -> set[str]:
    # Not the posting's numbers: "5+ years" there must never become a claim about you.
    text = yaml.safe_dump(source, allow_unicode=True) + yaml.safe_dump(bank or {}, allow_unicode=True)
    found = content.numbers(text) | content.numbers(posting.get("company", ""))
    # A year may be written short ("2021-26", "'22").
    return found | {n[2:] for n in found if re.fullmatch(r"(19|20)\d\d", n)}


def answer(client, source: dict, bank: dict, posting: dict, fields: list[Field],
           bases: dict | None = None) -> tuple[dict, list[dict]]:
    """{key: (Answer or None, reason)} for the given fields, and the request's usage.

    `bases` maps a field key to the bank's answer the model should reword."""
    if not fields:
        return {}, []
    bases = bases or {}
    replies, usage = llm.send(client, request(source, bank, posting, fields, bases))
    data = llm.reply_json(replies[-1])
    by_key = {i.get("key"): i for i in data.get("answers") or [] if isinstance(i, dict)}
    nums = allowed_numbers(source, bank, posting)
    out = {}
    for f in fields:
        item = by_key.get(f.key)
        out[f.key] = check(f, item, nums, bases.get(f.key, "")) if item else (None, "the model skipped it")
    return out, usage
