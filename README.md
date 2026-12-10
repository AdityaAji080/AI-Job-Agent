# AI Job Agent

A job-search agent that runs every morning on GitHub Actions. It reads company job boards
directly, has Claude judge each new opening against criteria you write, records the ones
that fit in a deduplicated tracker, and writes a tailored CV for each (plus a cover letter
when the posting requires one). Every CV is built only from your own structured CV source,
and deterministic checks reject anything it doesn't contain.

It records a handful of jobs a day, freshest first, at many different employers, and needs
no machine left on. A typical day costs $1–3 in API usage ([What it costs](#what-it-costs)).

- [How it works](#how-it-works)
- [Setup](#setup)
- [Configuration](#configuration)
- [Daily use](#daily-use)
- [Tailored CVs and cover letters](#tailored-cvs-and-cover-letters)
- [What it costs](#what-it-costs)
- [Commands](#commands)
- [Project layout](#project-layout)
- [Limitations](#limitations)

## How it works

```mermaid
flowchart LR
    R[(boards.csv<br/>board registry)] --> H[Harvester<br/>plain Python]
    H -->|every posting, via each<br/>board's public JSON API| F[Prefilter<br/>market, title, staleness,<br/>already seen]
    F --> P[Candidate pool<br/>ranked by market, then freshness]
    P --> A[Claude agent]
    A -->|record| J[(jobs.csv<br/>tracker)]
    A -->|skip, with reason| S[(seen.csv)]
    A -->|names companies;<br/>find_boards probes APIs| D[register_board]
    D --> R
    D -->|harvest immediately| P
    S -.->|never judged twice| F
    J -.-> F
    J --> T[CV tailoring<br/>Batch API]
    T -->|one PDF per job| C[(applications/)]
```

Each part does what it is good at:

- **Harvesting is deterministic code.** Greenhouse, Lever, Ashby, SmartRecruiters, Workable,
  Recruitee and Workday expose public JSON for their job boards, with first-party dates,
  locations, salaries and descriptions. One request returns every open role at a company.
  No scraping, no rendering, no model calls.
- **A cheap prefilter removes the obvious.** Postings outside your countries, plainly
  non-engineering titles, stale postings (over 90 days old on the employer's own board with
  no future date named) and anything already tracked or judged never reach the model. When
  unsure, it keeps the posting.
- **The model only judges.** It scans a compact summary of each candidate, including the
  sentences that state experience or PhD requirements, and opens the full posting only
  when the summary doesn't settle it. Every decision is written down, so nothing is judged
  twice.
- **The registry learns.** 30% of the budget (`DISCOVERY_RESERVE`) goes to a second,
  discovery-only session that names employers in your markets, starting with the markets
  that have the fewest registered boards. `find_boards` checks each name against six
  job-board APIs by trying likely slugs; a confirmed board is registered and harvested on
  the spot and on every later run.
- **Singapore's national portal covers the long tail** (when Singapore is one of your
  markets). Employers must advertise on MyCareersFuture for 14 days before applying for an
  Employment Pass, so a keyword search there reaches employers nobody would think of, with
  a live applicant count. Applying there is for citizens and PRs only, so the agent records
  the same role from the employer's own page instead, or skips it.
- **Roles on other systems still count.** For employers on iCIMS, Darwinbox, Personio, their
  own careers site and the like, the agent searches and fetches pages itself, under explicit
  verification rules (employer page over aggregator, never construct a URL).

### Spreading the search

- **Markets in your order.** `MARKET_SHARES` lists your countries in priority order with
  each one's share of a run's slots (`Singapore=0.6,India=0.2,Canada=0.2` gives 4, 1 and 1
  of 6). Equal shares are worked as equals. A market that hasn't filled its share after
  `MARKET_RELEASE_AFTER` of its candidates were judged gives its slots to the others.
  `SIDE_MARKETS` are judged last, from the pool only, with a cap per run.
- **Freshest first.** Within a market, postings up to 7 days old come first (best keyword
  fit first), then 8–30 days, then older ones.
- **Many employers, few crowds.** At most one job per company per run; a company recorded
  in the last `COMPANY_COOLDOWN_DAYS` is held back; postings from large employers (150+
  open roles) or with 100+ applicants are ranked last and capped at two per run; employers
  never recorded before rank ahead of returning ones. Level variants of one role ("Applied
  Scientist II" and "III") count as one job, and a role listed in two places is judged once.

## Setup

Your personal files live in a **separate private repository**, so this one can stay public
(GitHub Actions is free for public repositories).

> **Have an AI agent do it.** Give a coding agent (Claude, or any agent with a shell and the
> GitHub CLI) this repository's link and say *"Set this up for me by following
> [SETUP.md](SETUP.md)."* It does the work, interviews you for your CV and criteria, and
> stops whenever it needs you. Expect about an hour.

By hand:

1. **Fork this repository**, and turn on Actions in the fork's Actions tab.
2. **Create a private data repo** (e.g. `job-agent-data`):

   ```
   profile/cv_source.yaml    your CV as structured data: what the agent judges against,
                             and the only source tailored CVs may use
   profile/criteria.md       the roles you want, your markets and work authorization,
                             and the skip list
   profile/fit_keywords.txt  optional: weighted keywords that put the best fits first
   data/                     created on the first run
   ```

   Start from the files in [`example/profile/`](example/profile); their comments explain
   every field.
3. **Create a fine-grained token** (GitHub → Settings → Developer settings → Fine-grained
   tokens) with access to the data repo only and *Contents: Read and write*.
4. **In the fork's settings** (Settings → Secrets and variables → Actions) add the secrets
   `ANTHROPIC_API_KEY` and `DATA_REPO_TOKEN`, the variable `DATA_REPO`
   (`your-username/job-agent-data`), and the variable `MARKET_SHARES`
   (see [Configuration](#configuration)).
5. **Add starter boards**, locally, with `JOBAGENT_HOME` pointing at your data clone and
   `MARKET_SHARES` set: `python -m jobagent.seed --starter` keeps the public boards in
   [`example/boards.csv`](example/boards.csv) that have openings in your markets now.
   Commit `data/boards.csv` to the data repo.
6. **Check your CV renders**: `python -m jobagent.cv baseline --out out/` builds your CV
   from the source (up to six bullets per entry, in source order) with no model calls.
7. **Check the boards for free**: Actions → *Job search run* → Run workflow →
   *harvest-only* reads every board and prints the pool without calling the model.
8. **Run it** with *full*, or wait for the schedule (01:17 UTC daily; edit the `cron` line
   in `.github/workflows/run.yml`). Results are committed to the data repo; each run's
   summary is on its Actions page and in `data/runs.csv`.

GitHub pauses scheduled workflows in a public repository after 60 days without activity in
it (the agent's commits go to the data repo). It emails a warning first; re-enable the
workflow, or sync the fork now and then.

## Configuration

Set these as repository **variables** in the fork (secrets for the two keys). Only
`MARKET_SHARES` is required.

| Variable | Default | What it does |
| --- | --- | --- |
| `MARKET_SHARES` | *(required)* | Countries in priority order with each one's share of a run's slots, e.g. `Germany=0.7,Netherlands=0.3`. Names are those in `COUNTRIES` in [`jobagent/config.py`](jobagent/config.py) (about 55; add yours there with its main cities if missing). Postings anywhere else are dropped before the model. |
| `SIDE_MARKETS` | none | Countries judged last, pool only, capped per run, e.g. `United States=1`. |
| `SEARCH_TERMS` | ML and software terms | Comma-separated keywords for sources too big to list in full (Workday tenants, MyCareersFuture). |
| `MAX_NEW_JOBS` | 6 | Jobs recorded per run. |
| `MAX_BUDGET_USD` | 2.00 | Most a search run may spend. |
| `DISCOVERY_RESERVE` | 0.3 | Share of the budget kept for the discovery-only session; 0 turns it off. |
| `MAX_PER_COMPANY` | 1 | Jobs per company per run. |
| `COMPANY_COOLDOWN_DAYS` | 14 | Days a company is held back after a job of theirs is recorded. |
| `LARGE_EMPLOYER_POSTINGS` | 150 | Open roles that make an employer "crowded". |
| `CROWDED_APPLICANTS` | 100 | Applicants that make a posting "crowded". |
| `MAX_CROWDED_PER_RUN` | 2 | Crowded postings recorded per run. |
| `MARKET_RELEASE_AFTER` | 15 | Candidates judged in a market before its unfilled share goes to the others. |
| `BOARD_RETIRE_AFTER` | 300 | Pool candidates a board may feed with none recorded before it is disabled; 0 turns it off. |
| `JOBAGENT_MODEL` | `sonnet` | Model for the search (`opus` for the larger one). |
| `MAX_TAILOR` | 40 | CVs tailored per scheduled run. |
| `COVER_LETTERS` | `when_required` | `when_required`, `when_asked` or `unless_declined` ([Cover letters](#cover-letters)). |

Local-only settings: `JOBAGENT_HOME` (the data folder, default `./private`),
`TAILOR_DRAFT_MODEL` / `TAILOR_REVIEW_MODEL` (default Opus 5.5 / Sonnet 5.5),
`EVAL_JUDGE_MODEL`, and `TRACKER_DAILY_GOAL` for the tracker page.

## Daily use

Each morning's run records a few jobs and, within the hour, a CV for each. To work through
them, open `data/jobs.csv` in the data repo, use the posting link and the CV, then mark the
`applied` column and push:

- **`yes`** (or `y`, `x`, `done`): the next run moves the row to `data/archive/applied.csv`
  and the application folder to `data/archive/<company>_<role>_<id>/`, with the posting
  saved beside the CV as `posting.md` (postings vanish once a job closes; it's what to
  reread before an interview).
- **`no`** (or `n`, `skip`, `pass`): the row moves to `data/archive/not_applied.csv`, and
  its CV and saved posting are deleted.

Either way the job stays in `seen.csv` and counts in the duplicate check, so it is never
recorded again, even reposted under a new URL. CV tailoring stops on a job as soon as it is
marked, even mid-batch. To archive without waiting for a run: `python -m jobagent.archive`.

When a `jobs.csv` pull conflicts, take the remote file and redo your edits; never commit
an unchecked merge of the CSV.

### Tracker page (optional)

A page in Claude (an artifact) that lists the open jobs with their posting, CV and fit
notes, so you never edit the CSV by hand:

- **Applied** / **Skip** buttons; a scheduled Claude task writes them into the `applied`
  column and pushes, and the next search run archives them as usual.
- **CV**, **Letter** and **Folder** buttons open the files on GitHub.
- **Responses**: if the Gmail connector is on, the sync task reads (never sends, labels or
  moves) replies about jobs you applied to, and records rejections, assessments,
  interviews and offers in the `status` column.
- An "applied today" counter (`TRACKER_DAILY_GOAL`, default 6) and a **Sync** button.

It needs a Claude plan with artifacts and scheduled tasks. To set it up, ask Claude, in a
session that can reach both repositories, to:

1. publish [`tracker/page.html`](tracker/page.html) as an artifact and declare its
   capabilities: `db` with owner-only writes on `snapshots`, `marks`, `outcomes` and
   `meta`, plus `user`, and `mcp` with the Claude Code Remote connector's `fire_trigger`
   tool (for the Sync button);
2. create a scheduled task from [`tracker/SYNC_TASK.md`](tracker/SYNC_TASK.md) with your
   repositories and the artifact's slug filled in;
3. write `meta/sync` with `{"trigger_id": "<the task's id>", "schedule": "<when it runs>"}`
   and run the task once.

`python -m jobagent.tracker` is the CSV side of the sync. It uses only the standard library
(the task runs it without installing anything); jobs are keyed by the first 12 hex digits
of the SHA-1 of their URL.

## Tailored CVs and cover letters

A tailored CV is a **selection and rewording** of `profile/cv_source.yaml`, never free text.
The model returns which bullets to use, in what order and how to word them; a fixed LaTeX
template supplies the layout, and names, titles, employers, dates and contact details are
always copied from the source.

Each job goes through five steps, one API request each:

1. **Research** the company (Sonnet with up to 3 web searches), cached per company for 45
   days in `data/companies/`.
2. **Draft** the selection (Opus). The draft also records what the posting says about a
   cover letter.
3. **Critique** it as the hiring manager would (Sonnet): unsupported claims, requirements
   the source covers but the draft buries, emphasis.
4. **Revise** with the review (Opus), skipped when the review says it's ready.
5. **Check and render**, with up to two repair requests if the checks fail.

The checks are deterministic:

- **Content:** every bullet names the source bullet it came from and may only use numbers
  from that bullet or its entry's header; the summary may only use results the source's
  own summary states; skills, coursework and headline must come from the source; every
  role must appear; word and bullet limits hold.
- **The PDF:** it compiles, fits its page limit, and the name, email, phone and every bullet
  are readable in the text layer, which is what applicant-tracking systems parse.
- **Fitting:** a CV over its limit loses its least important bullet (the model lists them
  most relevant first) until it fits, and a last page holding a few stray lines loses up
  to two bullets to pull them back. Every removal is reported.

All model text is LaTeX-escaped, so nothing in a posting or a reply can act as a command.

**Layout** is set in the source: `layout.max_pages` and `layout.paper` (`letter` or `a4`),
with per-market overrides in `layout.markets` (e.g. two A4 pages by default, one Letter
page for the US). Projects marked `section: research` print under their own heading; the
model picks whether Experience, Projects or Research leads, and may pick a headline from
`headline_options`.

**When CVs are made:**

- **After every scheduled search**, for tracked jobs without a CV (status `new`, `applied`
  blank), newest first, up to `MAX_TAILOR`, through the Batch API at half price. Each
  posting is re-read first and a closed one is skipped. A batch still running at the time
  limit is collected by the next run; nothing is paid for twice.
- **The backlog:** Actions → *Tailor CVs* → Run workflow with the URL box empty.
- **Specific jobs now:** the same workflow with posting URLs, or `python -m jobagent.cv
  tailor URL` locally (standard prices).

The `cv` column then holds the PDF's path, `failed: <reason>` (details in the job's
`review.json`), or `skipped: posting closed`. Clear the cell to have it tried again.

Output goes to `data/applications/<company>_<role>_<id>/`: the PDF, named after you
(`Jane_Example_CV.pdf`), `cv.tex`, `tailored.json`, and `review.json` with every step, the
review, the posting requirements your source can't support (`gaps`) and the token usage.

The posting text comes from `data/postings/`, saved when the job is recorded: the job
board's text, or what the agent read on the page. A job with neither is re-read at
tailoring time from its board, or from the page itself (its schema.org JobPosting data, or
failing that its visible text). Re-read one by hand with `python -m jobagent.postings URL`.

### Cover letters

The draft step classifies what the posting says about a letter: **required**, **invited**
(optional, asks why you want the role, or apply by email to a named person), **not
mentioned**, or **declined**. `COVER_LETTERS` decides which get one: `when_required` (the
default), `when_asked` (required and invited), or `unless_declined` (every job unless the
posting declines one; forms often have a letter box the posting never mentions). To force
one for a single job, run *Tailor CVs* with its URL and **letter** ticked (or
`tailor URL --letter`).

The letter is written after the CV is final, in the same steps: a draft (Opus) from your
source, the finished CV, the posting and the company notes; a hiring-manager review
(Sonnet); a revision unless the review passes it; then checks with up to two repairs. The
checks reject a number found in none of the source, posting or notes, a placeholder like
`[Company]`, fewer than three or more than five paragraphs, or more than 380 words, and
flag stock phrases. Name, contact details, date, company and role line and signature come
from the source and the posting.

A failed letter never holds back the CV. The `cover_letter` column holds the letter's path,
`not needed: <reason>`, `not wanted: <reason>` (the posting declined one), or
`failed: <reason>`.

### Measuring CV quality against cost

Actions → *Evaluate CV tailoring* (or `python -m jobagent.cv.evaluate`) tailors a fixed set
of your saved postings with several setups: the current pipeline, the current pipeline
again (`current-rerun`, the null control), Sonnet drafting, and no review-and-revise step.
An Opus judge compares each setup's CV with the current one, blind and in both orders (a
win needs both), and lists claims the source doesn't support. The summary gives cost per
CV, wins, ties and losses with a sign-test p-value, unsupported claims and repairs. Read
each setup against `current-rerun`: that is how often the pipeline beats itself by chance.

The case set (`data/eval/cases.json`) only grows, so later runs compare like with like.
It runs at standard prices: about $0.30 per CV and $0.15 per comparison, so 20 postings
with the default setups cost about $25; a posting starts only if it can finish under
`max_usd`. An Opus judge may favour Opus drafts; set `EVAL_JUDGE_MODEL` to change it.

## What it costs

The Anthropic API is the only cost.

| | Per run | Per week (7 runs) |
| --- | --- | --- |
| Job search | up to `MAX_BUDGET_USD` ($2 by default; real runs $0.25–2.50) | up to $14 |
| CVs, Batch API | about $0.07–0.14 each, one per job recorded | about $3–6 |
| Cover letters, Batch API | about $0.05–0.08 each, only where required (by default) | usually under $1 |

A CV tailored by hand (standard prices) costs about $0.15. Each search run's real cost is
in the `cost_usd` column of `data/runs.csv`, and each CV's in its `review.json`. The judging
session gets 70% of the search budget and discovery the rest; a session that reaches its
share stops normally, and what it recorded is kept.

## Commands

Everything runs from this repository with `JOBAGENT_HOME` pointing at your data folder (on
Windows PowerShell: `$env:JOBAGENT_HOME = "private"`).

```bash
pip install -r requirements.txt
git clone https://github.com/your-username/job-agent-data private

# Search
python -m jobagent.harvest                         # read every registered board, no model calls
python -m jobagent.harvest https://jobs.lever.co/x # check one board
python -m jobagent.agent --dry-run                 # harvest and print the ranked pool
python -m jobagent.agent                           # a full run (needs ANTHROPIC_API_KEY)

# Boards
python -m jobagent.seed URL --company "Name"       # add a board from any posting or board URL
python -m jobagent.seed --from-tracker             # every board behind jobs.csv
python -m jobagent.seed --starter                  # starter boards with jobs in your markets
python -m jobagent.discover "Sarvam AI" "Qure.ai"  # look for companies' boards

# CVs
python -m jobagent.cv baseline --out out/          # your CV from the source, no model calls
python -m jobagent.cv check tailored.json --out out/ --market Singapore
python -m jobagent.cv tailor URL [--letter] [--posting-file F]
python -m jobagent.cv batch --max 40               # the backlog, through the Batch API
python -m jobagent.postings URL                    # re-read and save a posting's text

# Tracker
python -m jobagent.archive                         # archive rows marked applied now

python -m pytest -q                                # tests: no network or API calls
```

CVs need `pdflatex`: on Ubuntu, `texlive-latex-base texlive-latex-recommended
texlive-latex-extra texlive-fonts-recommended`; on Windows, MiKTeX with "install missing
packages on-the-fly". The CV fonts can't print a few symbols (∞, ε, ∈, ×), so keep source
bullets ASCII apart from – and ’.

## Project layout

```
jobagent/
  ats/            one adapter per job-board system, plus MyCareersFuture
  harvest.py      reads every board concurrently, prefilters and ranks
  filters.py      market, title, experience, PhD and staleness rules
  registry.py     boards.csv: every board found, with health and yield
  discover.py     finds a company's board from its name by probing each system's API
  store.py        jobs.csv and seen.csv, URL and company normalisation, deduplication
  agent.py        the Claude Agent SDK run and its seven tools
  prompt.py       the run instructions (profile text comes from your files)
  seed.py         add boards by hand, from the tracker, or from the starter list
  postings.py     saved posting text, and re-reading a posting from its board or page
  archive.py      moves rows marked applied (yes or no) out of the tracker
  tracker.py      the CSV side of the optional tracker page (standard library only)
  cv/             tailored CVs: requests, prompts, batch runs, content rules, LaTeX
                  templates, PDF checks, cover letters, and evaluate.py
tracker/          the tracker page and its scheduled sync task's prompt
example/          a sample profile and the starter board list
tests/            the test suite: fake API and model clients, no network
.github/workflows run.yml (daily search, then CVs), tailor.yml, evaluate.yml
```

### Adding a job-board system

Write a module in `jobagent/ats/` with `NAME`, `parse_url`, `parse` and `fetch` (plus
`detail` if descriptions need a second request), add it to `ADAPTERS`, and add a fixture
test. `parse` takes the raw payload and is pure, so it is tested without a network.

## Limitations

- Adapters are written against each system's response shape and tested on fixtures. A
  system can change its payload; a board that starts failing shows in the run summary and
  in `boards.csv`, and disables itself after three failed runs.
- Workday tenants are searched by keyword (`SEARCH_TERMS`) rather than read in full, and
  SmartRecruiters boards are read up to 2,000 postings. `find_boards` can't probe Workday,
  and Darwinbox, Keka, iCIMS, Personio and similar systems are reached only through the
  agent's own search.
- The title prefilter (`TITLE_INCLUDE` / `TITLE_EXCLUDE` in `config.py`) is tuned for
  engineering, data science and research roles; other fields need it edited.
- The model's judgement is only as good as your criteria. The skip list is the whole filter
  by design: a recorded maybe costs one line to dismiss, a skipped match is invisible.
- The automatic CV checks catch invented numbers, skills and roles, not every overstated
  claim ("led" where the source says "supported"). The reviewer step is there for those,
  but read a CV before you send it. A cover letter's claims about the company are checked
  only by the reviewer.
- Model text is printed to the Actions log, which is public in a public repository: it
  shows company names and roles, never CV content. CVs and the tracker stay in the private
  data repo; never upload them as Actions artifacts.
