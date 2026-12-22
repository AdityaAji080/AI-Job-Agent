"""The tracker page sync: marks and email outcomes written back to the CSVs."""
import json

import pytest

from jobagent import config, store, tracker


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "JOBS_CSV", tmp_path / "data" / "jobs.csv")
    monkeypatch.setattr(config, "SEEN_CSV", tmp_path / "data" / "seen.csv")
    monkeypatch.setenv("DATA_REPO", "jane/job-agent-data")
    (tmp_path / "data").mkdir()
    return tmp_path


def add(*companies):
    store.append_jobs([{"company": c, "role": f"{c} Engineer", "url": f"https://jobs.lever.co/{c.lower()}/1",
                        "market": "Singapore", "location": "Singapore", "why": "fits"} for c in companies])
    return {c: tracker.job_id(f"https://jobs.lever.co/{c.lower()}/1") for c in companies}


def rows(path):
    import csv
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def test_marks_set_and_clear_applied(data):
    ids = add("Acme", "Beta", "Gamma")
    changed = tracker.apply_marks([{"id": ids["Acme"], "applied": "yes"}, {"id": ids["Beta"], "applied": "no"},
                                   {"id": "nosuchjob000", "applied": "yes"}, {"id": ids["Gamma"], "applied": "maybe"}])
    assert [c["company"] for c in changed] == ["Acme", "Beta"]
    got = {r["company"]: r["applied"] for r in rows(config.JOBS_CSV)}
    assert got == {"Acme": "yes", "Beta": "no", "Gamma": ""}
    assert tracker.apply_marks([{"id": ids["Acme"], "applied": "yes"}]) == []   # nothing new
    tracker.apply_marks([{"id": ids["Acme"], "applied": ""}])                    # undo
    assert rows(config.JOBS_CSV)[0]["applied"] == ""


def test_writes_keep_crlf_line_endings(data):
    ids = add("Acme")
    tracker.apply_marks([{"id": ids["Acme"], "applied": "yes"}])
    raw = config.JOBS_CSV.read_bytes()
    assert raw.count(b"\r\n") == 2 and b"\n" not in raw.replace(b"\r\n", b"")


def test_outcomes_reach_jobs_and_archive(data):
    ids = add("Acme", "Beta")
    arch = config.DATA_DIR / "archive"
    arch.mkdir()
    fields = list(rows(config.JOBS_CSV)[0].keys()) + ["archived", "folder"]
    old = {f: "" for f in fields} | {"company": "Old", "role": "R", "url": "https://x.example/old",
                                     "status": "new", "applied": "yes", "archived": "2026-11-01"}
    tracker._write(arch / "applied.csv", fields, [old])
    changed = tracker.apply_outcomes([{"id": ids["Acme"], "status": "interview"},
                                      {"id": tracker.job_id("https://x.example/old"), "status": "rejected"},
                                      {"id": ids["Beta"], "status": "hired?"}])
    assert {(c["company"], c["status"]) for c in changed} == {("Acme", "interview"), ("Old", "rejected")}
    assert rows(arch / "applied.csv")[0]["status"] == "rejected"
    assert {r["company"]: r["status"] for r in rows(config.JOBS_CSV)} == {"Acme": "interview", "Beta": "new"}


def test_applied_jobs_lists_archive_and_live_yes(data):
    ids = add("Acme", "Beta")
    tracker.apply_marks([{"id": ids["Beta"], "applied": "yes"}])
    assert [j["company"] for j in tracker.applied_jobs()] == ["Beta"]


def test_snapshot_and_stale(data, tmp_path):
    ids = add("Acme", "Beta")
    doc = tracker.snapshot()
    assert doc["count"] == 2 and doc["repo"] == "jane/job-agent-data" and doc["daily_goal"] == 6
    assert {j["id"] for j in doc["jobs"]} == set(ids.values())
    assert tracker.snapshot()["hash"] == doc["hash"]                     # stable
    tracker.apply_marks([{"id": ids["Acme"], "applied": "yes"}])
    assert tracker.snapshot()["hash"] != doc["hash"]                     # changes with the CSV
    assert tracker.stale_marks([{"id": ids["Acme"]}, {"id": "gone00000000"}]) == ["gone00000000"]
    out = tmp_path / "snap.json"
    tracker.main(["snapshot", str(out)])
    assert json.loads(out.read_text())["count"] == 2


