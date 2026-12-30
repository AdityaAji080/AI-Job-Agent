# AI Job Agent: the full guide

How each part works, every setting, and the files it writes. The
[README](../README.md) has the overview; [SETUP.md](../SETUP.md) is the setup an AI agent
follows for you.

## Why it's built this way

The first version was a single LLM agent with web search and a page fetcher. It worked,
but it had three problems:

- **It found jobs by accident.** Search engines index a handful of each company's postings.
  Careers pages are mostly JavaScript, so a plain fetch often returned an empty page and the
  agent fell back to search.
- **It spent tokens on discovery, not judgement.** Most of the budget went on finding
  listings and confirming they were still open.
- **It forgot everything.** A role rejected on Monday was found, read and rejected again on
  Wednesday.

So the work is now split by what each part is good at:

```mermaid
flowchart LR
    R[(boards.csv<br/>board registry)] --> H[Harvester<br/>plain Python]
    H -->|every posting, via each<br/>board's public JSON API| F[Prefilter<br/>market, title,<br/>already seen]
    F --> P[Candidate pool<br/>ranked by market, then freshness]
    P --> A[Claude agent]
    A -->|record| J[(jobs.csv<br/>tracker)]
    A -->|skip, with reason| S[(seen.csv)]
    A -->|names companies;<br/>find_boards probes APIs,<br/>scan_careers_pages reads careers pages| D[register_board]
    D --> R
    D -->|harvest immediately| P
    S -.->|never judged twice| F
    J -.-> F
    J --> T[CV tailoring<br/>Batch API]
    T -->|one PDF per job| C[(applications/)]
```

- **The harvester is deterministic code.** Greenhouse, Lever, Ashby, SmartRecruiters,
  Workable, Recruitee and Workday all expose public JSON for their job boards. Reading
  those returns every open role at a company in one request, with first-party dates,
  locations, salaries and descriptions. No scraping, no rendering, no model calls.
- **Singapore's national job portal covers the long tail** (when Singapore is one of your
  markets). Employers must advertise on
  MyCareersFuture for 14 days before applying for an Employment Pass, so a keyword search
  there reaches employers nobody would think to look for, early in each posting's life,
  with a running count of applicants. Its employers also feed board discovery. Applying
  through MyCareersFuture itself is open to Singapore citizens and PRs only, so its links are
  never recorded: the agent finds the same role on the employer's own page and records that
  instead (`add_jobs` refuses a MyCareersFuture link), or skips it when there is no route
  to apply.
