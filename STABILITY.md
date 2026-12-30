# What's stable, and how releases work

`main` is where development happens, including automated applying, which is still in
progress. If you fork this repository to use it, follow the **`stable` branch** or the
**latest release** instead: those only move when the stable test suite passes, and they
say which features you can rely on.

## Feature tiers

| Tier | Feature | Code | Workflows |
|---|---|---|---|
| **Stable** | Harvesting job boards (8 adapters: Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee, Workday, MyCareersFuture) | `jobagent/ats/`, `harvest.py`, `registry.py`, `seed.py` | `run.yml` (harvest-only mode) |
| **Stable** | Discovery and judging (prefilter, ranking, markets, the agent run) | `agent.py`, `discover.py`, `filters.py`, `prompt.py`, `store.py`, `postings.py`, `config.py` | `run.yml` |
| **Stable** | Tailored CVs and cover letters | `jobagent/cv/` | `run.yml`, `tailor.yml`, `evaluate.yml` |
| **Stable** | Archiving what you've applied to | `archive.py` | `run.yml` |
| **Stable** | Application packets: forms read ahead, answered from your answer bank, waiting for your approval. Nothing is sent. | `jobagent/apply/forms.py`, `answers.py`, `draft.py`, `packet.py` | `packets.yml`, last step of `run.yml` |
| **Stable** | Runner dry run on Greenhouse and Ashby: fills approved packets, reads them back, takes screenshots, never submits | `jobagent/apply/runner.py` | `runner-dry.yml` |
| **Beta** | Runner `--submit` on Greenhouse and Ashby, from your own computer | `jobagent/apply/runner.py` | none (local only) |
| **Beta** | Tracker page and its sync task | `tracker.py`, `tracker/` | none |
| **Experimental** | Workday applying: account creation, the two-pass question read, verify links | `jobagent/apply/workday.py` | none |
| **Experimental** | Scoring the whole pool with a small model, (`pool-scoring`), and listing the pool best score first (`score-order`) | `scorer.py` | `run.yml`, `score-check.yml` |
| **Experimental** | The Windows runner install and the tracker desktop app's *Apply now* | `runner/` | none |

- **Stable**: covered by the release test gate. Breaking changes are called out in the
  release notes.
- **Beta**: tested and in daily use, but behaviour may still change between releases.
- **Experimental**: work in progress. It may change or break on `main` at any time; its
  tests run in CI but don't block a release.

Lever, SmartRecruiters, Workable, Recruitee and company-run sites stay manual in every
tier: they run bot checks, and the runner never tries to get past one.

## Switching on an experimental feature

Experimental features are **off by default**. With Workday off, a Workday job gets a
by-hand packet, like Lever, and the runner never opens a Workday site. To switch one on,
add its name on a line of `profile/experimental.txt` in your data repository:

```
# profile/experimental.txt
workday
```

The `JOBAGENT_EXPERIMENTAL` environment variable (comma-separated) overrides the file.

## Branches, CI and releases

- **`main`**: development. Every pull request and push runs **CI** (`ci.yml`) with two
  jobs: *Tests (stable features)* and *Tests (experimental features)* (the tests marked
  `@pytest.mark.experimental`).
- **Release** (`release.yml`, run by hand from `main` with a version such as `1.0.0`):
  runs the stable suite again, tags the commit `v1.0.0`, publishes a GitHub Release with
  generated notes, and fast-forwards **`stable`** to it.
- **Forks**: sync from `stable`, or download a release. Run the stable suite yourself with
  `python -m pytest -q -m "not experimental"`.

Versions follow semver: a minor version for new stable features, a patch for fixes, a
major version when a stable feature changes in a way that needs you to act (for example a
new required file in your data repository).
