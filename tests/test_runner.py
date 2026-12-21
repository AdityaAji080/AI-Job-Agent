"""The runner's bookkeeping (the browser part is checked by dry runs on real forms)."""
import json

import pytest

from jobagent import config
from jobagent.apply import packet, runner
from jobagent.apply.forms import FILE, LOCATION, MULTI, SELECT, TEXT


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    (tmp_path / "data" / "packets").mkdir(parents=True)
    return tmp_path


def write(home, pid, **kw):
    p = {"id": pid, "company": "Acme", "role": "Eng", "portal": "greenhouse", "apply_url": "https://x/apply",
         "status": "approved", "approved_at": "2026-12-18T10:00:00Z", "fields": [], **kw}
    (home / "data" / "packets" / f"{pid}.json").write_text(json.dumps(p))
    return p


def test_queue_takes_only_approved_packets_on_filled_portals(home):
    write(home, "a", approved_at="2026-12-18T11:00:00Z")
    write(home, "b")
    write(home, "c", status="review")
    write(home, "d", portal="lever")
    write(home, "e", status="submitted")
    assert [p["id"] for p in runner.queue()] == ["b", "a"]
    assert [p["id"] for p in runner.queue(["a"])] == ["a"]


@pytest.mark.parametrize("wanted,got,kind,ok", [
    ("Jane", " jane ", TEXT, True),
    ("https://github.com/x", "github.com/x", TEXT, True),
    ("Yes", "No", SELECT, False),
    (["A", "B"], ["B", "A"], MULTI, True),
    ("Kingston, Ontario, Canada", "Kingston, ON, Canada", LOCATION, True),
    ("Kingston, Ontario, Canada", "Ottawa, ON", LOCATION, False),
    ("applications/x/Jane_CV.pdf", "Jane_CV.pdf", FILE, True),
    ("applications/x/Jane_CV.pdf", "", FILE, False),
])
def test_read_back_comparison(wanted, got, kind, ok):
    assert runner.same(wanted, got, kind) is ok


def test_record_dry_run_keeps_packet_approved(home):
    p = write(home, "a")
    res = runner.RunResult("a", "Acme", "Eng", runner.FILLED, "2026-12-18T12:00:00+00:00", False)
    runner.record(p, res)
    saved = json.loads((home / "data" / "packets" / "a.json").read_text())
    assert saved["status"] == packet.APPROVED and saved["run"]["status"] == runner.FILLED
    assert (home / "data" / "runs" / "2026-12-18" / "a.json").exists()
    assert runner.queue() and runner.queue()[0]["id"] == "a"     # still to do


def test_record_submission_marks_applied(home, monkeypatch):
    marked = []
    from jobagent import tracker
    monkeypatch.setattr(tracker, "apply_marks", lambda marks: marked.extend(marks) or len(marks))
    p = write(home, "a")
    runner.record(p, runner.RunResult("a", "Acme", "Eng", runner.SUBMITTED, "2026-12-18T12:00:00+00:00", True))
    saved = json.loads((home / "data" / "packets" / "a.json").read_text())
    assert saved["status"] == runner.SUBMITTED and saved["submitted_at"]
    assert marked == [{"id": "a", "applied": "yes"}]
    assert runner.queue() == []


def test_dry_run_only_refuses_submit():
    from jobagent.apply.__main__ import main
    with pytest.raises(SystemExit, match="refusing"):
        main(["run", "--submit", "--dry-run-only"])


def test_best_option_picks_dropdown_entries():
    from jobagent.apply.forms import LOCATION
    from jobagent.apply.runner import best_option

    places = ["Kingston, Surrey, United Kingdom", "Kingston, Ontario, Canada", "Kingston, New York, United States"]
    assert best_option(places, "Kingston, Ontario, Canada", LOCATION) == 1
    assert best_option(["Kingston, NY, USA", "Kingston, ON, Canada"], "Kingston, Ontario, Canada", LOCATION) == 1
    assert best_option(["Kingston, Jamaica"], "Kingston, Ontario, Canada", LOCATION) is None
    assert best_option(["Canada +1", "Cameroon +237"], "Canada") == 0
    assert best_option(["Male", "Female", "Decline to self identify"], "Decline To Self Identify") == 2
    assert best_option(["Yes", "No"], "Yes, I am") == 0
    assert best_option(["Male", "Female"], "Malesia") is None


