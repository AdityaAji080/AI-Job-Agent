"""Compare CV-tailoring setups on a fixed set of real postings: quality against cost.

    python -m jobagent.cv.evaluate pick --n 20
        choose (or extend) the case set, data/eval/cases.json: saved postings from the
        tracker and the archive, spread across role types (AI/ML, software, reliability
        and infrastructure, customer-facing such as forward deployed engineer). The set only grows, so results
        stay comparable from one run to the next.
    python -m jobagent.cv.evaluate run [--configs current,sonnet-draft,no-revise] [--cases 20]
                                       [--max-usd 15]
        tailor every case with every setup (standard prices, no cover letters), then have
        a judge model compare each setup's CV with the current one, blind and in both
        orders. `current-rerun` (the current pipeline again) is the null control. A case
        starts only if all of it fits under --max-usd. Writes data/eval/<run>/results.json
        and summary.md.

Setups (`CONFIGS`): which model drafts, which reviews, and whether the revise step runs.
The current pipeline is the reference. A cheaper setup is worth switching to when it wins
or ties against the current one about as often as it loses, with no more unsupported
claims and no more failed CVs.

Company research is shared between setups (it is cached per company), so costs here
leave it out. Everything is written under data/eval/, never to data/applications/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .. import config, postings, store
from . import llm
from .content import load_source
from .tailor import tailor

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


@dataclass(frozen=True)
class Setup:
    draft: str
    review: str
    revise: bool = True


CONFIGS = {
    "current": Setup(llm.DRAFT_MODEL, llm.REVIEW_MODEL, True),
    # The null control: the current pipeline again. Judged against itself it shows how
    # often two equally good CVs come out as a "win" by chance.
    "current-rerun": Setup(llm.DRAFT_MODEL, llm.REVIEW_MODEL, True),
    "sonnet-draft": Setup(SONNET, SONNET, True),
    "no-revise": Setup(llm.DRAFT_MODEL, llm.REVIEW_MODEL, False),
    "sonnet-no-revise": Setup(SONNET, SONNET, False),
}
REFERENCE = "current"
JUDGE_MODEL = os.environ.get("EVAL_JUDGE_MODEL", OPUS)
MIN_POSTING_CHARS = 800
EST_USD_PER_CV = 0.35       # standard prices; measured ~$0.28 with research cached
EST_USD_PER_JUDGEMENT = 0.15  # two judge calls (both orders)
EST_USD_PER_RESEARCH = 0.10   # a company not researched in the last 45 days


ROLE_TYPES = [
    ("Customer-facing / FDE", re.compile(
        r"forward.deployed|\bfde\b|solutions? (engineer|architect)|customer engineer|"
        r"deployment engineer|implementation|transformation|field engineer", re.I)),
    ("AI / ML", re.compile(
        r"research (engineer|scientist)|scientist|researcher|machine learning|\bml\b|\bai\b|"
        r"computer vision|perception|data scien|\bllm|agentic|\bnlp\b", re.I)),
    ("Reliability / infrastructure", re.compile(
        r"reliability|\bsre\b|devops|platform|infrastructure|network|cloud", re.I)),
]
OTHER_ROLE = "Software / other"


def role_type(title: str) -> str:
    """A rough role family from the title, for spreading cases and reading results."""
    for name, rx in ROLE_TYPES:
        if rx.search(title or ""):
            return name
    return OTHER_ROLE


def _dir() -> Path:
    return config.DATA_DIR / "eval"


def _cases_path() -> Path:
    return _dir() / "cases.json"


# ---------------------------------------------------------------- the case set

def _rows() -> list[dict]:
    rows = list(store.read_jobs())
    archive = config.DATA_DIR / "archive" / "applied.csv"
    if archive.exists():
        import csv
        with open(archive, newline="", encoding="utf-8") as f:
            rows += list(csv.DictReader(f))
    return rows


def load_cases() -> list[dict]:
    p = _cases_path()
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else []


def pick(n: int) -> list[dict]:
    """Extend the case set to n cases. Existing cases stay; new ones are spread across
    role types in a fixed pseudo-random order, so the same data gives the same set."""
    cases = load_cases()
    have = {c["url"] for c in cases}
    pool: dict[str, list[dict]] = {}
    for r in _rows():
        url = r.get("url", "")
        if not url or url in have:
            continue
        saved = postings.load(url)
        if not saved or len(saved.get("text", "")) < MIN_POSTING_CHARS:
            continue
        have.add(url)
        kind = role_type(r.get("role", ""))
        pool.setdefault(kind, []).append(
            {"url": url, "company": r.get("company", ""), "role": r.get("role", ""),
             "market": r.get("market", ""), "role_type": kind})
    for kind in pool:
        # Fixed pseudo-random order, markets interleaved within each role type.
        pool[kind].sort(key=lambda c: hashlib.sha1(c["url"].encode()).hexdigest())
    kinds = sorted(pool, key=lambda k: -len(pool[k]))
    while len(cases) < n and any(pool.values()):
        for k in kinds:
            if pool[k] and len(cases) < n:
                case = pool[k].pop(0)
                case["id"] = postings.posting_id(case["url"])[:10]
                cases.append(case)
    _dir().mkdir(parents=True, exist_ok=True)
    _cases_path().write_text(json.dumps(cases, indent=1, ensure_ascii=False), encoding="utf-8")
    return cases


# ---------------------------------------------------------------- tailoring with a setup

@contextmanager
def _models(setup: Setup):
    old = llm.DRAFT_MODEL, llm.REVIEW_MODEL
    llm.DRAFT_MODEL, llm.REVIEW_MODEL = setup.draft, setup.review
    try:
        yield
    finally:
        llm.DRAFT_MODEL, llm.REVIEW_MODEL = old


def _posting(case: dict) -> dict:
    saved = postings.load(case["url"]) or {"text": ""}
    return {"url": case["url"], "company": case["company"], "role": case["role"],
            "market": case.get("market", ""), "text": saved["text"]}


def run_setup(client, source: dict, case: dict, name: str, out: Path, log=print) -> dict:
    setup = CONFIGS[name]
    with _models(setup):
        result = tailor(client, source, _posting(case), log=lambda m: log(f"    {m}"),
                        out=out, revise=setup.revise, letters_on=False)
    record = json.loads((out / "review.json").read_text(encoding="utf-8")) if (out / "review.json").exists() else {}
    steps = record.get("steps", [])
    usages = [u for s in steps if s["step"] != "research" for u in s["usage"]]
    research = [u for s in steps if s["step"] == "research" for u in s["usage"]]
    cv = record.get("final") or {}
    return {
        "ok": result.ok, "error": result.error,
        "cost_usd": round(llm.cost(usages), 4),
        "research_usd": round(llm.cost(research), 4),   # paid once per company, kept apart
        "seconds": round(sum(s.get("seconds", 0) for s in steps if s["step"] != "research"), 1),
        "first_pass_errors": record.get("first_pass_errors", 0),
        "repairs": sum(s["step"] == "repair" for s in steps),
        "revised": any(s["step"] == "revise" for s in steps),
        "lead": lead_of(cv),
        "cv": cv,
    }


def lead_of(cv: dict) -> dict:
    """What a reader sees first: the headline, the leading project, and the first bullets
    of the main role. Shows whether tailoring changes emphasis by role type."""
    exp = (cv.get("experience") or [{}])[0]
    projects = cv.get("projects") or []
    return {"headline": cv.get("headline") or "(default)",
            "section_order": cv.get("section_order", ""),
            "first_project": projects[0].get("id", "") if projects else "",
            "main_role_first": [b.get("from", "") for b in (exp.get("bullets") or [])[:2]]}


def leads_by_role(results: list[dict], name: str = REFERENCE) -> dict:
    """For one setup: per role type, how often each headline, leading project and leading
    main-role bullet was chosen."""
    from collections import Counter
    out: dict[str, dict] = {}
    for r in results:
        s = r["setups"].get(name)
        if not s or not s.get("ok") or not s.get("lead"):
            continue
        kind = r["case"].get("role_type") or role_type(r["case"].get("role", ""))
        d = out.setdefault(kind, {"cases": 0, "headline": Counter(), "first_project": Counter(),
                                  "main_role_first": Counter()})
        d["cases"] += 1
        d["headline"][s["lead"]["headline"]] += 1
        d["first_project"][s["lead"]["first_project"]] += 1
        d["main_role_first"].update(s["lead"]["main_role_first"][:1])
    return {k: {"cases": v["cases"], **{f: dict(v[f].most_common()) for f in
                                        ("headline", "first_project", "main_role_first")}}
            for k, v in out.items()}


# ---------------------------------------------------------------- the judge

JUDGE_SYSTEM = """You compare two CVs tailored for the same job posting, as the hiring
manager for that posting would read them. Both were made from the same source profile
below, by selecting and rewording it for the posting. Neither may claim anything the
source doesn't support.

