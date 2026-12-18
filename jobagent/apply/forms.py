"""Application forms, read before any browser opens.

Each supported portal publishes the questions of its application form:

  Greenhouse  boards-api.greenhouse.io/v1/boards/<token>/jobs/<id>?questions=true
  Ashby       jobs.ashbyhq.com/api/non-user-graphql  (the query the apply page itself runs)
  Lever       jobs.lever.co/<site>/<id>/apply        (server-rendered HTML; custom questions
                                                      ride along as JSON in hidden inputs)

All three are read into the same list of `Field`s, so answering and checking don't care
which portal a job is on. Nothing here submits anything.
"""
from __future__ import annotations

import html
import json
import re
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from ..ats.base import html_to_text, request_json

# What kind of answer a field takes, across portals.
TEXT, LONG_TEXT, SELECT, MULTI, BOOLEAN, FILE, LOCATION = (
    "text", "long_text", "select", "multi_select", "boolean", "file", "location")


@dataclass
class Field:
    key: str                      # the portal's own field name or id: what the runner fills
    label: str
    kind: str = TEXT
    required: bool = False
    options: list[str] = field(default_factory=list)
    description: str = ""
    group: str = "application"    # application | eeo (voluntary self-identification)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Form:
    portal: str                   # greenhouse | ashby | lever
    apply_url: str
    fields: list[Field]
    captcha: bool = False         # the page carries a captcha (Lever: hCaptcha)


class FormError(Exception):
    """A form could not be read; the job goes to the by-hand list."""


# ---------------------------------------------------------------- where a job's form is

_GH_HOST = re.compile(r"(^|\.)greenhouse\.io$")


@dataclass(frozen=True)
class Target:
    portal: str
    board: str
    job_id: str


def locate(url: str, greenhouse_boards: dict[str, str] | None = None, company: str = "") -> Target | None:
    """The portal, board and job id behind a posting URL, or None if not supported.

    `greenhouse_boards` maps a company name (lower case) to its Greenhouse board token, for
    career pages on the employer's own domain that embed Greenhouse (…?gh_jid=123).
    """
    parts = urlsplit(url.strip())
    host = parts.netloc.lower().removeprefix("www.")
    segs = [s for s in parts.path.split("/") if s]
    query = parse_qs(parts.query)
    if _GH_HOST.search(host):
        if host.startswith("boards-api") and len(segs) >= 5 and segs[:2] == ["v1", "boards"]:
            return Target("greenhouse", segs[2], segs[4])
        if segs[:1] == ["embed"]:
            board, jid = (query.get("for") or [""])[0], (query.get("token") or [""])[0]
            return Target("greenhouse", board, jid) if board and jid else None
        if len(segs) >= 3 and segs[1] == "jobs" and segs[2].isdigit():
            return Target("greenhouse", segs[0], segs[2])
        return None
    if host == "jobs.ashbyhq.com" and len(segs) >= 2:
        return Target("ashby", segs[0], segs[1])
    if host in ("jobs.lever.co", "jobs.eu.lever.co") and len(segs) >= 2:
        return Target("lever", segs[0], segs[1])
    jid = (query.get("gh_jid") or [""])[0]
    if jid.isdigit() and greenhouse_boards and company.lower() in greenhouse_boards:
        return Target("greenhouse", greenhouse_boards[company.lower()], jid)
    return None


def apply_url(t: Target) -> str:
    if t.portal == "greenhouse":
        return f"https://job-boards.greenhouse.io/{t.board}/jobs/{t.job_id}"
    if t.portal == "ashby":
        return f"https://jobs.ashbyhq.com/{t.board}/{t.job_id}/application"
    return f"https://jobs.lever.co/{t.board}/{t.job_id}/apply"


# ---------------------------------------------------------------- Greenhouse

_GH_KINDS = {"input_text": TEXT, "textarea": LONG_TEXT, "input_file": FILE,
             "multi_value_single_select": SELECT, "multi_value_multi_select": MULTI}


