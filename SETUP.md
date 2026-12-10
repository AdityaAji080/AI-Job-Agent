# Setting up AI Job Agent with an AI agent

> **To the person:** give a coding agent (Claude, or any agent with a shell and the GitHub
> CLI) this repository's link and say *"Set this up for me by following SETUP.md."* It does
> the work and stops when it needs you. Expect about an hour, most of it spent on your CV
> and on what you're looking for.
>
> **To the agent:** this file is your checklist. Work through it in order. Steps marked
> **⏸ STOP** need the person: ask, wait for the answer, and don't guess. Every step ends
> with a **Check**; don't go on until it passes. If you can't do a step, say which one
> and why, and stop.

## Rules for the agent

1. **Two repositories, never mixed.** The person's fork of this repo is **public**. Their
   CV, criteria, tracker and CVs go **only** in the private data repo. Never commit a
   profile file, a CV or anything from `data/` to the fork, and never upload one as an
   Actions artifact (anyone signed in to GitHub can download a public repo's artifacts).
2. **Secrets are typed by the person, into GitHub.** Never ask for an API key or token in
   the chat, and never write one to a file, a command line or a log. Tell the person where
   to paste it (step 4) and check that it exists afterwards.
3. **No invented facts.** `cv_source.yaml` is the only source tailored CVs may use. Every
   title, date, employer, number and skill in it must come from the person's own CV or
   their answers. When something is unclear, ask.
4. **Ask before anything that costs money.** Model calls cost money on the person's
   Anthropic account. The steps that spend are marked 💲; say roughly how much before each.
5. **Prefer the GitHub CLI** (`gh`), signed in as the person. Where something can only be
   done on github.com, give the exact page and button.

---

## Phase 1: Accounts and repositories

### 1. ⏸ STOP: accounts
Ask the person to confirm, or to set up:
- a **GitHub account**, signed in to the `gh` CLI on this machine (`gh auth login`, done
  by the person) with the `repo` and `workflow` scopes;
- an **Anthropic API account** at console.anthropic.com with billing set up, and a
  **spending limit** they're comfortable with (Settings → Limits). At the defaults it
  costs at most about US$90 a month, usually less; see the README's *What it costs*.

**Check:** `gh auth status` shows the account and both scopes.

### 2. Fork this repository
```bash
gh repo fork <this repo> --clone --default-branch-only
```
Forks start with GitHub Actions turned off.

**Check:** the fork exists under the person's account, and `git remote -v` in the clone
shows it as `origin`.

### 3. Create the private data repo
```bash
gh repo create <user>/job-agent-data --private --clone
mkdir -p profile data && cp <fork>/example/profile/* profile/
```
Commit and push. Phase 2 replaces the example files.

**Check:** `gh repo view <user>/job-agent-data --json visibility` says `PRIVATE`.

### 4. ⏸ STOP: keys and token
Ask the person to do these on github.com (give them the links with their names filled in):
1. **Fine-grained token** at github.com/settings/personal-access-tokens/new:
   repository access *Only select repositories* → the data repo; permission
   *Contents: Read and write*; any expiry they like (note the date: runs fail after it).
2. In the **fork** → Settings → Secrets and variables → Actions → *New repository secret*:
   - `ANTHROPIC_API_KEY`: a new key from console.anthropic.com → API keys
   - `DATA_REPO_TOKEN`: the token from 1

Then set the variable yourself:
```bash
gh variable set DATA_REPO --repo <user>/<fork> --body "<user>/job-agent-data"
```

**Check:** `gh secret list --repo <user>/<fork>` lists both secrets (the values are never shown).

### 5. ⏸ STOP: turn on Actions
Ask the person to open the fork's **Actions** tab and click *I understand my workflows, go
ahead and enable them*. Then:
```bash
gh workflow enable "Job search run" --repo <user>/<fork>
gh workflow enable "Tailor CVs" --repo <user>/<fork>
```

**Check:** `gh workflow list --repo <user>/<fork>` shows both as `active`.

---

## Phase 2: The profile

All files here go in the **data repo** under `profile/`.

### 6. ⏸ STOP: the CV
Ask for their current CV (PDF, Word, LinkedIn export or pasted text), plus anything they
want included that isn't on it (projects, publications, a GitHub profile).

### 7. Draft `profile/cv_source.yaml`
Follow `example/profile/cv_source.yaml` and its comments exactly: every bullet has an `id`
unique within its entry, and a bullet may only use numbers that appear in it or its
entry's header. Keep bullets plain ASCII except – and ’, and at most 42 words each.
Put research work in projects with `section: research`.

Ask about anything you need but don't have (dates, contact details, which layout:
one Letter page or two A4 pages, per market if they apply in several countries).

**Check:** `JOBAGENT_HOME=<data clone> python -m jobagent.cv baseline --out out/` builds a
PDF (needs `pdflatex`; see the README) without errors. Look at every page.

### 8. ⏸ STOP: confirm the CV
Show the person the rendered PDF and a list of every number, date and title in the file.
Ask them to confirm each, or correct it. Fix and re-render until they say it's right.

### 9. ⏸ STOP: what they're looking for
Interview them for `profile/criteria.md`, following `example/profile/criteria.md`'s
headings. Ask, one topic at a time:
- **Roles:** the kinds of work they want, and work they don't.
- **Markets:** which countries, in priority order, and their **work authorization** in
  each (citizen, permanent resident, needs sponsorship, visa type). Also any country to
  look at only now and then (a *side market*, judged last and capped per run).
- **Seniority:** anything that should rule a job out (a PhD requirement, a minimum of years).
- **Hard skips:** internships, agencies, industries, anything else.
- **Where to look:** domains, company types or sizes they like.