Judge in this order:
1. Accuracy. List every claim in each CV that the source doesn't support: a tool, number,
   scope, responsibility or outcome the source doesn't state. Rewording is fine; new
   facts are not. An unsupported claim is a serious fault.
2. Fit. Which CV makes the stronger, clearer case for this posting's main requirements,
   with the most relevant evidence first?
3. Writing. Plain, specific and free of filler.

Answer "tie" when neither is clearly better. Don't prefer a CV for being longer or for
its position (A or B).

<source>
{source}
</source>"""

JUDGE_SCHEMA = llm._obj({
    "unsupported_A": {"type": "array", "items": {"type": "string"}},
    "unsupported_B": {"type": "array", "items": {"type": "string"}},
    "winner": {"type": "string", "enum": ["A", "B", "tie"]},
    "reason": {"type": "string"},
})


def judge_request(source: dict, posting: dict, cv_a: dict, cv_b: dict) -> dict:
    return {
        "model": JUDGE_MODEL, "max_tokens": 3000,
        "system": [{"type": "text", "text": JUDGE_SYSTEM.format(source=llm.source_text(source)),
                    "cache_control": {"type": "ephemeral"}}],
        "output_config": llm._json_output(JUDGE_SCHEMA),
        "messages": [{"role": "user", "content": llm._posting_block(posting)
                      + f"\n\n<cv_A>\n{llm._cv_json(cv_a)}\n</cv_A>\n\n<cv_B>\n{llm._cv_json(cv_b)}\n</cv_B>"}],
    }


def compare(client, source: dict, posting: dict, candidate: dict, reference: dict) -> dict:
    """Judge candidate against reference twice, swapping positions. A win counts only
    when both orders agree; otherwise it's a tie."""
    votes, unsupported_c, unsupported_r, cost, reasons = [], 0, 0, 0.0, []
    for cand_is_a in (True, False):
        a, b = (candidate, reference) if cand_is_a else (reference, candidate)
        replies, used = llm.send(client, judge_request(source, posting, a, b))
        cost += llm.cost(used)
        v = llm.reply_json(replies[-1])
        w = v.get("winner")
        votes.append("tie" if w == "tie" else ("candidate" if (w == "A") == cand_is_a else "reference"))
        unsupported_c += len(v.get("unsupported_A" if cand_is_a else "unsupported_B") or [])
        unsupported_r += len(v.get("unsupported_B" if cand_is_a else "unsupported_A") or [])
        reasons.append(v.get("reason", ""))
    outcome = votes[0] if votes[0] == votes[1] else "tie"
    return {"outcome": outcome, "votes": votes, "unsupported_candidate": unsupported_c / 2,
            "unsupported_reference": unsupported_r / 2, "judge_cost_usd": round(cost, 4),
            "reasons": reasons}


