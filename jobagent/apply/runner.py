"""The runner: fills approved application packets into the real forms, in a browser.

Run it on your own computer (`python -m jobagent.apply run`), not in the cloud: the
application sites see your address, as they would if you applied by hand, and a captcha
can be handed to you in a window you can see.

For each approved packet (data/packets/<id>.json, status "approved") it:

  1. opens the job's apply page and fills every answered field, uploading the tailored CV;
  2. reads every field back and compares it with the packet;
  3. saves a screenshot of the filled form to data/runs/<date>/<id>.png;
  4. only with --submit, and only when every field read back as approved, the form has no
     question the packet doesn't know, and no captcha is showing: presses submit and
     waits for the site's confirmation. A captcha, an error or anything unexpected stops
     the job and, in a visible browser, leaves the form open for you to finish.

Results go into the packet ("run") and data/runs/<date>/<id>.json. A confirmed submission
sets the packet's status to "submitted" and marks the job applied in jobs.csv.

Without --submit nothing is ever sent: that is the dry run to check first.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from .forms import BOOLEAN, FILE, LOCATION, LONG_TEXT, MULTI, SELECT, TEXT  # noqa: F401
from .packet import APPROVED, packets_dir

SUBMITTED, FILLED, STOPPED, FAILED = "submitted", "filled", "stopped", "failed"
CHOSE_BY_HAND = "you chose to apply by hand"   # set by the tracker page (tracker.apply_approvals)
READ = "read"       # a Workday form's questions were read (nothing filled for sending)
# Lever forms turn every automatic submit down ("There was an error verifying your
# application"), so Lever jobs are applied to by hand, in your own browser.
PORTALS = ("greenhouse", "ashby", "workday")
REFUSED_NOTE = "the site's verification turned the automatic submit down: apply in your own browser"

# What the page says once an application went through.
CONFIRMED = re.compile(r"thank(s| you) for (your )?appl|application (has been |was )?(received|submitted)|"
                       r"we.?ve received your application|successfully submitted|application submitted|"
                       r"application (is |was )?(complete|sent)|thank(s| you) for (submitting|your submission)", re.I)
# The site turned the automatic submit down (Ashby's verification check): nothing was sent.
REFUSED = re.compile(r"error verifying your application|couldn.?t verify (that )?you|verification failed", re.I)
# The address the site moves to once an application is in (Greenhouse: .../confirmation).
SUCCESS_URL = re.compile(r"/(confirmation|thank[-_]?you|thanks|success|application[-_]?submitted)(\b|/|\?|$)", re.I)
SUCCESS_BLOCKS = "[class*='application-form-success'], [class*='success-container'], [data-testid*='success' i]"
CAPTCHA_FRAMES = "iframe[src*='hcaptcha'], iframe[src*='recaptcha/api2/bframe'], iframe[src*='recaptcha/enterprise/bframe'], iframe[title*='challenge' i]"


@dataclass
class FieldResult:
    key: str
    label: str
    wanted: str | list[str]
    got: str | list[str] = ""
    ok: bool = False
    note: str = ""


@dataclass
class RunResult:
    id: str
    company: str
    role: str
    status: str
    at: str
    submit: bool
    url: str = ""
    problems: list[str] = field(default_factory=list)
    fields: list[FieldResult] = field(default_factory=list)
    screenshot: str = ""
    pressed_submit: bool = False    # Submit was pressed: it may have gone through unconfirmed

    def to_dict(self) -> dict:
        return asdict(self)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def runs_dir() -> Path:
    return config.DATA_DIR / "runs"


# ---------------------------------------------------------------- the queue

def open_jobs() -> set[str] | None:
    """Ids of the jobs still to apply to in jobs.csv (not applied, skipped or archived by the
    search run); None when there's no jobs.csv to go by."""
    from .. import tracker
    if not config.JOBS_CSV.exists():
        return None
    _, rows = tracker._read(config.JOBS_CSV)
    return {tracker.job_id(r["url"]) for r in rows if r.get("url") and not (r.get("applied") or "").strip()}


def queue(only: list[str] | None = None) -> list[dict]:
    """Approved packets not yet submitted, on a portal the runner fills, oldest approval first.
    A job that has left your list meanwhile (applied, skipped or archived) is left out."""
    still = open_jobs()
    out = []
    for path in sorted(packets_dir().glob("*.json")):
        try:
            p = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if only and p.get("id") not in only:
            continue
        if p.get("status") != APPROVED or p.get("portal") not in PORTALS or not p.get("apply_url"):
            continue
        if still is not None and p.get("id") not in still:
            continue
        if p.get("portal") == "workday" and not config.experimental("workday"):
            continue    # experimental, switched off (STABILITY.md)
        out.append(p)
    return sorted(out, key=lambda p: p.get("approved_at") or "")


PORTAL_EFFORT = {"ashby": 0, "greenhouse": 0, "lever": 1, "workday": 3}
_STALLS = re.compile(r"captcha|verify|security check|429|didn't open|wouldn't move on|stayed greyed|"
                     r"didn't take|didn't read back|over to you|finished by you", re.I)


def effort(p: dict) -> tuple:
    """How likely a job is to stall: the quick ones run first, so a slow form or a stop
    waiting on you (up to --wait minutes) never holds the rest back.

    Portal (Ashby and Greenhouse are one page; Workday is several, behind a sign-in), then
    a stop on the last run (captcha, an email to verify, the site's security check, a field
    that didn't take), then how many questions the form has."""
    from . import workday
    last = p.get("run") or {}
    stalled = last.get("status") in (STOPPED, FAILED) or any(_STALLS.search(str(x)) for x in last.get("problems") or [])
    site = workday.host(p.get("apply_url") or p.get("url", "")) if p.get("portal") == workday.PORTAL else ""
    unverified = bool(site) and workday.accounts().get(site, {}).get("verified") is False \
        and not workday.pending_verify_link(site)
    return (PORTAL_EFFORT.get(p.get("portal", ""), 2), int(stalled) + 2 * int(unverified),
            len(p.get("fields") or []), p.get("approved_at") or "")