def test_snapshot_keeps_archived_applied_history(data):
    ids = add("Acme")
    arch = config.DATA_DIR / "archive"
    arch.mkdir()
    fields = list(rows(config.JOBS_CSV)[0].keys()) + ["archived", "folder"]
    old = {f: "" for f in fields} | {"company": "Old", "role": "R", "url": "https://x.example/old", "why": "long note",
                                     "status": "Rejected", "applied": "Yes", "archived": "2026-11-01",
                                     "cv": "archive/old_r/CV.pdf"}
    dup = old | {"company": "Acme", "url": "https://jobs.lever.co/acme/1"}      # also still in jobs.csv
    tracker._write(arch / "applied.csv", fields, [old, dup])
    doc = tracker.snapshot()
    assert doc["count"] == 1 and doc["archived"] == 1
    hist = [j for j in doc["jobs"] if j.get("archived")]
    assert [(j["company"], j["applied"], j["status"], j["archived"], j["cv"]) for j in hist] == \
        [("Old", "yes", "rejected", "2026-11-01", "archive/old_r/CV.pdf")]
    assert "why" not in hist[0]
    assert {j["id"] for j in doc["jobs"]} == {ids["Acme"], tracker.job_id("https://x.example/old")}


def test_silent_applications_count_as_no_response(data):
    import csv as _csv
    from datetime import date
    arch = data / "data" / "archive"
    arch.mkdir()
    cols = store.COLUMNS + ["archived", "folder"]
    def row(company, archived, status):
        return {"company": company, "role": "Eng", "url": f"https://jobs.lever.co/{company}/1",
                "status": status, "applied": "yes", "archived": archived}
    with open(arch / "applied.csv", "w", encoding="utf-8", newline="") as f:
        w = _csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows([row("old", "2026-11-01", "new"), row("edge", "2026-11-18", ""),
                     row("recent", "2026-12-01", "new"), row("replied", "2026-10-01", "interview"),
                     row("undated", "", "new")])
    changed = tracker.mark_silent(today=date(2026, 12, 18))
    assert [c["company"] for c in changed] == ["old", "edge"]
    got = {r["company"]: r["status"] for r in rows(arch / "applied.csv")}
    assert got == {"old": "no_response", "edge": "no_response", "recent": "new",
                   "replied": "interview", "undated": "new"}
    assert tracker.mark_silent(today=date(2026, 12, 18)) == []                  # idempotent
    # A late reply still wins over the 30-day rule.
    tracker.apply_outcomes([{"id": tracker.job_id("https://jobs.lever.co/old/1"), "status": "interview"}])
    assert {r["company"]: r["status"] for r in rows(arch / "applied.csv")}["old"] == "interview"


def test_packets_for_page_and_approvals(data):
    ids = add("Acme", "Done")
    tracker.apply_marks([{"id": ids["Done"], "applied": "yes"}])
    pdir = data / "data" / "packets"
    pdir.mkdir()
    packet = {"id": ids["Acme"], "company": "Acme", "role": "Eng", "status": "needs_you", "portal": "greenhouse",
              "open": [{"key": "q2", "label": "Languages?", "why": "empty in the answer bank"}],
              "fields": [{"key": "q1", "label": "Email", "required": True, "options": [],
                          "answer": {"value": "a@b.c", "source": "cv", "review": False, "note": ""}},
                         {"key": "q2", "label": "Languages?", "required": True, "options": [], "answer": None,
                          "why_open": "empty in the answer bank"},
                         {"key": "q3", "label": "Pronouns", "required": False, "options": [],
                          "answer": {"value": "", "source": "skip", "review": False, "note": ""}}]}
    (pdir / f"{ids['Acme']}.json").write_text(json.dumps(packet))
    (pdir / f"{ids['Done']}.json").write_text(json.dumps({**packet, "id": ids["Done"]}))
    docs = tracker.packets_for_page()
    assert [d["id"] for d in docs] == [ids["Acme"]]              # applied jobs drop out
    h = docs[0]["hash"]
    # An approval on an older version is not applied.
    out = tracker.apply_approvals([{"id": ids["Acme"], "decision": "approve", "answers": {"q2": "English"},
                                    "packet_hash": "old"}])
    assert out["stale"] and not out["applied"] and out["done"] == [ids["Acme"]]
    # Approving without filling a required question leaves it waiting on you.
    out = tracker.apply_approvals([{"id": ids["Acme"], "decision": "approve", "answers": {}, "packet_hash": h}])
    assert out["applied"][0]["status"] == "needs_you"
    h = tracker.packets_for_page()[0]["hash"]
    out = tracker.apply_approvals([{"id": ids["Acme"], "decision": "approve", "answers": {"q2": " English "},
                                    "packet_hash": h, "at": "2026-12-18T10:00:00Z"}])
    saved = json.loads((pdir / f"{ids['Acme']}.json").read_text())
    assert saved["status"] == "approved" and saved["approved_at"] == "2026-12-18T10:00:00Z" and saved["open"] == []
    assert saved["fields"][1]["answer"] == {"value": "English", "source": "you", "review": False, "note": ""}
    h = tracker.packets_for_page()[0]["hash"]
    tracker.apply_approvals([{"id": ids["Acme"], "decision": "by_hand", "packet_hash": h}])
    assert json.loads((pdir / f"{ids['Acme']}.json").read_text())["status"] == "by_hand"