def test_location_searches_narrow_down():
    from jobagent.apply.runner import location_searches

    assert location_searches("Kingston, Ontario, Canada") == [
        "Kingston", "Kingston, Ontario", "Kingston, Ontario, Canada", "Kingston Canada"]
    assert location_searches("Singapore") == ["Singapore"]


def test_best_option_reads_country_codes_and_local_spellings():
    from jobagent.apply.forms import LOCATION
    from jobagent.apply.runner import best_option

    opts = ["Pune, Maharashtra, IND", "Kochi, Ernakulam, Keralam, IND"]
    assert best_option(opts, "Kochi, Kerala, India", LOCATION) == 1
    assert best_option(["Kingston, ON, CAN"], "Kingston, Ontario, Canada", LOCATION) == 0
    assert best_option(["Kingston, Surrey, GBR"], "Kingston, Ontario, Canada", LOCATION) is None


def test_record_never_requeues_a_pressed_but_unconfirmed_submit(home):
    from jobagent.apply import runner

    p = {"id": "j1", "status": "approved", "fields": []}
    res = runner.RunResult(id="j1", company="C", role="R", status=runner.STOPPED, at=runner.now(), submit=True,
                           problems=["the window closed before a confirmation showed"], pressed_submit=True)
    runner.record(p, res)
    assert p["status"] == "by_hand" and "check your email" in p["problems"][-1]
    p2 = {"id": "j2", "status": "approved", "fields": []}
    res2 = runner.RunResult(id="j2", company="C", role="R", status=runner.STOPPED, at=runner.now(), submit=True,
                            problems=["captcha after submit"], pressed_submit=True)
    runner.record(p2, res2)
    assert p2["status"] == "by_hand"        # a captcha after Submit may hide a page that went through


def test_record_keeps_a_packet_marked_sent_meanwhile(home):
    import json as _json

    from jobagent.apply import runner
    (home / "data" / "packets" / "j3.json").write_text(_json.dumps({"id": "j3", "status": "submitted"}))
    p = {"id": "j3", "status": "approved", "fields": []}
    res = runner.RunResult(id="j3", company="C", role="R", status=runner.STOPPED, at=runner.now(), submit=True)
    runner.record(p, res)
    assert _json.loads((home / "data" / "packets" / "j3.json").read_text())["status"] == "submitted"


def test_cities_with_two_names():
    from jobagent.apply.forms import LOCATION
    from jobagent.apply.runner import best_option, location_searches, same

    opts = ["Thiruvananthapuram, Keralam, IND", "Trichy, Tamil Nadu, IND"]
    assert best_option(opts, "Trivandrum, Kerala, India", LOCATION) == 0
    assert location_searches("Trivandrum, Kerala, India")[:2] == ["Trivandrum", "Thiruvananthapuram"]
    assert same("Trivandrum, Kerala, India", "Thiruvananthapuram, Kerala, India", LOCATION)


def test_number_answer():
    from jobagent.apply.runner import number_answer
    assert number_answer("3 months") == "3"
    assert number_answer("120,000") == "120000"
    assert number_answer("Immediately") == "0"
    assert number_answer("Available ASAP") == "0"
    assert number_answer("Depends on the role") is None


def test_easy_jobs_run_first(tmp_path, monkeypatch):
    """One-page forms first; Workday and anything that stalled last time after them."""
    from jobagent import config
    from jobagent.apply import runner
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    gh = {"id": "a", "portal": "greenhouse", "fields": [1, 2, 3], "approved_at": "2026-12-21T03:00"}
    ashby_stuck = {"id": "b", "portal": "ashby", "fields": [1], "approved_at": "2026-12-20",
                   "run": {"status": "stopped", "problems": ["captcha"]}}
    wd = {"id": "c", "portal": "workday", "apply_url": "https://x.wd3.myworkdayjobs.com/E/job/1", "fields": [1],
          "approved_at": "2026-12-19"}
    lever = {"id": "d", "portal": "lever", "fields": [], "approved_at": "2026-12-18"}
    short = {"id": "e", "portal": "ashby", "fields": [1], "approved_at": "2026-12-21T05:00"}
    order = [p["id"] for p in sorted([wd, ashby_stuck, gh, lever, short], key=runner.effort)]
    assert order == ["e", "a", "b", "d", "c"]
