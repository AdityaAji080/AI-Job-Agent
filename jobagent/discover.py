"""Find a company's job board from its name, without web search.

Most job-board systems address a company's board by a short slug ("sarvam", "sarvam-ai").
Given company names, this tries the likely slugs on each system's public API and reports
the boards that exist and have open postings. Web search is unreliable for this: `site:`
queries mostly come back as aggregator pages.

Workday is not probed: its boards live on per-company hosts that can't be guessed.
"""
from __future__ import annotations

import asyncio
import html
import re
import unicodedata
from urllib.parse import urljoin, urlsplit

import httpx

from . import config
from .ats import ADAPTERS, Board, detect_board, unsupported_system

# (system, list URL template, public board URL template)
PROBES = [
    ("greenhouse", "https://boards-api.greenhouse.io/v1/boards/{s}/jobs", "https://job-boards.greenhouse.io/{s}"),
    ("lever", "https://api.lever.co/v0/postings/{s}?mode=json", "https://jobs.lever.co/{s}"),
    ("ashby", "https://api.ashbyhq.com/posting-api/job-board/{s}", "https://jobs.ashbyhq.com/{s}"),
    ("smartrecruiters", "https://api.smartrecruiters.com/v1/companies/{s}/postings?limit=100",
     "https://jobs.smartrecruiters.com/{s}"),
    ("workable", "https://apply.workable.com/api/v1/widget/accounts/{s}", "https://apply.workable.com/{s}/"),
    ("recruitee", "https://{s}.recruitee.com/api/offers/", "https://{s}.recruitee.com/"),
]

_SUFFIXES = {"ai", "labs", "lab", "inc", "technologies", "technology", "tech", "india", "pvt", "private",
             "ltd", "limited", "llc", "corp", "corporation", "co", "group", "software", "systems",
             "solutions", "global", "hq", "the", "singapore", "sg", "canada"}


def slug_variants(name: str, limit: int = 4) -> list[str]:
    """Likely board slugs for a company name: 'Sarvam AI' -> sarvamai, sarvam-ai, sarvam."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    text = text.replace("&", " and ")
    words = re.findall(r"[a-z0-9]+", text)
    if not words:
        return []
    core = [w for w in words if w not in _SUFFIXES] or words
    variants = ["".join(words), "-".join(words), "".join(core), "-".join(core)]
    if len(core[0]) >= 5:  # a lone short first word ("open", "deep") collides with unrelated boards
        variants.append(core[0])
    out: list[str] = []
    for v in variants:
        if v and v not in out:
            out.append(v)
    return out[:limit]


# Systems that rate-limit a burst of lookups get fewer at a time: Workable answered almost
# every probe with HTTP 429 on several December runs when it shared the general limit.
SYSTEM_CONCURRENCY = {"workable": 2}
RETRIES_ON_429 = 2


def _retry_after(resp: httpx.Response, attempt: int) -> float:
    try:
        wait = float(resp.headers.get("retry-after", ""))
    except ValueError:
        wait = 2.0 * (attempt + 1)
    return max(0.5, min(wait, 10.0))


async def _probe_one(client: httpx.AsyncClient, sem: asyncio.Semaphore, name: str, system: str,
                     url_t: str, board_t: str, slug: str,
                     system_sems: dict[str, asyncio.Semaphore] | None = None) -> dict | None:
    own = (system_sems or {}).get(system) or asyncio.Semaphore(1_000)
    async with own:
        for attempt in range(RETRIES_ON_429 + 1):
            async with sem:
                try:
                    resp = await client.get(url_t.format(s=slug), timeout=12.0)
                except httpx.HTTPError as exc:
                    return {"company_queried": name, "error": f"{system}: {type(exc).__name__}"}
            if resp.status_code != 429 or attempt == RETRIES_ON_429:
                break
            await asyncio.sleep(_retry_after(resp, attempt))
    if resp.status_code in (403, 407, 429) or resp.status_code >= 500:
        # Blocked, rate-limited or down: not the same as "no such board".
        return {"company_queried": name, "error": f"{system}: HTTP {resp.status_code}"}
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
        postings = ADAPTERS[system].parse(data, Board(system, slug, name))
    except Exception:
        return None
    if not postings:
        return None
    board_name = data.get("name") if isinstance(data, dict) and isinstance(data.get("name"), str) else ""
    return {
        "company_queried": name,
        "system": system,
        "slug": slug,
        "board_url": board_t.format(s=slug),
        "board_name": board_name,  # only some systems report it
        "postings": len(postings),
        "sample": [f"{p.title} | {p.location}" for p in postings[:4]],
    }


async def probe(names: list[str], client: httpx.AsyncClient | None = None,
                known_keys: set[str] = frozenset()) -> dict:
    """Probe every system for every name. Returns {name: [hits]} plus names with no hit."""
    own = client is None
    client = client or httpx.AsyncClient(follow_redirects=True,
                                         headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"})
    sem = asyncio.Semaphore(16)
    system_sems = {k: asyncio.Semaphore(n) for k, n in SYSTEM_CONCURRENCY.items()}
    tasks, already = [], {}
    try:
        for name in names:
            for system, url_t, board_t in PROBES:
                for slug in slug_variants(name):
                    if f"{system}:{slug}" in known_keys:
                        already.setdefault(name, []).append(f"{system}:{slug}")
                        continue
                    tasks.append(_probe_one(client, sem, name, system, url_t, board_t, slug, system_sems))
        results = await asyncio.gather(*tasks)
    finally:
        if own:
            await client.aclose()

    found: dict[str, list[dict]] = {}
    errors: dict[str, set[str]] = {}
    for hit in filter(None, results):
        if "error" in hit:
            errors.setdefault(hit["company_queried"], set()).add(hit["error"])
        else:
            found.setdefault(hit["company_queried"], []).append(hit)
    for hits in found.values():  # a slug and its hyphenated twin can point at the same board
        seen, unique = set(), []
        for h in sorted(hits, key=lambda h: -h["postings"]):
            key = (h["system"], tuple(h["sample"]))
            if key not in seen:
                seen.add(key)
                unique.append(h)
        hits[:] = unique
    missing = [n for n in names if n not in found and n not in already]
    out = {
        "found": found,
        "already_registered": already,
        "not_found": [n for n in missing if n not in errors],
    }
    # Names where some systems couldn't be reached: "not found" would be a guess.
    unreachable = {n: sorted(errors[n])[:4] for n in missing if n in errors}
    if unreachable:
        out["unreachable"] = unreachable
    return out


# ---------------------------------------------------------------- careers pages

_ATTR_URL = re.compile(r"""(?:href|src|action|data-src|data-url)\s*=\s*["']([^"']+)["']""", re.I)
_RAW_URL = re.compile(r"""https?://[^\s"'<>\\)\]}]+""")
_CAREERS_LINK = re.compile(r"career|/jobs?\b|jobs\.|job-openings|openings|join-?us|work-with-us|"
                           r"vacanc|opportunit|hiring|positions", re.I)