def _gh_question(q: dict, group: str) -> list[Field]:
    out = []
    label = " ".join((q.get("label") or "").split())
    fields = q.get("fields") or []
    # "Resume/CV" comes as a file plus a paste-in textarea: the file is the answer.
    if any(f.get("type") == "input_file" for f in fields):
        fields = [f for f in fields if f.get("type") == "input_file"]
    for f in fields:
        kind = _GH_KINDS.get(f.get("type"))
        if kind is None:          # input_hidden (latitude/longitude) is filled by the page
            continue
        out.append(Field(key=f["name"], label=label, kind=kind, required=bool(q.get("required")),
                         options=[str(v.get("label", "")) for v in f.get("values") or []],
                         description=html_to_text(q.get("description")), group=group))
    return out


def parse_greenhouse(data: dict) -> list[Field]:
    out: list[Field] = []
    for q in data.get("questions") or []:
        out += _gh_question(q, "application")
    for q in data.get("location_questions") or []:
        for f in _gh_question(q, "application"):
            if f.key == "location":
                f.kind = LOCATION
            out.append(f)
    for block in data.get("compliance") or []:
        for q in block.get("questions") or []:
            out += _gh_question(q, "eeo")
    demo = data.get("demographic_questions") or {}
    for q in demo.get("questions") or [] if isinstance(demo, dict) else []:
        kind = MULTI if q.get("type") == "multi_value_multi_select" else SELECT
        out.append(Field(key=f"demographic_{q.get('id')}", label=" ".join((q.get("label") or "").split()),
                         kind=kind, required=bool(q.get("required")),
                         options=[str(a.get("label", "")) for a in q.get("answer_options") or []],
                         group="eeo"))
    return out


async def _greenhouse(client, t: Target) -> list[Field]:
    data = await request_json(client, "GET",
                              f"https://boards-api.greenhouse.io/v1/boards/{t.board}/jobs/{t.job_id}",
                              params={"questions": "true"})
    return parse_greenhouse(data)


# ---------------------------------------------------------------- Ashby

ASHBY_QUERY = (
    "query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) {"
    " jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName,"
    " jobPostingId: $jobPostingId) { id title applicationForm { ...FormRenderParts }"
    " surveyForms { ...FormRenderParts } } }"
    " fragment FormRenderParts on FormRender { id sections { title fieldEntries {"
    " ... on FormFieldEntry { id field isRequired descriptionHtml isHidden } } } }")

_ASHBY_KINDS = {"String": TEXT, "Email": TEXT, "Phone": TEXT, "Url": TEXT, "Number": TEXT,
                "Date": TEXT, "LongText": LONG_TEXT, "File": FILE, "Boolean": BOOLEAN,
                "ValueSelect": SELECT, "MultiValueSelect": MULTI, "Location": LOCATION}


def _ashby_form(form: dict | None, group: str) -> list[Field]:
    out = []
    for section in (form or {}).get("sections") or []:
        for entry in section.get("fieldEntries") or []:
            f = entry.get("field") or {}
            if entry.get("isHidden") or f.get("isDeactivated") or not f.get("path"):
                continue
            kind = _ASHBY_KINDS.get(f.get("type"), TEXT)
            options = [str(v.get("label", "")) for v in f.get("selectableValues") or []]
            if kind == BOOLEAN:
                options = ["Yes", "No"]
            out.append(Field(key=f["path"], label=" ".join((f.get("title") or "").split()), kind=kind,
                             required=bool(entry.get("isRequired")), options=options,
                             description=html_to_text(entry.get("descriptionHtml")), group=group))
    return out


def parse_ashby(data: dict) -> list[Field]:
    posting = ((data or {}).get("data") or {}).get("jobPosting")
    if not posting:
        raise FormError("Ashby returned no job posting (closed or unlisted)")
    out = _ashby_form(posting.get("applicationForm"), "application")
    for survey in posting.get("surveyForms") or []:
        out += _ashby_form(survey, "eeo")
    return out


async def _ashby(client, t: Target) -> list[Field]:
    data = await request_json(client, "POST", "https://jobs.ashbyhq.com/api/non-user-graphql",
                              params={"op": "ApiJobPosting"},
                              json={"operationName": "ApiJobPosting", "query": ASHBY_QUERY,
                                    "variables": {"organizationHostedJobsPageName": t.board,
                                                  "jobPostingId": t.job_id}})
    return parse_ashby(data)


# ---------------------------------------------------------------- Lever

# The fixed part of every Lever form: field name -> label.
_LEVER_STANDARD = {"resume": "Resume/CV", "name": "Full name", "email": "Email", "phone": "Phone",
                   "location": "Current location", "org": "Current company"}
