import asyncio

import httpx

from jobagent.discover import probe, slug_variants
from tests.fixtures import payloads as P


def test_slug_variants():
    assert slug_variants("Sarvam AI") == ["sarvamai", "sarvam-ai", "sarvam"]
    assert slug_variants("Qure.ai") == ["qureai", "qure-ai", "qure"]
    assert slug_variants("Applied Intuition")[:2] == ["appliedintuition", "applied-intuition"]
    assert "open" not in slug_variants("Open Robotics")  # short first words collide
    assert slug_variants("") == []


def test_probe_finds_only_boards_with_postings():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://api.lever.co/v0/postings/sarvam?"):
            return httpx.Response(200, json=P.LEVER)
        if url == "https://api.ashbyhq.com/posting-api/job-board/sarvamai":
            return httpx.Response(200, json={"jobs": []})  # exists but empty: not a hit
        if "smartrecruiters" in url:
            return httpx.Response(200, json={"totalFound": 0, "content": []})
        return httpx.Response(404, json={})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await probe(["Sarvam AI", "Nobody Corp"], client=client,
                               known_keys={"greenhouse:sarvamai"})

    out = asyncio.run(go())
    hits = out["found"]["Sarvam AI"]
    assert [(h["system"], h["slug"], h["board_url"]) for h in hits] == [
        ("lever", "sarvam", "https://jobs.lever.co/sarvam")]
    assert hits[0]["postings"] == 1 and "Forward Deployed" in hits[0]["sample"][0]
    assert out["already_registered"] == {"Sarvam AI": ["greenhouse:sarvamai"]}
    assert out["not_found"] == ["Nobody Corp"]


def test_probe_retries_a_rate_limited_system_and_limits_its_concurrency(monkeypatch):
    from jobagent import discover

    async def no_wait(_):
        return None
    monkeypatch.setattr(discover.asyncio, "sleep", no_wait)
    tries, live, peak = {}, {"n": 0}, {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "workable" not in url:
            return httpx.Response(404, json={})
        live["n"] += 1
        peak["n"] = max(peak["n"], live["n"])
        await asyncio.sleep(0)
        live["n"] -= 1
        tries[url] = tries.get(url, 0) + 1
        if url.endswith("/acmerobotics") and tries[url] < 3:
            return httpx.Response(429, headers={"retry-after": "1"})
        if url.endswith("/acmerobotics"):
            return httpx.Response(200, json=P.WORKABLE)
        return httpx.Response(404, json={})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await probe(["Acme Robotics", "Beta Labs", "Gamma Vision"], client=client)

    out = asyncio.run(go())
    assert out["found"]["Acme Robotics"][0]["system"] == "workable"
    assert peak["n"] <= discover.SYSTEM_CONCURRENCY["workable"]


CAREERS_PAGE = """<html><body>
<a href="/about">About</a> <a href="/careers/open-roles">Open roles</a>
<iframe src="https://boards.greenhouse.io/embed/job_board?for=acmerobotics&amp;b=x"></iframe>
<script>window.cfg = {"jobs": "https:\\/\\/acme.wd3.myworkdayjobs.com\\/en-US\\/External"};</script>
<a href="https://acme.taleo.net/careersection/2/jobsearch.ftl">Legacy roles</a>
<a href="https://jobs.lever.co/">Lever</a>
</body></html>"""


def test_boards_in_finds_embedded_and_linked_boards():
    from jobagent.discover import boards_in
    out = boards_in("https://www.acme.com/careers", CAREERS_PAGE, known_keys={"greenhouse:acmerobotics"})
    found = {b["system"]: b for b in out["boards"]}
    assert set(found) == {"greenhouse", "workday"}
    assert found["greenhouse"]["already_registered"] is True
    assert found["workday"]["board_url"] == "https://acme.wd3.myworkdayjobs.com/en-US/External"
    assert out["other_systems"] == ["taleo"] and "careers_links" not in out


def test_scan_careers_pages_follows_redirects_and_offers_next_links():
    from jobagent.discover import scan_careers_pages
    plain = '<a href="/careers/jobs">See all jobs</a><a href="/blog">Blog</a><a href="/app.js">x</a>'

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://acme.com/careers":
            return httpx.Response(301, headers={"location": "https://www.acme.com/careers/"})
        if url == "https://www.acme.com/careers/":
            return httpx.Response(200, text=CAREERS_PAGE)
        if url == "https://beta.io/join":
            return httpx.Response(200, text=plain)
        return httpx.Response(403)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await scan_careers_pages(["https://acme.com/careers", "https://beta.io/join",
                                             "https://gamma.ai/careers",
                                             "https://jobs.ashbyhq.com/gamma"], client=c)

    out = asyncio.run(go())
    assert out["https://acme.com/careers"]["final_url"] == "https://www.acme.com/careers/"
    assert len(out["https://acme.com/careers"]["boards"]) == 2
    assert out["https://beta.io/join"] == {"boards": [], "careers_links": ["https://beta.io/careers/jobs"]}
    assert out["https://gamma.ai/careers"] == {"error": "HTTP 403"}
    assert out["https://jobs.ashbyhq.com/gamma"]["boards"][0]["system"] == "ashby"
