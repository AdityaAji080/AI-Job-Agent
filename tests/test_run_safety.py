"""What a run keeps when it is cut off, and what it learns from a bad day."""
import asyncio
import csv
from datetime import date, timedelta

import pytest

from jobagent import agent, config, filters, harvest, poollog, store
from jobagent.ats import Board, Posting, workday
from jobagent.ats.base import BoardError
from jobagent.harvest import BoardResult
from jobagent.registry import Entry, Registry
from tests.test_agent_tools import TODAY, call, setup_run

TODAY_D = date.today()


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    for attr, name in [("RUNS_CSV", "runs.csv"), ("POOL_DIR", "pool"),
                       ("MUST_HAVE_CSV", "must_have_skips.csv")]:
        monkeypatch.setattr(config, attr, tmp_path / name)


def _disabled(slug, days_ago, **kw):
    return Entry(company=slug, ats="workday", slug=slug, enabled="no", failures="3",
                 last_checked=(TODAY_D - timedelta(days=days_ago)).isoformat(),
                 last_status="every Workday search failed", **kw)


# ---------------------------------------------------------------- boards

def test_failed_boards_are_retried_weekly_and_come_back():
    retired = _disabled("retired", 30)
    retired.last_status = "retired: 300 candidates, none recorded"
    by_hand = _disabled("byhand", 30)
    by_hand.failures, by_hand.last_status = "0", "ok"
    reg = Registry([_disabled("old", 7), _disabled("recent", 6), retired, by_hand])
    assert [e.slug for e in reg.due_for_retry()] == ["old"]

    reg.record_check("workday:old", ok=False, status="down")
    assert reg.due_for_retry() == [] and reg.entries["workday:old"].enabled == "no"  # wait a week

    reg.entries["workday:recent"].last_checked = "2026-01-01"
    reg.record_check("workday:recent", ok=True, postings=5)
    assert reg.entries["workday:recent"].enabled == "yes"
    # Switched off by hand stays off, even if something reads it.
    reg.record_check("workday:byhand", ok=True, postings=5)
    assert reg.entries["workday:byhand"].enabled == "no"


def _absorb(ok_count, bad_count, ats="workday", start_failures="2"):
    boards = [Board(ats, f"b{i}", f"B{i}") for i in range(ok_count + bad_count)]
    reg = Registry([Entry(company=b.company, ats=ats, slug=b.slug, failures=start_failures) for b in boards])
    run = agent.Run(reg)
    run.absorb([BoardResult(b, ok=i < ok_count, error="" if i < ok_count else "429")
                for i, b in enumerate(boards)])
    return run


def test_a_day_when_most_boards_fail_disables_none(tmp_path, monkeypatch):
    for attr in ("JOBS_CSV", "SEEN_CSV", "BOARDS_CSV"):
        monkeypatch.setattr(config, attr, tmp_path / attr)
    run = _absorb(2, 8)
    assert run.outages == {"workday"} and len(run.registry.active()) == 10
    assert all(e.failures in ("0", "2") for e in run.registry.entries.values())
    assert "treated as an outage" in agent.harvest_summary(run)

    run = _absorb(8, 2)  # an ordinary day: the two that failed a third time are disabled
    assert not run.outages and len(run.registry.active()) == 8


def test_workday_gives_up_early_on_a_dead_board(monkeypatch):
    calls = []

    async def dead(client, method, url, **kw):
        calls.append(url)
        raise BoardError("HTTPStatusError: 429")
    monkeypatch.setattr(workday, "request_json", dead)
    with pytest.raises(BoardError, match="429"):  # and it says why
        asyncio.run(workday.fetch(None, Board("workday", "x.wd3.myworkdayjobs.com/Jobs", "X")))
    assert len(calls) == workday.GIVE_UP_AFTER


# ---------------------------------------------------------------- time limit and saving

def test_search_tools_stop_near_the_time_limit(tmp_path, monkeypatch):
    run, tools = setup_run(tmp_path, monkeypatch)
    assert call(tools, "get_candidates", {"market": "India"})["total_open"] == 3
    run.started -= 60 * (config.MAX_RUN_MINUTES - agent.WRAP_UP_MINUTES + 1)
    for name, args in [("get_candidates", {"market": "India"}), ("find_boards", {"companies": ["X"]}),
                       ("scan_careers_pages", {"urls": ["https://x.com"]}),
                       ("register_board", {"url": "https://jobs.lever.co/x", "company": "X"})]:
        assert call(tools, name, args) == agent.TIME_UP
    cid = next(iter(run.pool))  # what was already read can still be recorded
    assert call(tools, "add_jobs", {"jobs": [{"candidate_id": cid, "why": "fits"}]})["added"] == 1


def test_a_session_past_its_time_is_ended_and_closed(monkeypatch):
    closed = []

    async def endless(prompt, options):
        try:
            while True:
                await asyncio.sleep(0.01)
                yield object()
        finally:
            closed.append(True)
    monkeypatch.setattr(agent, "query", endless)
    monkeypatch.setattr(agent, "max", lambda a, b: b, raising=False)
    text, result = asyncio.run(agent._session("go", None, minutes=0.001))
    assert (text, result) == ("", None) and closed


