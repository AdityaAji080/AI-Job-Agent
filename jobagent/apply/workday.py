"""Workday applications, which need an account at each employer and show their questions
only to a signed-in applicant, one page at a time.

So a Workday job takes two runs of the runner on your PC:

  1. read   The runner signs in (creating the account the first time, with your email and
            the one Workday password kept on your PC), walks the application's pages and
            saves every question it finds to data/forms/<job id>.json. Pages are filled
            only with facts from the answer bank (name, address, phone, your CV), so that
            Next takes it to the following page; nothing is ever submitted in this run.
            The next packet update (`apply prepare`) turns the saved questions into a
            normal packet for you to approve on the tracker page.
  2. apply  Once approved, the runner fills every page from the packet, reads each field
            back and, with --submit, presses Submit on the Review page.

A page with a question the packet doesn't know stops the job: the question is added to
the saved form and the packet is rebuilt for you to approve again. A captcha, an email
the site wants verified, or a password the site won't take stops it too, and in a
visible browser the window is left open for you. The runner never tries to get past a
captcha: a site that shows one goes to your by-hand list.

The password: `python -m jobagent.apply workday-password` saves it in the Windows
Credential Manager (through the keyring package), or set JOBAGENT_WORKDAY_PASSWORD. It
is never written to the data repo. data/workday_accounts.json records only which
employers have an account, and when it was made.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .. import config
from .forms import FILE, SELECT, TEXT, Field, Form

PORTAL = "workday"
KEYRING_SERVICE = "job-agent-workday"
PASSWORD_ENV = "JOBAGENT_WORKDAY_PASSWORD"

# Terms and consent boxes: the read run leaves them for you to approve on the packet
CONSENT = re.compile(r"\bconsent\b|terms and conditions|\bi (agree|accept|acknowledge)\b|privacy (policy|statement|notice)", re.I)
NOT_READ = "Workday: the runner reads this form on your PC first (at the next Apply now); the questions then come here for you to approve"
READ_NOTE = "Workday: questions read on your PC; this packet is rebuilt with them at the next packet update"
NEW_QUESTIONS = "Workday showed questions this packet doesn't have: they were saved, and the packet is rebuilt for you to approve again"

_HOST = re.compile(r"^[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com$")


def is_workday(url: str) -> bool:
    return bool(_HOST.match(urlsplit(url.strip()).netloc.lower()))


def job_url(url: str) -> str:
    """The job's own page (an /apply/... address taken back to the posting)."""
    u = url.strip()
    return re.sub(r"/apply(/[^?#]*)?(?=$|[?#])", "", u)


def host(url: str) -> str:
    return urlsplit(url.strip()).netloc.lower()


# ---------------------------------------------------------------- files

def forms_dir() -> Path:
    return config.DATA_DIR / "forms"


def form_path(job_id: str) -> Path:
    return forms_dir() / f"{job_id}.json"