def test_page_answers_are_learned_for_the_same_question(data):
    from jobagent.apply import answers, forms
    ids = add("Acme")
    pdir = data / "data" / "packets"
    pdir.mkdir()
    fields = [{"key": "q1", "label": "Have you used Tailscale before?", "kind": "select", "required": True,
               "options": ["Yes", "No"], "answer": None},
              {"key": "q2", "label": "Location", "kind": "text", "required": True, "options": [],
               "answer": {"value": "Singapore", "source": "bank", "review": False, "note": ""}},
              {"key": "q3", "label": "Why Acme?", "kind": "long_text", "required": True, "options": [],
               "answer": {"value": "Because", "source": "written", "review": True, "note": ""}}]
    (pdir / f"{ids['Acme']}.json").write_text(json.dumps({"id": ids["Acme"], "company": "Acme", "status": "needs_you",
                                                          "open": [], "fields": fields}))
    h = tracker.packets_for_page()[0]["hash"]
    tracker.apply_approvals([{"id": ids["Acme"], "decision": "approve", "packet_hash": h, "at": "2026-12-18",
                              "answers": {"q1": "No", "q2": "Bedford", "q3": "Because I like it"}}])
    learned = json.loads((data / "data" / "learned_answers.json").read_text())
    assert list(learned) == ["have you used tailscale before"]   # not the bank's or a per-job answer
    bank = answers.load_bank(data / "profile" / "answers.yaml", data / "data" / "learned_answers.json")
    ctx = {"bank": bank, "source": {}, "market": "Canada", "cv": "", "letter": ""}
    f = forms.Field("x", "Have you used Tailscale before?", kind=forms.SELECT, required=True, options=["Yes", "No"])
    a = answers.answer_by_rule(f, ctx)
    assert a.value == "No" and a.source == "you" and a.review and "Acme" in a.note
    # An option the new form doesn't offer is not forced in.
    f = forms.Field("x", "Have you used Tailscale before?", kind=forms.SELECT, required=True, options=["Daily", "Never"])
    assert answers.answer_by_rule(f, ctx) is None


def test_approvals_never_reopen_a_sent_application(tmp_path, monkeypatch):
    import json as _json

    from jobagent import tracker
    d = tmp_path / "packets"
    d.mkdir()
    p = {"id": "x1", "status": "submitted", "fields": []}
    (d / "x1.json").write_text(_json.dumps(p))
    monkeypatch.setattr(tracker, "_packets_dir", lambda: d)
    monkeypatch.setattr(tracker, "_learned_path", lambda: tmp_path / "learned.json")
    out = tracker.apply_approvals([{"id": "x1", "decision": "approve", "packet_hash": tracker._packet_hash(p)}])
    assert out["applied"] == [] and out["stale"][0]["why"] == "already sent"
    assert _json.loads((d / "x1.json").read_text())["status"] == "submitted"


