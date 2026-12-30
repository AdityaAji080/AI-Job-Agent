"""Scoring the pool, with a stand-in for the API."""
import json
from types import SimpleNamespace as NS

import pytest

from jobagent import config, poollog, scorer
from tests.test_agent_tools import setup_run

pytestmark = pytest.mark.experimental

REPLY = {"requirements": [{"quote": "2+ years of experience", "kind": "must", "shown": "yes", "evidence": "x"},
                          {"quote": "a made-up line", "kind": "must", "shown": "no", "evidence": "none"}],
         "missing_must_haves": [], "want": 8, "match": 5, "note": "Close to the target work."}


def message(data=REPLY, stop="end_turn"):
    text = data if isinstance(data, str) else json.dumps(data)
    return {"model": scorer.MODEL, "stop_reason": stop, "usage": {"input_tokens": 1000, "output_tokens": 200},
            "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}]}


class Batches:
    """The batch endpoints: one batch, answered as `reply` says."""

    def __init__(self):
        self.sent, self.status, self.reply = [], "in_progress", lambda cid: ("succeeded", message())

    def create(self, requests):
        self.sent.append(requests)
        return NS(id=f"b{len(self.sent)}")

    def retrieve(self, batch_id):
        return NS(processing_status=self.status)

    def results(self, batch_id):
        for r in self.sent[-1]:
            kind, msg = self.reply(r["custom_id"])
            yield {"custom_id": r["custom_id"], "result": {"type": kind, "message": msg}}


@pytest.fixture
def pool(tmp_path, monkeypatch):
    run, _ = setup_run(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "POOL_DIR", tmp_path / "pool")
    monkeypatch.setattr(config, "CRITERIA_PATH", tmp_path / "criteria.md")
    monkeypatch.setattr(config, "CV_SOURCE_PATH", tmp_path / "cv.yaml")
    config.CRITERIA_PATH.write_text("AI {work}", encoding="utf-8")  # braces must survive
    config.CV_SOURCE_PATH.write_text("name: A\nheadline: ML\ncontact: {email: a@b.c}\n", encoding="utf-8")
    batches = Batches()
    return run, NS(messages=NS(batches=batches)), batches


def test_scores_arrive_once_and_show_in_the_pool(pool):
    run, client, batches = pool
    cands = run.open_candidates()
    assert scorer.submit(client, cands) == 3
    params = batches.sent[0][0]["params"]
    assert "AI {work}" in params["system"][0]["text"] and "a@b.c" not in json.dumps(params)
    assert scorer.collect(client) == {}            # still running
    assert scorer.submit(client, cands) == 0       # and not sent twice
    batches.status = "ended"
    assert scorer.collect(client)["scored"] == 3
    row = next(iter(scorer.read_scores().values()))
    assert (row["score"], row["want"], row["match"], row["quotes_found"]) == ("4.0", "8", "5", "1/2")
    assert scorer.submit(client, cands) == 0       # every one has a score
    assert [r["model_score"] for r in poollog.read_gz(poollog.save_pool(run))] == ["4.0"] * 3

    config.CRITERIA_PATH.write_text("something else", encoding="utf-8")
    assert scorer.submit(client, cands) == 3       # new criteria, new scores


def test_unusable_answers_are_sent_again(pool):
    run, client, batches = pool
    cands = run.open_candidates()
    scorer.submit(client, cands)
    bad = iter([("errored", None), ("succeeded", message(stop="refusal")),
                ("succeeded", message({**REPLY, "want": "many"}))])
    batches.status, batches.reply = "ended", lambda cid: next(bad)
    got = scorer.collect(client)
    assert (got["scored"], got["failed"]) == (0, 3)
    assert scorer.submit(client, cands) == 3


def test_trouble_never_stops_the_run(pool, monkeypatch, capsys):
    run, _, _ = pool
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("JOBAGENT_EXPERIMENTAL", "workday")

    def boom(*a):
        raise RuntimeError("down")
    monkeypatch.setattr(scorer, "collect", boom)
    scorer.daily("submit", run.open_candidates())
    assert capsys.readouterr().out == ""           # off: nothing is tried
    monkeypatch.setenv("JOBAGENT_EXPERIMENTAL", "pool-scoring")
    scorer.daily("submit", run.open_candidates())
    assert "Pool scoring skipped: RuntimeError" in capsys.readouterr().out


def test_a_missing_must_have_sinks_the_score():
    assert scorer.combined(9, 9, []) > scorer.combined(6, 6, []) > scorer.combined(9, 9, ["Go"])
    assert scorer.combined(10, 0, []) == 0


def test_the_report_compares_the_orders(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(scorer, "system_text", lambda: "s")
    labels = ["apply", "no", "maybe", "no"] * 5
    jobs = [{"id": f"j{i}", "company": "SecretCo", "role": "R", "market": "India", "text": "t", "fit": 0,
             "position": 20 - i, "half": "hold" if i < 12 else "tune", "label": label}
            for i, label in enumerate(labels)] + [{"id": "x", "label": None}]
    scorer.labels_path().parent.mkdir()
    scorer.labels_path().write_text(json.dumps(jobs), encoding="utf-8")
    order = iter([])

    def create(**kw):
        return message({**REPLY, "want": 9, "match": next(order)})
    monkeypatch.setattr(scorer, "ThreadPoolExecutor", _OneByOne)
    order = iter([{"apply": 9, "maybe": 5, "no": 1}[label] for label in labels])
    monkeypatch.setattr("anthropic.Anthropic", lambda: NS(messages=NS(create=create)))
    assert scorer.main(["check"]) == 0
    text = next((tmp_path / "reports").glob("scorer-*.md")).read_text(encoding="utf-8")
    assert "20 labelled jobs: 5 would apply, 5 maybe, 10 no." in text
    assert "| New score | 100% | 3 of 10 |" in text and "| Keyword score | 50% |" in text
    assert "SecretCo" not in text


class _OneByOne:
    def __init__(self, n):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def submit(self, fn, *args):
        value = fn(*args)
        return NS(result=lambda: value, exception=lambda: None)