PAGE_BYTES = 1_500_000


def page_links(page_url: str, body: str) -> list[str]:
    """Every URL a page names: link and frame targets, script sources, and full URLs
    in its scripts and JSON (where careers widgets keep their board address)."""
    text = html.unescape(body[:PAGE_BYTES]).replace("\\/", "/")
    out, seen = [], set()
    for raw in [*_ATTR_URL.findall(text), *_RAW_URL.findall(text)]:
        raw = raw.strip()
        if not raw or raw.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue
        url = urljoin(page_url, raw).rstrip(".,;")
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def boards_in(page_url: str, body: str, known_keys: set[str] = frozenset()) -> dict:
    """The job boards and other hiring systems a careers page links to or embeds, plus the
    same-site links that look like the way on to its job list."""
    boards: dict[str, dict] = {}
    others: set[str] = set()
    careers: list[str] = []
    site = urlsplit(page_url).netloc.lower().removeprefix("www.")
    for url in [page_url, *page_links(page_url, body)]:
        board = detect_board(url)
        if board and board.ats != "mycareersfuture":
            boards.setdefault(board.key, {"system": board.ats, "board_url": url,
                                          "already_registered": board.key in known_keys})
            continue
        system = unsupported_system(url)
        if system:
            others.add(system)
            continue
        host = urlsplit(url).netloc.lower().removeprefix("www.")
        same_site = host == site or host.endswith("." + site) or site.endswith("." + host)
        if same_site and url != page_url and _CAREERS_LINK.search(urlsplit(url).path + " " + host) \
                and len(careers) < 8 and not re.search(r"\.(css|js|png|jpe?g|svg|gif|ico|woff2?)(\?|$)", url, re.I):
            careers.append(url)
    out: dict = {"boards": list(boards.values())}
    if others:
        out["other_systems"] = sorted(others)
    if not boards and careers:
        out["careers_links"] = careers
    return out


async def scan_careers_pages(urls: list[str], client: httpx.AsyncClient | None = None,
                             known_keys: set[str] = frozenset()) -> dict:
    """Open each careers page and report the job boards it links to or embeds.

    Cheaper and more reliable than reading the page through the model: a summarised page
    usually loses the board address, which sits in a link, an iframe or a script."""
    own = client is None
    client = client or httpx.AsyncClient(
        follow_redirects=True, timeout=15.0,
        headers={"User-Agent": config.USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*"})
    sem = asyncio.Semaphore(6)

    async def one(url: str) -> tuple[str, dict]:
        target = url if url.startswith("http") else "https://" + url
        board = detect_board(target)
        if board:  # already a board address: nothing to open
            return url, {"boards": [{"system": board.ats, "board_url": target,
                                     "already_registered": board.key in known_keys}]}
        async with sem:
            try:
                resp = await client.get(target)
            except httpx.HTTPError as exc:
                return url, {"error": type(exc).__name__}
        if resp.status_code >= 400:
            return url, {"error": f"HTTP {resp.status_code}"}
        final = str(resp.url)
        found = boards_in(final, resp.text, known_keys)
        if final.rstrip("/") != target.rstrip("/"):
            found["final_url"] = final
        return url, found

    try:
        results = await asyncio.gather(*(one(u) for u in urls))
    finally:
        if own:
            await client.aclose()
    return dict(results)


if __name__ == "__main__":
    # python -m jobagent.discover "Sarvam AI" "Qure.ai" ...
    import json
    import sys
    print(json.dumps(asyncio.run(probe(sys.argv[1:])), indent=1))