def test_a_registered_board_is_saved_at_once(tmp_path, monkeypatch):
    run, tools = setup_run(tmp_path, monkeypatch)

    async def found(client, board, known, sem):
        return BoardResult(board, ok=True, postings=4)
    monkeypatch.setattr(agent, "harvest_board", found)
    call(tools, "register_board", {"url": "https://jobs.lever.co/newco", "company": "NewCo"})
    assert "lever:newco" in Registry.load().entries


def test_the_run_row_is_there_before_the_run_ends(tmp_path, monkeypatch):
    run, _ = setup_run(tmp_path, monkeypatch)
    with open(config.RUNS_CSV, "w", encoding="utf-8") as f:
        f.write("date,boards\n2026-12-01,5\n")  # an older version's file

    def rows():
        with open(config.RUNS_CSV, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    agent.log_run(run, [], "", unfinished="judging")
    assert [r["outcome"] for r in rows()] == ["", "cut off during judging"]
    agent.log_run(run, [None], "done")
    assert [r["date"] for r in rows()] == ["2026-12-01", TODAY]
    assert rows()[1]["outcome"] == "stopped" and rows()[1]["summary"] == "done" and rows()[1]["version"]


# ---------------------------------------------------------------- the pool and must-haves

def test_the_pool_is_saved_with_what_happened_to_each(tmp_path, monkeypatch):
    run, tools = setup_run(tmp_path, monkeypatch)
    run.opening = [c.id for c in run.open_candidates()]
    path = poollog.save_pool(run)
    a, b, _ = run.opening
    call(tools, "get_candidates", {"market": "India", "limit": 2})
    call(tools, "get_posting", {"candidate_id": a})
    call(tools, "add_jobs", {"jobs": [{"candidate_id": a, "why": "fits"}]})
    call(tools, "skip_candidates", {"items": [{"candidate_id": b, "reason": "7+ years"}]})
    assert poollog.save_pool(run) == path  # the same file, rewritten
    rows = poollog.read_gz(path)
    assert [r["position"] for r in rows] == ["1", "2", "3"]
    assert [r["looked_at"] for r in rows] == ["read", "listed", ""]
    assert [r["decision"] for r in rows] == ["recorded", "skipped", ""]
    other = agent.Run(run.registry)
    assert poollog.save_pool(other).name == f"{TODAY}-2.csv.gz"  # a second run keeps the first's


def test_missing_must_haves_are_logged_with_the_posting_words(tmp_path, monkeypatch):
    run, tools = setup_run(tmp_path, monkeypatch)
    ids = list(run.pool)
    run.pool[ids[0]].description = "You must have:\n- 3 years of Go, in production."
    call(tools, "add_jobs", {"jobs": [{"candidate_id": ids[0], "why": "x", "missing_must_haves": ["Go"]}]})
    call(tools, "skip_candidates", {"items": [
        {"candidate_id": ids[0], "reason": "missing must-have: Go", "missing_must_haves": ["Go"],
         "requirement_quote": "3 years of Go in production"},
        {"candidate_id": ids[1], "reason": "missing must-have: Rust", "missing_must_haves": ["Rust"],
         "requirement_quote": "Expert Rust required"},
        {"candidate_id": ids[2], "reason": "too senior"}]})
    rows = store._read(config.MUST_HAVE_CSV)
    assert [(r["missing"], r["quote_in_posting"]) for r in rows] == [("Go", "yes"), ("Rust", "no")]


def test_version_changes_with_the_settings(monkeypatch):
    before = poollog.version()
    assert poollog.version() == before
    monkeypatch.setattr(config, "STRONG_FIT", 99)
    assert poollog.version() != before


# ---------------------------------------------------------------- places and titles

@pytest.mark.parametrize("place,market", [
    ("Tallinn, Estonia", "Other"), ("San José, Costa Rica", "Other"), ("Costa Rica - San Jose", "Other"),
    ("Bratislava", "Other"), ("Remote - Bulgaria", "Other"), ("San Jose, CA", "United States"),
    ("Singapore / Tallinn, Estonia", "Singapore"), ("2 Locations", "Unknown"), ("", "Unknown"),
    ("Remote", "Remote (unspecified)"), ("Sofia Bldg, Bengaluru, India", "India"),
])
def test_places_outside_every_market(place, market):
    assert filters.market_of(place) == market


def test_the_full_posting_can_rule_a_place_out(monkeypatch):
    class Adapter:
        @staticmethod
        async def fetch(client, board):
            return [Posting("workday", "x", "X", str(i), "ML Engineer", f"https://x.com/{i}", posted=TODAY,
                            location="2 Locations", needs_detail=True) for i in range(2)]

        @staticmethod
        async def detail(client, p):
            p.location = "Stuttgart" if p.job_id == "0" else "Singapore"
    monkeypatch.setitem(harvest.ADAPTERS, "workday", Adapter)
    res = asyncio.run(harvest.harvest_board(None, Board("workday", "x", "X"), set(), asyncio.Semaphore(1)))
    assert [c.market for c in res.candidates] == ["Singapore"]
    assert res.dropped == {"outside the markets, by the full posting": 1}


def test_title_drops_name_the_word():
    assert filters.title_drop("AI Engineer, Customer Success") == "customer success"
    assert filters.title_drop("AI Engineer") == ""        # kept
    assert filters.title_drop("Receptionist") == ""       # never a technical role