def read_queue(only: list[str] | None = None) -> list[dict]:
    """Workday packets whose questions the runner hasn't read yet (see workday.py): reading
    signs in and walks the pages, and never submits. Only with the experimental workday
    feature switched on (STABILITY.md)."""
    from . import workday
    if not config.experimental("workday"):
        return []
    still = open_jobs()
    out = []
    for path in sorted(packets_dir().glob("*.json")):
        try:
            p = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if only and p.get("id") not in only:
            continue
        if p.get("status") != "by_hand" or p.get("fields") or not workday.is_workday(p.get("url", "")):
            continue
        if still is not None and p.get("id") not in still:
            continue        # applied, skipped or archived since: nothing to read
        problems = p.get("problems") or []
        if CHOSE_BY_HAND in problems:
            continue
        older = p.get("portal") != workday.PORTAL and any(str(x).startswith("portal not covered") for x in problems)
        # A read that stopped before any question was saved left READ_NOTE without a form: read it again.
        unfinished = workday.READ_NOTE in problems and workday.load_form(p.get("id", ""), p.get("url", "")) is None
        if workday.NOT_READ not in problems and not older and not unfinished:
            continue
        if unfinished:
            p["problems"] = [workday.NOT_READ]
        if older:       # made before Workday was covered: read it without waiting for the packet update
            p["portal"], p["apply_url"] = workday.PORTAL, workday.job_url(p["url"])
            p["problems"] = [workday.NOT_READ]
        out.append(p)
    return out


def wanted_value(f: dict):
    a = f.get("answer") or {}
    v = a.get("value")
    if v in (None, "", []):
        return None
    return v


def file_path(rel: str) -> Path:
    """Packet file paths are relative to data/."""
    p = Path(rel)
    return p if p.is_absolute() else config.DATA_DIR / p


# ---------------------------------------------------------------- comparing

