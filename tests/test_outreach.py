"""Outreach drafts: choosing jobs, checking notes, and handing them to the Gmail sync."""
import csv
import json

from jobagent import config, outreach
from jobagent.tracker import job_id

FIELDS = ["date_added", "company", "role", "location", "market", "posted", "url", "why",
          "status", "applied", "cv", "cover_letter"]
SOURCE = """name: Jane Doe
headline: AI Engineer
summary: Built an agent that ran 37 daily runs.
experience: []
projects: []
"""


def _home(tmp_path, monkeypatch, rows):
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "JOBS_CSV", tmp_path / "data" / "jobs.csv")
    monkeypatch.setattr(config, "CV_SOURCE_PATH", tmp_path / "profile" / "cv_source.yaml")
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "cv_source.yaml").write_text(SOURCE)
    (tmp_path / "data").mkdir()
    with (tmp_path / "data" / "jobs.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})


def _job(i, day, cv=True, applied=""):
    return {"date_added": day, "company": f"Co{i}", "role": "ML Engineer", "url": f"https://co{i}.com/j",
            "cv": f"applications/co{i}/CV.pdf" if cv else "", "applied": applied, "why": "fits"}


def _contact(**kw):
    c = {"name": "Sam Lee", "title": "ML Lead", "why_them": "leads the team",
         "source_url": "https://co1.com/team", "profile_url": "https://linkedin.com/in/x",
         "email": "", "email_source_url": "", "subject": "ML Engineer role",
         "body": "I'm applying for the ML Engineer role. I built an agent that ran 37 daily runs. "
                 "Could we talk for 15 minutes?", "short": "Applying for ML Engineer; built an agent."}
    c.update(kw)
    return c


class FakeClient:
    def __init__(self, contacts):
        text = "Searched.\n<contacts>" + json.dumps({"contacts": contacts}) + "</contacts>"
        self.reply = {"content": [{"type": "text", "text": text}],
                      "stop_reason": "end_turn", "model": "claude-sonnet-5-5",
                      "usage": {"input_tokens": 1000, "output_tokens": 300}}
        self.messages = self
        self.calls = []

    def create(self, **params):
        self.calls.append(params)
        return self.reply


def test_candidates_need_a_cv_and_skip_declined_and_done(tmp_path, monkeypatch):
    rows = [_job(1, "2026-12-20"), _job(2, "2026-12-21"), _job(3, "2026-12-21", cv=False),
            _job(4, "2026-12-21", applied="no"), _job(5, "2026-12-19")]
    _home(tmp_path, monkeypatch, rows)
    outreach._save(outreach.path_for("https://co5.com/j"), {"contacts": []})
    assert [r["company"] for r in outreach.candidates(rows)] == ["Co2", "Co1"]


def test_prepare_keeps_checked_notes_and_drops_invented_numbers(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, [_job(1, "2026-12-21")])
    client = FakeClient([
        _contact(),
        _contact(name="Ana", body="I cut costs by 45% at my last job.", email="ana@co1.com",
                 email_source_url="https://co1.com/team"),
    ])
    counts = outreach.prepare(client, 5, log=lambda *_: None)
    assert counts["jobs"] == 1 and counts["notes"] == 1 and counts["dropped"] == 1
    params = client.calls[0]
    assert params["tools"][0]["name"] == "web_search" and "Jane Doe" in params["system"][0]["text"]
    item = json.loads(outreach.path_for("https://co1.com/j").read_text())
    assert [c["name"] for c in item["contacts"]] == ["Sam Lee"]
    assert item["contacts"][0]["channel"] == "linkedin" and item["contacts"][0]["status"] == "pending"


def test_an_unsourced_email_falls_back_to_linkedin():
    c = outreach.tidy(_contact(email="guess@co1.com"))
    assert c["email"] == "" and c["channel"] == "linkedin"
    c = outreach.tidy(_contact(email="team@co1.com", email_source_url="https://co1.com/contact"))
    assert c["channel"] == "email"


def test_pending_and_drafted_round_trip(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, [])
    cv = tmp_path / "data" / "applications" / "co1" / "CV.pdf"
    cv.parent.mkdir(parents=True)
    cv.write_bytes(b"%PDF-1.4 test")
    email = outreach.tidy(_contact(name="Ana", email="ana@co1.com", email_source_url="https://co1.com/t"))
    linked = outreach.tidy(_contact())
    jid = job_id("https://co1.com/j")
    outreach._save(outreach.path_for("https://co1.com/j"), {
        "id": jid, "company": "Co1", "role": "ML Engineer", "url": "https://co1.com/j",
        "cv": "applications/co1/CV.pdf", "contacts": [email, linked]})

    items = outreach.pending(tmp_path)
    assert [i["key"] for i in items] == [f"{jid}:0", f"{jid}:1"]
    assert items[0]["to"] == ["ana@co1.com"] and items[0]["body"].endswith("\n\nJane Doe")
    assert items[0]["attachment"]["filename"] == "CV.pdf" and len(items[0]["attachment"]["sha256"]) == 64
    assert items[1]["to"] == [] and items[1]["subject"].startswith("[LinkedIn] Sam Lee, Co1")
    assert "Profile: https://linkedin.com/in/x" in items[1]["body"]

    assert outreach.drafted([{"key": f"{jid}:1", "draft_id": "r-1"}], tmp_path) == 1
    assert outreach.drafted([{"key": f"{jid}:1", "draft_id": "r-2"}], tmp_path) == 0  # never twice
    assert [i["key"] for i in outreach.pending(tmp_path)] == [f"{jid}:0"]


def test_parse_takes_the_last_tagged_block_and_fills_missing_fields():
    import pytest
    text = ('<contacts>{"contacts": []}</contacts> then <contacts>{"contacts": '
            '[{"name": "Sam", "title": null}]}</contacts>')
    assert outreach.parse(text)[0] == {**{k: "" for k in outreach.FIELDS}, "name": "Sam"}
    with pytest.raises(ValueError):
        outreach.parse("no tags here")