# ---------------------------------------------------------------- a run

def sign_test(wins: int, losses: int) -> float:
    """Two-sided p-value that wins and losses differ only by chance (ties left out)."""
    n = wins + losses
    if n == 0:
        return 1.0
    k = min(wins, losses)
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)


def summarise(results: list[dict], names: list[str]) -> dict:
    """Per setup, over the cases where every setup ran (so costs compare like with like).
    Mean cost counts failed attempts too: they cost the same."""
    complete = [r for r in results if all(n in r["setups"] for n in names)]
    out = {}
    ref = [r["setups"][REFERENCE]["cost_usd"] for r in complete]
    for name in names:
        s = [r["setups"][name] for r in complete]
        if not s:
            continue
        ok = [x for x in s if x["ok"]]
        entry = {
            "cases": len(s), "ok": len(ok),
            "mean_cost_usd": round(sum(x["cost_usd"] for x in s) / len(s), 4),
            "mean_seconds": round(sum(x["seconds"] for x in s) / len(s), 1),
            "first_pass_errors": sum(x["first_pass_errors"] for x in s),
            "repairs": sum(x["repairs"] for x in s),
        }
        if ref and sum(ref):
            entry["cost_vs_current"] = round(sum(x["cost_usd"] for x in s) / sum(ref), 3)
        if name != REFERENCE:
            judged = [r["judged"][name] for r in complete if name in r.get("judged", {})]
            wins = sum(j["outcome"] == "candidate" for j in judged)
            losses = sum(j["outcome"] == "reference" for j in judged)
            entry.update({
                "judged": len(judged), "wins": wins, "losses": losses,
                "ties": sum(j["outcome"] == "tie" for j in judged),
                "p_value": round(sign_test(wins, losses), 3),
                "unsupported_claims": round(sum(j["unsupported_candidate"] for j in judged), 1),
                "unsupported_claims_current": round(sum(j["unsupported_reference"] for j in judged), 1),
            })
        out[name] = entry
    return out