def _norm(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def same(wanted, got, kind: str) -> bool:
    if kind == FILE:
        return bool(got) and Path(str(wanted)).name.lower() in _norm(got)
    if isinstance(wanted, list):
        return sorted(_norm(w) for w in wanted) == sorted(_norm(g) for g in (got if isinstance(got, list) else [got]))
    if kind == LOCATION:
        # Location pickers show the place they matched: "Kingston, ON, Canada" for "Kingston, Ontario, Canada".
        first = _norm(str(wanted).split(",")[0])
        return bool(first) and any(name in _norm(got) for name in city_names(first))
    w, g = _norm(wanted), _norm(got)
    if kind in (TEXT, LONG_TEXT) and w.startswith("https://") and not g.startswith("http"):
        g = "https://" + g
    return w == g


_STATES = {"nova scotia": "ns", "new brunswick": "nb", "ontario": "on", "british columbia": "bc", "quebec": "qc",
           "alberta": "ab", "manitoba": "mb", "saskatchewan": "sk", "kerala": "kl", "karnataka": "ka"}


_COUNTRY_CODES = {"canada": ["ca", "can"], "india": ["in", "ind"], "singapore": ["sg", "sgp"],
                  "united states": ["us", "usa"], "united kingdom": ["uk", "gb", "gbr"]}


def _place_hit(bit: str, wanted: set[str]) -> bool:
    """One part of a suggestion ("Keralam", "IND", "NS") names one of the wanted parts."""
    if bit in wanted:
        return True
    return any(len(w) >= 4 and len(bit) >= 4 and (bit.startswith(w) or w.startswith(bit)) for w in wanted)


def _words(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9+]+", _norm(s)))


def best_option(options: list[str], value: str, kind: str = SELECT) -> int | None:
    """Index of the dropdown option that matches the answer, or None when none fits well enough.
    Exact text first, then the option that starts with or contains the answer (or the
    answer the option), then for places the option with the same city and the same
    province or country ("Kingston, ON, Canada" for "Kingston, Ontario, Canada")."""
    want = _norm(value)
    if not want:
        return None
    texts = [_norm(o) for o in options]
    for i, t in enumerate(texts):
        if t == want:
            return i
    if kind == LOCATION:
        parts = [_norm(x) for x in str(value).split(",") if x.strip()]
        city, rest = parts[0], parts[1:]
        extra = set()
        for r in rest:
            extra |= {r, _STATES.get(r, r), *_COUNTRY_CODES.get(r, [])}
        scored = []
        for i, t in enumerate(texts):
            bits = [b.strip() for b in t.split(",")]
            if not bits or bits[0] not in city_names(city):
                continue
            hits = sum(1 for b in bits[1:] if _place_hit(b, extra))
            if rest and not hits:
                continue        # same city name elsewhere (Kingston, Jamaica)
            scored.append((hits, -len(t), i))
        return max(scored)[2] if scored else None
    for i, t in enumerate(texts):
        if re.match(re.escape(want) + r"\b", t) or re.match(re.escape(t) + r"\b", want):
            return i
    w = _words(value)
    scored = []
    for i, t in enumerate(texts):
        o = _words(t)
        if not o:
            continue
        share = len(w & o) / len(w | o)
        if share >= 0.6:
            scored.append((share, i))
    return max(scored)[1] if scored else None


# Cities known by two names: a place list may use either.
CITY_ALIASES = [{"trivandrum", "thiruvananthapuram"}, {"bangalore", "bengaluru"}, {"bombay", "mumbai"},
                {"madras", "chennai"}, {"calcutta", "kolkata"}, {"cochin", "kochi"}, {"gurgaon", "gurugram"}]


def city_names(city: str) -> set[str]:
    c = _norm(city)
    for group in CITY_ALIASES:
        if c in group:
            return set(group)
    return {c}


def location_searches(place: str) -> list[str]:
    """What to type into a place search, widest first: "Bedford", then "Bedford, Nova Scotia",
    the whole place, and "Bedford Canada", for when the first suggestions are a same-named
    town elsewhere (Bedford, England)."""
    parts = [x.strip() for x in str(place).split(",") if x.strip()]
    if not parts:
        return []
    # the city's other name ("Thiruvananthapuram" for "Trivandrum") comes second: some place
    # lists know only one of them, and every search that finds nothing costs seconds
    others = [o.title() for o in sorted(city_names(parts[0]) - {_norm(parts[0])})]
    out = [parts[0]] + others
    if len(parts) > 1:
        out += [", ".join(parts[:2]), ", ".join(parts), f"{parts[0]} {parts[-1]}"]
        out += [f"{name}, {parts[1]}" for name in others]
    return list(dict.fromkeys(out))


def number_answer(text: str) -> str | None:
    """The number to put in a number-only box: the first number in the answer, or 0 when
    the answer means none at all ("Immediately" for a notice period in months)."""
    m = re.search(r"\d[\d,]*(\.\d+)?", str(text))
    if m:
        return m.group(0).replace(",", "")
    if re.search(r"immediate|asap|as soon|right away|^\s*now\s*$|^\s*none\s*$|no notice", str(text), re.I):
        return "0"
    return None


# ---------------------------------------------------------------- the browser

class Page:
    """Filling and reading one form. Each field is found by its container on the page
    (the block holding its label and controls), from the portal's own field key, then
    from its label; filling and reading then work on whatever control the block holds."""

    def __init__(self, page, portal: str):
        self.page = page
        self.portal = portal
        self.entered: dict[str, str] = {}   # field key -> what was typed instead (a date for "Immediately")
        self.start_url = ""                 # the form's own address, set before Submit

    # ------------------------------------------------------------ finding

    def _by_id(self, key: str):
        loc = self.page.locator(f"[id={_css_str(key)}]")
        return loc if loc.count() else None

    def container(self, f: dict):
        key, label = f["key"], f.get("label", "")
        page = self.page
        if self.portal == "ashby":
            c = page.locator(f"[data-field-path={_css_str(key)}]")
            if c.count():
                return c.first
        if self.portal == "greenhouse":
            # demographic questions are keyed demographic_<id> in the packet, <id> on the page
            keys = [key] + ([key.split("_", 1)[1]] if key.startswith("demographic_") else [])
            for k in keys:
                for group in (f"[aria-labelledby={_css_str('upload-label-' + k)}]", f"[aria-labelledby={_css_str(k + '-label')}]"):
                    c = page.locator(group)
                    if c.count():
                        return self._wrap(c.first, k)
            ids = keys + (["candidate-location"] if key == "location" else [])
            for i in ids:
                el = self._by_id(i)
                if el is not None:
                    return self._wrap(el.first, i)
        if self.portal == "lever":
            for sel in (f"[name={_css_str(key)}]", f"[name={_css_str(key + '[]')}]"):
                el = page.locator(sel)
                if el.count():
                    wrap = el.first.locator("xpath=ancestor::li[contains(@class,'application-question')][1]"
                                            " | ancestor::div[contains(@class,'application-question')][1]")
                    return wrap.first if wrap.count() else el.first.locator("xpath=ancestor::*[self::li or self::fieldset][1]")
        # By label: its `for` names the control; else the block around the label.
        if label:
            lab = page.locator("label, legend, [id$='-label']").filter(
                has_text=re.compile(r"^\s*" + re.escape(label) + r"\s*\*?\s*$", re.I))
            if lab.count():
                target = lab.first.get_attribute("for")
                if target and self._by_id(target) is not None:
                    el = self._by_id(target)
                    wrap = el.first.locator("xpath=ancestor::div[contains(@class,'field-wrapper') or contains(@class,'field')][1]")
                    return wrap.first if wrap.count() else el.first.locator("xpath=..")
                return lab.first.locator("xpath=ancestor::*[self::fieldset or self::li or contains(@class,'field')][1]").first
        el = self._by_id(key)
        if el is not None:
            return el.first.locator("xpath=..")
        return None

    def _wrap(self, el, key: str):
        """The block around a Greenhouse control: its field-wrapper, else the nearest
        block that also holds the control's label (the self-identification section has
        no field-wrapper), else the control's parent."""
        for xp in ("xpath=ancestor-or-self::div[contains(@class,'field-wrapper')][1]",
                   f"xpath=ancestor::div[.//*[@id={_xpath_str(key + '-label')}]][1]"):
            w = el.locator(xp)
            if w.count():
                return w.first
        return el.locator("xpath=..")

    # ------------------------------------------------------------ filling

    def fill(self, f: dict, value) -> str:
        """Fill one field; returns a note when something was off ("" if fine)."""
        kind = f.get("kind", TEXT)
        c = self.container(f)
        if c is None:
            return "field not found on the page"
        values = [str(v) for v in value] if isinstance(value, list) else [str(value)]
        if re.search(r"linked\s*in", f.get("label", ""), re.I) and not f.get("required"):
            # An optional LinkedIn question can be a "connect your LinkedIn" box: never click
            # it (it opens LinkedIn's sign-in); type the profile only where there's a plain box.
            box = c.locator("input[type=text], input[type=url], input:not([type])")
            if not box.count() or not box.first.is_editable():
                return "optional LinkedIn box with nowhere to type: left alone"
            box.first.fill(values[0])
            return ""
        if kind == FILE:
            inp = c.locator("input[type=file]")
            if not inp.count():
                return "no upload field found"
            path = file_path(values[0])
            if not path.exists():
                return f"file missing: {path.name}"
            inp.first.set_input_files(str(path))
            self.page.wait_for_timeout(1500)
            return ""
        sel = c.locator("select")
        if sel.count():
            labels = [t.strip() for t in sel.first.locator("option").all_text_contents()]
            picked = []
            for v in values if kind == MULTI else values[:1]:
                i = best_option(labels, v, kind)
                if i is None:
                    return f"no option {v!r} in the list"
                picked.append(labels[i])
            sel.first.select_option(label=picked if kind == MULTI else picked[0])
            self._picked(f, value, picked, kind)
            return ""
        if kind in (TEXT, LONG_TEXT):
            tel = c.locator("input[type=tel]")
            if tel.count():
                return self._phone(c, tel.first, values[0])
        combo = c.locator("input[role=combobox], input.select__input, input[aria-autocomplete=list], input.location-input")
        if combo.count() and kind != LONG_TEXT:
            # a dropdown that searches as you type: always pick one of its options
            note, picked = self._combobox(combo.first, values, kind)
            if picked:
                self._picked(f, value, picked, kind)
            return note
        pressed = c.locator("button[aria-pressed], button[data-option]")
        if pressed.count() and kind in (BOOLEAN, SELECT, MULTI):
            return self._click_options(c, values)
        choices = c.locator("input[type=radio], input[type=checkbox]")
        if choices.count():
            return self._check_options(c, choices, values)
        box = c.locator("textarea, input:not([type=hidden]):not([type=file]):not([type=radio]):not([type=checkbox])")
        if not box.count():
            return "no input in the field"
        el = box.first
        text = values[0]
        if "date" in (el.get_attribute("class") or "") + (el.get_attribute("type") or "") and not re.match(r"\d", text):
            if not re.search(r"immediate|asap|as soon|now|today", text, re.I):
                return "date field: the answer isn't a date"
            text = datetime.now().strftime("%Y-%m-%d" if el.get_attribute("type") == "date" else "%m/%d/%Y")
            self.entered[f["key"]] = text
        if (el.get_attribute("type") or "") == "number":
            num = number_answer(text)
            if num is None:
                return "number field: the answer has no number"
            text = num
            self.entered[f["key"]] = text
        limit = el.get_attribute("maxlength")
        if limit and limit.isdigit() and len(text) > int(limit):
            return f"answer is {len(text)} characters; the field takes {limit}"
        el.fill(text)
        if "date" in (el.get_attribute("class") or ""):
            self.page.keyboard.press("Escape")
        if kind == LOCATION:
            self.page.keyboard.press("Escape")
        return ""

    COUNTRY_BY_CODE = {"+1": "Canada", "+65": "Singapore", "+91": "India", "+44": "United Kingdom"}

    def _phone(self, c, tel, number: str) -> str:
        """Phone with a country picker (Greenhouse): pick the country from the number's code."""
        country = c.locator("input#country, input[id$='country'][role=combobox]")
        if country.count():
            code = next((k for k in sorted(self.COUNTRY_BY_CODE, key=len, reverse=True) if number.startswith(k)), "")
            if not code:
                return "phone: can't tell the country from the number"
            note, _ = self._combobox(country.first, [self.COUNTRY_BY_CODE[code]], SELECT)
            if note:
                return "phone country: " + note
        tel.fill(number)
        return ""

    def _click_options(self, c, values: list[str]) -> str:
        for v in values:
            b = c.get_by_role("button", name=v, exact=True)
            if not b.count():
                return f"option {v!r} not found"
            if b.first.get_attribute("aria-pressed") != "true":
                b.first.click()
        return ""

    def _check_options(self, c, choices, values: list[str]) -> str:
        for v in values:
            hit = None
            lab = c.get_by_label(v, exact=True)
            if lab.count():
                hit = lab.first
            else:
                by_value = c.locator(f"input[value={_css_str(v)}]")
                if by_value.count():
                    hit = by_value.first
                else:
                    text = c.locator("label").filter(has_text=re.compile(r"^\s*" + re.escape(v) + r"\s*$"))
                    if text.count():
                        text.first.click()
                        continue
            if hit is None:
                return f"option {v!r} not found"
            hit.check(force=True)
        return ""

    def _picked(self, f: dict, wanted, picked: list[str], kind: str) -> None:
        """Remember the option text chosen, so the read-back compares against what the page shows."""
        if kind == LOCATION:
            return          # read-back for places already allows the page's own spelling
        got = picked if kind == MULTI else picked[0]
        if not same(wanted, got, kind):
            self.entered[f["key"]] = got

    def _options(self, el):
        """The options of the list this box controls. Scoped to that list, because other
        dropdowns on the page (the phone country picker) keep their options in the page too."""
        page = self.page
        sel = "[role=option], [class*='select__option'], .dropdown-results > div"
        for attr in ("aria-controls", "aria-owns"):
            ref = el.get_attribute(attr)
            if ref:
                box = page.locator(f"[id={_css_str(ref)}]")
                if box.count():
                    return box.first.locator(sel)
        eid = el.get_attribute("id")
        if eid:
            box = page.locator(f"[id={_css_str('react-select-' + eid + '-listbox')}]")
            if box.count():
                return box.first.locator(sel)
        # no list named: the options next to the box (Lever's location results), then any shown
        near = el.locator("xpath=ancestor::*[position()<=4]").last.locator(sel)
        if near.count():
            return near
        return page.locator(sel).locator("visible=true")

    def _click(self, el) -> None:
        try:
            el.click(timeout=5000)
        except Exception:
            el.focus()      # a label or overlay sits on top of the box (seen on Greenhouse)

    def _combobox(self, el, values: list[str], kind: str) -> tuple[str, list[str]]:
        """Type into a searching dropdown and click the option that matches. Returns (note, picked)."""
        page = self.page
        picked: list[str] = []
        for v in values:
            pick_text = None
            tries = location_searches(v) if kind == LOCATION else [v]
            if kind != LOCATION and len(v) > 25:
                tries.append(" ".join(v.split()[:2]))      # long answers: search by the first words
            for typed in tries:
                self._click(el)
                if kind != MULTI:
                    el.fill("")     # in a multi-select, clearing would remove the last choice
                el.type(typed, delay=40)
                deadline = time.time() + (6 if kind == LOCATION else 5)
                while time.time() < deadline:
                    page.wait_for_timeout(400)
                    opts = self._options(el)
                    texts = [t.strip() for t in opts.all_text_contents()]
                    i = best_option(texts, v, kind)
                    if i is not None:
                        opts.nth(i).click()
                        pick_text = texts[i]
                        break
                if pick_text:
                    break
                page.keyboard.press("Escape")
            if pick_text is None:
                if kind == LOCATION and "location-input" in (el.get_attribute("class") or ""):
                    el.fill(v)      # Lever takes a place as typed when it has no suggestion
                    continue
                return f"no option matching {v!r} in the dropdown", picked
            picked.append(pick_text)
            page.wait_for_timeout(300)
        return "", picked

    # ------------------------------------------------------------ reading back

    def read(self, f: dict):
        kind = f.get("kind", TEXT)
        c = self.container(f)
        if c is None:
            return ""
        return c.evaluate("""(c, kind) => {
          const txt = e => (e.textContent || '').replace(/\\s+/g, ' ').trim();
          if (kind === 'file') {
            const i = c.querySelector('input[type=file]');
            const names = i && i.files ? Array.from(i.files).map(x => x.name).join(', ') : '';
            return names || txt(c);
          }
          const sel = c.querySelector('select');
          if (sel) {
            const got = Array.from(sel.selectedOptions).map(o => txt(o));
            return kind === 'multi_select' ? got : (got[0] || '');
          }
          const chips = c.querySelectorAll("[class*='single-value'], [class*='multi-value__label']");
          if (chips.length && kind !== 'text' && kind !== 'long_text') {
            const got = Array.from(chips).map(txt);
            return kind === 'multi_select' ? got : got[0];
          }
          const pressed = c.querySelectorAll("button[aria-pressed=true]");
          if (pressed.length) {
            const got = Array.from(pressed).map(txt);
            return kind === 'multi_select' ? got : got[0];
          }
          const checked = c.querySelectorAll('input[type=radio]:checked, input[type=checkbox]:checked');
          if (checked.length) {
            const got = Array.from(checked).map(i => {
              const l = (i.labels && i.labels[0]) || i.closest('label');
              const t = l ? txt(l) : '';
              return t || (i.value !== 'on' ? i.value : '');
            });
            return kind === 'multi_select' ? got : got[0];
          }
          const tel = c.querySelector('input[type=tel]');
          if (tel && (kind === 'text' || kind === 'long_text')) return tel.value;
          const box = c.querySelector('textarea, input:not([type=hidden]):not([type=file]):not([type=radio]):not([type=checkbox])');
          return box ? box.value : '';
        }""", kind)

    # ------------------------------------------------------------ the page

    def captcha_showing(self) -> bool:
        try:
            frames = self.page.locator(CAPTCHA_FRAMES).all()
        except Exception:  # noqa: BLE001  (the page is navigating after Submit)
            return False
        for fr in frames:
            try:
                if fr.is_visible():
                    box = fr.bounding_box()
                    if box and box["width"] > 100 and box["height"] > 100:
                        return True
            except Exception:  # noqa: BLE001  (a frame can go while we look)
                continue
        return False

    def confirmed(self) -> bool:
        """The site's own confirmation: its wording, or a success block Ashby shows in place of
        the form. A tab the form opened counts too (some sites show the thank-you page in one);
        other jobs' tabs left open for you don't."""
        pages = [self.page]
        try:
            pages += [pg for pg in self.page.context.pages if pg is not self.page and pg.opener() == self.page]
        except Exception:  # noqa: BLE001
            pass
        for pg in pages:
            try:
                if SUCCESS_URL.search(pg.url) and not SUCCESS_URL.search(self.start_url or ""):
                    return True
                if pg.locator(SUCCESS_BLOCKS).count():
                    return True
                if CONFIRMED.search(pg.inner_text("body")):
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def fill_education(self, schools: list[dict]) -> list[FieldResult]:
        """Greenhouse's education section (School, Degree, Discipline, start and end year),
        which the posting's question list doesn't include: entry i from the bank's
        education.schools[i], each dropdown taking the first wording it offers."""
        out: list[FieldResult] = []
        page = self.page
        for i, sch in enumerate(schools):
            if not page.locator(f"[id='school--{i}']").count():
                break
            for name in ("school", "degree", "discipline"):
                el = page.locator(f"[id='{name}--{i}']")
                wordings = sch.get(name)
                wordings = [str(w) for w in (wordings if isinstance(wordings, list) else [wordings]) if w]
                if not el.count() or not wordings:
                    continue
                label = f"{name.title()} ({i + 1})"
                note, got = "no option matching any of " + ", ".join(repr(w) for w in wordings), ""
                for w in wordings:
                    try:
                        n, picked = self._combobox(el.first, [w], SELECT)
                    except Exception as e:  # noqa: BLE001
                        n, picked = f"{type(e).__name__}", []
                    if not n and picked:
                        note, got = "", picked[0]
                        break
                out.append(FieldResult(f"{name}--{i}", label, wordings[0], got=got, ok=not note, note=note))
            for when in ("start", "end"):
                year = sch.get(f"{when}_year")
                if not year:
                    continue
                el = page.locator(f"input[id*='{when}'][id*='year'][id$='--{i}'], select[id*='{when}'][id*='year'][id$='--{i}']")
                if not el.count():
                    continue
                el = el.first
                note = ""
                try:
                    tag = el.evaluate("e => e.tagName.toLowerCase()")
                    if tag == "select":
                        el.select_option(label=str(year))
                    elif (el.get_attribute("role") or "") == "combobox":
                        note, _ = self._combobox(el, [str(year)], SELECT)
                    else:
                        el.fill(str(year))
                except Exception as e:  # noqa: BLE001
                    note = f"couldn't fill: {type(e).__name__}"
                out.append(FieldResult(el.get_attribute("id") or f"{when}-year--{i}", f"{when.title()} year ({i + 1})",
                                       str(year), got=str(year) if not note else "", ok=not note, note=note))
        return out

    def refused(self) -> bool:
        try:
            return bool(REFUSED.search(self.page.inner_text("body")))
        except Exception:  # noqa: BLE001
            return False

    def submit_button(self):
        page = self.page
        for sel in ("button[type=submit]", "input[type=submit]", "#btn-submit", "button:has-text('Submit application')",
                    "button:has-text('Submit Application')", "button:has-text('Submit')"):
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                return loc.first
        return None


def _xpath_str(s: str) -> str:
    return "'" + s + "'" if "'" not in s else '"' + s + '"'


def _css_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _labels_on_page(page) -> list[str]:
    """Required questions on the page, to spot ones the packet doesn't know."""
    return page.evaluate("""() => {
      const out = new Set();
      document.querySelectorAll('label, legend').forEach(l => {
        const t = (l.textContent || '').replace(/\\s+/g, ' ').trim();
        if (/\\*\\s*$/.test(t) || l.querySelector('[aria-hidden=true]') && /\\*/.test(t)) out.add(t.replace(/\\s*\\*\\s*$/, ''));
      });
      return Array.from(out);
    }""")


def unknown_required(page, fields: list[dict]) -> list[str]:
    known = {_norm(f.get("label", "")) for f in fields}
    out = []
    for label in _labels_on_page(page):
        n = _norm(label)
        if n and n not in known and not any(n in k or k in n for k in known if k):
            out.append(label)
    return out


# ---------------------------------------------------------------- one job

def _education() -> list[dict]:
    """The bank's education.schools (profile/answers.yaml)."""
    try:
        import yaml

        from .packet import bank_path
        bank = yaml.safe_load(bank_path().read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return []
    return list(((bank.get("education") or {}).get("schools")) or [])


FORM_READY = "form, input[type=file], [data-field-path], .application-form"


def _open(page, p: dict) -> bool:
    """Load the apply page and wait for its form. A Greenhouse job shown inside a
    company's own careers page is opened from Greenhouse's own job page instead."""
    url = p["apply_url"]
    for attempt in range(2):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception:  # noqa: BLE001
            continue
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:  # noqa: BLE001  (pages that never go quiet)
            pass
        if p.get("portal") == "greenhouse" and "greenhouse.io" not in page.url:
            m = re.search(r"greenhouse\.io/([^/]+)/jobs/(\d+)", url)
            if m:
                url = f"https://job-boards.greenhouse.io/embed/job_app?for={m.group(1)}&token={m.group(2)}"
                continue
        if p.get("portal") == "ashby" and not page.locator("[data-field-path]").count():
            tab = page.get_by_role("tab", name=re.compile("application", re.I))
            if tab.count():
                tab.first.click()
        try:
            page.locator(FORM_READY).first.wait_for(timeout=15000)
            page.wait_for_timeout(1000)
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def run_one(browser_page, p: dict, submit: bool, shots: Path, wait_for_you: int = 0, log=print,
            keep_html: bool = False) -> RunResult:
    res = RunResult(id=p["id"], company=p.get("company", ""), role=p.get("role", ""), status=FAILED,
                    at=now(), submit=submit, url=p.get("apply_url", ""))
    page = browser_page
    if p.get("portal") == "workday":
        from . import workday
        page.set_default_timeout(10000)
        res = workday.run_job(page, p, submit, "apply", shots, log, keep_html)
        if res.status == STOPPED and submit and not res.pressed_submit:
            return _hand_over(page, Page(page, "workday"), res, wait_for_you, log)
        return res
    if not _open(page, p):
        res.problems.append("the form didn't load")
        return res
    page.set_default_timeout(10000)     # a field that won't take an answer costs 10 s, not 30
    form = Page(page, p.get("portal", ""))
    from .answers import meant_for_ai
    # a question planted for AI tools is never filled, whatever the packet says
    fields = [f for f in p.get("fields") or []
              if wanted_value(f) is not None and not meant_for_ai(f.get("label", ""), f.get("help", "") or f.get("description", ""))]
    for f in fields:
        value = wanted_value(f)
        try:
            note = form.fill(f, value)
        except Exception as e:  # noqa: BLE001
            note = f"couldn't fill: {type(e).__name__}: {str(e).splitlines()[0][:120]}"
        res.fields.append(FieldResult(f["key"], f.get("label", ""), value, note=note))
    # Some questions appear only after an earlier answer (Greenhouse shows Race once
    # "Hispanic or Latino" is answered): try the ones not found once more.
    for f, r in zip(fields, res.fields):
        if r.note == "field not found on the page":
            try:
                r.note = form.fill(f, wanted_value(f))
            except Exception as e:  # noqa: BLE001
                r.note = f"couldn't fill: {type(e).__name__}: {str(e).splitlines()[0][:120]}"
    page.wait_for_timeout(800)
    for f, r in zip(fields, res.fields):
        try:
            r.got = form.read(f)
        except Exception as e:  # noqa: BLE001
            r.got, r.note = "", r.note or f"couldn't read back: {type(e).__name__}"
        r.ok = not r.note and same(form.entered.get(f["key"], r.wanted), r.got, f.get("kind", TEXT))
        if f["key"] in form.entered and r.ok:
            r.note = f"typed {form.entered[f['key']]!r} for {r.wanted!r}"
        if not r.ok and not f.get("required"):
            r.note = (r.note + "; " if r.note else "") + "optional: left as the page has it"
    bad = [r for f, r in zip(fields, res.fields) if not r.ok and f.get("required")]
    if bad:
        res.problems.append(f"{len(bad)} field(s) didn't read back as approved: "
                            + "; ".join(r.label[:60] for r in bad[:6]))
    edu: list[FieldResult] = []
    if p.get("portal") == "greenhouse" and page.locator("[id='school--0']").count():
        edu = form.fill_education(_education())
        res.fields.extend(edu)
        if not edu:
            res.problems.append("education section: no schools in the answer bank")
        elif any(not r.ok for r in edu):
            res.problems.append("education didn't take: " + "; ".join(r.label for r in edu if not r.ok))
    done = {_norm(r.label.split(" (")[0]) for r in edu if r.ok}
    extra = [e for e in unknown_required(page, p.get("fields") or [])
             if not (_norm(e) == "country" and page.locator("fieldset.phone-input").count())
             and not (edu and re.search(r"school|degree|discipline|start|end|year|month", e, re.I)
                      and all(r.ok for r in edu))
             and _norm(e) not in done]
    if extra:
        res.problems.append("required questions not in the packet: " + "; ".join(e[:60] for e in extra[:5]))
    shots.mkdir(parents=True, exist_ok=True)
    shot = shots / f"{p['id']}.png"
    try:
        page.screenshot(path=str(shot), full_page=True)
        res.screenshot = str(shot.relative_to(config.DATA_DIR)).replace("\\", "/")
    except Exception:  # noqa: BLE001
        pass
    if keep_html:
        try:
            (shots / f"{p['id']}.html").write_text(page.content(), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    if not submit:
        res.status = FILLED if not res.problems else STOPPED
        return res
    if res.problems:
        res.status = STOPPED
        return _hand_over(page, form, res, wait_for_you, log)
    if form.captcha_showing():
        res.problems.append("captcha")
        res.status = STOPPED
        return _hand_over(page, form, res, wait_for_you, log)
    button = form.submit_button()
    if button is None:
        res.problems.append("no submit button found")
        res.status = STOPPED
        return res
    form.start_url = page.url
    saw_captcha = False
    try:
        # no_wait_after: don't sit up to 30 s waiting for the page to settle; the loop below
        # looks for the confirmation twice a second.
        button.click(timeout=10000, no_wait_after=True)
    except Exception as e:  # noqa: BLE001  (something covers the button)
        res.problems.append(f"couldn't press Submit ({type(e).__name__})")
        res.status = STOPPED
        return _hand_over(page, form, res, wait_for_you, log)
    res.pressed_submit = True
    deadline = time.time() + 40
    while time.time() < deadline:
        try:
            page.wait_for_timeout(500)
        except Exception:  # noqa: BLE001  (the window was closed)
            res.problems.append("the window closed before a confirmation showed")
            res.status = STOPPED
            return res
        if form.confirmed():
            res.status = SUBMITTED
            return res
        if form.refused():
            res.pressed_submit = False      # the site says it didn't take it
            res.problems.append(REFUSED_NOTE)
            res.status = STOPPED
            return res
        if form.captcha_showing():
            saw_captcha = True      # keep looking: a captcha frame can flash up as the page changes
    res.problems.append("captcha after submit" if saw_captcha else "no confirmation after submitting")
    res.status = STOPPED
    return _hand_over(page, form, res, wait_for_you, log)


def _hand_over(page, form: Page, res: RunResult, wait_for_you: int, log) -> RunResult:
    """In a visible browser, leave the form to you for up to `wait_for_you` seconds."""
    if wait_for_you <= 0:
        return res
    log(f"  {res.company}: over to you ({res.problems[-1]}). Finish the form in the browser window;"
        f" waiting up to {wait_for_you // 60} min.")
    deadline = time.time() + wait_for_you
    while time.time() < deadline:
        try:
            page.wait_for_timeout(2000)
            if form.confirmed():
                res.status = SUBMITTED
                res.problems.append("finished by you")
                return res
        except Exception:  # noqa: BLE001  (the window was closed)
            break
    return res


# ---------------------------------------------------------------- recording

def record(p: dict, res: RunResult) -> None:
    day = res.at[:10]
    out = runs_dir() / day
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{res.id}.json").write_text(json.dumps(res.to_dict(), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    p["run"] = {"status": res.status, "at": res.at, "submit": res.submit, "problems": res.problems,
                "screenshot": res.screenshot}
    path = packets_dir() / f"{res.id}.json"
    try:
        if json.loads(path.read_text(encoding="utf-8")).get("status") == SUBMITTED:
            p["status"] = SUBMITTED     # marked sent meanwhile (by you, or another run): keep it
    except Exception:  # noqa: BLE001
        pass
    if REFUSED_NOTE in res.problems and p.get("status") != SUBMITTED:
        p["status"] = "by_hand"
        p["problems"] = [*(p.get("problems") or []), REFUSED_NOTE]
    if res.pressed_submit and res.status != SUBMITTED and p.get("status") != SUBMITTED:
        # It may have gone through without the runner seeing it: never send it a second time.
        p["status"] = "by_hand"
        p["problems"] = [*(p.get("problems") or []),
                         "Submit was pressed but no confirmation was seen: check your email before applying again"]
    from . import workday
    if res.status == READ:
        # Only a read that saved questions moves the packet on; one that stopped first (stuck on
        # a page, say) keeps NOT_READ, so the next Apply now reads it again.
        done = workday.load_form(res.id, p.get("url", "")) is not None
        note = workday.READ_NOTE if done else workday.NOT_READ
        p["problems"] = [note] + [x for x in res.problems if x != note]
    if workday.NEW_QUESTIONS in res.problems and p.get("status") != SUBMITTED and not res.pressed_submit:
        p["status"] = "by_hand"         # rebuilt with the new questions at the next packet update
        p["problems"] = [workday.NEW_QUESTIONS]
    if res.status == SUBMITTED:
        p["status"] = SUBMITTED
        p["submitted_at"] = res.at
        from .. import tracker
        tracker.apply_marks([{"id": res.id, "applied": "yes"}])
    path.write_text(json.dumps(p, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def _browser(pw, headless: bool, profile_dir: Path | None, log=print):
    """Playwright's own Chromium; Microsoft Edge (also Chromium) when it won't start, as on
    some Windows PCs where the bundled browser can't open a visible window."""
    view = {"width": 1280, "height": 900}
    last = None
    for channel in (None, "msedge", "chrome"):
        opts = {"headless": headless, **({"channel": channel} if channel else {})}
        try:
            if profile_dir:
                return pw.chromium.launch_persistent_context(str(profile_dir), viewport=view, **opts)
            return pw.chromium.launch(**opts).new_context(viewport=view)
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"{'Bundled Chromium' if channel is None else channel} didn't start "
                f"({str(e).splitlines()[0][:100]}); trying the next browser.")
    raise RuntimeError(f"no browser would start: {last}")


def run(submit: bool = False, max_jobs: int = 10, only: list[str] | None = None, headless: bool = True,
        wait_for_you: int = 0, profile_dir: Path | None = None, keep_html: bool = False, log=print) -> dict:
    """Fill (and with submit=True, send) approved packets. Returns counts by result."""
    from playwright.sync_api import sync_playwright
    jobs = sorted(queue(only), key=effort)[:max_jobs]
    reads = sorted(read_queue(only), key=effort)[:max(0, max_jobs - len(jobs))]
    counts = {SUBMITTED: 0, FILLED: 0, STOPPED: 0, FAILED: 0, READ: 0}
    jobs = [*jobs, *reads]
    reading = {p["id"] for p in reads}
    if not jobs:
        log("Nothing approved to apply to.")
        return counts
    shots = runs_dir() / now()[:10]
    log(f"{'Applying to' if submit else 'Dry run (nothing is sent) for'} {len(jobs) - len(reads)} job(s)"
        + (f"; reading the Workday questions of {len(reads)} more (never sent)" if reads else "") + ".")
    with sync_playwright() as pw:
        ctx = _browser(pw, headless, profile_dir, log)
        for p in jobs:
            try:
                page = ctx.new_page()
            except Exception:  # noqa: BLE001  (the browser window was closed: open it again)
                ctx = _browser(pw, headless, profile_dir, log)
                page = ctx.new_page()
            try:
                if p["id"] in reading:
                    from . import workday
                    page.set_default_timeout(10000)
                    res = workday.run_job(page, p, False, "read", shots, log, keep_html)
                else:
                    res = run_one(page, p, submit, shots, wait_for_you if not headless else 0, log, keep_html)
            except Exception as e:  # noqa: BLE001  one job's error must not end the run
                res = RunResult(id=p["id"], company=p.get("company", ""), role=p.get("role", ""), status=FAILED,
                                at=now(), submit=submit, url=p.get("apply_url", ""))
                msg = (str(e).strip().splitlines() or [""])[0][:160]
                res.problems.append(f"runner error: {type(e).__name__}: {msg}")
                shot = shots / f"{p['id']}.png"
                if shot.exists():
                    res.screenshot = str(shot.relative_to(config.DATA_DIR)).replace("\\", "/")
            record(p, res)
            counts[res.status] += 1
            log(f"  {res.company}: {res.status}" + (f" ({'; '.join(res.problems)[:160]})" if res.problems else ""))
            if res.status != STOPPED or headless:
                try:
                    page.close()
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(2)
        try:
            ctx.close()
        except Exception:  # noqa: BLE001
            pass
    log(", ".join(f"{v} {k}" for k, v in counts.items() if v) or "no results")
    return counts
