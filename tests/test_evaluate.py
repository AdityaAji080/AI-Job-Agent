"""The CV-tailoring evaluation, with a scripted client instead of the API."""
import json
import shutil

import pytest

from jobagent import config, postings, store
from jobagent.cv import evaluate, llm
from tests.test_tailor import READY, REVISE, SOURCE, good_cv, json_reply

needs_latex = pytest.mark.skipif(not shutil.which("pdflatex"), reason="pdflatex not installed")


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "JOBS_CSV", tmp_path / "jobs.csv")
    monkeypatch.setattr(config, "SEEN_CSV", tmp_path / "seen.csv")
    return tmp_path


def add_jobs(n, market="Singapore", text_len=1000):
    jobs = [{"company": f"Co{i}{market[:2]}", "role": "ML Engineer", "url": f"https://jobs.lever.co/co{i}{market}/1",
             "market": market, "location": market, "why": "fits"} for i in range(n)]
    store.append_jobs(jobs)
    for j in jobs:
        postings.save(url=j["url"], company=j["company"], role=j["role"], text="Build things. " * (text_len // 14))
    return jobs


def test_role_types():
    assert evaluate.role_type("Forward Deployed Engineer") == "Customer-facing / FDE"
    assert evaluate.role_type("Machine Learning Engineer II") == "AI / ML"
    assert evaluate.role_type("Site Reliability Engineer") == "Reliability / infrastructure"
    assert evaluate.role_type("Senior Backend Engineer") == "Software / other"


def test_pick_spreads_role_types_and_only_grows(data):
    add_jobs(4, "Singapore")                         # "ML Engineer": AI / ML
    store.append_jobs([{"company": "Be", "role": "Backend Engineer", "url": "https://jobs.lever.co/be/1",
                        "market": "India", "location": "India", "why": "fits"}])
    postings.save(url="https://jobs.lever.co/be/1", company="Be", role="Backend Engineer", text="x" * 900)
    add_jobs(1, "Canada", text_len=100)              # too short to be a case
    first = evaluate.pick(3)
    assert [c["role_type"] for c in first] == ["AI / ML", "Software / other", "AI / ML"]
    again = evaluate.pick(5)
    assert again[:3] == first and len(again) == 5    # existing cases stay, in order
    assert len(evaluate.pick(50)) == 5               # all usable postings


class JudgingClient:
    """Tailoring replies per kind, and a judge that prefers whichever CV is `favour`."""

    def __init__(self, favour):
        self.favour, self.messages, self.requests = favour, self, []

    def create(self, **params):
        self.requests.append(params)
        schema = params["output_config"]["format"]["schema"]
        if schema is evaluate.JUDGE_SCHEMA:
            body = params["messages"][0]["content"]
            a = body.split("<cv_A>")[1].split("</cv_A>")[0]
            winner = "A" if (self.favour in a) else "B"
            return json_reply({"unsupported_A": [], "unsupported_B": [], "winner": winner,
                               "reason": "r"}, evaluate.JUDGE_MODEL)
        if schema is llm.REVIEW_SCHEMA:
            return json_reply(REVISE, params["model"])
        cv = good_cv()
        cv["gaps"] = [params["model"]]
        return json_reply({**cv, "cover_letter": {"decision": "not_mentioned", "reason": ""}}
                          if "cover_letter" in schema["properties"] else cv, params["model"])


def test_compare_needs_both_orders_to_agree(data):
    a, b = good_cv(), good_cv()
    a["gaps"], b["gaps"] = ["cand"], ["ref"]
    a["headline"] = "cand"
    posting = {"url": "u", "company": "C", "role": "R", "text": "T"}
    always_a = type("C", (), {})()
    always_a.messages = always_a
    always_a.create = lambda **p: json_reply({"unsupported_A": ["x"], "unsupported_B": [], "winner": "A",
                                              "reason": ""}, evaluate.JUDGE_MODEL)
    j = evaluate.compare(always_a, SOURCE, posting, a, b)
    assert j["outcome"] == "tie" and j["votes"] == ["candidate", "reference"]   # position bias -> tie
    assert j["unsupported_candidate"] == 0.5 and j["unsupported_reference"] == 0.5


@needs_latex
def test_run_tailors_each_setup_judges_against_current_and_summarises(data, monkeypatch):
    add_jobs(2)
    evaluate.pick(2)
    monkeypatch.setattr("jobagent.cv.tailor.cached_notes", lambda company: "notes")
    client = JudgingClient(favour="Developer")   # no CV text differs, so expect ties
    root = evaluate.run(client, SOURCE, ["no-revise"], n_cases=2, max_usd=50, log=lambda m: None)
    res = json.loads((root / "results.json").read_text())
    s = res["summary"]
    assert s["current"]["ok"] == 2 and s["no-revise"]["ok"] == 2
    assert s["no-revise"]["wins"] + s["no-revise"]["ties"] + s["no-revise"]["losses"] == 2
    # no-revise skipped the revise step; current revised (the review said "revise")
    case = res["cases"][0]
    assert case["setups"]["current"]["revised"] and not case["setups"]["no-revise"]["revised"]
    # no-revise skips the review as well as the revision
    reviews = [r for r in client.requests if r["output_config"]["format"]["schema"] is llm.REVIEW_SCHEMA]
    assert len(reviews) == 2    # one per case, from current only
    assert s["no-revise"]["mean_cost_usd"] < s["current"]["mean_cost_usd"]
    # nothing written to the real applications folder
    assert not (data / "applications").exists()
    md = (root / "summary.md").read_text()
    assert "| no-revise |" in md and "What the current pipeline put first" in md
    assert res["leads_by_role"]["AI / ML"]["cases"] == 2


def test_models_are_restored_after_a_setup(data):
    before = llm.DRAFT_MODEL, llm.REVIEW_MODEL
    with evaluate._models(evaluate.CONFIGS["sonnet-draft"]):
        assert llm.DRAFT_MODEL == evaluate.SONNET
    assert (llm.DRAFT_MODEL, llm.REVIEW_MODEL) == before


def test_budget_cap_stops_the_run(data, monkeypatch):
    add_jobs(3)
    evaluate.pick(3)
    calls = []
    monkeypatch.setattr(evaluate, "run_setup", lambda *a, **k: calls.append(a[3]) or
                        {"ok": False, "error": "x", "cost_usd": 0.5, "seconds": 1, "first_pass_errors": 0,
                         "repairs": 0, "revised": False, "cv": {}})
    evaluate.run(None, SOURCE, ["no-revise"], n_cases=3, max_usd=1.0, log=lambda m: None)
    assert len(calls) == 2      # one whole case (2 setups) fits; the next can't finish under $1


def test_sign_test_and_paired_summary():
    assert evaluate.sign_test(0, 0) == 1.0
    assert evaluate.sign_test(10, 0) < 0.01 and evaluate.sign_test(5, 5) == 1.0
    ok = {"ok": True, "cost_usd": 0.3, "seconds": 1, "first_pass_errors": 0, "repairs": 0}
    bad = {**ok, "ok": False, "cost_usd": 0.1}
    tie = {"outcome": "tie", "unsupported_candidate": 0, "unsupported_reference": 0}
    results = [
        {"setups": {"current": ok, "no-revise": bad}, "judged": {}},
        {"setups": {"current": ok, "no-revise": ok}, "judged": {"no-revise": tie}},
        {"setups": {"current": ok}, "judged": {}},          # incomplete: left out
    ]
    s = evaluate.summarise(results, ["current", "no-revise"])
    assert s["current"]["cases"] == 2 and s["no-revise"]["ok"] == 1
    assert s["no-revise"]["mean_cost_usd"] == 0.2          # failed attempts count
    assert s["no-revise"]["cost_vs_current"] == round(0.4 / 0.6, 3)
    assert s["no-revise"]["ties"] == 1 and s["no-revise"]["p_value"] == 1.0