_LEVER_CUSTOM_KINDS = {"text": TEXT, "textarea": LONG_TEXT, "dropdown": SELECT,
                       "multiple-choice": SELECT, "multiple-select": MULTI, "file-upload": FILE}
_TEMPLATE = re.compile(r"^(cards|surveysResponses)\[([^\]]+)\]\[baseTemplate\]$")


class _LeverPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.inputs: list[dict] = []       # every input/select/textarea, in page order
        self.selects: dict[str, list[str]] = {}
        self._select: str | None = None
        self._option = False
        self.captcha = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "captcha" in (a.get("class") or "") or "captcha" in (a.get("name") or "") \
                or "captcha" in (a.get("src") or ""):
            self.captcha = True
        if tag in ("input", "textarea", "select"):
            a["_tag"] = tag
            self.inputs.append(a)
            if tag == "select":
                self._select = a.get("name") or ""
                self.selects[self._select] = []
        elif tag == "option" and self._select is not None:
            self._option = True
            self.selects[self._select].append("")

    def handle_endtag(self, tag):
        if tag == "select":
            self._select = None
        elif tag == "option":
            self._option = False

    def handle_data(self, data):
        if self._option and self._select is not None:
            self.selects[self._select][-1] += data


def parse_lever(page: str) -> tuple[list[Field], bool]:
    p = _LeverPage()
    p.feed(page)
    names = {a.get("name") for a in p.inputs}
    out: list[Field] = []
    for a in p.inputs:
        name = a.get("name") or ""
        if name in _LEVER_STANDARD:
            out.append(Field(key=name, label=_LEVER_STANDARD[name],
                             kind=FILE if name == "resume" else (LOCATION if name == "location" else TEXT),
                             required="required" in a or name in ("resume", "name", "email")))
        elif name.startswith("urls[") and name.endswith("]"):
            site = name[5:-1]
            out.append(Field(key=name, label=f"{site} URL", required="required" in a))
        elif name.startswith("eeo[") and a["_tag"] == "select":
            opts = [o.strip() for o in p.selects.get(name, []) if o.strip() and not o.strip().startswith("Select")]
            out.append(Field(key=name, label=name[4:-1].capitalize(), kind=SELECT, options=opts, group="eeo"))
        elif (m := _TEMPLATE.match(name)):
            kind_of_block, block = m.group(1), m.group(2)
            try:
                template = json.loads(html.unescape(a.get("value") or ""))
            except ValueError:
                raise FormError(f"Lever question block {block} is not readable") from None
            for i, q in enumerate(template.get("fields") or []):
                key = (f"cards[{block}][field{i}]" if kind_of_block == "cards"
                       else f"surveysResponses[{block}][responses][field{i}]")
                if kind_of_block == "cards" and key not in names:
                    continue
                out.append(Field(key=key, label=" ".join((q.get("text") or "").split()),
                                 kind=_LEVER_CUSTOM_KINDS.get(q.get("type"), TEXT),
                                 required=bool(q.get("required")),
                                 options=[str(o.get("text", "")) for o in q.get("options") or []],
                                 description=q.get("description") or "",
                                 group="application" if kind_of_block == "cards" else "eeo"))
    if not out:
        raise FormError("no application form on the Lever page (closed posting?)")
    return out, p.captcha


async def _lever(client, t: Target) -> tuple[list[Field], bool]:
    resp = await client.get(apply_url(t), follow_redirects=True)
    if resp.status_code != 200:
        raise FormError(f"Lever apply page answered HTTP {resp.status_code}")
    return parse_lever(resp.text)


# ---------------------------------------------------------------- entry point

async def read_form(client, t: Target) -> Form:
    try:
        if t.portal == "greenhouse":
            return Form("greenhouse", apply_url(t), await _greenhouse(client, t))
        if t.portal == "ashby":
            return Form("ashby", apply_url(t), await _ashby(client, t))
        if t.portal == "lever":
            fields, captcha = await _lever(client, t)
            return Form("lever", apply_url(t), fields, captcha=captcha)
    except FormError:
        raise
    except Exception as e:  # board errors, HTTP errors, unexpected JSON
        raise FormError(f"{t.portal} form could not be read: {e}") from None
    raise FormError(f"unsupported portal {t.portal}")
