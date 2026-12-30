# AI Job Agent

A job-search agent that runs on its own every morning. It reads company job boards
directly, has Claude judge each opening against what you're looking for, keeps a tracker
of the jobs worth applying to, and writes a tailored CV for each one. It can also read
each job's application form ahead, draft the answers for you to approve, and fill the
approved ones in for you.

> **Forking this?** Use the [`stable`](https://github.com/AdityaAji080/AI-Job-Agent/tree/stable) branch or the
> [latest release](https://github.com/AdityaAji080/AI-Job-Agent/releases/latest). `main` carries work in progress, mainly automated
> applying. [STABILITY.md](STABILITY.md) lists which features are stable, beta and experimental.

## What it is

Two repositories work together. This one, which can be public, holds the code and the
scheduled GitHub Actions workflows. A second, **private** repository that you create holds
everything about you: your CV, what you're looking for, the tracker, and every CV it
writes. No personal data ever goes in the public one.

Each day:

```mermaid
flowchart LR
    subgraph cloud["GitHub Actions, every morning"]
        B[(Job boards<br/>Greenhouse, Lever, Ashby,<br/>Workday and more)] --> H[Harvest<br/>plain Python, no model]
        H --> F[Prefilter<br/>country, title, age,<br/>already seen]
        F --> J[Claude judges<br/>against your criteria]
        J -->|also finds new<br/>companies' boards| B
        J --> T[Tailor a CV<br/>and cover letter]
        T --> P[Read the application form<br/>and draft answers]
    end
    subgraph private["Your private data repo"]
        D[(jobs.csv tracker,<br/>CVs, answer packets)]
    end
    subgraph you["You"]
        R[Review on the tracker page:<br/>approve answers, mark applied]
        A[Runner on your PC fills<br/>approved forms, optional]
    end
    P --> D
    D --> R --> A
    A -->|results| D
```

- **Search** reads every open role straight from each company's job board through the
  board's public API: no scraping and no model calls. Only fresh postings in your
  countries with a plausible title reach Claude.
- **Claude only judges.** It reads each candidate against your written criteria, records
  the good ones with the reason why, and writes down every skip so nothing is judged twice.
- **Every recorded job gets a CV** chosen and reworded from your own CV source. Checks
  reject any number, skill or role that isn't in your source.
- **Applying stays in your hands.** Answers are drafted for you to review. The runner on
  your own computer submits only what you approved, and only when you ask it to.

## Features

| Feature | What it does | Tier |
| --- | --- | --- |
| Job-board harvesting | Reads Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee and Workday boards, plus Singapore's MyCareersFuture, many at a time | Stable |
| Board discovery | Finds new employers in your markets each run, locates their boards by probing each system's API or their careers page, and reads them from then on | Stable |
| Judging and ranking | Shares each run's slots across your countries, puts the freshest postings first, spreads jobs across many employers, and holds back crowded ones | Stable |
| Tailored CVs | One or two pages per job, by market. A model drafts it, a hiring-manager review critiques it, and deterministic checks plus PDF checks follow. Runs through the Batch API at half price | Stable |
| Cover letters | Written when the posting requires one, or whenever you choose | Stable |
| Archiving | Mark a job `yes` or `no` and the next run files it away with its CV and the posting text | Stable |
| Application packets | Reads each job's form ahead and answers it from your answer bank and CV. Anything unclear is left for you, and nothing is sent | Stable |
| Runner, dry run | Fills approved packets into the real form, reads every field back and takes a screenshot without submitting | Stable |
| Runner, submit | Submits approved Greenhouse and Ashby applications from your own computer | Beta |
| Tracker page | A page in Claude with the open jobs, their CVs, Applied and Skip buttons, answer review, and employer replies read from Gmail | Beta |
| Workday applying | Creates the account, reads the questions page by page, then fills and submits. Off unless you switch it on | Experimental |
| Privacy check | `python -m jobagent.privacy` finds your own details in the code repo before you push | Stable |

How each part works and every setting are covered in the **[full guide](docs/GUIDE.md)**.

## What it costs

GitHub Actions is free for a public repository, so the only cost is the Anthropic API.
Every limit below is a setting you can change.

| Part | Cost | At the defaults |
| --- | --- | --- |
| Daily search | Capped by `MAX_BUDGET_USD` plus `DISCOVERY_EXTRA_USD` | at most $3.50 a run. With the larger model it has averaged about $2.40 |
| Tailored CV | About $0.07 to $0.14 each, at Batch API prices | up to 6 a day, so about $0.40 to $0.85 |
| Cover letter | About $0.05 to $0.08 each | only where a posting requires one |
| Application packets | One small request per job, only for questions the answer bank can't settle | a few cents a day |
| Runner, tracker page | No API cost. The runner runs on your PC, and the page uses your Claude plan | none |

A month at the defaults costs at most about $135, and usually far less. A **harvest-only**
run reads every board without calling a model and costs nothing, so you can check your
setup for free. Each run's real cost goes to `data/runs.csv`, and each CV's cost goes to
its `review.json`. Set a monthly spending limit in the Anthropic Console as a backstop.

## Which AI models it works with

**Running the agent needs Claude, through an Anthropic API key.** The parts use Anthropic
features that have no drop-in equivalent elsewhere: the Claude Agent SDK for the search
session, the Batch API for half-price CVs, structured outputs, and server-side web search
for company research. Other providers such as OpenAI, Gemini or local models would need
those parts rewritten.

Within Claude, you choose the models:

| Setting | Used for | Default |
| --- | --- | --- |
| `JOBAGENT_MODEL` | the daily search and judging | `sonnet` (set `opus` for the larger model) |
| `TAILOR_DRAFT_MODEL` | drafting and revising CVs and letters | Claude Opus |
| `TAILOR_REVIEW_MODEL` | company research, the hiring-manager review, answer drafting | Claude Sonnet |

`python -m jobagent.cv.evaluate` measures CV quality against cost across model setups
before you switch.

**Setting it up works with any AI coding agent** that can run a shell and the GitHub CLI.
That includes Claude Code, Codex, Gemini CLI and Cursor. [SETUP.md](SETUP.md) is written
as a checklist for any of them, so it doesn't rely on one vendor's features. The optional
tracker page is the one part that needs a Claude plan, because it runs as a Claude
artifact with a scheduled task.

## Make your own

Fork it and set it up for yourself with one prompt to an AI coding agent. Copy this into
Claude Code or any other agent that can run a shell and the GitHub CLI:

```text
Set up AI Job Agent for me by following SETUP.md in
https://github.com/AdityaAji080/AI-Job-Agent, step by step.
Keep my CV and all personal data in a private repository, never in the public fork.
Ask me before anything that costs money, and tell me where to paste keys myself
instead of asking for them in the chat.
```

[SETUP.md](SETUP.md) is the agent's checklist. The agent forks this repo, creates your
private data repo, and turns your CV into the structured source that tailored CVs draw on.
It then writes your criteria with you, sets your countries and budget, and runs a free
boards-only check before the first paid run. It stops whenever it needs you: to sign in,
to paste your Anthropic key and GitHub token into GitHub, to confirm your CV, and before
spending money. Expect about an hour, most of it on your CV and on what you're looking for.

You'll need:

- a GitHub account, signed in to the `gh` CLI;
- an Anthropic API key with billing and a spending limit set;
- your current CV (PDF, Word or text).

Prefer to do it by hand? Follow [Manual setup](docs/GUIDE.md#manual-setup) in the guide.

## Project layout

```
jobagent/
  ats/            one adapter per job-board system (and MyCareersFuture)
  harvest.py      reads all boards concurrently, prefilters and ranks
  filters.py      country, title, experience and staleness checks
  registry.py     boards.csv: every board found, with health and yield stats
  discover.py     finds a company's board from its name
  agent.py        the Claude run and the tools it gets
  prompt.py       the run instructions (your criteria come from your files)
  store.py        jobs.csv and seen.csv, with deduplication
  seed.py         adds boards by hand, or the starter set
  postings.py     saved posting text, re-read from the job board
  archive.py      moves jobs you've marked into the archive
  cv/             tailored CVs and cover letters: prompts, batch runs, checks, LaTeX
                  templates, and evaluate.py (quality against cost)
  apply/          application packets, the answer bank, and the runner (workday.py
                  is experimental)
  tracker.py      the tracker page's sync: marks, approvals and replies
  scorer.py       scores every posting, and can order the pool by it (experimental)
  poollog.py      each run's candidates and must-have skips, saved for checking the choices
  outcomes.py     which applications move forward, by market, seniority and more
  outreach.py     people to contact for each new job, with a drafted note (never sent)
  privacy.py      checks the repo for your own details
  config.py       settings, countries and experimental switches
.github/workflows/
  run.yml         the daily search, then CVs and packets
  tailor.yml      CVs on demand, or for the backlog
  packets.yml     application packets on demand
  outcomes.yml    weekly report on which applications move forward
  runner-dry.yml  runner dry run in the cloud
  evaluate.yml    CV quality against cost
  ci.yml          tests on every push and pull request
  release.yml     tags a release and moves the stable branch
runner/           Windows install and run scripts for the runner
tracker/          the tracker page and its scheduled sync task
example/          a sample profile (CV source, criteria, answer bank) and starter boards
tests/            no network or API key needed
docs/GUIDE.md     the full guide
SETUP.md          step-by-step setup for an AI agent to follow
STABILITY.md      feature tiers, CI and releases
```

Your private data repo holds `profile/` (your CV source, criteria and answer bank) and
`data/` (the tracker, CVs, packets and run history). The guide lists
[every data file](docs/GUIDE.md#the-data-files).