Write the file, read it back to them, and adjust until they agree.

### 10. Fit keywords (optional)
Draft `profile/fit_keywords.txt` (weighted regexes, as in the example) from the CV and the
criteria. They only reorder candidates, so a rough first version is fine. Commit and push
the data repo.

**Check:** `git -C <data clone> status` is clean and the push succeeded.

---

## Phase 3: Settings

### 11. ⏸ STOP: budget and pace
Ask, and offer the defaults:
- jobs recorded per run (`MAX_NEW_JOBS`, default 6) and the most they'll spend per run
  (`MAX_BUDGET_USD`, default 2.00);
- **markets (required):** `MARKET_SHARES` from step 9, in priority order with each
  country's share of a run's slots, e.g. `Germany=0.7,Netherlands=0.3` (equal shares are
  worked as equals). Use the exact names in `COUNTRIES` in `jobagent/config.py`; if a
  country is missing, stop and tell the person (it needs adding there, with its main
  cities). Side markets go in `SIDE_MARKETS`, e.g. `United States=1`;
- **search terms**, only if their field isn't ML or software engineering: `SEARCH_TERMS`,
  a comma-separated list of job-title keywords (e.g. `data engineer,analytics engineer`);
- cover letters: only when a posting requires one (default), also when invited, or always
  unless declined (`COVER_LETTERS`: `when_required`, `when_asked`, `unless_declined`);
- what time of day the search should run, in their time zone.

Set `MARKET_SHARES`, and each answer that differs from the default, with
`gh variable set NAME --repo <user>/<fork> --body "..."`. For the time, edit the `cron`
line in the fork's `.github/workflows/run.yml` (it is in UTC; the default is 01:17 UTC) and
push.

For the local commands in Phase 4, export the same values in your shell:
`export JOBAGENT_HOME=<data clone> MARKET_SHARES="..." SIDE_MARKETS="..."`.

**Check:** `gh variable list --repo <user>/<fork>` matches the answers, and
`python -c "from jobagent import config; print(config.check_markets() or 'ok')"` prints `ok`.

---

## Phase 4: First runs

### 12. Tests
```bash
pip install -r requirements.txt && python -m pytest -q
```
**Check:** all pass.

### 13. Boards
A new data repo starts with no job boards. Add the starter boards that have openings in
their markets right now (needs network access; takes a few minutes):
```bash
python -m jobagent.seed --starter
```
It prints how many boards each market got and names the thin ones. For a thin market (fewer
than about 10), add employers that fit step 9: ask the person for favourites, add your own,
and run `python -m jobagent.discover "Company A" "Company B" …`. It prints the boards it
found as JSON; check each `sample` looks like that company (a generic slug can belong to
someone else), then add the good ones with
`python -m jobagent.seed <board_url> --company "Company A"`. A board or posting URL found
any other way works with `seed` too.
Commit and push `data/boards.csv` in the data repo.

**Check:** `data/boards.csv` exists and every market in `MARKET_SHARES` has boards. If a
market has none after this, tell the person: its first runs will rely on the agent's own
discovery and will be thin for a while.

### 14. Boards-only run (free)
```bash
gh workflow run "Job search run" --repo <user>/<fork> -f mode=harvest-only
gh run watch --repo <user>/<fork>
```
**Check:** the run succeeds, and its log shows a pool of candidates in each market.
If a market is empty, go back to step 13.

### 15. ⏸ STOP 💲 First full run
Say: *"The first real run reads every board, has Claude judge the best candidates against
your criteria, and records up to N jobs; it costs up to $MAX_BUDGET_USD, plus about
$0.07–0.14 per tailored CV."* On a yes:
```bash
gh workflow run "Job search run" --repo <user>/<fork> -f mode=full
gh run watch --repo <user>/<fork>
```
The CV tailoring job runs after it (30–60 minutes).

**Check:** `data/jobs.csv` in the data repo has new rows, each `why` makes sense against
the criteria, and `data/applications/` has a CV for each. Show the person one or two jobs
and CVs, and ask whether they look right. If not, adjust the criteria (step 9) or the CV
source (step 7) and say what changed.

---

## Phase 5: Daily use

### 16. Explain how it works day to day
Tell the person, briefly:
- The search runs every day on its own and records a few jobs; CVs follow within the hour.
- To apply: open `jobs.csv` in the data repo, use the posting link and the CV, then put
  `yes` (applied) or `no` (skip) in the `applied` column and push. The next run archives it.
- To tailor a CV for a job they found themselves: Actions → *Tailor CVs* → enter the URL.
- Costs: `data/runs.csv` records each run's cost.

### 17. ⏸ STOP: tracker page (optional, Claude only)
If you are Claude with artifacts and scheduled tasks, offer the **Tracker page**: a page
that shows the jobs with Applied/Skip buttons, so they never edit the CSV by hand, plus
replies from employers read from Gmail if the Gmail connector is on. Set it up as the
README's *Tracker page* section says, if they want it.

### 18. Wrap up
Give the person a short summary: their two repos, the schedule, the budget per run, where
the jobs and CVs appear, and the token's expiry date from step 4.

---

## Known limits

- **Engineering and research roles.** The title prefilter (`TITLE_INCLUDE`/`TITLE_EXCLUDE`
  in `jobagent/config.py`) keeps individual-contributor engineering, data science and
  research titles. For other fields it needs editing in the fork.
- **Countries** come from `COUNTRIES` in `jobagent/config.py`. A missing one needs adding
  there (step 11).
- **Starter boards** come from one person's search (ML and software roles in Singapore,
  India, Canada and the US), so other fields and countries start with fewer.
- **CV fonts** can't print some symbols (∞, ε, ∈, ×); step 7 keeps bullets ASCII.
