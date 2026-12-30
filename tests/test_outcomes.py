"""The weekly outcome report, on a small made-up history."""
import csv
import json
from datetime import date

from jobagent import config, outcomes
from jobagent.tracker import job_id

FIELDS = ["date_added", "company", "role", "location", "market", "posted", "experience", "url",
          "status", "applied", "cover_letter"]


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})


def _row(i, market, role, status, experience="", applied="yes", posted="2026-11-01"):
    return {"date_added": "2026-11-03", "company": f"Co{i}", "role": role, "market": market,
            "posted": posted, "experience": experience, "url": f"https://x.com/{i}",
            "status": status, "applied": applied}


def test_report_groups_and_callouts(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "SENIOR_MIN_YEARS", 5)
    archive = [_row(i, "India", "Senior ML Engineer", "no_response") for i in range(10)]
    archive += [_row(10 + i, "Canada", "ML Engineer", "rejected" if i < 4 else "no_response")
                for i in range(10)]
    archive.append(_row(30, "Canada", "Software Engineer", "interview", experience="6+ yrs"))
    _write(tmp_path / "data" / "archive" / "applied.csv", archive)
    _write(tmp_path / "data" / "jobs.csv", [_row(40, "Singapore", "AI Engineer", "new"),
                                            _row(41, "Singapore", "AI Engineer", "new", applied="")])
    pk = tmp_path / "data" / "packets"
    pk.mkdir(parents=True)
    (pk / f"{job_id('https://x.com/40')}.json").write_text(json.dumps({"status": "submitted"}))

    text = outcomes.report(tmp_path, today=date(2026, 12, 21))
    assert text.startswith("# What moves forward (2026-12-21)")
    # 22 applied (the unmarked tracker row is left out). Rejections are not a good sign.
    assert "22 applications: 1 moved forward (assessment, interview or offer), 4 rejected, " \
           "16 silent, 1 still waiting. Moved forward: 1 of 22 (5%)." in text
    assert "Nothing can be said yet: 1 of 22" in text and "**Canada**" not in text
    assert "| senior | 11 | 1 | 0 | 10 | 0 |" in text  # the 6+ yrs role counts as senior
    assert "| auto-applied | 1 | 0 | 0 | 0 | 1 |" in text
    assert "Co1" not in text  # no employer names


def test_groups_are_compared_once_enough_moved_forward(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HOME", tmp_path)
    rows = [_row(i, "Canada", "ML Engineer", "interview" if i < 8 else "rejected") for i in range(16)]
    rows += [_row(100 + i, "India", "ML Engineer", "rejected") for i in range(24)]
    _write(tmp_path / "data" / "archive" / "applied.csv", rows)
    text = outcomes.report(tmp_path)
    assert "**Canada** has 8 of 16 (50%) moved forward, against 20% overall" in text
    # 24 rejections are 24 answers, but none is a good one.
    assert "**India** has 0 of 24 (0%) moved forward, where the overall rate would give about 5" in text


def test_report_with_no_applications(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HOME", tmp_path)
    assert "No applications marked applied yet." in outcomes.report(tmp_path)


def test_main_writes_dated_and_latest(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HOME", tmp_path)
    _write(tmp_path / "data" / "archive" / "applied.csv", [_row(1, "Canada", "ML Engineer", "rejected")])
    outcomes.main([])
    reports = sorted(p.name for p in (tmp_path / "data" / "reports").iterdir())
    assert reports == [f"outcomes-{date.today().isoformat()}.md", "outcomes-latest.md"]
