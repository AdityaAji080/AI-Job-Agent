"""The tracker's direct sync, against real git repositories."""
import json
import subprocess

import pytest

from jobagent import config, page_sync, tracker

URL = "https://jobs.example.com/1"
HEAD = "date_added,company,role,location,market,posted,url,applied,cv\r\n"


def run(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """A bare origin, this PC's clone, and someone else's clone."""
    run(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    other = tmp_path / "other"
    run(tmp_path, "clone", "-q", "origin.git", "other")
    run(other, "checkout", "-q", "-B", "main")
    (other / "data" / "packets").mkdir(parents=True)
    (other / "data" / "jobs.csv").write_text(HEAD + f"2026-12-01,Acme,Engineer,Halifax,Canada,,{URL},,\r\n",
                                             encoding="utf-8", newline="")
    packet = {"id": tracker.job_id(URL), "company": "Acme", "status": "review", "portal": "ashby", "fields": []}
    (other / "data" / "packets" / f"{packet['id']}.json").write_text(json.dumps(packet), encoding="utf-8")
    run(other, "add", "-A")
    run(other, "commit", "-qm", "start")
    run(other, "push", "-q", "-u", "origin", "main")
    run(tmp_path, "clone", "-q", "origin.git", "pc")
    home = tmp_path / "pc"
    for k, v in (("user.name", "t"), ("user.email", "t@example.com")):
        run(home, "config", k, v)
    monkeypatch.setattr(config, "HOME", home)
    monkeypatch.setattr(config, "DATA_DIR", home / "data")
    monkeypatch.setattr(config, "JOBS_CSV", home / "data" / "jobs.csv")
    monkeypatch.setenv("DATA_REPO", "you/data")
    return home, other, packet


def approval(packet):
    return {"id": packet["id"], "decision": "approve", "answers": {}, "at": "2026-12-30T06:00:00Z",
            "packet_hash": tracker._packet_hash(packet)}


def elsewhere(other, name="data/seen.csv"):
    run(other, "pull", "-q", "--rebase")
    (other / name).write_text("x\n", encoding="utf-8")
    run(other, "add", "-A")
    run(other, "commit", "-qm", "elsewhere")
    run(other, "push", "-q")


def test_marks_and_reviews_reach_github(pc):
    home, other, packet = pc
    out = page_sync.sync([], [approval(packet)])
    assert (out["pushed"], out["reviewed"], out["again"]) == (0, 1, [])
    assert out["packets"][0]["status"] == "approved"
    assert out["approvals_done"] == [packet["id"]]
    out = page_sync.sync([{"id": packet["id"], "applied": "yes"}, {"id": "gone", "applied": "no"}], [])
    assert out["pushed"] == 1 and out["marks_stale"] == ["gone"]
    assert out["snapshot"]["jobs"][0]["applied"] == "yes"
    run(other, "pull", "-q")
    assert ",yes," in (other / "data" / "jobs.csv").read_text(encoding="utf-8")


def test_nothing_to_do_makes_no_commit(pc):
    home, _, _ = pc
    head = run(home, "rev-parse", "HEAD")
    page_sync.sync([], [])
    assert run(home, "rev-parse", "HEAD") == head


def test_a_push_that_loses_the_race_is_redone(pc, monkeypatch):
    home, other, packet = pc
    real, raced = page_sync.git, []

    def git(*args, ok=True):
        if args[0] == "push" and not raced:
            raced.append(1)
            elsewhere(other)
        return real(*args, ok=ok)
    monkeypatch.setattr(page_sync, "git", git)
    out = page_sync.sync([{"id": packet["id"], "applied": "no"}], [])
    assert raced and out["pushed"] == 1
    run(other, "pull", "-q")
    assert ",no," in (other / "data" / "jobs.csv").read_text(encoding="utf-8")
    assert run(other, "log", "--format=%s").splitlines()[:2] == ["Tracker sync: 1 marks, 0 reviews (this PC)", "elsewhere"]


def test_results_a_cut_short_run_left_behind_are_kept(pc):
    home, other, packet = pc
    path = home / "data" / "packets" / f"{packet['id']}.json"
    path.write_text(json.dumps({**packet, "status": "submitted"}), encoding="utf-8")
    elsewhere(other)
    out = page_sync.sync([], [approval(packet)])            # reviewed on the page, sent already
    assert out["reviewed"] == 0 and out["again"] == []
    run(other, "pull", "-q")
    assert json.loads((other / "data" / "packets" / path.name).read_text(encoding="utf-8"))["status"] == "submitted"


def test_problems_are_reported_and_nothing_is_lost(pc, tmp_path):
    home, other, packet = pc
    run(home, "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))
    (tmp_path / "in.json").write_text(json.dumps({"marks": [{"id": packet["id"], "applied": "yes"}]}), encoding="utf-8")
    assert page_sync.main([str(tmp_path / "in.json"), str(tmp_path / "out.json")]) == 1
    assert "GitHub" in json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))["error"]
    assert run(home, "status", "--porcelain") == ""
