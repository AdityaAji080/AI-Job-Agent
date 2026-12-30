"""Settings. Everything you are likely to tune lives here.

Personal files (resume, criteria) and data (tracker, board registry) live under
JOBAGENT_HOME, which defaults to ./private. In CI that folder is a checkout of a
separate private repository, so this code repository can stay public.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

HOME = Path(os.environ.get("JOBAGENT_HOME", "private")).resolve()
PROFILE_DIR = HOME / "profile"
DATA_DIR = HOME / "data"

CRITERIA_PATH = PROFILE_DIR / "criteria.md"
# Optional. One "weight  regex" per line; used to put the best-fitting jobs first.
FIT_KEYWORDS_PATH = PROFILE_DIR / "fit_keywords.txt"
# Structured CV content: the only source the tailored CVs may draw from.
CV_SOURCE_PATH = PROFILE_DIR / "cv_source.yaml"

JOBS_CSV = DATA_DIR / "jobs.csv"
SEEN_CSV = DATA_DIR / "seen.csv"
BOARDS_CSV = DATA_DIR / "boards.csv"
RUNS_CSV = DATA_DIR / "runs.csv"
# Each run's candidates with their scores and list position (see jobagent.poollog).
POOL_DIR = DATA_DIR / "pool"
# The requirement behind every job skipped for a missing must-have, for checking the rule.
MUST_HAVE_CSV = DATA_DIR / "must_have_skips.csv"

# --- Experimental features (see STABILITY.md) ---------------------------------
# Off unless named, one per line, in profile/experimental.txt of your data repository,
# or in the JOBAGENT_EXPERIMENTAL variable (comma-separated; it wins over the file).
# Known names: workday (applying through Workday), pool-scoring and
# score-order (see jobagent.scorer).


def experimental_features() -> set[str]:
    raw = os.environ.get("JOBAGENT_EXPERIMENTAL")
    if raw is None:
        try:
            raw = ",".join(line.split("#", 1)[0] for line in (PROFILE_DIR / "experimental.txt").read_text(encoding="utf-8").splitlines())
        except OSError:
            raw = ""
    return {x.strip().lower() for x in raw.split(",") if x.strip()}


def experimental(name: str) -> bool:
    """Whether the experimental feature `name` is switched on (read each time, so a change
    to the file or the variable applies without a restart)."""
    return name.lower() in experimental_features()

# --- Run limits -------------------------------------------------------------
# Minutes a run may take, counted from its start. The workflow kills the job at 60, so this
# leaves room for the setup before it and saving after it. Five minutes earlier the search
# tools stop and ask the agent to write its summary; at the limit the session is ended.
MAX_RUN_MINUTES = float(os.environ.get("MAX_RUN_MINUTES", "50"))
MAX_NEW_JOBS = int(os.environ.get("MAX_NEW_JOBS", "6"))
# One large board (a university, a big employer) shouldn't fill a run on its own.
# Roles past the cap stay in the pool for later runs.
MAX_PER_COMPANY = int(os.environ.get("MAX_PER_COMPANY", "1"))
# A company that had a job recorded in the last this-many days is held back, so the
# tracker fills with many different employers rather than the same few every day.
# Its roles stay undecided and come back when the time is up.
COMPANY_COOLDOWN_DAYS = int(os.environ.get("COMPANY_COOLDOWN_DAYS", "14"))
# Crowded postings: a large employer (this many open roles or more on its own board) or
# an ad that already has this many applicants. They draw the most applicants, so they
# rank after other postings and only MAX_CROWDED_PER_RUN of them are recorded per run.
LARGE_EMPLOYER_POSTINGS = int(os.environ.get("LARGE_EMPLOYER_POSTINGS", "150"))
CROWDED_APPLICANTS = int(os.environ.get("CROWDED_APPLICANTS", "100"))
MAX_CROWDED_PER_RUN = int(os.environ.get("MAX_CROWDED_PER_RUN", "2"))
# Senior postings: a Senior/Sr/Staff/Lead/Principal title, or a stated requirement of
# SENIOR_MIN_YEARS years or more. They rank after the others in their group and only
# MAX_SENIOR_PER_RUN are recorded per run, so most slots go to roles that reply more often.
# Set MAX_SENIOR_PER_RUN to MAX_NEW_JOBS or more to turn the cap off.
MAX_SENIOR_PER_RUN = int(os.environ.get("MAX_SENIOR_PER_RUN", "2"))
SENIOR_MIN_YEARS = int(os.environ.get("SENIOR_MIN_YEARS", "5"))
# Must-haves: when on, add_jobs refuses a job whose posting requires a core skill (what the
# job is mainly about), spoken language or licence the background doesn't show. SKIP_MISSING_MUST_HAVES=0 records such
# jobs anyway, with the gap named in `why`.
SKIP_MISSING_MUST_HAVES = os.environ.get("SKIP_MISSING_MUST_HAVES", "1").strip().lower() \
    not in ("0", "no", "false", "off")
# A fit score (see profile/fit_keywords.txt) from which a fresh posting is a strong match,
# listed before every weaker one, crowded and senior ones included.
STRONG_FIT = int(os.environ.get("STRONG_FIT", "9"))
# Cover letters: "when_required" (the default) writes one only where the posting requires
# one; "when_asked" also where it invites one (optional, or apply by email to a named
# person); "unless_declined" for every job unless the posting asks not to send one.
# A letter can always be forced for one job with the Tailor CVs workflow's "letter" box.
COVER_LETTERS = os.environ.get("COVER_LETTERS", "when_required")
# --- Target markets -------------------------------------------------------------
# MARKET_SHARES names the countries this person is looking in, in priority order, with each
# one's share of a run's slots: MARKET_SHARES="Singapore=0.6,India=0.2,Canada=0.2". Markets
# with equal shares are worked together, as equals. A market at its share may take more
# only once every other market still under its share has had a fair look, so spare slots
# flow over and none are wasted. Names come from COUNTRIES below. Required for a run.
#
# SIDE_MARKETS are countries judged from the pool only, last, with no discovery and a cap
# per run: SIDE_MARKETS="United States=1". Useful for a market with plentiful listings that
# would otherwise fill the run. Postings anywhere else are dropped before the model.


def _parse_shares(text: str) -> dict[str, float]:
    shares = {}
    for part in (text or "").split(","):
        name, _, value = part.partition("=")
        try:
            if name.strip() and float(value) > 0:
                shares[name.strip()] = float(value)
        except ValueError:
            continue  # a malformed entry is ignored; check_markets() reports what's left
    return shares


def _parse_caps(text: str) -> dict[str, int]:
    caps = {}
    for part in (text or "").split(","):
        name, _, value = part.partition("=")
        try:
            if name.strip() and int(value) >= 0:
                caps[name.strip()] = int(value)
        except ValueError:
            continue
    return caps


MARKET_SHARES = _parse_shares(os.environ.get("MARKET_SHARES", ""))
SIDE_MARKETS = {m: n for m, n in _parse_caps(os.environ.get("SIDE_MARKETS", "")).items()
                if m not in MARKET_SHARES}
# A market under its share holds its spare slots only until this many of its candidates
# have been judged (recorded or skipped) this run. Pools run to thousands, so "until it has
# no candidates left" would hold them all run; after a fair look that found too little,
# its slots go to the other markets.
MARKET_RELEASE_AFTER = int(os.environ.get("MARKET_RELEASE_AFTER", "15"))


def market_slots(max_jobs: int | None = None) -> dict[str, int]:
    """Slots per target market for a run: 5 jobs at 0.6/0.2/0.2 -> 3, 1, 1."""
    n = MAX_NEW_JOBS if max_jobs is None else max_jobs
    return {m: max(1, int(n * s + 0.5)) for m, s in MARKET_SHARES.items()}


def market_groups() -> list[list[str]]:
    """Target markets grouped into priority tiers: equal shares share a tier."""
    groups: list[list[str]] = []
    for share in sorted(set(MARKET_SHARES.values()), reverse=True):
        groups.append([m for m, s in MARKET_SHARES.items() if s == share])
    return groups


MAX_BUDGET_USD = float(os.environ.get("MAX_BUDGET_USD", "2.00"))
# Share of MAX_BUDGET_USD held back from judging for a second, discovery-only session aimed
# at the target markets with the fewest registered boards, whose pools keep returning the
# same employers. The
# judging session gets the rest; the discovery session gets whatever is left after it
# (at least this share), and is skipped when under DISCOVERY_MIN_USD. 0 turns it off.
DISCOVERY_RESERVE = float(os.environ.get("DISCOVERY_RESERVE", "0.3"))
DISCOVERY_MIN_USD = 0.25
# Extra budget for the discovery session, on top of what the judging session left of
# MAX_BUDGET_USD. Discovery (finding new employers' careers pages and boards) is what keeps
# the tracker from returning to the same employers, so it gets its own money. 0 turns it off.
DISCOVERY_EXTRA_USD = float(os.environ.get("DISCOVERY_EXTRA_USD", "1.50"))
MODEL = os.environ.get("JOBAGENT_MODEL", "sonnet")

# --- Harvester --------------------------------------------------------------
HTTP_TIMEOUT = 25.0
CONCURRENCY = 8
USER_AGENT = "job-agent/1.0 (personal job search; +https://github.com)"
# A board that fails this many runs in a row is disabled, then tried again once every
# BOARD_RETRY_DAYS and switched back on as soon as it answers. 0 never retries.
MAX_BOARD_FAILURES = 3
BOARD_RETRY_DAYS = int(os.environ.get("BOARD_RETRY_DAYS", "7"))
# When more than half of the boards on one job system fail in the same run (at least this
# many tried), the fault is the system's or ours: no board is blamed for it.
OUTAGE_MIN_BOARDS = 5
# A board whose postings have reached the pool this many times in all (counted per run) with
# none ever recorded, from an employer never recorded anywhere, is disabled: it only adds
# crowded or ill-fitting roles. Re-enable in boards.csv; 0 turns this off.
BOARD_RETIRE_AFTER = int(os.environ.get("BOARD_RETIRE_AFTER", "300"))
# Keyword searches for sources too big to list in full (Workday tenants, MyCareersFuture).
# SEARCH_TERMS="backend engineer,platform engineer,data engineer" replaces both lists below.
_SEARCH_TERMS = [t.strip() for t in os.environ.get("SEARCH_TERMS", "").split(",") if t.strip()]
# Workday tenants are huge, so we search them rather than list everything.
WORKDAY_SEARCH_TERMS = _SEARCH_TERMS or [
    "machine learning", "AI engineer", "software engineer", "computer vision",
    "research engineer", "robotics", "embedded", "perception",
]
WORKDAY_MAX_PER_TERM = 60
DESCRIPTION_CHARS = 12000  # how much of a posting the model sees per get_posting

# --- MyCareersFuture (Singapore's national job portal) -------------------------
# Employers must advertise there for 14 days before applying for an Employment Pass,
# so it covers the long tail of Singapore employers, early in each posting's life.
MCF_SEARCH_TERMS = _SEARCH_TERMS or [
    "machine learning", "artificial intelligence", "AI engineer", "deep learning",
    "computer vision", "LLM", "generative AI", "NLP", "MLOps", "data scientist",
    "research engineer", "robotics", "embedded software", "software engineer",
    "backend engineer", "solutions engineer",
]
MCF_PAGES_PER_TERM = 3      # x 50 results per page
# Hard cut-off: a job posted (or reposted) more than this many days ago is never recorded.
# The harvester drops older postings before the model sees them, and add_jobs refuses any
# job whose posting date is older or unknown. The date is the board's own: Greenhouse's
# first publication, MyCareersFuture's latest (re)posting, and so on.
MAX_POSTING_AGE_DAYS = int(os.environ.get("MAX_POSTING_AGE_DAYS", "15"))
MCF_MAX_AGE_DAYS = min(45, MAX_POSTING_AGE_DAYS)  # postings older than this are ignored at harvest

# --- Title prefilter ----------------------------------------------------------
# A title must match INCLUDE and must not match EXCLUDE. Deliberately loose:
# the model applies the real criteria. This only drops obvious non-matches.
TITLE_INCLUDE = re.compile(
    r"engineer|engineering|scientist|developer|research (engineer|scientist)|\bml\b|\bmle\b|machine learning|"
    r"\bai\b|\ba\.i\.|artificial intelligence|\bllm|computer vision|perception|robotic|"
    r"autonomy|member of technical staff|\bmts\b|architect|deploy|solutions|\bswe\b|\bsde\b|"
    r"software|embedded|firmware|real-time|applied|programmer",
    re.I,
)
TITLE_EXCLUDE = re.compile(
    r"\bintern\b|internship|\bco-?op\b|apprentice|working student|"
    r"\bsales\b|account (executive|manager)|business development|recruit|"
    r"counsel|paralegal|accountant|"
    r"people (partner|operations)|"
    r"data analyst|business analyst|business intelligence|\bbi (developer|engineer|analyst)\b|"
    r"reporting analyst|"
    r"customer (success|support)|support specialist|"
    r"operations (manager|associate|analyst|specialist|coordinator)|"
    r"(product|program|project|office|facilities) manager|"
    # Clear people-management and leadership titles. A bare "Manager" is left for the
    # model: at consulting firms and banks it is a grade, not a people-management job.
    r"engineering manager|manager,? (of )?(software )?engineering|"
    r"(success|delivery|partner|vendor|relationship|portfolio|community|content|channel|"
    r"category|brand|procurement|supply chain) manager|"
    r"\bdirector\b|\bhead of\b|\bvp\b|vice president|"
    r"salesforce|\bgtm\b|go-to-market|technical (writer|writing|documentation)|"
    r"technician|mechanic|electrician|driver\b|"
    # Academic and research-administration roles (university boards are full of these).
    r"lecturer|professor|teaching|\btutor|postdoc|post-doc|research fellow|research assistant|"
    r"research associate|project officer|assistant manager|programme (manager|management)|"
    r"program management|partnership|\bgrants?\b|"
    r"chemistry|chemical|biolog|electrocatalys|geolog|physics|materials science|"
    r"(graphic|visual|ux|ui|product) designer",
    re.I,
)
# Department words: they rule a title out only when it names no engineering role, so
# "Finance Manager" goes but "Backend Engineer, Payments & Finance" stays.
TITLE_EXCLUDE_UNLESS_ENGINEERING = re.compile(
    r"marketing|\blegal\b|finance|accounting|payroll|\bhr\b|talent|dashboard|"
    r"(business|sales|revenue|people|marketing|warehouse|terminal|fleet|store) operations",
    re.I,
)
ENGINEERING_ROLE = re.compile(
    r"engineer\b|developer|programmer|scientist|\bswe\b|\bsde\b|\bmle\b|architect", re.I)

# --- Countries ----------------------------------------------------------------
# Every country a posting can be placed in. MARKET_SHARES and SIDE_MARKETS use these names.
# For a multi-city listing, the person's markets are checked first, in priority order, so
# "Singapore / Bengaluru" counts for whichever comes first for them; then the rest in this
# order. Add a country here (with its main cities) to make it usable as a market.
COUNTRIES: list[tuple[str, re.Pattern]] = [
    ("Singapore", re.compile(r"singapore|^\s*sg\s*$", re.I)),
    ("India", re.compile(
        # "Little India" is a district of Singapore, not the country.
        r"(?<!little )\bindia\b|bangalore|bengaluru|mumbai|delhi|gurgaon|gurugram|noida|hyderabad|"
        r"pune|chennai|kochi|thiruvananthapuram|trivandrum|ahmedabad|kolkata|"
        r"thane|lucknow|jaipur|indore|coimbatore|mysore|mysuru|chandigarh|mohali|bhubaneswar|"
        r"visakhapatnam|vadodara|nagpur|\bgoa\b|"
        r"karnataka|maharashtra|telangana|tamil nadu|kerala|haryana|uttar pradesh|gujarat|"
        r"\bind\b|^in-[a-z]{2}-", re.I)),
    ("Canada", re.compile(
        r"canada|toronto|vancouver|montr[eé]al|ottawa|waterloo|kitchener|calgary|edmonton|"
        r"halifax|winnipeg|qu[eé]bec|victoria, bc|, ?(on|bc|ab|qc|ns|mb|sk|nb|nl)\b|"
        r"ontario(?!,? ?(ca|california)\b)|british columbia|alberta|nova scotia|manitoba|saskatchewan|new brunswick|"
        r"newfoundland|mississauga|markham|brampton|oakville|richmond hill|vaughan|kanata|"
        r"burnaby|saskatoon|regina, sk|guelph|fredericton|moncton|\bcan\b$", re.I)),
    ("United States", re.compile(
        r"united states|\busa?\b|u\.s\.|americas|"
        r"san francisco|new york|seattle|boston|austin|los angeles|chicago|mountain view|"
        r"palo alto|menlo park|sunnyvale|san jose|san mateo|redmond|pittsburgh|denver|"
        r"atlanta|washington|ann arbor|detroit|miami|dallas|houston|bay area|"
        r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|"
        r"georgia(?!,? ?(tbilisi|country))|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|"
        r"maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|"
        r"nevada|new hampshire|new jersey|new mexico|north carolina|north dakota|ohio|"
        r"oklahoma|oregon|pennsylvania|rhode island|south carolina|south dakota|tennessee|"
        r"texas|utah|vermont|virginia|wisconsin|wyoming",
        re.I)),
    ("United Kingdom", re.compile(r"\buk\b|united kingdom|england|scotland|wales|london|cambridge, uk|"
                                  r"oxford|edinburgh|glasgow|manchester|birmingham|bristol|leeds|belfast|cardiff|"
                                  r"northern ireland|\bderry\b|londonderry|"
                                  r"reading, uk|nottingham|sheffield|liverpool|newcastle(?!,? ?(nsw|australia))|"
                                  r"\bbath\b", re.I)),
    ("Ireland", re.compile(r"(?<!northern )ireland|dublin|cork\b|galway|limerick|waterford", re.I)),
    ("Germany", re.compile(r"germany|deutschland|berlin|munich|m[uü]nchen|hamburg|frankfurt|cologne|k[oö]ln|stuttgart|d[uü]sseldorf|"
                           r"leipzig|nuremberg|n[uü]rnberg|hannover|hanover|dresden|bremen|karlsruhe|heidelberg|"
                           r"\bbonn\b|\bessen\b|dortmund|mannheim|aachen|darmstadt", re.I)),
    ("France", re.compile(r"france|paris|lyon|toulouse|marseille|nantes|grenoble", re.I)),
    ("Netherlands", re.compile(r"netherlands|amsterdam|rotterdam|utrecht|eindhoven|the hague|den haag|delft|haarlem|"
                               r"groningen|leiden|nijmegen|arnhem|\btilburg|breda", re.I)),
    ("Belgium", re.compile(r"belgium|brussels|antwerp|ghent", re.I)),
    ("Switzerland", re.compile(r"switzerland|z[uü]rich|geneva|lausanne|basel|\bbern\b", re.I)),
    ("Austria", re.compile(r"austria|vienna|wien|graz", re.I)),
    ("Poland", re.compile(r"poland|warsaw|krak[oó]w|wroc[lł]aw|gda[nń]sk|pozna[nń]", re.I)),
    ("Spain", re.compile(r"spain|madrid|barcelona|valencia|seville", re.I)),
    ("Portugal", re.compile(r"portugal|lisbon|porto\b", re.I)),
    ("Italy", re.compile(r"italy|milan|rome\b|turin|bologna", re.I)),
    ("Sweden", re.compile(r"sweden|stockholm|gothenburg|malm[oö]", re.I)),
    ("Denmark", re.compile(r"denmark|copenhagen|aarhus", re.I)),
    ("Norway", re.compile(r"norway|oslo|bergen", re.I)),
    ("Finland", re.compile(r"finland|helsinki|espoo|tampere", re.I)),
    ("Czechia", re.compile(r"czech|prague|brno", re.I)),
    ("Romania", re.compile(r"romania|bucharest|cluj", re.I)),
    ("Hungary", re.compile(r"hungary|budapest", re.I)),
    ("Ukraine", re.compile(r"ukraine|kyiv|kiev|lviv", re.I)),
    ("Serbia", re.compile(r"serbia|belgrade|novi sad", re.I)),
    ("Greece", re.compile(r"greece|athens", re.I)),
    ("Turkey", re.compile(r"turkey|t[uü]rkiye|istanbul|ankara", re.I)),
    ("Israel", re.compile(r"israel|tel aviv|jerusalem|haifa", re.I)),
    ("United Arab Emirates", re.compile(r"\buae\b|united arab emirates|dubai|abu dhabi", re.I)),
    ("Saudi Arabia", re.compile(r"saudi|riyadh|jeddah", re.I)),
    ("Qatar", re.compile(r"qatar|doha", re.I)),
    ("Egypt", re.compile(r"egypt|cairo", re.I)),
    ("Nigeria", re.compile(r"nigeria|lagos", re.I)),
    ("Kenya", re.compile(r"kenya|nairobi", re.I)),
    ("South Africa", re.compile(r"south africa|cape town|johannesburg", re.I)),
    ("Japan", re.compile(r"japan|tokyo|osaka|kyoto|yokohama|fukuoka", re.I)),
    ("South Korea", re.compile(r"korea|seoul|busan|pangyo", re.I)),
    ("China", re.compile(r"china|beijing|shanghai|shenzhen|hangzhou|guangzhou|chengdu", re.I)),
    ("Hong Kong", re.compile(r"hong kong", re.I)),
    ("Taiwan", re.compile(r"taiwan|taipei|hsinchu", re.I)),
    ("Philippines", re.compile(r"philippines|manila|cebu", re.I)),
    ("Vietnam", re.compile(r"vietnam|viet nam|hanoi|ho chi minh", re.I)),
    ("Indonesia", re.compile(r"indonesia|jakarta", re.I)),
    ("Malaysia", re.compile(r"malaysia|kuala lumpur|penang|johor", re.I)),
    ("Thailand", re.compile(r"thailand|bangkok", re.I)),
    ("Australia", re.compile(r"australia|sydney|melbourne|brisbane|perth|adelaide|canberra|, ?(nsw|vic|qld)\b", re.I)),
    ("New Zealand", re.compile(r"new zealand|auckland|wellington|christchurch", re.I)),
    ("Brazil", re.compile(r"brazil|brasil|s[aã]o paulo|rio de janeiro", re.I)),
    ("Mexico", re.compile(r"mexico(?!,? ?(nm|new mexico))|ciudad de m|guadalajara|monterrey", re.I)),
    ("Argentina", re.compile(r"argentina|buenos aires", re.I)),
    ("Colombia", re.compile(r"colombia|bogot[aá]|medell[ií]n", re.I)),
    ("Chile", re.compile(r"chile|santiago", re.I)),
    ("Peru", re.compile(r"peru\b|lima\b", re.I)),
    ("Pakistan", re.compile(r"pakistan|karachi|lahore|islamabad", re.I)),
    ("Bangladesh", re.compile(r"bangladesh|dhaka", re.I)),
    ("Sri Lanka", re.compile(r"sri lanka|colombo", re.I)),
]
COUNTRY_NAMES = [name for name, _ in COUNTRIES]
# Places that can't be a market but do turn up on boards. Checked after everything above, so
# they only decide locations that would otherwise be "Unknown". Names that are also a US
# state, a person or a common word (Georgia, Jordan, Chad) are left out.
OTHER_PLACES = re.compile(
    r"estonia|tallinn|\btartu\b|latvia|\briga\b|lithuania|vilnius|kaunas|slovakia|bratislava|ko[sš]ice|"
    r"slovenia|ljubljana|croatia|zagreb|bulgaria|\bsofia\b|plovdiv|\bmalta\b|valletta|cyprus|nicosia|"
    r"limassol|luxembourg|iceland|reykjavik|albania|tirana|macedonia|skopje|bosnia|sarajevo|montenegro|"
    r"moldova|chi[sș]in[aă]u|belarus|minsk|armenia|yerevan|tbilisi|azerbaijan|\bbaku\b|kazakhstan|almaty|"
    r"uzbekistan|tashkent|russia|moscow|costa rica|heredia|panama|guatemala|honduras|el salvador|nicaragua|"
    r"dominican republic|santo domingo|puerto rico|jamaica|trinidad|bolivia|ecuador|\bquito\b|uruguay|"
    r"montevideo|paraguay|venezuela|caracas|morocco|casablanca|\brabat\b|tunisia|\btunis\b|algeria|ghana|"
    r"\baccra\b|ethiopia|addis ababa|uganda|kampala|rwanda|kigali|tanzania|senegal|dakar|mauritius|"
    r"bahrain|manama|kuwait|\boman\b|muscat|lebanon|beirut|iraq|baghdad|nepal|kathmandu|cambodia|"
    r"phnom penh|myanmar|yangon|\blaos\b|brunei|mongolia|maca[uo]\b|taguig|makati", re.I)
# Two-letter codes, for telling "Bengaluru, IN" (India) from "Dublin, CA" (California).
ISO_CODES = {
    "Singapore": "sg", "India": "in", "Canada": "ca", "United States": "us", "United Kingdom": "gb",
    "Ireland": "ie", "Germany": "de", "France": "fr", "Netherlands": "nl", "Belgium": "be",
    "Switzerland": "ch", "Austria": "at", "Poland": "pl", "Spain": "es", "Portugal": "pt", "Italy": "it",
    "Sweden": "se", "Denmark": "dk", "Norway": "no", "Finland": "fi", "Czechia": "cz", "Romania": "ro",
    "Hungary": "hu", "Ukraine": "ua", "Serbia": "rs", "Greece": "gr", "Turkey": "tr", "Israel": "il",
    "United Arab Emirates": "ae", "Saudi Arabia": "sa", "Qatar": "qa", "Egypt": "eg", "Nigeria": "ng",
    "Kenya": "ke", "South Africa": "za", "Japan": "jp", "South Korea": "kr", "China": "cn",
    "Hong Kong": "hk", "Taiwan": "tw", "Philippines": "ph", "Vietnam": "vn", "Indonesia": "id",
    "Malaysia": "my", "Thailand": "th", "Australia": "au", "New Zealand": "nz", "Brazil": "br",
    "Mexico": "mx", "Argentina": "ar", "Colombia": "co", "Chile": "cl", "Peru": "pe",
    "Pakistan": "pk", "Bangladesh": "bd", "Sri Lanka": "lk",
}
# Regions that name no single country. A posting there is kept (as Remote or Unknown) when
# the region includes one of the person's markets, and dropped otherwise.
_EUROPE = ["United Kingdom", "Ireland", "Germany", "France", "Netherlands", "Belgium", "Switzerland",
           "Austria", "Poland", "Spain", "Portugal", "Italy", "Sweden", "Denmark", "Norway", "Finland",
           "Czechia", "Romania", "Hungary", "Ukraine", "Serbia", "Greece"]
_MENA = ["Turkey", "Israel", "United Arab Emirates", "Saudi Arabia", "Qatar", "Egypt"]
REGIONS: list[tuple[re.Pattern, list[str]]] = [
    (re.compile(r"\beurope\b|\beu\b|\beea\b|european union", re.I), _EUROPE),
    (re.compile(r"\bemea\b", re.I), _EUROPE + _MENA + ["Nigeria", "Kenya", "South Africa"]),
    (re.compile(r"\bmena\b|middle east", re.I), _MENA),
    (re.compile(r"\bapac\b|asia[- ]pacific|\basia\b|south[- ]east asia|\bsea\b(?= region)", re.I),
     ["Singapore", "India", "Japan", "South Korea", "China", "Hong Kong", "Taiwan", "Philippines",
      "Vietnam", "Indonesia", "Malaysia", "Thailand", "Australia", "New Zealand", "Pakistan",
      "Bangladesh", "Sri Lanka"]),
    (re.compile(r"\blatam\b|latin america|south america", re.I),
     ["Brazil", "Mexico", "Argentina", "Colombia", "Chile", "Peru"]),
    (re.compile(r"north america", re.I), ["United States", "Canada", "Mexico"]),
]
# "Austin, TX". Checked after every country above, because several state codes are also
# country codes ("Berlin, DE", "Tel Aviv, IL", "Jakarta, ID"): see filters.market_of.
US_STATE_CODE = re.compile(
    r", ?(al|ak|az|ar|ca|co|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|"
    r"ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy|dc)\b", re.I)
# State codes that are also ISO country codes. After a place outside the US they mean the
# country ("Berlin, DE"), not the state.
COUNTRY_LIKE_STATE_CODES = {"al", "ar", "co", "de", "ga", "id", "il", "la", "ma", "md", "me", "mn",
                            "ms", "mt", "nc", "ne", "pa", "sc", "sd", "tn", "va"}

# Priority tiers: lower is worked first. The target markets by share (equal shares share a
# tier), then Remote and Unknown, then the side markets.
MARKET_TIERS: dict[str, int] = {}
for _tier, _group in enumerate(market_groups(), start=1):
    for _m in _group:
        MARKET_TIERS[_m] = _tier
_n = len(MARKET_TIERS and set(MARKET_TIERS.values()))
MARKET_TIERS.update({"Remote (unspecified)": _n + 1, "Unknown": _n + 1})
MARKET_TIERS.update({_m: _n + 2 for _m in SIDE_MARKETS})


def check_markets() -> str:
    """Why the market settings can't run, or "" if they can."""
    if not MARKET_SHARES:
        return ("MARKET_SHARES is not set. Name the countries to search, in priority order, with "
                'each one\'s share of a run\'s slots, e.g. MARKET_SHARES="Germany=0.7,Netherlands=0.3".')
    unknown = [m for m in [*MARKET_SHARES, *SIDE_MARKETS] if m not in COUNTRY_NAMES]
    if unknown:
        return (f"Unknown market name(s): {', '.join(unknown)}. Use these names: "
                f"{', '.join(COUNTRY_NAMES)} (or add the country to config.COUNTRIES).")
    return ""


REMOTE = re.compile(r"remote|anywhere|distributed|work from home|\bwfh\b", re.I)
STALE_DAYS = MAX_POSTING_AGE_DAYS
# Freshness tiers for ranking. Early applicants are screened first, so postings up to
# FRESH_DAYS old are worked before anything else; OLD_DAYS is the cut-off itself.
FRESH_DAYS = 7
OLD_DAYS = MAX_POSTING_AGE_DAYS
