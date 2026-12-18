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
PORTALS = ("greenhouse", "ashby", "lever")

# What the page says once an application went through.
CONFIRMED = re.compile(r"thank(s| you) for (your )?appl|application (has been |was )?(received|submitted)|"
                       r"we.?ve received your application|successfully submitted|application submitted", re.I)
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

    def to_dict(self) -> dict:
        return asdict(self)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def runs_dir() -> Path:
    return config.DATA_DIR / "runs"


# ---------------------------------------------------------------- the queue

def queue(only: list[str] | None = None) -> list[dict]:
    """Approved packets not yet submitted, on a portal the runner fills, oldest approval first."""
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
        out.append(p)
    return sorted(out, key=lambda p: p.get("approved_at") or "")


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
        # Location pickers show the place they matched: "Bedford, NS, Canada" for "Bedford, Nova Scotia, Canada".
        first = _norm(str(wanted).split(",")[0])
        return bool(first) and first in _norm(got)
    w, g = _norm(wanted), _norm(got)
    if kind in (TEXT, LONG_TEXT) and w.startswith("https://") and not g.startswith("http"):
        g = "https://" + g
    return w == g


# ---------------------------------------------------------------- the browser

class Page:
    """Filling and reading one form. Each field is found by its container on the page
    (the block holding its label and controls), from the portal's own field key, then
    from its label; filling and reading then work on whatever control the block holds."""

    def __init__(self, page, portal: str):
        self.page = page
        self.portal = portal
        self.entered: dict[str, str] = {}   # field key -> what was typed instead (a date for "Immediately")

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
            for group in (f"[aria-labelledby={_css_str('upload-label-' + key)}]", f"[aria-labelledby={_css_str(key + '-label')}]"):
                c = page.locator(group)
                if c.count():
                    return c.first.locator("xpath=ancestor-or-self::div[contains(@class,'field-wrapper')][1]").first \
                        if c.first.locator("xpath=ancestor::div[contains(@class,'field-wrapper')]").count() else c.first
            ids = [key] + (["candidate-location"] if key == "location" else [])
            for i in ids:
                el = self._by_id(i)
                if el is not None:
                    wrap = el.first.locator("xpath=ancestor::div[contains(@class,'field-wrapper')][1]")
                    return wrap.first if wrap.count() else el.first.locator("xpath=..")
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

    # ------------------------------------------------------------ filling

    def fill(self, f: dict, value) -> str:
        """Fill one field; returns a note when something was off ("" if fine)."""
        kind = f.get("kind", TEXT)
        c = self.container(f)
        if c is None:
            return "field not found on the page"
        values = [str(v) for v in value] if isinstance(value, list) else [str(value)]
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
            if kind == MULTI:
                sel.first.select_option(label=values)
            else:
                sel.first.select_option(label=values[0])
            return ""
        if kind in (TEXT, LONG_TEXT):
            tel = c.locator("input[type=tel]")
            if tel.count():
                return self._phone(c, tel.first, values[0])
        combo = c.locator("input[role=combobox], input.select__input, input[aria-autocomplete=list], input.location-input")
        if combo.count() and kind not in (TEXT, LONG_TEXT):
            return self._combobox(combo.first, values, kind)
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
            m = re.search(r"\d[\d,]*(\.\d+)?", text)
            if not m:
                return "number field: the answer has no number"
            text = m.group(0).replace(",", "")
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
            note = self._combobox(country.first, [self.COUNTRY_BY_CODE[code]], SELECT)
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

    def _combobox(self, el, values: list[str], kind: str) -> str:
        page = self.page
        for v in values:
            el.click()
            if kind != MULTI:
                el.fill("")     # in a multi-select, clearing would remove the last choice
            typed = v.split(",")[0] if kind == LOCATION else v
            el.type(typed, delay=40)
            want = re.compile(r"^\s*" + re.escape(v) + r"\s*$", re.I)
            loose = re.compile(re.escape(typed), re.I)
            deadline = time.time() + (10 if kind == LOCATION else 5)
            pick = None
            while time.time() < deadline:
                page.wait_for_timeout(300)
                opts = page.locator("[role=option], [class*='select__option'], .dropdown-results > div")
                exact = opts.filter(has_text=want)
                if exact.count():
                    pick = exact.first
                    break
                if kind == LOCATION and opts.filter(has_text=loose).count():
                    pick = opts.filter(has_text=loose).first
                    break
            if pick is None:
                page.keyboard.press("Escape")
                if kind == LOCATION:
                    el.fill(v)      # no suggestion came up: leave the place as typed
                    continue
                return f"no option {v!r} in the list"
            pick.click()
            page.wait_for_timeout(300)
        return ""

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
        for fr in self.page.locator(CAPTCHA_FRAMES).all():
            try:
                if fr.is_visible():
                    box = fr.bounding_box()
                    if box and box["width"] > 100 and box["height"] > 100:
                        return True
            except Exception:  # noqa: BLE001  (a frame can go while we look)
                continue
        return False

    def confirmed(self) -> bool:
        try:
            return bool(CONFIRMED.search(self.page.inner_text("body")))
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
    if not _open(page, p):
        res.problems.append("the form didn't load")
        return res
    form = Page(page, p.get("portal", ""))
    fields = [f for f in p.get("fields") or [] if wanted_value(f) is not None]
    for f in fields:
        value = wanted_value(f)
        try:
            note = form.fill(f, value)
        except Exception as e:  # noqa: BLE001
            note = f"couldn't fill: {type(e).__name__}: {str(e).splitlines()[0][:120]}"
        res.fields.append(FieldResult(f["key"], f.get("label", ""), value, note=note))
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
    extra = [e for e in unknown_required(page, p.get("fields") or [])
             if not (_norm(e) == "country" and page.locator("fieldset.phone-input").count())]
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
    button.click()
    deadline = time.time() + 40
    while time.time() < deadline:
        page.wait_for_timeout(1000)
        if form.confirmed():
            res.status = SUBMITTED
            return res
        if form.captcha_showing():
            res.problems.append("captcha after submit")
            res.status = STOPPED
            return _hand_over(page, form, res, wait_for_you, log)
    res.problems.append("no confirmation after submitting")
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
    if res.status == SUBMITTED:
        p["status"] = SUBMITTED
        p["submitted_at"] = res.at
        from .. import tracker
        tracker.apply_marks([{"id": res.id, "applied": "yes"}])
    (packets_dir() / f"{res.id}.json").write_text(json.dumps(p, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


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
    jobs = queue(only)[:max_jobs]
    counts = {SUBMITTED: 0, FILLED: 0, STOPPED: 0, FAILED: 0}
    if not jobs:
        log("Nothing approved to apply to.")
        return counts
    shots = runs_dir() / now()[:10]
    log(f"{'Applying to' if submit else 'Dry run (nothing is sent) for'} {len(jobs)} job(s).")
    with sync_playwright() as pw:
        ctx = _browser(pw, headless, profile_dir, log)
        for p in jobs:
            page = ctx.new_page()
            res = run_one(page, p, submit, shots, wait_for_you if not headless else 0, log, keep_html)
            record(p, res)
            counts[res.status] += 1
            log(f"  {res.company}: {res.status}" + (f" ({'; '.join(res.problems)[:160]})" if res.problems else ""))
            if res.status != STOPPED or headless:
                page.close()
            time.sleep(2)
        ctx.close()
    log(", ".join(f"{v} {k}" for k, v in counts.items() if v) or "no results")
    return counts