def leads_markdown(leads: dict) -> str:
    if not leads:
        return ""
    fmt = lambda d: ", ".join(f"{k} ({n})" for k, n in d.items()) or "-"
    lines = ["", "### What the current pipeline put first, by role type", "",
             "| Role type | CVs | Headline | First project | First bullet of the main role |",
             "| --- | --- | --- | --- | --- |"]
    for kind, d in sorted(leads.items()):
        lines.append(f"| {kind} | {d['cases']} | {fmt(d['headline'])} | {fmt(d['first_project'])} | "
                     f"{fmt(d['main_role_first'])} |")
    return "\n".join(lines) + "\n"


def summary_markdown(summary: dict, run_id: str) -> str:
    lines = [f"## CV tailoring evaluation {run_id}", "",
             f"Judge: {JUDGE_MODEL}, blind, both orders (a win needs both). Costs exclude "
             "company research.", "",
             "| Setup | OK | Cost per CV | vs current | Wins / ties / losses vs current | p (sign test) | "
             "Unsupported claims (vs current's) | Repairs |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for name, e in summary.items():
        wtl = (f"{e['wins']} / {e['ties']} / {e['losses']}" if "wins" in e else "reference")
        uns = (f"{e['unsupported_claims']} ({e['unsupported_claims_current']})" if "wins" in e else "")
        cost = f"${e['mean_cost_usd']:.3f}" if e["mean_cost_usd"] is not None else "n/a"
        ratio = f"{e['cost_vs_current']:.0%}" if "cost_vs_current" in e else ""
        p = f"{e['p_value']:.2f}" if "p_value" in e else ""
        lines.append(f"| {name} | {e['ok']}/{e['cases']} | {cost} | {ratio} | {wtl} | {p} | {uns} | {e['repairs']} |")
    lines += ["", "Read a setup against the current-rerun row: that is how often the current pipeline "
                  "\"wins\" or \"loses\" against itself. A p-value under 0.05 means its wins and "
                  "losses differ by more than chance."]
    return "\n".join(lines) + "\n"


def run(client, source: dict, names: list[str], n_cases: int, max_usd: float, log=print) -> Path:
    if REFERENCE not in names:
        names = [REFERENCE, *names]
    cases = load_cases()[:n_cases]
    if not cases:
        raise SystemExit("No cases yet: run `python -m jobagent.cv.evaluate pick --n 20` first.")
    run_id = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M")
    root = _dir() / run_id
    root.mkdir(parents=True, exist_ok=True)
    spent, results = 0.0, []
    per_case = (len(names) * EST_USD_PER_CV + (len(names) - 1) * EST_USD_PER_JUDGEMENT
                + EST_USD_PER_RESEARCH)
    for i, case in enumerate(cases, 1):
        # Only start a case that can finish: every setup and its judging, inside the cap.
        if spent + per_case > max_usd:
            log(f"stopping before case {i}: it could pass the ${max_usd:.2f} cap (spent ${spent:.2f})")
            break
        log(f"[{i}/{len(cases)}] {case['company']}: {case['role']}")
        row = {"case": case, "setups": {}, "judged": {}}
        for name in names:
            log(f"  {name}")
            r = run_setup(client, source, case, name, root / case["id"] / name, log)
            spent += r["cost_usd"] + r.get("research_usd", 0)
            row["setups"][name] = r
        ref = row["setups"].get(REFERENCE)
        for name, r in row["setups"].items():
            if name == REFERENCE or not (ref and ref["ok"] and r["ok"]):
                continue
            try:
                j = compare(client, source, _posting(case), r["cv"], ref["cv"])
            except llm.TailorError as exc:
                log(f"  judge failed for {name}: {exc}")
                continue
            spent += j["judge_cost_usd"]
            row["judged"][name] = j
        results.append(row)
        _write(root, run_id, results, names, spent)
    log(f"\nSpent about ${spent:.2f}. Results in {root}")
    return root


def _write(root: Path, run_id: str, results: list[dict], names: list[str], spent: float) -> None:
    summary = summarise(results, names)
    leads = leads_by_role(results)
    slim = [{**r, "setups": {k: {kk: vv for kk, vv in v.items() if kk != "cv"} for k, v in r["setups"].items()}}
            for r in results]
    (root / "results.json").write_text(json.dumps(
        {"run": run_id, "judge": JUDGE_MODEL, "spent_usd": round(spent, 2),
         "setups": {n: CONFIGS[n].__dict__ for n in names}, "summary": summary,
         "leads_by_role": leads, "cases": slim},
        indent=1, ensure_ascii=False), encoding="utf-8")
    md = summary_markdown(summary, run_id) + leads_markdown(leads)
    (root / "summary.md").write_text(md, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pick")
    p.add_argument("--n", type=int, default=20)
    r = sub.add_parser("run")
    r.add_argument("--configs", default="current,current-rerun,sonnet-draft,no-revise")
    r.add_argument("--cases", type=int, default=20)
    r.add_argument("--max-usd", type=float, default=25.0)
    args = ap.parse_args(argv)
    if args.cmd == "pick":
        cases = pick(args.n)
        print(f"{len(cases)} cases in {_cases_path()}")
        for c in cases:
            print(f"  [{c.get('market') or '?'}] {c['company']}: {c['role']}")
        return 0
    names = [n.strip() for n in args.configs.split(",") if n.strip()]
    unknown = [n for n in names if n not in CONFIGS]
    if unknown:
        print(f"Unknown setup(s): {', '.join(unknown)}. Choose from {', '.join(CONFIGS)}.", file=sys.stderr)
        return 2
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("Set ANTHROPIC_API_KEY first.", file=sys.stderr)
        return 2
    import anthropic
    source = load_source(config.CV_SOURCE_PATH)
    root = run(anthropic.Anthropic(), source, names, args.cases, args.max_usd)
    md = (root / "summary.md").read_text(encoding="utf-8")
    print(md)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
