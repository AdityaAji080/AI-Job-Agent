"""Markets come from MARKET_SHARES and SIDE_MARKETS, for anyone, not one person's defaults.

Settings are read when jobagent.config is imported, so another person's set-up runs in
a fresh interpreter.
"""
import json
import os
import subprocess
import sys
import textwrap

from jobagent import config, prompt


def run_as(env: dict, code: str) -> dict:
    full = {k: v for k, v in os.environ.items() if k not in ("MARKET_SHARES", "SIDE_MARKETS")} | env
    out = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], env=full,
                         capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


GERMANY = {"MARKET_SHARES": "Germany=0.7,Netherlands=0.3"}


def test_another_person_gets_their_own_markets_and_prompt():
    got = run_as(GERMANY, """
        import json
        from jobagent import config, filters, prompt, registry
        text = prompt.system_prompt(today="2026-12-10", background="r", criteria="c")
        print(json.dumps({
            "order": filters.MARKET_ORDER,
            "markets": {loc: filters.market_of(loc) for loc in [
                "Berlin, Germany", "Amsterdam", "Munich / London", "London, UK", "Singapore",
                "Bengaluru, India", "Austin, TX", "Remote", "Hybrid", "Berlin, DE", "EMEA"]},
            "prompt": text,
            "kickoff": prompt.discovery_kickoff_text(recorded=0, registered="none", registry_markets="",
                                                     board_counts={"Germany": 40, "Netherlands": 3}),
            "builtin": [b.ats for b in registry.BUILTIN_SOURCES],
            "problem": config.check_markets(),
        }))
    """)
    assert got["order"] == ["Germany", "Netherlands", "Remote (unspecified)", "Unknown"]
    assert got["markets"] == {
        "Berlin, Germany": "Germany", "Amsterdam": "Netherlands", "Munich / London": "Germany",
        "London, UK": "Other", "Singapore": "Other", "Bengaluru, India": "Other",
        "Austin, TX": "Other", "Remote": "Remote (unspecified)", "Hybrid": "Unknown",
        "Berlin, DE": "Germany", "EMEA": "Remote (unspecified)"}
    text = got["prompt"]
    assert "**Germany first.**" in text and "**Then Netherlands.**" in text
    assert "{" not in text
    for personal in ("Singapore", "MyCareersFuture", "India", "Canada", "United States", "MSc", "RTG", "GPS"):
        assert personal not in text, personal
    assert "Do step B for Netherlands and Germany" in got["kickoff"]   # fewest boards first
    assert got["builtin"] == [] and got["problem"] == ""


def test_equal_shares_are_one_tier_and_side_markets_come_last():
    got = run_as({"MARKET_SHARES": "United Kingdom=0.5,Ireland=0.5", "SIDE_MARKETS": "United States=2"}, """
        import json
        from jobagent import config, filters, prompt
        print(json.dumps({"tiers": config.MARKET_TIERS, "order": filters.MARKET_ORDER,
                          "prompt": prompt.system_prompt(today="2026-12-10", background="r", criteria="c"),
                          "dublin_ca": filters.market_of("Dublin, CA"), "dublin": filters.market_of("Dublin")}))
    """)
    assert got["tiers"] == {"United Kingdom": 1, "Ireland": 1, "Remote (unspecified)": 2, "Unknown": 2,
                            "United States": 3}
    assert got["order"][-1] == "United States"
    flat = " ".join(got["prompt"].split())
    assert "**United Kingdom and Ireland first, as equals.**" in flat
    assert "**United States**: pool only, no discovery, at most 2 recorded." in flat
    assert "at most 2 in United States" in flat
    assert got["dublin_ca"] == "United States" and got["dublin"] == "Ireland"


def test_missing_or_unknown_markets_are_reported():
    assert "MARKET_SHARES is not set" in run_as({}, """
        import json; from jobagent import config; print(json.dumps(config.check_markets()))""")
    assert "Unknown market name(s): Atlantis" in run_as({"MARKET_SHARES": "Atlantis=1"}, """
        import json; from jobagent import config; print(json.dumps(config.check_markets()))""")


