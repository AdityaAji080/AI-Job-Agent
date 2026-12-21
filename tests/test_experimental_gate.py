"""Experimental features are off unless switched on (STABILITY.md): with Workday off, a
Workday job is left to you, as in a stable release."""
import pytest

from jobagent import config
from jobagent.apply import packet, runner, workday

URL = "https://acme.wd3.myworkdayjobs.com/External/job/Halifax/ML-Engineer_R1"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "PROFILE_DIR", tmp_path / "profile")
    (tmp_path / "data" / "packets").mkdir(parents=True)
    (tmp_path / "profile").mkdir()
    monkeypatch.delenv("JOBAGENT_EXPERIMENTAL", raising=False)
    return tmp_path


def test_off_by_default(home):
    assert config.experimental_features() == set()
    assert not config.experimental("workday")


def test_switched_on_by_file_or_variable(home, monkeypatch):
    (home / "profile" / "experimental.txt").write_text("# experimental features\nWorkday  # applying\n",
                                                       encoding="utf-8")
    assert config.experimental("workday")
    monkeypatch.setenv("JOBAGENT_EXPERIMENTAL", "")          # the variable wins, even empty
    assert not config.experimental("workday")
    monkeypatch.setenv("JOBAGENT_EXPERIMENTAL", "other, workday")
    assert config.experimental("workday")


def test_workday_off_runner_leaves_workday_alone(home):
    job = {"url": URL, "company": "Acme", "role": "ML"}
    approved = packet.build(job, None, {}, [])
    approved.update(portal=workday.PORTAL, apply_url=workday.job_url(URL), status=packet.APPROVED, id="approved1")
    packet.save(approved)
    old = packet.build({**job, "url": URL + "2"}, None, {}, ["portal not covered: apply by hand"])
    packet.save(old)
    unread = packet.build({**job, "url": URL + "3"}, None, {}, [workday.NOT_READ])
    unread["portal"], unread["apply_url"] = workday.PORTAL, workday.job_url(URL + "3")
    packet.save(unread)

    assert runner.queue() == []
    assert runner.read_queue() == []
    assert not packet._stale(packet.packets_dir() / f"{old['id']}.json", "")
    # Switched on, the same packets are picked up again.
    (home / "profile" / "experimental.txt").write_text("workday\n", encoding="utf-8")
    assert [p["id"] for p in runner.queue()] == ["approved1"]
    assert {p["id"] for p in runner.read_queue()} == {old["id"], unread["id"]}


def test_workday_off_packet_is_by_hand(home):
    import asyncio
    job = {"url": URL, "company": "Acme", "role": "ML"}
    assert asyncio.run(packet._read_forms([job]))[URL].startswith("portal not covered")