def test_review_survives_a_rebuild(tmp_path, monkeypatch):
    """A packet rebuilt after you reviewed it on the page: your approval applies to the
    version you saw, if it asked the same questions."""
    import json as _json

    from jobagent import tracker
    from jobagent.apply import packet as packet_mod
    d = tmp_path / "packets"
    d.mkdir()
    monkeypatch.setattr(tracker, "_packets_dir", lambda: d)
    monkeypatch.setattr(packet_mod, "packets_dir", lambda: d)
    monkeypatch.setattr(tracker, "_learned_path", lambda: tmp_path / "learned.json")
    field = lambda v: {"key": "q1", "label": "Why us?", "required": True, "options": [],  # noqa: E731
                       "answer": {"value": v, "source": "written", "review": True, "note": ""}}
    seen = {"id": "x1", "status": "review", "fields": [field("The version you read.")]}
    (d / "x1.json").write_text(_json.dumps(seen))
    page_hash = tracker._packet_hash(seen)
    rebuilt = {"id": "x1", "status": "review", "fields": [field("A redraft you never saw.")]}
    packet_mod._keep_previous(rebuilt)
    packet_mod.save(rebuilt)
    out = tracker.apply_approvals([{"id": "x1", "decision": "approve", "answers": {}, "packet_hash": page_hash}])
    assert out["applied"] and not out["stale"]
    saved = _json.loads((d / "x1.json").read_text())
    assert saved["status"] == "approved" and saved["fields"][0]["answer"]["value"] == "The version you read."
    assert "previous_fields" not in saved
    # different questions since: the review can't carry over
    seen = {"id": "x2", "status": "review", "fields": [field("a")]}
    (d / "x2.json").write_text(_json.dumps(seen))
    rebuilt = {"id": "x2", "status": "review", "fields": [{**field("b"), "key": "q9"}]}
    packet_mod._keep_previous(rebuilt)
    packet_mod.save(rebuilt)
    out = tracker.apply_approvals([{"id": "x2", "decision": "approve", "answers": {},
                                    "packet_hash": tracker._packet_hash(seen)}])
    assert out["stale"] and not out["applied"]


def test_review_already_applied_on_the_pc_is_not_stale(tmp_path, monkeypatch):
    """Apply now hands the page's reviews to the PC, which applies them (and may send the
    application) before the next sync: that sync reports them as already applied."""
    import json as _json

    from jobagent import tracker
    d = tmp_path / "packets"
    d.mkdir()
    monkeypatch.setattr(tracker, "_packets_dir", lambda: d)
    monkeypatch.setattr(tracker, "_learned_path", lambda: tmp_path / "learned.json")
    page = {"id": "x1", "status": "review", "fields": []}
    review = {"id": "x1", "decision": "approve", "answers": {}, "packet_hash": tracker._packet_hash(page),
              "at": "2026-12-21T09:41:33.317Z"}
    (d / "x1.json").write_text(_json.dumps(page))
    assert tracker.apply_approvals([review])["applied"]          # on the PC
    out = tracker.apply_approvals([review])                      # the sync afterwards
    assert out["stale"] == [] and out["already"][0]["id"] == "x1" and out["done"] == ["x1"]
    sent = {**_json.loads((d / "x1.json").read_text()), "status": "submitted"}
    (d / "x1.json").write_text(_json.dumps(sent))
    assert tracker.apply_approvals([review])["already"]           # sent meanwhile: still not stale
    hand = {"id": "x2", "status": "review", "fields": []}
    (d / "x2.json").write_text(_json.dumps(hand))
    choice = {"id": "x2", "decision": "by_hand", "packet_hash": tracker._packet_hash(hand), "at": "2026-12-21T10:00:00Z"}
    tracker.apply_approvals([choice])
    assert tracker.apply_approvals([choice])["already"]


def test_verify_links_command_reads_entries_without_an_id(data, capsys):
    """The sync task writes [{"url", "date"}...]: no id, unlike marks and outcomes."""
    from datetime import datetime, timezone
    site = "acme.wd3.myworkdayjobs.com"
    link = f"https://{site}/External/activate/abc123/?redirect=%2Fen-US%2FExternal"
    (data / "data" / "workday_accounts.json").write_text(json.dumps({site: {"verified": False}}))
    src = data / "verify.json"
    src.write_text(json.dumps([{"url": link, "date": datetime.now(timezone.utc).isoformat()}]))
    tracker.main(["verify-links", str(src)])
    assert json.loads(capsys.readouterr().out) == {"added": [site], "ignored": 0}
    assert json.loads(tracker.verify_links_path().read_text())[site]["url"] == link
