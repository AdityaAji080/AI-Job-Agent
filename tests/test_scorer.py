"""Scoring the pool, with a stand-in for the API."""
import json
from types import SimpleNamespace as NS

import pytest

from jobagent import config, poollog, prompt, scorer
from tests.test_agent_tools import call, setup_run

pytestmark = pytest.mark.experimental

REPLY = {"requirements": [{"quote": "2+ years of experience", "kind": "must", "shown": "yes", "evidence": "x"},
                          {"quote": "a made-up line", "kind": "must", "shown": "no", "evidence": "none"}],
         "missing_must_haves": [], "want": 8, "match": 5, "note": "Close to the target work."}


def message(data=REPLY, stop="end_turn"):
    text = data if isinstance(data, str) else json.dumps(data)
    return {"model": scorer.MODEL, "stop_reason": stop, "usage": {"input_tokens": 1000, "output_tokens": 200},
            "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}]}


class Client:
    """Answers each posting as `reply(title)` says, and keeps what was sent."""

    def __init__(self):
        self.sent, self.reply = [], lambda title: message()
        self.messages = NS(create=self.create)

    def create(self, **params):
        self.sent.append(params)
        got = self.reply(params["messages"][0]["content"].split("Title: ")[1].split("\n")[0])
        if isinstance(got, Exception):
            raise got
        return got


@pytest.fixture
def pool(tmp_path, monkeypatch):
    run, tools = setup_run(tmp_path, monkeypatch, n=5)
    monkeypatch.setattr(config, "POOL_DIR", tmp_path / "pool")
    monkeypatch.setattr(config, "CRITERIA_PATH", tmp_path / "criteria.md")
    monkeypatch.setattr(config, "CV_SOURCE_PATH", tmp_path / "cv.yaml")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("JOBAGENT_EXPERIMENTAL", "pool-scoring,score-order")
    config.CRITERIA_PATH.write_text("AI {work}", encoding="utf-8")  # braces must survive
    config.CV_SOURCE_PATH.write_text("name: A\nheadline: ML\ncontact: {email: a@b.c}\n", encoding="utf-8")
    client = Client()
    monkeypatch.setattr("anthropic.Anthropic", lambda **kw: client)
    return run, client, tools


def titles(run):
    return [c.title for c in run.open_candidates()]


def by_number(title):
    """ML Engineer 3 matches best, then 4, 2, 1, 0."""
    return message({**REPLY, "match": {"3": 9, "4": 8, "2": 6, "1": 4, "0": 2}[title[-1]]})


def test_the_scores_choose_what_comes_first(pool):
    run, client, tools = pool
    before = titles(run)
    client.reply = by_number
    scorer.daily(run.open_candidates())
    assert [t[-1] for t in titles(run)] == ["3", "4", "2", "1", "0"] != [t[-1] for t in before]
    assert "AI {work}" in client.sent[0]["system"][0]["text"] and "a@b.c" not in json.dumps(client.sent[0])
    shown = call(tools, "get_candidates", {"market": "India"})["candidates"][0]
    assert shown["model_score"] == {"score": 7.2, "want": "8", "match": "9", "note": REPLY["note"]}
    row = next(iter(scorer.read_scores().values()))
    assert row["quotes_found"] == "1/2"
    assert sorted(float(r["model_score"]) for r in poollog.read_gz(poollog.save_pool(run)))[-1] == 7.2

    scorer.daily(run.open_candidates())
    assert len(client.sent) == 5                   # each posting is scored once
    config.CRITERIA_PATH.write_text("something else", encoding="utf-8")
    scorer.daily(run.open_candidates())
    assert len(client.sent) == 10                  # until the criteria change


def test_without_score_order_the_usual_order_stays(pool, monkeypatch):
    run, client, _ = pool
    before, client.reply = titles(run), by_number
    monkeypatch.setenv("JOBAGENT_EXPERIMENTAL", "pool-scoring")
    v = poollog.version()
    scorer.daily(run.open_candidates())
    assert titles(run) == before and len(scorer.read_scores()) == 5
    monkeypatch.setenv("JOBAGENT_EXPERIMENTAL", "pool-scoring,score-order")
    assert poollog.version() != v                  # results before and after can be told apart


def test_old_crowded_and_unscored_postings(pool, monkeypatch):
    run, client, _ = pool
    client.reply = by_number
    scorer.daily(run.open_candidates())
    c = {c.title[-1]: c for c in run.pool.values()}
    monkeypatch.setattr(config, "STRONG_FIT", 9)
    c["3"].age_days = config.OLD_DAYS + 1          # the best, but old: last
    c["4"].crowded = "large employer"              # 6.4 counts as 4.48, under 4.8
    c["1"].model_score, c["1"].fit = None, 0       # no score, nothing in its favour: after 1.6
    assert [t[-1] for t in titles(run)] == ["2", "4", "0", "1", "3"]
    c["1"].fit = 12                                # a strong keyword match still waits for good scores
    assert [t[-1] for t in titles(run)] == ["2", "4", "0", "1", "3"]
    c["0"].model_score = 1.0
    assert [t[-1] for t in titles(run)] == ["2", "4", "1", "0", "3"]


def test_unusable_answers_are_asked_again(pool, capsys):
    run, client, _ = pool
    bad = {"0": RuntimeError("down"), "1": message(stop="refusal"), "2": message({**REPLY, "want": "many"})}
    client.reply = lambda title: bad.get(title[-1]) or message()
    # Once one posting has worked, the bad ones cost only themselves.
    got = scorer.score(client, sorted(run.pool.values(), key=lambda c: c.title, reverse=True))
    assert (got["scored"], got["failed"], got["left"]) == (2, 3, 0)
    bad.clear()
    assert scorer.score(client, run.pool.values())["scored"] == 3


def test_a_dead_account_stops_after_three(pool, capsys):
    run, client, _ = pool
    before, client.reply = titles(run), lambda title: RuntimeError("no credit")
    scorer.daily(run.open_candidates())
    assert len(client.sent) == 3 and titles(run) == before
    assert "0 scored, 3 without a usable answer, 2 left" in capsys.readouterr().out


def test_time_up_leaves_the_rest_for_next_time(pool):
    run, client, _ = pool
    assert scorer.score(client, run.pool.values(), minutes=-1)["left"] == 5 and not client.sent


def test_trouble_never_stops_the_run(pool, monkeypatch, capsys):
    run, client, _ = pool

    def boom(*a):
        raise RuntimeError("down")
    monkeypatch.setattr(scorer, "score", boom)
    monkeypatch.setenv("JOBAGENT_EXPERIMENTAL", "workday")
    scorer.daily(run.open_candidates())
    assert capsys.readouterr().out == ""           # off: nothing is tried
    monkeypatch.setenv("JOBAGENT_EXPERIMENTAL", "pool-scoring")
    scorer.daily(run.open_candidates())
    assert "Pool scoring skipped: RuntimeError" in capsys.readouterr().out


def test_side_countries_share_one_list_best_first(pool, monkeypatch):
    run, client, tools = pool
    monkeypatch.setattr(config, "SIDE_MARKETS", {"United Kingdom": 1, "Ireland": 1})
    monkeypatch.setitem(config.MARKET_TIERS, "United Kingdom", 9)
    monkeypatch.setitem(config.MARKET_TIERS, "Ireland", 9)
    for c in run.pool.values():
        c.market = {"3": "Ireland", "4": "United Kingdom", "2": "Ireland"}.get(c.title[-1], "India")
    client.reply = by_number
    scorer.daily(run.open_candidates())
    listed = call(tools, "get_candidates", {"market": "side"})["candidates"]
    assert [(c["market"], c["title"][-1]) for c in listed] == [
        ("Ireland", "3"), ("United Kingdom", "4"), ("Ireland", "2")]
    text = prompt.market_order_text()
    assert "market `side`" in text and "United Kingdom 1, Ireland 1" in text
    monkeypatch.setattr(config, "SIDE_MARKETS", {"Ireland": 1})
    assert "`side`" not in prompt.market_order_text()


def test_the_agent_is_told_how_the_list_is_ordered():
    a, b = (prompt.system_prompt(today="t", resume="r", criteria="c", scored=s) for s in (False, True))
    assert "ordered by freshness first" in a and "model_score" not in a
    assert "ordered by `model_score`" in b and "ordered by freshness first" not in b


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
    monkeypatch.setattr("anthropic.Anthropic", lambda **kw: NS(messages=NS(create=create)))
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
