"""Test settings, fixed whatever the shell exports: the markets are read once, when
jobagent.config is imported, and JOBAGENT_HOME points at a throwaway folder so no test
can write into a real data repo."""
import os
import tempfile

os.environ["MARKET_SHARES"] = "Singapore=0.6,India=0.2,Canada=0.2"
os.environ["SIDE_MARKETS"] = "United States=1"
os.environ["JOBAGENT_HOME"] = tempfile.mkdtemp(prefix="jobagent-tests-")
for name in ("SEARCH_TERMS", "MAX_NEW_JOBS", "MAX_BUDGET_USD", "MAX_PER_COMPANY", "COMPANY_COOLDOWN_DAYS"):
    os.environ.pop(name, None)


def pytest_configure(config):
    # Tests of features still in progress (STABILITY.md). CI runs them, but a failure
    # there doesn't block a stable release: `pytest -m "not experimental"` is the gate.
    config.addinivalue_line("markers", "experimental: tests of an experimental feature (see STABILITY.md)")