def accounts_path() -> Path:
    return config.DATA_DIR / "workday_accounts.json"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_saved(job_id: str) -> dict | None:
    try:
        return json.loads(form_path(job_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_form(job_id: str, url: str) -> Form | None:
    """The questions the runner saved for this job, as a Form; None until it has read them."""
    saved = load_saved(job_id)
    if not saved or not saved.get("fields"):
        return None
    fields = []
    for f in saved["fields"]:
        fields.append(Field(key=f["key"], label=f.get("label", ""), kind=f.get("kind", TEXT),
                            required=bool(f.get("required")), options=list(f.get("options") or []),
                            description=f.get("step", ""), group=f.get("group", "application")))
    return Form(PORTAL, job_url(url), fields)


def prefilled(job_id: str) -> dict[str, str | list[str]]:
    """What Workday itself had put in each field when the runner read it (from your CV or
    your account), by field key."""
    saved = load_saved(job_id) or {}
    return {f["key"]: f["value"] for f in saved.get("fields") or [] if f.get("value") not in (None, "", [])}


def save_read(job_id: str, url: str, fields: list[dict], steps: list[str], complete: bool) -> Path:
    """Merge newly seen questions into the saved form: questions seen before keep their
    place, new ones are added, and read_at changes only when something new was seen."""
    old = load_saved(job_id) or {}
    by_key = {f["key"]: f for f in old.get("fields") or []}
    new = False
    for f in fields:
        keep = {k: f.get(k) for k in ("key", "label", "kind", "required", "options", "step", "group", "value", "control")}
        if f["key"] not in by_key:
            new = True
        elif any(by_key[f["key"]].get(k) != keep.get(k) for k in ("kind", "required", "options")):
            new = True
        by_key[f["key"]] = keep
    out = {"portal": PORTAL, "url": job_url(url), "steps": list(dict.fromkeys((old.get("steps") or []) + steps)),
           "complete": bool(complete or old.get("complete")),
           "read_at": now() if new or not old else old.get("read_at", now()),
           "fields": list(by_key.values())}
    path = form_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def accounts() -> dict:
    try:
        return json.loads(accounts_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def note_account(site: str, **kw) -> None:
    acc = accounts()
    entry = acc.setdefault(site, {})
    entry.update(kw)
    accounts_path().parent.mkdir(parents=True, exist_ok=True)
    accounts_path().write_text(json.dumps(acc, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def pending_verify_link(site: str) -> str:
    """The activation link the sync task found in Gmail for this site, not yet opened."""
    from ..tracker import verify_links_path
    try:
        entry = json.loads(verify_links_path().read_text(encoding="utf-8")).get(site) or {}
    except (OSError, ValueError):
        return ""
    from ..tracker import fresh_link
    if entry.get("used") or accounts().get(site, {}).get("verified") or not fresh_link(entry.get("date", "")):
        return ""
    return entry.get("url", "")


def mark_verify_link_used(site: str) -> None:
    from ..tracker import verify_links_path
    path = verify_links_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if site in data:
        data[site]["used"] = now()
        path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- the password

def password(email: str) -> str | None:
    v = os.environ.get(PASSWORD_ENV)
    if v:
        return v
    try:
        import keyring
        return keyring.get_password(KEYRING_SERVICE, email)
    except Exception:  # noqa: BLE001  (no keyring package, or no backend)
        return None


PASSWORD_RULES = ("at least 8 characters, with an uppercase letter, a lowercase letter, "
                  "a number and a special character")


def strong_enough(pw: str) -> bool:
    return (len(pw) >= 8 and re.search(r"[A-Z]", pw) and re.search(r"[a-z]", pw)
            and re.search(r"\d", pw) and re.search(r"[^A-Za-z0-9]", pw)) is not None


def save_password(email: str) -> None:
    """Ask for the Workday password twice and keep it in the system's credential store."""
    import getpass

    import keyring
    print(f"The Workday password for {email}, used at every employer.\n"
          f"Workday asks for {PASSWORD_RULES}. If you already have Workday accounts, use the same password.")
    while True:
        a = getpass.getpass("Password: ")
        if not strong_enough(a):
            print("That doesn't meet Workday's rules; try again.")
            continue
        if getpass.getpass("Again: ") != a:
            print("They don't match; try again.")
            continue
        break
    keyring.set_password(KEYRING_SERVICE, email, a)
    print("Saved in this PC's credential store.")


# ---------------------------------------------------------------- answers for Workday's own wording

def phone_parts(number: str) -> tuple[str, str]:
    """("+1", "5550100100") from "+1 555-010-0100"."""
    m = re.match(r"\s*(\+\d{1,3})[\s-]*(.*)", str(number))
    if not m:
        return "", re.sub(r"\D", "", str(number))
    return m.group(1), re.sub(r"\D", "", m.group(2))


PHONE_CODE = re.compile(r"country\s*(/\s*(region|territory)\s*)?phone code", re.I)   # "Country / Region Phone Code"
COUNTRY_BY_CODE = {"+1": "Canada", "+65": "Singapore", "+91": "India", "+44": "United Kingdom"}


def page_value(label: str, value, labels_on_page: list[str]):
    """What to put in a Workday field for an answer: the phone number without its country
    code where the page asks for the code separately."""
    if re.search(r"phone number", label, re.I) and any(PHONE_CODE.search(x) for x in labels_on_page):
        return phone_parts(str(value))[1] or value
    return value


CLEAR_NOTE = "left empty: Workday filled it from your CV, and your profile has none"

_PREVIOUS = re.compile(r"(have|did) you (ever )?(previously )?work(ed)? (for|at)|previous(ly)? work|worked .{0,60}before|"
                       r"current or former (employee|worker)|previous(ly)? employed", re.I)


def _company_words(name: str) -> set[str]:
    legal = {"inc", "ltd", "limited", "llc", "plc", "pte", "corp", "corporation", "co", "group", "financial", "the"}
    return {w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in legal}


def linkedin_url(v: str) -> str:
    """https://www.linkedin.com/in/<handle>, the form Workday's LinkedIn box accepts."""
    m = re.search(r"linkedin\.com/(in|pub)/([^/?#\s]+)", str(v), re.I)
    if m:
        return f"https://www.linkedin.com/in/{m.group(2)}"
    return str(v).strip()


DEGREES = [(r"doctor|ph\.?d", r"doctor"), (r"master|m\.?sc|mba|meng", r"master"),
           (r"bachelor|b\.?sc|b\.?eng|undergrad", r"bachelor"), (r"associate|college diploma", r"associate")]


MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}


def cv_dates(text: str) -> tuple[str, str, bool]:
    """("04/2022", "05/2024", False) from "April 2022 – May 2024"; the last item is True
    for a job still held ("... – Present")."""
    found = re.findall(r"([A-Za-z]{3,})\.?\s+(\d{4})|(\b\d{4}\b)", str(text))
    out = []
    for mon, year, bare in found:
        if mon and mon[:3].lower() in MONTHS:
            out.append(f"{MONTHS[mon[:3].lower()]:02d}/{year}")
        elif bare:
            out.append(f"01/{bare}")
    current = bool(re.search(r"present|current|now", str(text), re.I))
    return (out[0] if out else "", out[1] if len(out) > 1 and not current else "", current)


def _field_id(f: Field) -> tuple[str, int]:
    """("jobTitle", 1) for "My Experience|jobTitle#2": Workday's field id and the block's place."""
    tail = f.key.split("|", 1)[1] if "|" in f.key else f.key
    name, _, n = tail.partition("#")
    return name, (int(n) - 1 if n.isdigit() else 0)


def experience_answer(f: Field, ctx: dict, had: dict, suffix: str, now):
    """My Experience. Work history and education come from the CV source and answer bank,
    block by block in the CV's order (Workday's own reading of the CV mixes sections
    together); anything else keeps what Workday filled in."""
    from .answers import BANK, CV, FILE_SRC, SKIP, Answer, Missing, _bank
    if f.kind == FILE:
        # the CV ("Upload a file (5MB max)" on a site without an Autofill with Resume page)
        if re.search(r"cover", f.label, re.I):
            return None         # the bank's rule
        return Answer(ctx["cv"], FILE_SRC) if ctx.get("cv") else None
    name, i = _field_id(f)
    keep = Answer(now, "page", note="as Workday filled it in from your CV") if now not in (None, "", []) else None
    jobs = list((ctx.get("source") or {}).get("experience") or [])
    schools = list(_bank(ctx["bank"], "education", "schools") or [])
    job = jobs[i] if i < len(jobs) else None
    sch = schools[i] if i < len(schools) else None
    first = lambda v: (v[0] if isinstance(v, list) and v else v) or ""  # noqa: E731
    if job and name in ("jobTitle", "companyName", "location", "startDate", "endDate", "currentlyWorkHere", "roleDescription"):
        start, end, current = cv_dates(job.get("dates", ""))
        value = {"jobTitle": job.get("title"), "companyName": job.get("org"), "location": job.get("location"),
                 "startDate": start, "endDate": "" if current else end,
                 "currentlyWorkHere": "Yes" if current else "",
                 "roleDescription": "\n".join(f"- {b.get('text', '')}" for b in job.get("bullets") or [] if b.get("text"))}[name]
        if value:
            return Answer(value, CV)
        return Answer("", SKIP) if not f.required else Missing("not in your CV source")
    if sch and name in ("schoolName", "degree", "fieldOfStudy", "firstYearAttended", "lastYearAttended"):
        if name == "degree":
            words = sch.get("degree") or []
            words = words if isinstance(words, list) else [words]
            clean = [re.sub(r"\(\s*[^()]*years?\s*\)|[()]", " ", o).strip() for o in f.options]
            for w in words:
                for rx, opt_rx in DEGREES:
                    if re.search(rx, str(w), re.I):
                        hit = [o for o, c in zip(f.options, clean, strict=True) if re.search(opt_rx, c, re.I)]
                        if hit:
                            return Answer(hit[0], BANK)
            return Missing("no degree option matches the answer bank")
        value = {"schoolName": first(sch.get("school")), "fieldOfStudy": first(sch.get("discipline")),
                 "firstYearAttended": sch.get("start_year"), "lastYearAttended": sch.get("end_year")}[name]
        if value not in (None, ""):
            return Answer(str(value), BANK)
        return Answer("", SKIP) if not f.required else Missing("not in the answer bank's education")
    if keep:
        return keep
    if f.required:
        return Missing("Workday left this empty after reading your CV")
    return Answer("", SKIP, note="left as Workday has it")


def workday_answer(f: Field, ctx: dict):
    """Answers for questions every Workday form asks in its own words (None: not one of them)."""
    from .answers import BANK, CV, SKIP, Answer, _bank, _by_market
    from .runner import best_option

    label = f.label

    def option(*patterns):
        for rx in patterns:
            hit = [o for o in f.options if re.search(rx, o, re.I)]
            if hit:
                return hit[0]
        return None

    step = f.description.lower()
    had = ctx.get("had") or {}
    suffix = "#" + f.key.rsplit("#", 1)[1] if "#" in f.key else ""
    now = had.get(f.key)

    if re.search(r"linked ?in", label, re.I):
        v = linkedin_url(_bank(ctx["bank"], "links", "linkedin") or (ctx.get("source") or {}).get("contact", {}).get("linkedin") or "")
        return Answer(v, CV) if v else None
    if step.startswith("my experience"):
        return experience_answer(f, ctx, had, suffix, now)

    if re.search(r"phone device type", label, re.I):
        v = option(r"mobile|cell", r"personal.*primary", r"personal", r"home") if f.options else "Mobile"
        return Answer(v, BANK, note="Workday's phone type") if v else None
    if PHONE_CODE.search(label):
        phones = _bank(ctx["bank"], "phone") or {}
        number = phones.get(ctx.get("market")) or phones.get("default") or ""
        country = COUNTRY_BY_CODE.get(phone_parts(number)[0])
        return Answer(country, BANK) if country else None
    if re.search(r"\bextension\b|^ext\.?$", label, re.I):
        return Answer("", SKIP, note="no extension")
    if re.search(r"middle name", label, re.I):
        middle = _bank(ctx["bank"], "name", "middle")
        return Answer(middle, BANK) if middle else Answer("", BANK, note=CLEAR_NOTE)
    if re.search(r"^local (given|family|first|last)", label, re.I):
        return Answer("", SKIP)
    if re.fullmatch(r"\s*country(\s*/\s*(territory|region))?\s*", label, re.I) and f.description.lower().startswith("my information"):
        country = _by_market(_bank(ctx["bank"], "location", "country"), ctx.get("market", ""))
        return Answer(country, BANK) if country else None
    if re.search(r"how did you (hear|find)", label, re.I) and f.options:
        # Workday lists sources as "Category: Item" ("Career Site: Acme Careers (Canada)")
        heard = str(_bank(ctx["bank"], "how_heard") or "")
        i = best_option(f.options, heard, SELECT) if heard else None
        if i is not None:
            return Answer(f.options[i], BANK)
        if re.search(r"career|company|website", heard, re.I):
            market = ctx.get("market", "")
            v = (option(rf"career site.*{re.escape(market)}") if market else None) or \
                option(r"^career site", r"\bcareer ?site\b|\bcareers? (web ?site|page|portal)\b|company (web ?site|careers)|corporate (web ?site|careers)")
            return Answer(v, BANK, note=f"your answer bank: {heard}") if v else None
        return None
    if re.search(r"how did you (hear|find)", label, re.I) and not f.options:
        # a search box (Workday's "prompt"), its list not read: search it for the bank's kind of
        # source; the first result starting with the word is picked ("Career Site: Acme Careers")
        heard = str(_bank(ctx["bank"], "how_heard") or "")
        if re.search(r"career|company|website", heard, re.I):
            return Answer("Career", BANK, review=True, note=f"your answer bank: {heard}; the site's own careers entry")
        return None
    if _PREVIOUS.search(label):
        mine = _company_words(ctx.get("company", ""))
        orgs = [_company_words(e.get("org") or e.get("employer") or "") for e in (ctx.get("source") or {}).get("experience") or []]
        past = bool(mine) and any(o and (o <= mine or mine <= o) for o in orgs)
        v = "Yes" if past else "No"
        if f.options:
            v = option(rf"^{v}\b") or (option(r"\bnever\b|\bnot\b|\bno\b") if not past else None)
        return Answer(v, CV, review=True, note="from the employers in your CV") if v else None
    return None


# ---------------------------------------------------------------- the browser

# Reads every question on the current page. Each question sits in a block whose
# data-automation-id starts with "formField-"; the block is tagged with data-ja-key so
# the runner can find it again. Workday's hidden "beecatcher" box is not a question and
# is never touched.
READ_JS = r"""
() => {
  const vis = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const step = (() => {
    const s = document.querySelector('[data-automation-id=progressBarActiveStep]');
    if (!s) return '';
    const labels = Array.from(s.querySelectorAll('label')).map(txt).filter(t => !/^current step/i.test(t));
    return labels.length ? labels[labels.length - 1] : txt(s).replace(/^current step \d+ of \d+/i, '').trim();
  })();
  const blocks = Array.from(document.querySelectorAll('[data-automation-id^="formField-"]'))
    .filter(b => vis(b) && !b.querySelector('[data-automation-id^="formField-"]'))
    .filter(b => !b.querySelector('[data-automation-id=beecatcher], [data-automation-id=createAccountCheckbox]'))
    .filter(b => !b.closest('[data-automation-id=signInFormo], [data-automation-id=signInContent]'));
  const seen = {};
  const out = [];
  for (const b of blocks) {
    const lab = b.querySelector('legend, label');
    let label = txt(lab).replace(/\s*\*\s*$/, '').trim();
    const inputs = Array.from(b.querySelectorAll('input, textarea, button[aria-haspopup=listbox]')).filter(i => i.type !== 'hidden');
    if (!label && inputs[0]) label = (inputs[0].getAttribute('aria-label') || '').trim();
    if (!label) continue;
    const required = /\*/.test(txt(lab)) || !!b.querySelector('[aria-required=true], [required]');
    let control = 'text', kind = 'text', value = '', options = [];
    const file = b.querySelector('input[type=file]');
    const listbox = b.querySelector('button[aria-haspopup=listbox]');
    const prompt = b.querySelector('[data-automation-id=multiselectInputContainer], [data-uxi-widget-type=selectinput], input[data-automation-id=searchBox]');
    const radios = Array.from(b.querySelectorAll('input[type=radio]'));
    const boxes = Array.from(b.querySelectorAll('input[type=checkbox]'));
    const dates = b.querySelectorAll('[data-automation-id^=dateSection][data-automation-id$=-input], input[data-automation-id^=dateSection]');
    // an option's own label (the last one naming it: the question's label can name it too)
    const optLabel = i => (txt((i.labels && i.labels[i.labels.length - 1]) || i.closest('label'))
                           || i.getAttribute('aria-label') || i.value || '').replace(/\s*\*\s*$/, '');
    if (file) {
      control = 'file'; kind = 'file';
      value = Array.from(b.querySelectorAll('[data-automation-id=file-upload-item-name], [data-automation-id$=fileName]')).map(txt).join(', ');
    } else if (listbox) {
      control = 'listbox'; kind = 'select';
      value = txt(listbox); if (/^select one$/i.test(value)) value = '';
    } else if (prompt) {
      control = 'prompt'; kind = 'text';   // a search box: the answer is typed, then its option picked
      const chosen = Array.from(new Set(Array.from(b.querySelectorAll('[data-automation-id=selectedItem], [data-automation-id=selectedItemList] li')).map(txt).filter(Boolean)));
      value = chosen.length > 1 ? chosen : (chosen[0] || '');
    } else if (radios.length) {
      control = 'radio'; kind = 'select';
      options = radios.map(optLabel);
      const on = radios.find(r => r.checked); value = on ? optLabel(on) : '';
    } else if (boxes.length > 1) {
      control = 'checkboxes'; kind = 'multi_select';
      options = boxes.map(optLabel);
      value = boxes.filter(x => x.checked).map(optLabel);
    } else if (boxes.length === 1) {
      control = 'checkbox'; kind = 'boolean'; options = ['Yes', 'No'];
      value = boxes[0].checked ? 'Yes' : '';
      const own = optLabel(boxes[0]);
      if (own && own !== label && own.length > label.length) label = own;
    } else if (dates.length) {
      control = 'date'; kind = 'text';
      value = Array.from(dates).map(d => d.value).filter(Boolean).join('/');
    } else if (b.querySelector('textarea')) {
      control = 'textarea'; kind = 'long_text'; value = b.querySelector('textarea').value;
    } else {
      const i = b.querySelector('input:not([type=hidden])');
      if (!i) continue;
      value = i.value;
    }
    // keyed by Workday's own field id where it has one: labels change with the country
    // ("Given Name(s)" for India, "First Name" for Canada)
    const aid = (b.getAttribute('data-automation-id') || '').replace(/^formField-/, '');
    let key = step + '|' + (aid || label);
    seen[key] = (seen[key] || 0) + 1;
    if (seen[key] > 1) key += '#' + seen[key];
    b.setAttribute('data-ja-key', key);
    out.push({key, label, kind, control, required, options, value, step,
              aid: b.getAttribute('data-automation-id')});
  }
  return {step, fields: out};
}
"""

NEXT_BUTTONS = ("[data-automation-id=pageFooterNextButton]", "[data-automation-id=bottom-navigation-next-button]",
                "button:has-text('Save and Continue')", "button:has-text('Next')")
# Errors stop a page; Workday's "Alert" boxes (inputAlert: "verify the capitalisation") are
# warnings it lets you past, so they never count.
ERRORS = "[data-automation-id=errorBanner], [data-automation-id=errorMessage]"
ERRORS_JS = r"""
() => {
  const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const els = Array.from(document.querySelectorAll('[data-automation-id*="error" i], [role=alert]'))
    .filter(e => vis(e) && !e.closest('[data-automation-id=inputAlert], [data-automation-id=alertHeading]'));
  const texts = els.map(e => (e.innerText || '').replace(/\s+/g, ' ').trim())
    .filter(t => t && !/^alerts?\b/i.test(t) && !/^errors? found$/i.test(t) && !/successfully uploaded|upload (complete|successful)/i.test(t));
  // the innermost wording of each message, once
  return Array.from(new Set(texts)).filter(t => !texts.some(o => o !== t && t.includes(o)));
}
"""
VERIFY_EMAIL = re.compile(r"verify your (email|account)|verification (email|link)|check your (email|inbox)|"
                          r"activate your account|account (is )?not (yet )?(verified|activated)", re.I)
BAD_LOGIN = re.compile(r"wrong email address or password|invalid (email|user ?name|credentials)|"
                       r"incorrect (email|password)|password is incorrect|account (is )?locked", re.I)
ACCOUNT_EXISTS = re.compile(r"already (exists|in use|registered)|an account .{0,30}already", re.I)
SIGN_IN_STEP = re.compile(r"sign ?in|create account", re.I)
REVIEW_STEP = re.compile(r"^\s*review\s*$", re.I)


class Workday:
    """One Workday application in a Playwright page."""

    def __init__(self, page, log=print):
        self.page = page
        self.log = log

    # ------------------------------------------------------------ clicking

    def click(self, loc) -> None:
        """Workday covers many buttons with its own "click_filter" layer, which is the part
        that takes the click: click that when it's there."""
        flt = loc.locator("xpath=preceding-sibling::*[@data-automation-id='click_filter'][1]")
        if flt.count() and flt.first.is_visible():
            flt.first.click()
            return
        loc.click()

    def by_aid(self, aid: str):
        return self.page.locator(f"[data-automation-id={_q(aid)}]")

    def visible(self, aid: str) -> bool:
        loc = self.by_aid(aid)
        try:
            return loc.count() > 0 and loc.first.is_visible()
        except Exception:  # noqa: BLE001
            return False

    def body(self) -> str:
        try:
            return self.page.inner_text("body")
        except Exception:  # noqa: BLE001
            return ""

    def settle(self, ms: int = 1500) -> None:
        try:
            self.page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:  # noqa: BLE001
            pass
        self.page.wait_for_timeout(ms)

    # ------------------------------------------------------------ getting to the form

    def open(self, url: str) -> str:
        """The job page, then Apply, then "Autofill with Resume" (Workday reads your CV into
        the experience page), else "Apply Manually". "" once the sign-in or first page shows,
        else what was showing instead."""
        page = self.page
        try:
            resp = page.goto(job_url(url), wait_until="domcontentloaded", timeout=45000)
        except Exception as e:  # noqa: BLE001
            return f"the job page didn't load ({type(e).__name__}: {str(e).splitlines()[0][:120]})"
        self.settle()
        if resp is not None and (resp.status == 429 or self.BLOCKED.search(self.page.title() or "")):
            # the site's bot check or rate limit: never worked around, so you apply by hand
            # or the next run tries again
            return f"blocked by the site's security check (HTTP {resp.status}): apply by hand, or let a later run try"
        if resp is not None and resp.status >= 400:
            return f"the job page answered HTTP {resp.status}" + self._why()
        if self.visible("legalNoticeAcceptButton"):
            self.click(self.by_aid("legalNoticeAcceptButton"))
        apply = self.by_aid("adventureButton")
        if not apply.count():
            # Workday draws the posting after the page loads: give it a moment more
            self.page.wait_for_timeout(5000)
        if not apply.count():
            return "no Apply button on the job page" + self._why()
        self.click(apply.first)
        self.page.wait_for_timeout(2500)
        for choice in ("autofillWithResume", "applyManually", "useMyLastApplication"):
            if self.visible(choice):
                self.click(self.by_aid(choice).first)
                break
        self.settle(2500)
        if self.signed_out() or self.step() != "":
            return ""
        return "after Apply, neither the sign-in nor the form showed" + self._why()

    BLOCKED = re.compile(r"^just a moment|security check|attention required|access denied", re.I)
    CLOSED = re.compile(r"no longer (available|accepting|exists)|position (has been )?(filled|closed)|"
                        r"job (posting )?(is )?(closed|expired|not found)|page (you are looking for )?(isn't|is not|doesn't|does not) exist", re.I)
    DOWN = re.compile(r"maintenance|temporarily unavailable|service unavailable|something went wrong|"
                      r"try again later|bad gateway|gateway time-?out|we'?re sorry", re.I)

    def _why(self) -> str:
        """A short note on what the page says: closed posting, outage, or its heading."""
        text = " ".join(self.body().split())
        if self.CLOSED.search(text):
            return " - the posting looks closed: " + self.CLOSED.search(text).group(0)
        if self.DOWN.search(text):
            return " - the site looks down: " + self.DOWN.search(text).group(0)
        try:
            title = self.page.title().strip()
        except Exception:  # noqa: BLE001
            title = ""
        return f" - page title: {title[:80]!r}" if title else " - the page was blank"

    def signed_out(self) -> bool:
        return any(self.visible(a) for a in ("createAccountSubmitButton", "signInSubmitButton"))

    def in_form(self) -> bool:
        """Past sign-in: a page of the application shows (the sign-in form can vanish for a
        moment while Workday redraws it, which isn't being signed in)."""
        if self.signed_out() or self.email_choice() is not None:
            return False
        step = self.step()
        if SIGN_IN_STEP.search(step):
            return False
        return self.loading() or step != "" or self.upload_page()

    def email_choice(self):
        """Some sites' sign-in page first offers Apple, Google or "Sign in with
        email". The runner always takes email."""
        for sel in ("[data-automation-id=SignInWithEmailButton]", "button:has-text('Sign in with email')",
                    "[role=button]:has-text('Sign in with email')"):
            loc = self.page.locator(sel)
            try:
                if loc.count() and loc.first.is_visible():
                    return loc.first
            except Exception:  # noqa: BLE001
                pass
        return None

    def after_sign_in(self, seconds: int = 25) -> str:
        """What pressing Sign In / Create Account led to: "in", "captcha", "verify", "bad",
        "exists", or "out" (still the sign-in form)."""
        from .runner import CAPTCHA_FRAMES
        deadline = time.time() + seconds
        while True:
            text = self.body()
            if self.page.locator(CAPTCHA_FRAMES).count() and self.page.locator(CAPTCHA_FRAMES).first.is_visible():
                return "captcha"
            if VERIFY_EMAIL.search(text):
                return "verify"
            if BAD_LOGIN.search(text):
                return "bad"
            if ACCOUNT_EXISTS.search(text):
                return "exists"
            if self.in_form():
                return "in"
            if time.time() > deadline:
                return "out"
            self.page.wait_for_timeout(700)

    def step(self) -> str:
        try:
            return self.page.evaluate(READ_JS)["step"]
        except Exception:  # noqa: BLE001
            return ""

    def sign_in(self, email: str, pw: str, site: str) -> str:
        """"ok", or why not: "captcha", "verify_email", "bad_password" or "error: ..."."""
        from .runner import CAPTCHA_FRAMES
        known = accounts().get(site, {}).get("created_at")
        # wait for the sign-in form or the application to show
        deadline = time.time() + 20
        while time.time() < deadline and not self.signed_out() and not self.in_form() and self.email_choice() is None:
            self.page.wait_for_timeout(700)
        for attempt in range(3):
            pick = self.email_choice()
            if pick is not None:
                self.click(pick)
                self.settle(1500)
            if self.in_form():
                return "ok"
            if self.page.locator(CAPTCHA_FRAMES).count() and self.page.locator(CAPTCHA_FRAMES).first.is_visible():
                return "captcha"
            creating = self.visible("createAccountSubmitButton")
            if creating and (known or attempt > 0):
                self.click(self.by_aid("signInLink").first)
                self.page.wait_for_timeout(1500)
                creating = False
            elif not creating and not known and attempt == 0 and self.visible("createAccountLink"):
                self.click(self.by_aid("createAccountLink").first)
                self.page.wait_for_timeout(1500)
                creating = True
            self.by_aid("email").first.fill(email)
            self.by_aid("password").first.fill(pw)
            if creating:
                self.by_aid("verifyPassword").first.fill(pw)
                box = self.by_aid("createAccountCheckbox")
                if box.count() and not box.first.is_checked():
                    box.first.check(force=True)
                self.click(self.by_aid("createAccountSubmitButton").first)
            else:
                self.click(self.by_aid("signInSubmitButton").first)
            self.settle(2000)
            got = self.after_sign_in()
            if got == "exists" and creating:
                known = True        # made earlier, by hand: sign in instead
                continue
            if got == "captcha":
                return "captcha"
            if got == "verify":
                note_account(site, created_at=accounts().get(site, {}).get("created_at") or now(), verified=False)
                return "verify_email"
            if got == "bad":
                return "bad_password"
            if got == "in":
                if creating:
                    note_account(site, created_at=now(), verified=True)
                elif not accounts().get(site, {}).get("verified"):
                    note_account(site, created_at=accounts().get(site, {}).get("created_at") or now(), verified=True)
                self.settle()
                return "ok"
            errs = self.errors()
            if errs:
                return "error: " + "; ".join(errs)[:200]
        return "error: still on the sign-in page"

    # ------------------------------------------------------------ the pages

    def read(self) -> tuple[str, list[dict]]:
        got = self.page.evaluate(READ_JS)
        return got["step"], got["fields"]

    def block(self, key: str):
        loc = self.page.locator(f"[data-ja-key={_q(key)}]").first
        if not loc.count():
            self.page.evaluate(READ_JS)     # the page redrew its blocks: tag them again
            loc = self.page.locator(f"[data-ja-key={_q(key)}]").first
        return loc

    def options(self) -> list:
        # not the chosen item of a search box (some sites' Country Phone Code shows its choice as a
        # role=option chip holding a promptOption): it is always there, and isn't a list
        loc = self.page.locator("[data-automation-id=promptOption]:not([data-automation-id=selectedItem] *), "
                                "[role=option]:not([data-automation-id=selectedItem]):not([data-automation-id=selectedItem] *)")
        return loc.locator("visible=true")

    def current(self, key: str):
        """A field's value as the page shows it now (an earlier answer can change it:
        Country Phone Code follows Country)."""
        try:
            for f in self.page.evaluate(READ_JS)["fields"]:
                if f["key"] == key:
                    return f["value"]
        except Exception:  # noqa: BLE001
            pass
        return None

    def close_popups(self) -> None:
        """Close whatever list is open, so the next one's options aren't mixed with its own."""
        for _ in range(3):
            if not self.options().count():
                return
            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(300)

    def list_options(self, f: dict) -> list[str]:
        """The choices of a dropdown, read by opening it (and closing it again)."""
        if f["control"] != "listbox":
            return f.get("options") or []
        btn = self.block(f["key"]).locator("button[aria-haspopup=listbox]").first
        self.close_popups()
        try:
            btn.click()
            self.page.wait_for_timeout(700)
            texts = [t.strip() for t in self.options().all_text_contents() if t.strip()]
        finally:
            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(200)
        return list(dict.fromkeys(t for t in texts if not re.fullmatch(r"select one", t, re.I)))

    def fill(self, f: dict, value) -> str:
        """Put one answer in; returns a note when something was off ("" if fine)."""
        from .runner import best_option, file_path
        b = self.block(f["key"])
        if not b.count():
            return "field not found on the page"
        values = [str(v) for v in value] if isinstance(value, list) else [str(value)]
        c = f["control"]
        if c == "file":
            # already there (Workday keeps the CV from the upload page): nothing to do
            now = self.current(f["key"]) or f.get("value")
            if now and Path(values[0]).name.lower() in str(now).lower():
                return ""
            path = file_path(values[0])
            if not path.exists():
                return f"file missing: {path.name}"
            b.locator("input[type=file]").first.set_input_files(str(path))
            self.page.wait_for_timeout(2500)
            return ""
        if c == "listbox":
            btn = b.locator("button[aria-haspopup=listbox]").first
            now = self.current(f["key"])
            if now and best_option([str(now)], values[0], f["kind"]) == 0:
                return ""       # already showing the answer
            self.close_popups()
            btn.click()
            self.page.wait_for_timeout(700)
            opts = self.options()
            texts = [t.strip() for t in opts.all_text_contents()]
            i = best_option(texts, values[0], f["kind"])
            if i is None:
                self.page.keyboard.press("Escape")
                return f"no option {values[0]!r} in the list"
            opts.nth(i).click()
            self.page.wait_for_timeout(500)
            return ""
        if c == "prompt":
            current = self.current(f["key"])
            current = current if isinstance(current, list) else [current] if current else []
            if current and all(any(best_option([str(x)], v, SELECT) == 0 for x in current) for v in values):
                return ""       # already showing the answer (Country Phone Code follows Country)
            self.close_popups()
            box = b.locator("input[data-uxi-widget-type=selectinput], input").first
            for v in values:
                # the choice already there stays until a new one is picked: picking replaces it
                try:
                    box.click(timeout=3000)
                except Exception:  # noqa: BLE001  (the box sits under the chosen item)
                    b.locator("[data-automation-id=multiselectInputContainer]").first.click()
                    try:
                        box.focus()
                    except Exception:  # noqa: BLE001
                        pass
                self.page.keyboard.press("Control+A")
                self.page.keyboard.press("Backspace")
                self.page.keyboard.type(v, delay=30)
                self.page.keyboard.press("Enter")
                picked = False
                deadline = time.time() + 5
                while time.time() < deadline and not picked:
                    self.page.wait_for_timeout(500)
                    opts = self.options()
                    texts = [t.strip() for t in opts.all_text_contents()]
                    i = best_option(texts, v, SELECT)
                    if i is not None:
                        opts.nth(i).click()
                        picked = True
                if not picked:
                    self.page.keyboard.press("Escape")
                    return f"no option matching {v!r} in the list"
                self.page.wait_for_timeout(500)
            return ""
        if c == "radio":
            labels = f.get("options") or []
            i = best_option(labels, values[0], SELECT)
            if i is None:
                return f"option {values[0]!r} not found"
            radio = b.locator("input[type=radio]").nth(i)
            try:
                radio.check(force=True, timeout=3000)
            except Exception:  # noqa: BLE001  (Workday's styled radio: the click lands elsewhere)
                pass
            if not radio.is_checked():
                # click the option's own label, as a person would
                rid = radio.get_attribute("id")
                target = b.locator(f'label[for="{rid}"]').first if rid else None
                if target is None or not target.count():
                    target = b.get_by_text(labels[i], exact=True).first
                target.click(timeout=3000)
                self.page.wait_for_timeout(300)
                if not radio.is_checked():
                    return f"option {values[0]!r} didn't take"
            return ""
        if c == "checkboxes":
            labels = f.get("options") or []
            boxes = b.locator("input[type=checkbox]")
            for v in values:
                i = best_option(labels, v, SELECT)
                if i is None:
                    return f"option {v!r} not found"
                boxes.nth(i).check(force=True)
            return ""
        if c == "checkbox":
            yes = re.match(r"\s*(yes|true|i (agree|accept|consent|acknowledge|confirm)|agree|accept)", values[0], re.I)
            box = b.locator("input[type=checkbox]").first
            if yes:
                box.check(force=True)
            elif box.is_checked():
                box.uncheck(force=True)
            return ""
        if c == "date":
            text = values[0]
            if not re.match(r"\d", text):
                if not re.search(r"immediate|asap|as soon|now|today", text, re.I):
                    return "date field: the answer isn't a date"
                text = datetime.now().strftime("%m/%d/%Y")
            parts = re.split(r"[/.-]", text)
            inputs = b.locator("input[data-automation-id^=dateSection][data-automation-id$=-input], "
                               "[data-automation-id^=dateSection] input")
            if inputs.count() >= len(parts):
                # Workday draws each part's text over its input, so the input can't be clicked:
                # focus it and type
                for i, part in enumerate(parts):
                    inputs.nth(i).focus()
                    self.page.keyboard.press("Control+A")
                    self.page.keyboard.type(part, delay=40)
            else:
                inputs.first.focus()
                self.page.keyboard.type(re.sub(r"\D", "", text), delay=40)
            return ""
        box = b.locator("textarea" if c == "textarea" else "input:not([type=hidden])").first
        box.fill(values[0])
        box.press("Tab")
        return ""

    def errors(self) -> list[str]:
        """The page's error messages: anything Workday marks as an error, or role=alert, but
        not its "Alert:" warnings (inputAlert), which let the page move on."""
        try:
            return self.page.evaluate(ERRORS_JS)[:6]
        except Exception:  # noqa: BLE001
            return []

    @staticmethod
    def disabled(btn) -> bool:
        try:
            return btn.is_disabled() or (btn.get_attribute("aria-disabled") or "") == "true"
        except Exception:  # noqa: BLE001
            return False

    def next_button(self):
        for sel in NEXT_BUTTONS:
            loc = self.page.locator(sel)
            if loc.count() and loc.first.is_visible():
                return loc.first
        return None

    LOADING = "[data-automation-id=applyFlowLoadingPage]"
    QUESTIONS = "[data-automation-id^='formField-']:not([data-automation-id='formField-'])"
    UPLOAD_PAGE = "[data-automation-id=applyFlowAutoFillPage], [data-automation-id=resumeUpload]"

    def loading(self) -> bool:
        loc = self.page.locator(self.LOADING)
        try:
            return loc.count() > 0 and loc.first.is_visible()
        except Exception:  # noqa: BLE001
            return False

    def ready(self) -> bool:
        """The page's own content is showing: Workday moves the progress bar before the
        page under it has loaded (seen on some sites' My Information page)."""
        if self.loading():
            return False
        if REVIEW_STEP.match(self.step()):
            return True
        if self.page.locator(self.QUESTIONS).locator("visible=true").count():
            return True
        return self.upload_page()

    def upload_page(self) -> bool:
        """The "Autofill with Resume" page: one upload, no questions."""
        loc = self.page.locator(self.UPLOAD_PAGE)
        try:
            return loc.count() > 0 and loc.first.is_visible() and \
                not self.page.locator(self.QUESTIONS).locator("visible=true").count()
        except Exception:  # noqa: BLE001
            return False

    def wait_ready(self, seconds: int = 25) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self.ready():
                self.page.wait_for_timeout(800)     # the page fills in its saved values
                return True
            self.page.wait_for_timeout(500)
        return False

    def upload_resume(self, path: Path) -> str:
        """Put the CV in on the "Autofill with Resume" page; Workday reads it into the next pages."""
        inp = self.page.locator(f"{self.UPLOAD_PAGE.split(',')[0]} input[type=file], "
                                "[data-automation-id=resumeUpload] input[type=file], "
                                "input[type=file][data-automation-id=file-upload-input-ref]")
        if not inp.count():
            return "no upload box on the resume page"
        if not path.exists():
            return f"file missing: {path.name}"
        inp.first.set_input_files(str(path))
        deadline = time.time() + 30
        self.page.wait_for_timeout(1500)
        while time.time() < deadline and self.loading():
            self.page.wait_for_timeout(500)
        self.page.wait_for_timeout(1000)
        return ""

    def ensure_panels(self, section: str, wanted: int) -> int:
        """Press a section's Add button until it has `wanted` blocks (Work Experience,
        Education: one per entry in your CV). Returns how many it has."""
        sec = self.page.locator(f"[role=group][aria-labelledby={_q(section + '-section')}]")
        if not sec.count() or wanted <= 0:
            return 0
        panels = lambda: sec.first.locator(f"[role=group][aria-labelledby^={_q(section + '-')}][aria-labelledby$='-panel']").count()  # noqa: E731
        for _ in range(6):
            n = panels()
            if n >= wanted:
                return n
            add = sec.first.locator("[data-automation-id=add-button]")
            if not add.count():
                return n
            self.click(add.last)
            self.page.wait_for_timeout(1000)
        return panels()

    def next(self) -> list[str]:
        """Press Save and Continue / Next. Returns the page's error messages ([] if it moved on)."""
        before = self.step()
        btn = self.next_button()
        if btn is None:
            return ["no Next button on the page"]
        # greyed out while Workday reads an uploaded CV: wait for it
        deadline = time.time() + 60
        while time.time() < deadline and self.disabled(btn):
            self.page.wait_for_timeout(700)
        if self.disabled(btn):
            return ["the Continue button stayed greyed out"]
        self.click(btn)
        again, clicked = False, time.time()
        deadline = time.time() + 20
        while time.time() < deadline:
            self.page.wait_for_timeout(700)
            if self.step() != before:
                self.wait_ready()
                return []
            errs = self.errors()
            if errs:
                return errs
            if not again and time.time() - clicked > 3 and self.alerts_shown() and self.step() == before:
                # "Alerts Found" (a name with several capitals, say) only warns: Workday moves
                # on when Next is pressed a second time, as a person would after checking
                btn = self.next_button()
                if btn is not None and not self.disabled(btn):
                    again = True
                    self.click(btn)
                    deadline = time.time() + 20
        return self.errors() or ["the page didn't move on after Next"]

    def alerts_shown(self) -> bool:
        """Workday's "Alerts Found" box (warnings, not errors) is on the page."""
        try:
            return bool(self.page.evaluate(
                "() => Array.from(document.querySelectorAll('[data-automation-id=alertHeading], [data-automation-id*=error i], [role=alert]'))"
                ".some(e => (e.offsetWidth || e.offsetHeight) && (e.dataset.automationId === 'alertHeading'"
                " || /^alerts? found/i.test((e.innerText || '').trim())))"))
        except Exception:  # noqa: BLE001
            return False

    def at_review(self) -> bool:
        return bool(REVIEW_STEP.match(self.step()))

    def submit_button(self):
        for sel in ("[data-automation-id=pageFooterNextButton]", "[data-automation-id=bottom-navigation-next-button]",
                    "button:has-text('Submit')"):
            loc = self.page.locator(sel)
            if loc.count() and loc.first.is_visible() and re.search(r"submit", loc.first.inner_text(), re.I):
                return loc.first
        return None


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def group_of(step: str) -> str:
    return "eeo" if re.search(r"voluntary|self.?identif|disclosure", step, re.I) else "application"


# ---------------------------------------------------------------- one job

def _cv_counts() -> tuple[int, int]:
    """How many jobs the CV source lists, and how many schools the answer bank does."""
    from ..cv.content import load_source
    from .answers import _bank, load_bank
    from .packet import bank_path
    try:
        jobs = len(load_source(config.CV_SOURCE_PATH).get("experience") or [])
    except Exception:  # noqa: BLE001
        jobs = 0
    try:
        schools = len(_bank(load_bank(bank_path()), "education", "schools") or [])
    except Exception:  # noqa: BLE001
        schools = 0
    return jobs, schools


def _rule_answers(fields: list[dict], p: dict) -> dict[str, object]:
    """Answers from the bank alone, for the read run (no model, nothing written)."""
    from ..cv.content import load_source
    from .answers import Answer, answer_by_rule, load_bank, meant_for_ai
    from .packet import bank_path, learned_path
    try:
        source = load_source(config.CV_SOURCE_PATH)
    except Exception:  # noqa: BLE001
        source = {}
    bank = load_bank(bank_path(), learned_path())
    files = p.get("files") or {}
    ctx = {"bank": bank, "source": source, "market": p.get("market", ""), "company": p.get("company", ""),
           "cv": files.get("cv", ""),
           "letter": files.get("cover_letter", "") if str(files.get("cover_letter", "")).endswith(".pdf") else ""}
    ctx["had"] = {f["key"]: f.get("value") for f in fields}
    out = {}
    for f in fields:
        fld = Field(key=f["key"], label=f["label"], kind=f["kind"], required=f["required"],
                    options=f.get("options") or [], description=f.get("step", ""), group=group_of(f.get("step", "")))
        try:
            a = workday_answer(fld, ctx) or answer_by_rule(fld, ctx)
        except Exception:  # noqa: BLE001
            a = None
        if isinstance(a, Answer) and a.source == "page":
            continue            # already there
        if CONSENT.search(f.get("label") or ""):
            continue            # you agree to a company's terms on the packet, not on a read
        if meant_for_ai(f.get("label") or ""):
            continue            # a trap for AI tools: never answered
        if isinstance(a, Answer) and a.value not in (None, "", []):
            out[f["key"]] = a.value
        elif isinstance(a, Answer) and a.note == CLEAR_NOTE and f.get("value"):
            out[f["key"]] = ""
    return out


def _screenshot(page, shots: Path, pid: str, res) -> None:
    shot = shots / f"{pid}.png"
    try:
        shots.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(shot), full_page=True)
        res.screenshot = str(shot.relative_to(config.DATA_DIR)).replace("\\", "/")
    except Exception:  # noqa: BLE001
        pass


def run_job(page, p: dict, submit: bool, mode: str, shots: Path, log=print, keep_html: bool = False):
    """Read (mode "read") or fill and maybe submit (mode "apply") one Workday application.
    Returns the runner's RunResult."""
    from ..cv.content import load_source
    from . import runner
    from .runner import FAILED, FILLED, STOPPED, SUBMITTED, FieldResult, RunResult

    res = RunResult(id=p["id"], company=p.get("company", ""), role=p.get("role", ""), status=FAILED,
                    at=runner.now(), submit=submit and mode == "apply", url=p.get("apply_url") or p.get("url", ""))
    wd = Workday(page, log)
    try:
        email = (load_source(config.CV_SOURCE_PATH).get("contact") or {}).get("email", "")
    except Exception:  # noqa: BLE001
        email = ""
    pw = password(email) if email else None
    if not pw:
        res.problems.append("no Workday password saved on this PC: run `python -m jobagent.apply workday-password` once")
        res.status = STOPPED
        return res
    from ..tracker import VERIFY_LINK
    link = pending_verify_link(host(res.url))
    if link and VERIFY_LINK.match(link) and host(link) == host(res.url):
        # the account's "verify your email" link, from Gmail: opening it is all it takes
        log(f"  {p.get('company') or host(res.url)}: opening the account's verify link from your email")
        try:
            page.goto(link, wait_until="domcontentloaded", timeout=45000)
            wd.settle(2500)
            mark_verify_link_used(host(res.url))
        except Exception as e:  # noqa: BLE001  (kept for the next run)
            log(f"  verify link didn't load ({type(e).__name__})")
    why = wd.open(res.url)
    if why:
        res.problems.append(f"the Workday application didn't open: {why}")
        _screenshot(page, shots, p["id"], res)
        return res
    site = host(res.url)
    how = wd.sign_in(email, pw, site)
    if how != "ok":
        res.problems.append({
            "captcha": "Workday showed a captcha at sign-in: apply in your own browser",
            "verify_email": f"{p.get('company') or site} sent you an email to verify your Workday account: "
                            "click its link, then run again",
            "bad_password": f"{p.get('company') or site}'s Workday didn't take your saved password: "
                            "reset it there to the same one, or apply by hand",
        }.get(how, f"Workday sign-in: {how}"))
        res.status = STOPPED
        return res

    from .answers import meant_for_ai
    packet_fields = {f["key"]: f for f in p.get("fields") or []}
    answers = {k: runner.wanted_value(f) for k, f in packet_fields.items()
               if runner.wanted_value(f) is not None and not meant_for_ai(f.get("label", ""), f.get("description", ""))}
    answers.update({k: "" for k, f in packet_fields.items() if (f.get("answer") or {}).get("note") == CLEAR_NOTE})
    if mode == "read":
        answers = {}            # filled per page from the bank, below
    seen: list[dict] = []
    steps: list[str] = []
    shots.mkdir(parents=True, exist_ok=True)
    complete = False
    for _ in range(12):
        wd.wait_ready()
        step, fields = wd.read()
        if re.match(r"my experience", step, re.I):
            jobs, schools = _cv_counts()
            added = wd.ensure_panels("Work-Experience", jobs) + wd.ensure_panels("Education", schools)
            if added:
                page.wait_for_timeout(500)
                step, fields = wd.read()
        if not step:
            res.problems.append("couldn't tell which Workday page this is")
            break
        steps.append(step)
        if keep_html:
            try:
                (shots / f"{p['id']}-{len(steps)}.html").write_text(page.content(), encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
        if REVIEW_STEP.match(step):
            complete = True
            break
        if not fields and wd.upload_page():
            from .runner import file_path
            cv = (p.get("files") or {}).get("cv", "")
            note = wd.upload_resume(file_path(cv)) if cv else "no tailored CV in the packet"
            if note:
                res.problems.append(f"'{step}': {note}")
                break
            errs = wd.next()
            if errs:
                res.problems.append(f"Workday wouldn't move on from '{step}': " + "; ".join(errs)[:200])
                break
            continue
        if not fields:
            # never press Next on a page whose questions weren't seen: it would only be refused
            res.problems.append(f"no questions found on '{step}' (the page may not have loaded)")
            break
        for f in fields:
            f["group"] = group_of(step)
            if f["control"] == "listbox" and not f.get("options"):
                try:
                    f["options"] = wd.list_options(f)
                except Exception:  # noqa: BLE001
                    f["options"] = []
        seen += fields
        todo = _rule_answers(fields, p) if mode == "read" else answers
        labels = [f["label"] for f in fields]
        unknown: list[str] = []
        page_results: list[tuple[dict, FieldResult]] = []
        done: set[str] = set()
        # two passes: an answer can bring up a follow-up question below it
        for _pass in range(2):
            if _pass:
                page.wait_for_timeout(600)
                _, fields = wd.read()
                new = [f for f in fields if f["key"] not in {x["key"] for x in seen}]
                for f in new:
                    f["group"] = group_of(step)
                    if f["control"] == "listbox" and not f.get("options"):
                        try:
                            f["options"] = wd.list_options(f)
                        except Exception:  # noqa: BLE001
                            f["options"] = []
                seen += new
                if mode == "read":
                    todo = {**todo, **_rule_answers(new, p)}
                labels = [f["label"] for f in fields]
            for f in fields:
                if f["key"] in done:
                    continue
                if f["key"] not in todo:
                    if mode == "apply" and f["key"] not in packet_fields and f["required"] \
                            and f.get("value") in ("", [], None) and f["label"] not in unknown:
                        unknown.append(f["label"])
                    continue
                done.add(f["key"])
                value = page_value(f["label"], todo[f["key"]], labels)
                try:
                    note = wd.fill(f, value)
                except Exception as e:  # noqa: BLE001
                    note = f"couldn't fill: {type(e).__name__}: {str(e).splitlines()[0][:120]}"
                page_results.append((f, FieldResult(f["key"], f["label"], todo[f["key"]], note=note)))
                if os.environ.get("JOBAGENT_WORKDAY_DEBUG"):
                    log(f"    {time.strftime('%M:%S')} {f['key']} <- {value!r}: {note or 'ok'}")
        page.wait_for_timeout(500)
        _, now_fields = wd.read()
        got = {a["key"]: a for a in now_fields}
        for f, r in page_results:
            a = got.get(f["key"])
            r.got = a["value"] if a else ""
            kind = (packet_fields.get(f["key"]) or f).get("kind", TEXT)
            r.ok = not r.note and _same_wd(page_value(f["label"], r.wanted, labels), r.got, kind, a)
        if mode == "apply":
            res.fields += [r for _, r in page_results]
            bad = [r for f, r in page_results if not r.ok and (packet_fields.get(f["key"]) or f).get("required")]
            if unknown:
                res.problems.append("questions not in the packet: " + "; ".join(u[:60] for u in unknown[:5]))
            if bad:
                res.problems.append(f"{len(bad)} field(s) didn't read back as approved: "
                                    + "; ".join(r.label[:60] for r in bad[:6]))
            if unknown or bad:
                break
        errs = wd.next()
        if errs:
            if mode == "read":
                res.problems.append(f"stopped on '{step}': " + "; ".join(errs)[:200])
            else:
                res.problems.append(f"Workday wouldn't move on from '{step}': " + "; ".join(errs)[:200])
            break
    if not complete and not res.problems:
        res.problems.append("didn't reach the Review page")
    _screenshot(page, shots, p["id"], res)
    if seen:
        for f in seen:
            f.pop("_value", None)
            f.pop("_note", None)
        save_read(p["id"], res.url, seen, steps, complete)
    if mode == "read":
        res.status = "read"
        return res
    if any(r.startswith("questions not in the packet") for r in res.problems):
        res.problems.append(NEW_QUESTIONS)
    if res.problems or not submit:
        res.status = STOPPED if res.problems else FILLED
        return res
    page_obj = runner.Page(page, PORTAL)
    if page_obj.captcha_showing():
        res.problems.append("captcha")
        res.status = STOPPED
        return res
    btn = wd.submit_button()
    if btn is None:
        res.problems.append("no Submit button on the Review page")
        res.status = STOPPED
        return res
    page_obj.start_url = page.url
    wd.click(btn)
    res.pressed_submit = True
    deadline = time.time() + 40
    while time.time() < deadline:
        page.wait_for_timeout(500)
        if page_obj.confirmed():
            res.status = SUBMITTED
            return res
        errs = wd.errors()
        if errs:
            res.problems.append("Workday: " + "; ".join(errs)[:200])
            res.pressed_submit = False      # it said no: nothing went in
            break
    if not res.problems:
        res.problems.append("no confirmation after submitting")
    res.status = STOPPED
    return res


def _same_wd(wanted, got, kind: str, block: dict | None) -> bool:
    from .runner import _norm, best_option, same
    if same(wanted, got, kind):
        return True
    control = (block or {}).get("control")
    if control == "checkbox":
        return bool(re.match(r"\s*(yes|true|i |agree|accept)", str(wanted), re.I)) == (got == "Yes")
    if control == "date":
        # 04/2022 and 4/2022 are the same date
        parts = lambda v: [int(x) for x in re.findall(r"\d+", str(v))]  # noqa: E731
        return parts(got) != [] and (not re.match(r"\d", str(wanted)) or parts(wanted) == parts(got))
    if control in ("listbox", "prompt", "radio") and got:
        # the option picked for the answer ("Canada" -> "Canada (+1)")
        return best_option([str(got)], str(wanted), SELECT) == 0 or _norm(wanted) in _norm(got)
    if control == "file":
        return bool(got)
    return False