- **A cheap prefilter removes the obvious.** Postings outside the target countries,
  non-engineering titles, postings older than `MAX_POSTING_AGE_DAYS` (15 by default, by the
  board's own posted or reposted date), and anything already tracked or judged never reach
  the model. `add_jobs` also refuses any job whose posting date is older or can't be found.
  It is deliberately loose: when unsure, it keeps the posting.
- **The model only judges.** It reads a compact summary of each candidate, including the
  sentences that state experience or PhD requirements, and opens the full posting only
  when the summary doesn't settle it. Every decision is written down, so nothing is judged
  twice.
- **The registry learns.** A share of the budget (`DISCOVERY_RESERVE`, 30% by default),
  plus `DISCOVERY_EXTRA_USD` on top ($1.50 by default), funds a second, discovery-only
  session, starting with the markets that have the fewest registered boards. It names
  employers in each market that the registry doesn't know, and `find_boards` checks each
  name against six job-board systems' APIs by trying likely slugs. For names it misses, the
  agent finds the company's own careers page and `scan_careers_pages` reads the boards it
  links to or embeds, Workday included (web `site:` searches mostly return aggregators, so
  they're a fallback). A confirmed board is registered and harvested on the spot and on every
  later run, so one discovered company is worth every role it ever posts. Discovery doesn't
  use up the run's job slots, so it continues after they're full.
- **No single source dominates.** Your markets are worked in the order `MARKET_SHARES`
  gives, markets with equal shares as equals, and each has a share of the run's slots
  (`Singapore=0.6,India=0.2,Canada=0.2` gives 4, 1 and 1 of 6). A market that hasn't filled
  its share after 15 of its candidates have been judged (or that runs out) gives its slots
  to the others, the first market first; `SIDE_MARKETS` come last and are capped. With several, they are listed
  together, best first, and compete for the slots left over. The rest
  wait in the pool.
- **Many employers, few crowds.** A company is recorded at most once per run, and a company
  that had a job recorded in the last `COMPANY_COOLDOWN_DAYS` (default 14) days is held
  back (its roles come back later).
  Postings from large employers (150+ open roles on their own board) or with 100+
  applicants are marked crowded, ranked after the rest, and capped at two per run.
  Employers recorded on any earlier run rank after ones never recorded, and level
  variants of one role ("Applied Scientist II" and "III") count as the same job.
  Discovery is aimed at employers most applicants never think of: scale-ups, SMEs,
  regional hubs, research institutes and industrial firms hiring for AI.
  A job listed both on a company's board and on MyCareersFuture is judged once.
- **Roles on unsupported systems still count.** For employers on Darwinbox, Keka, iCIMS
  and the like, the agent falls back to search and fetch, with explicit verification
  rules (employer page over aggregator, never construct a URL).
- **Every recorded job gets a CV, and the CV can't invent anything.** After each search, a
  second job tailors a CV per new job: a model selects and rewords bullets from your CV
  source, a second model reviews it as the hiring manager would, and deterministic checks
  reject any number, skill or role the source doesn't contain. A cover letter is written
  the same way, on the finished CV, when the posting requires one. See
  [Tailored CVs](#tailored-cvs).

## Manual setup

Personal files live in a **separate private repository**, so this one can be public.

> **Have an AI agent do it:** give a coding agent this repo's link and ask it to follow
> [SETUP.md](../SETUP.md). It does the steps below and stops when it needs you.

1. **Create the private data repo** (for example `job-agent-data`) with this layout:

   ```
   profile/cv_source.yaml    your CV as structured data: what the agent judges against and
                             the only source tailored CVs use (see example/profile)
   profile/criteria.md       what you want, and the skip list (see example/profile)
   profile/fit_keywords.txt  optional: weighted keywords that put the best-fitting jobs first
   data/                     created on the first run
   ```

2. **Create a fine-grained access token** at GitHub → Settings → Developer settings →
   Fine-grained tokens. Give it access to the data repo only, with
   *Contents: Read and write*.

3. **In this repo's settings** (Settings → Secrets and variables → Actions):
   - Secret `ANTHROPIC_API_KEY`: your key from console.anthropic.com
   - Secret `DATA_REPO_TOKEN`: the token from step 2
   - Variable `DATA_REPO`: `your-username/job-agent-data`
   - Variable `MARKET_SHARES`: the countries to search, in priority order, with each one's
     share of a run's slots, e.g. `Germany=0.7,Netherlands=0.3`. Equal shares are worked
     as equals. Country names are those in `COUNTRIES` in `jobagent/config.py` (about 55;
     add one there with its main cities if yours is missing). Postings anywhere else are
     dropped before the model sees them.
   - Optional variable `SIDE_MARKETS`: countries judged last, from the pool only, with a
     cap per run, e.g. `United States=1`, for a market whose listings would otherwise fill
     the run.
   - Optional variable `SEARCH_TERMS`: comma-separated keywords for sources too big to list
     in full (Workday tenants, and Singapore's MyCareersFuture portal, which is searched only
     when Singapore is a market). The defaults are for ML and software roles.
   - Optional variables `MAX_BUDGET_USD` (default 2.00), `MAX_NEW_JOBS` (default 6),
     `MAX_PER_COMPANY` (default 1), `COMPANY_COOLDOWN_DAYS`
     (default 14), `LARGE_EMPLOYER_POSTINGS` (default 150), `CROWDED_APPLICANTS` (default
     100), `MAX_CROWDED_PER_RUN` (default 2), `MAX_SENIOR_PER_RUN` (default 2: roles with a
     Senior/Staff/Lead/Principal title, or asking for `SENIOR_MIN_YEARS` (default 5) years
     or more, recorded per run), `SKIP_MISSING_MUST_HAVES` (default 1: a job that requires a
     skill, tool, spoken language or licence your background doesn't show is skipped; 0 records
     it with the gap named), `STRONG_FIT` (default 9: the `fit_keywords.txt` score from which
     a fresh posting is listed before weaker matches), `COVER_LETTERS` (default `when_required`;
     or `when_asked`, `unless_declined`), `MARKET_RELEASE_AFTER` (default 15: candidates
     judged in a market before its unfilled share goes to the others), `DISCOVERY_RESERVE`
     (default 0.3: share of the budget kept for a second, discovery-only session that
     starts with the markets with the fewest registered boards), `DISCOVERY_EXTRA_USD`
     (default 1.50: added to the discovery session's budget, on top of `MAX_BUDGET_USD`),
     `MAX_POSTING_AGE_DAYS` (default 15: jobs posted or reposted longer ago are never
     recorded), `MAX_RUN_MINUTES` (default 50: the run stops itself then, before the
     workflow's 60-minute limit), `BOARD_RETRY_DAYS` (default 7: how often a board that was
     disabled for failing is tried again; 0 never), `BOARD_RETIRE_AFTER` (default 300: a board is disabled after this many pool
     candidates with none recorded; 0 turns it off), `JOBAGENT_MODEL` (default `sonnet`; set to
     `opus` for the larger model)
     and `MAX_TAILOR` (default 40: CVs tailored per scheduled run)

4. **Add starter boards**, locally: `python -m jobagent.seed --starter` (with
   `JOBAGENT_HOME` and `MARKET_SHARES` set) reads the public boards in
   `example/boards.csv` and adds those with openings in your markets now. Commit
   `data/boards.csv` to the data repo. The agent finds more boards on every run.

5. **Check the boards first.** Actions → Job search run → Run workflow → *harvest-only*.
   This reads every board and prints the pool without calling the model.

6. **Check your CV renders**, locally: `python -m jobagent.cv baseline --out out/` (see
   [Running locally](#running-locally)). It builds your full CV from `cv_source.yaml` with
   no model calls, so layout problems show up before any money is spent.

7. **Run it for real** with *full*, or wait for the schedule. Results are committed to
   the data repo. Each run's summary appears on the Actions run page and in
   `data/runs.csv`; the CV tailoring job after it adds its own summary.

8. **Optional: catch up on older jobs.** Actions → Tailor CVs → Run workflow with the URL
   box empty tailors every tracked job that has no CV yet, at batch prices.

### Running locally

```bash
pip install -r requirements.txt
git clone https://github.com/your-username/job-agent-data private
python -m jobagent.harvest                         # check every registered board
python -m jobagent.harvest https://jobs.lever.co/x # check one board
python -m jobagent.seed URL --company "Name"       # add a board by hand
python -m jobagent.seed --starter                  # starter boards with jobs in your markets
python -m jobagent.discover "Sarvam AI" "Qure.ai"  # look for companies' boards
ANTHROPIC_API_KEY=... python -m jobagent.agent     # full run
python -m jobagent.cv baseline --out out/          # your full CV, no model calls
ANTHROPIC_API_KEY=... python -m jobagent.cv tailor URL  # one tailored CV, standard prices
python -m pytest -q
```

CVs need `pdflatex`: on Ubuntu, `texlive-latex-base texlive-latex-recommended
texlive-latex-extra texlive-fonts-recommended`; on Windows, MiKTeX with "install missing
packages on-the-fly" turned on. On Windows PowerShell, set variables with
`$env:JOBAGENT_HOME = "private"` instead of the `NAME=value` prefix.

Before you push changes to your fork, check that none of your own details slipped into
it: `JOBAGENT_HOME=private python -m jobagent.privacy` reads your name, email, phone
numbers and profile links from the private profile and lists every tracked file line
that holds one (without printing the value). It exits 1 when it finds any.

## Tailored CVs

Three ways to get one:

- **Automatically:** after every scheduled search, for the jobs it just recorded (and any
  older ones still without a CV, newest first, up to `MAX_TAILOR`).
- **The backlog:** Actions → Tailor CVs → Run workflow with the URL box empty.
- **Specific jobs now:** the same workflow with posting URLs pasted in (separated by
  spaces), or locally:

```bash
python -m jobagent.cv tailor URL [URL ...]           # needs ANTHROPIC_API_KEY
python -m jobagent.cv tailor URL --posting-file F     # when the job board can't be read
python -m jobagent.cv tailor URL --letter             # a cover letter even if not asked for
```

For each posting there are five steps, each a single API request:

1. **Research** what the company does (Sonnet with up to 3 web searches). Notes are cached
   per company in `data/companies/` for 45 days, so the fourth Cohere role costs nothing here.
2. **Draft** a tailored selection of your CV source (Opus). The draft also records what
   the posting says about a cover letter (see [Cover letters](#cover-letters)).
3. **Critique** it as the hiring manager would (Sonnet): claims the source doesn't support,
   requirements the source covers but the draft leaves out, emphasis.
4. **Revise** with that review (Opus), skipped when the review says it's ready.
5. **Check and render**: the content checks below, with up to two repair requests if they
   fail, then the PDF build and its checks.

**Automatically, after every scheduled search**, a second job tailors CVs for tracked jobs
that don't have one yet (status `new`, not applied to), newest first, up to `MAX_TAILOR`
per run. It sends the same requests through the Batch API at half price, about $0.07–0.14
per CV. Just before tailoring, each posting is re-read from its job board, and one that
has closed is skipped. A batch still running when the job's time runs out is collected by
the next run.

The tracker's `cv` column then holds the PDF's path, `failed: <reason>` (details in that
job's `review.json`), or `skipped: posting closed`. Clear the cell to have it tried again.

### Cover letters

The CV's draft step records, from the posting text alone, what it says about a letter:
**required**, **invited** (optional, asks why you want the role, or apply by email to a
named person), **not mentioned**, or **declined** (asks you not to send one). By default
(`COVER_LETTERS=when_required`) only a job whose posting requires a letter gets one, to
keep costs down. With `COVER_LETTERS=when_asked`, invited ones get one too; with
`COVER_LETTERS=unless_declined`, every job does unless the posting declines one (forms
often have a cover letter box the posting never mentions). Set it as a repository
variable to change it. The decision costs no extra request.

The letter is written after the CV is final, so the two agree, in the same steps: a draft
(Opus) from your CV source, the finished CV, the posting and the company notes; a
hiring-manager review (Sonnet); a revision unless the review passes it; then checks, with
up to two repairs. The checks reject a number that appears in none of your source, the
posting or the company notes, a placeholder like `[Company]`, fewer than three or more than
five paragraphs, or more than 380 words, and flag stock phrases. Your name, contact
details, the date, the company and role, and the signature come from the source and the
posting, never from the model.

A letter that fails never holds back the CV. The tracker's `cover_letter` column holds the
letter's path, `not wanted: <reason>` (the posting declined one), `not needed: <reason>`
(the posting doesn't require one), or `failed: <reason>`. To force a letter anyway, run the Tailor CVs
workflow with the job's URL and **letter** ticked (or `tailor URL --letter`). At batch
prices a letter costs about $0.05–0.08.

The posting text comes from `data/postings/`, which `add_jobs` fills as jobs are recorded:
the job board's own text, or, for a job the agent found by open search, the text it read on
the page (`posting_text`). A job with neither is read again at tailoring time: from its job
board, or else from the page itself (its schema.org JobPosting data, which most careers
sites and LinkedIn carry, or failing that its visible text). Older tracker rows can be
re-read by hand with `python -m jobagent.postings URL`.
Output goes to `data/applications/<company>_<role>_<id>/`: the PDF (named after you, e.g.
`Jane_Example_CV.pdf`, since that is what recruiters see), `tailored.json`, and
`review.json` with every step, the review, any gaps the posting asks for that your CV can't
support, and the token usage. With a letter, the same folder holds
`Jane_Example_Cover_Letter.pdf`, `cover_letter.tex` and `cover_letter.json`, and
`review.json` records its decision, drafts, review and checks. The tracker's `cv` and
`cover_letter` columns point to the PDFs.

A tailored CV is a **selection and rewording** of `profile/cv_source.yaml`, never free
text. A model returns which bullets to use, in what order and how to word them; the
fixed LaTeX template in `jobagent/cv/` supplies the layout, and titles, employers,
dates and contact details are always copied from the source file. That keeps every CV
in the same format and makes the checks deterministic:

- **Content, before rendering:** every bullet names the source bullet it came from and
  may only use numbers from that bullet (or its entry's header); skills and coursework
  must exist in the source; every role must appear; summary and bullets have word limits.
- **The PDF, after rendering:** it compiles; it fits its page limit; name, email, phone
  and every bullet are readable in the text layer, which is what applicant-tracking
  systems parse.
- **Page limit and paper:** `layout.max_pages` and `layout.paper` (`letter` or `a4`) set
  the defaults, and `layout.markets` overrides them per market, so a CV can be two A4
  pages for Singapore and one Letter page for the US. The model is told to make the case
  on page 1 and use page 2 only for supporting material that serves the posting; a
  second page doesn't have to be full.
- **Layout choices:** projects marked `section: research` print under their own
  Research heading (`layout.section_titles` renames headings). The model picks which
  block leads after the skills: Experience, Projects or Research (jobs always stay in
  date order), and may pick a headline from your `headline_options`; anything else is
  rejected.
- **Fitting:** a CV over its page limit loses its least important bullet (the model lists
  them most-relevant first) until it fits. A last page holding only a few stray lines
  loses up to two bullets to pull them back onto the page before. Every removal is
  reported.

All model text is LaTeX-escaped, so nothing in a posting or a model reply can act as a
LaTeX command.

```bash
python -m jobagent.cv baseline --out out/          # your full CV, every bullet
python -m jobagent.cv check tailored.json --out out/ --market Singapore
```

Needs `pdflatex` with `texlive-latex-extra` and `texlive-fonts-recommended`.

## Archiving what you've applied to

When you apply, put `yes` (or `y`, `x`, `done`) in that job's `applied` column and push.
The next search run, before it searches, moves the job out of `jobs.csv`:

- the row goes to `data/archive/applied.csv`, with the date it was archived and its folder;
- the application folder (CV, cover letter, `review.json`) moves to
  `data/archive/<company>_<role>_<id>/`, with the `cv` and `cover_letter` paths updated;
- the posting text is copied into that folder as `posting.md`, because postings usually
  disappear once a job closes, and it's what to reread before an interview.

Not applying? Put `no` (or `n`, `skip`, `pass`) in the `applied` column instead. The next
run moves the row to `data/archive/not_applied.csv` and deletes its CV and cover letter.
The saved posting text stays, so the jobs you turned down can be compared with the ones you
took.

An archived job, either way, stays in `seen.csv`, so it is never recorded again, and its
company and role count in the duplicate check, so a repost under a new URL isn't either.
CV tailoring stops work on a job as soon as it is marked `yes` or `no` (or leaves the
tracker), even mid-batch, and cancels a running batch that holds nothing else, so you can
apply without waiting for the CV and nothing more is spent on it. To archive straight
away without a search: `python -m jobagent.archive`.

Rather not edit the CSV? The [Tracker page](#tracker-page-optional) does the same from a
browser.

## Tracker page (optional)

A page in Claude (an artifact) that lists the open jobs in `jobs.csv` with the posting, the
tailored CV and the fit notes, so you can work through them without pulling the data repo:

- **Applied** / **Skip** on each job; a scheduled Claude task writes them into the
  `applied` column and pushes, and the next search run archives them as usual.
- **CV**, **Letter** and **Folder** buttons open the files on GitHub (you need to be signed
  in to see the private repo), so a CV downloads without a pull.
- **Responses**: the sync task also reads Gmail, if the Gmail connector is connected, for
  replies about jobs you applied to and records rejections, assessments, interview
  invites and offers in the `status` column (in `jobs.csv` or `archive/applied.csv`). It
  only reads mail; it never replies, labels or moves anything.
- **No response**: an application with no reply 30 days after it was archived gets the
  status `no_response`, counted as a rejection (`python -m jobagent.tracker silent`). A
  reply found later still replaces it.
- An "applied today" counter (`TRACKER_DAILY_GOAL`, default 6) and a **Sync** button. In the
  page's desktop app on a PC with the runner installed, it syncs straight with GitHub
  (`runner/sync-tracker.ps1`, `jobagent/page_sync.py`): marks, reviews, jobs and packets,
  without a Claude task. Elsewhere, or if that fails, it starts the task at once. Gmail
  (replies, verify links, outreach drafts) and `no_response` stay with the scheduled task,
  which **Check Gmail** starts at once.

It needs a Claude plan with artifacts and scheduled tasks; the search and the CVs don't.
To set it up, ask Claude, in a session that can reach both repos:

1. Publish `tracker/page.html` as an artifact and declare its capabilities:
   `db` with owner-only writes on `snapshots`, `marks`, `outcomes` and `meta`, plus `user`,
   and `mcp` with the Claude Code Remote connector's `fire_trigger` tool (for the button).
2. Create a scheduled task from `tracker/SYNC_TASK.md`, with your repos and the artifact's
   slug filled in.
3. Write `meta/sync` with `{"trigger_id": "<the task's id>", "schedule": "<when it runs>"}`,
   then run the task once.

`python -m jobagent.tracker` holds the CSV side (stdlib only, tested in
`tests/test_tracker.py`); jobs are keyed by the first 12 hex digits of the SHA-1 of their URL.

## Application packets (optional, first step of automated applying)

With `profile/answers.yaml` in the data repo (start from `example/profile/answers.yaml`),
each search run ends by reading the application form of every job whose CV is ready and
writing a packet of proposed answers to `data/packets/<job id>.json`. Nothing is submitted.

- **Portals:** Greenhouse (including career pages that embed it with `?gh_jid=`), Ashby
  and Lever, through the questions each publishes for its own apply page; Workday through
  the questions the runner reads on your PC (see below). Other jobs get a `by_hand` packet.
- **Where answers come from:** facts that must never vary (contact details, work
  authorisation per market, notice period, consents, self-identification) from the
  answer bank, word for word; name and links from `cv_source.yaml`; the tailored CV and
  letter as uploads. What's left (free-text questions, salary expectations, odd
  dropdowns) goes to one model request per job, which must answer from the bank and CV
  source only. A choice must be one of the form's options; a written answer may use only
  numbers from the CV source or bank; salary is labelled an estimate.
- **What it never does:** guess. A bank entry left `null` means "ask me": a required
  question that needs it leaves the packet `needs_you` (listed under `open`), and the
  packet is rebuilt once the bank changes. Self-identification questions never reach
  the model.
- **Status:** `review` (all required questions answered; work authorisation, legal,
  salary, consent and written answers flagged for review), `needs_you`, `by_hand`, or
  `approved` once you've reviewed it.
- **Reviewing:** on the [tracker page](#tracker-page-optional), **Answers** under a job
  shows every question with its proposed answer and where it came from. Edit any answer,
  then **Approve**, or send the job to **Apply by hand**. The sync task writes your
  decisions into the packet (`python -m jobagent.tracker approvals`); a decision made on a
  packet that has since been rebuilt is dropped and the job shows again.
- **Learning from you:** an answer you give on the page to a question the bank and CV
  don't decide (say "Have you used our product?") is kept in `data/learned_answers.json`
  and used, for review, when the same question appears on another form. Experience
  questions the CV doesn't support get an honest "no" or "none" drafted for you to
  change, rather than a blank.

`python -m jobagent.apply prepare [--max N] [--no-model]` runs it by hand. Repository
variable `MAX_PACKETS` (default 20) caps packets per run. Tests in `tests/test_apply.py`
use forms recorded from each portal.

## Applying: the runner (optional, runs on your own computer)

`python -m jobagent.apply run` fills each **approved** packet into the real application
form in a browser (Greenhouse, Ashby, Workday), reads every field back, and saves a
screenshot and a report to `data/runs/<date>/`. Without `--submit` nothing is sent.
Lever turns automatic submits down ("There was an error verifying your application"), so
Lever jobs are applied to by hand, with their approved answers in the packet; a site that
does the same is recorded as not sent and set aside for you. The runner never tries to
get past such checks.

**Workday** is experimental and off unless `profile/experimental.txt` in your data repo
has a `workday` line (see [STABILITY.md](../STABILITY.md)); otherwise Workday jobs are by hand.
It needs an account at each employer and shows its questions only once you're
signed in, a page at a time, so a Workday job takes two runs (`jobagent/apply/workday.py`).
The first signs in (creating the account the first time, with the email in
`cv_source.yaml` and one Workday password), walks the pages filling only bank facts so
Next works, and saves the questions to `data/forms/<job id>.json`; it never submits. The
next packet update builds a normal packet from them for you to approve. The run after
that fills every page from the packet and, with `--submit`, submits from the Review page.
A page with a question the packet lacks stops the job and the packet is rebuilt for you;
a captcha, an email to verify, or a password the site won't take stops it too. When the
tracker sync task has Gmail, it saves the site's "Verify your candidate account" link
(`data/workday_verify.json`, Workday activation links only) and the next run opens it
before signing in. The
password is set once with `python -m jobagent.apply workday-password` (kept in Windows
Credential Manager, or set `JOBAGENT_WORKDAY_PASSWORD`); `data/workday_accounts.json`
records only which employers have an account.

With `--submit`, a job is sent only when every required field read back exactly as you
approved it, the form asks nothing the packet doesn't know, and no captcha is showing; then
the runner waits for the site's confirmation, marks the job applied and sets the packet to
`submitted`. Anything else stops the job; with `--show --wait N` its form stays open N
minutes for you to finish (a captcha, a question the packet lacks), and the runner records
the confirmation if you submit.

Run it from your own computer, where the sites see your own address, as when you apply by
hand. On Windows, `runner/setup-windows.ps1 -DataRepo you/your-data` installs it under
`%USERPROFILE%\job-agent`; `runner/run-applications.ps1` runs it (dry run, or `-Submit`) and
pushes the results to your data repo. To start it from the tracker page instead, install the
page as an app from the Claude desktop app on that PC: its *Apply now* button runs
`run-applications.ps1 -Submit`, taking along approvals made on the page since the last sync
(*Test run* sends nothing). *Skip sites that need a sign-in*, above the
buttons, leaves Workday out of runs started there and shows its jobs as yours to apply by
hand; switch it off again and they rejoin the queue. `setup-windows.ps1 ... -Schedule` adds a daily scheduled task
instead, if you'd rather it ran by itself. Actions → *Dry-run the application runner* checks forms from GitHub without
sending anything (results go to the data repo only).

## Outreach drafts (optional)

Set the Actions variable `MAX_OUTREACH` (for example 4) and each daily run ends by drafting
outreach for that many of the newest jobs with a CV: `python -m jobagent.outreach prepare`
asks Sonnet, with web search, for up to two real people at the company (the team's hiring
manager or lead, an engineer on the team, the role's recruiter, or an alumnus of your
university) and a note from you to each, under 100 words, plus a version under 280
characters for a LinkedIn connection request. Each person needs a public page that shows
them; an email address is kept only when it is printed on a public page, never guessed.
Notes that add a number not in your CV source or the posting are dropped. The results go
to `data/outreach/<job id>.json` and the log shows counts only.

Nothing is sent. The tracker sync (step 7c of `tracker/SYNC_TASK.md`) saves each note as a
Gmail draft: to the published address with your CV attached, or, for LinkedIn, with no
recipient, the profile link at the top and both versions of the note. Read, edit and send
them yourself. Cost is roughly $0.05–0.10 per job.

## What moves forward

`python -m jobagent.outcomes` (or Actions → *Weekly outcome report*, Mondays 08:00 IST)
writes `data/reports/outcomes-<date>.md` and `outcomes-latest.md` in the data repo. It
counts every application marked applied, in the tracker and the archive, by market,
seniority (the same test as `MAX_SENIOR_PER_RUN`), role type, how old the posting was when
recorded, cover letter, and whether the runner sent it or you did. Applications that moved
forward (assessment, interview or offer) are counted apart from rejections, silence past the
tracker's 30-day wait, and those still waiting. Groups are compared only once five have moved
forward in all; before that, any difference is chance. After that, use it to set `MARKET_SHARES`, `MAX_SENIOR_PER_RUN` and the criteria. The
report names no employers, and nothing from it is printed to the public Actions log.

## Measuring CV quality against cost

`python -m jobagent.cv.evaluate` (or Actions → *Evaluate CV tailoring*) tailors a fixed set
of your saved postings with several setups: the current pipeline, the current pipeline again
(`current-rerun`, the null control), Sonnet drafting, and no review-and-revise step. A judge
model then compares each setup's CV with the current one, blind and in both orders (a win
needs both), and lists any claim the source doesn't support. The summary table gives cost
per CV (failed attempts included), cost relative to the current pipeline over the same
postings, wins, ties and losses with a sign-test p-value, unsupported claims and repairs.
Read each setup against `current-rerun`: that is how often the pipeline beats itself by
chance. The case set (`data/eval/cases.json`) only grows, so later runs compare like with
like. It runs at standard prices: about $0.30 per CV and $0.15 per comparison, so 20
postings with the default setups cost about $25. A posting is started only if it can
finish under `max_usd`. An Opus judge may favour Opus drafts; set `EVAL_JUDGE_MODEL` to
judge with another model.

## The data files

| File | What it holds |
| --- | --- |
| `jobs.csv` | The tracker. `status` and `applied` are yours to edit (the tracker page's sync writes employer replies into `status`: `rejected`, `assessment`, `interview`, `offer`). The agent only appends rows; CV tailoring fills in each row's `cv` and `cover_letter` columns. A job is tailored while its `status` is `new` and `applied` is blank. |
| `seen.csv` | Every posting judged, with the decision and the reason. Delete a row to have it judged again. |
| `boards.csv` | The registry. Set `enabled` to `no` to stop reading a board. A board that fails three runs in a row disables itself and is tried again every `BOARD_RETRY_DAYS`; a run where most boards on one job system fail together counts against none of them. A board that has fed `BOARD_RETIRE_AFTER` candidates without a job recorded is disabled for good. |
| `runs.csv` | One line per run: boards read, pool size, recorded, skipped, cost, minutes, and `version`, which names the code, criteria and settings used. `outcome` says "cut off during ..." when the run was killed. |
| `pool/` | Each run's candidates (`<date>.csv.gz`): score, list position, whether the agent looked, and what it decided. `title-drops.csv.gz` lists the technical titles the title filter ruled out in the latest run. |
| `pool/scores.csv` | With `pool-scoring` on (experimental): each posting's score from the small model, whether the work suits and whether the background would pass, and why. With `score-order` on as well, each market's pool is listed to the agent best score first. |
| `must_have_skips.csv` | Every job skipped for a missing must-have, with the posting's own words and whether they were found in the posting. Read a few to check the rule isn't too strict. |
| `postings/` | The text of each recorded posting, saved when it was recorded. |
| `applications/` | Tailored CVs and cover letters, one folder per posting. |
| `archive/` | Jobs marked applied: `applied.csv` and one folder each with the CV, letter and posting. Jobs marked `no`: `not_applied.csv` (rows only; their text stays in `postings/`). |
| `companies/` | Company research notes used by the CV reviewer, reused for 45 days. |
| `tailor_state.json` | CV tailoring in progress between runs (normally empty). |

## What it costs

GitHub Actions is free here, because the workflows run in this public repository. The
Anthropic API is the only cost:

| | Per run | Per week (7 runs) |
| --- | --- | --- |
| Job search | up to `MAX_BUDGET_USD` plus `DISCOVERY_EXTRA_USD` ($3.50 by default) | up to $24.50 |
| CV tailoring, Batch API | about $0.07–0.14 per CV, one per job recorded (6 by default) | about $3–6 |
| Cover letters, Batch API | about $0.05–0.08 each, only where the posting requires one (by default) | usually under $1 |

The judging session gets 70% of `MAX_BUDGET_USD` and a discovery-only session the rest
(`DISCOVERY_RESERVE`) plus `DISCOVERY_EXTRA_USD`. The `discovery_cost_usd` column of
`data/runs.csv` shows what discovery spent. A session that reaches its share simply stops; what it recorded is
kept.

Tailoring a job by hand (the Tailor CVs workflow with URLs, or `tailor` locally) skips the
batch discount: about $0.15 per CV. The `cost_usd` column of `data/runs.csv` has each
search run's real cost, and each CV's `review.json` has its own.

## Adding a job-board system

Write a module in `jobagent/ats/` with `NAME`, `parse_url`, `parse` and `fetch` (plus
`detail` if descriptions need a second request), add it to `ADAPTERS`, and add a fixture
test. `parse` takes the raw payload and is pure, so it can be tested without a network.

## Limitations

- Adapter parsers are written against each system's documented response shape and tested
  on fixtures. A system can change its payload; a board that starts failing shows up in
  the run summary and in `boards.csv`.
- Workday tenants are searched by keyword (see `WORKDAY_SEARCH_TERMS` in `config.py`)
  rather than read in full, because large employers list thousands of roles.
- The model's judgement is only as good as the criteria file. The skip list is the whole
  filter by design: recording a maybe costs one line to dismiss, a skipped match is
  invisible.
- A tailored CV's automatic checks catch invented numbers, skills and roles, not every
  overstated claim: "led" where the source says "supported" has no number to check. The
  reviewer step is there for those, and caught every one in the test runs, but read a CV
  before you send it. The same goes for cover letters, whose claims about the company are
  checked only by the reviewer.