def test_singapore_keeps_mycareersfuture_in_these_settings():
    # tests/conftest.py sets the original Singapore/India/Canada + US settings.
    text = prompt.system_prompt(today="2026-12-10", background="r", criteria="c")
    assert "**MyCareersFuture candidates.**" in text and "**Singapore first.**" in text
    assert "**India and Canada together, as equals.**" in text
    assert config.market_slots(6) == {"Singapore": 4, "India": 1, "Canada": 1}


def test_starter_boards_keep_only_those_with_jobs_in_the_markets(tmp_path, monkeypatch):
    from jobagent import seed
    from jobagent.ats import Posting
    from jobagent.harvest import BoardResult, to_candidate
    monkeypatch.setattr(config, "BOARDS_CSV", tmp_path / "boards.csv")
    starter = tmp_path / "starter.csv"
    starter.write_text("company,ats,slug\nSgCo,lever,sgco\nBerlinCo,lever,berlinco\nGone,lever,gone\n")

    async def fake_harvest(boards, known):
        place = {"sgco": "Singapore", "berlinco": "Berlin, Germany"}
        out = []
        for b in boards:
            if b.slug == "gone":
                out.append(BoardResult(b, ok=False, error="404"))
                continue
            p = Posting(b.ats, b.slug, b.company, "1", "Software Engineer", f"https://x/{b.slug}/1",
                        location=place[b.slug], description="Build things.")
            out.append(BoardResult(b, ok=True, postings=1, candidates=[to_candidate(p, b)]))
        return out
    monkeypatch.setattr(seed, "harvest", fake_harvest)
    assert seed.starter(starter) == 0
    text = (tmp_path / "boards.csv").read_text()
    assert "sgco" in text and "berlinco" not in text and "gone" not in text


def test_a_run_without_an_api_key_stops_before_spending(tmp_path, monkeypatch, capsys):
    import asyncio

    from jobagent import agent
    for attr, rel in [("CRITERIA_PATH", "criteria.md"), ("CV_SOURCE_PATH", "cv.yaml")]:
        (tmp_path / rel).write_text("x")
        monkeypatch.setattr(config, attr, tmp_path / rel)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr("sys.argv", ["agent"])
    assert asyncio.run(agent.main()) == 2
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().err


def test_department_words_only_drop_titles_without_an_engineering_role():
    from jobagent.filters import title_ok
    assert title_ok("Backend Engineer, Payments & Finance")
    assert title_ok("Software Engineer, Marketing Platform")
    assert title_ok("Fleet Operations Software Engineer")
    assert not title_ok("Finance Manager") and not title_ok("Marketing Operations Specialist")
    assert not title_ok("Talent Acquisition Partner") and not title_ok("Engineering Manager, Payments")


def test_regions_are_kept_only_when_they_include_a_market():
    got = run_as(GERMANY, """
        import json
        from jobagent import filters
        print(json.dumps({l: filters.market_of(l) for l in
                          ["Remote - Europe", "EMEA", "Europe", "APAC", "Remote - LATAM", "DE", "Leipzig"]}))
    """)
    assert got == {"Remote - Europe": "Remote (unspecified)", "EMEA": "Remote (unspecified)",
                   "Europe": "Remote (unspecified)", "APAC": "Other", "Remote - LATAM": "Other",
                   "DE": "Germany", "Leipzig": "Germany"}


def test_criteria_headings_nest_under_the_prompt_section():
    text = prompt.system_prompt(today="2026-12-10", background="r", criteria="## The shape of the role\nX")
    assert "### The shape of the role" in text and "\n## The shape of the role" not in text


def test_uk_and_ireland_place_names():
    got = run_as({"MARKET_SHARES": "United Kingdom=0.7,Ireland=0.3"}, """
        import json
        from jobagent import filters
        print(json.dumps({l: filters.market_of(l) for l in
                          ["Belfast, Northern Ireland", "Derry", "Limerick", "London, ON",
                           "Newcastle, NSW", "Newcastle upon Tyne", "Dublin, CA", "Cork"]}))
    """)
    assert got == {"Belfast, Northern Ireland": "United Kingdom", "Derry": "United Kingdom",
                   "Limerick": "Ireland", "London, ON": "Other", "Newcastle, NSW": "Other",
                   "Newcastle upon Tyne": "United Kingdom", "Dublin, CA": "Other", "Cork": "Ireland"}
