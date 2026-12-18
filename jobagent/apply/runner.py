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
    """Filling and reading one form, by the portal's own field keys first, then by label."""

    def __init__(self, page, portal: str):
        self.page = page
        self.portal = portal

    def find(self, f: dict):
        key, label = f["key"], f.get("label", "")
        page = self.page
        candidates = []
        if self.portal == "lever":
            candidates += [f"[name='{key}']", f"[name='{key}[]']"]
        candidates += [f"[id='{key}']", f"[name='{key}']"]
        for sel in candidates:
            loc = page.locator(sel)
            if loc.count():
                return loc
        if label:
            loc = page.get_by_label(label, exact=True)
            if loc.count():
                return loc
        return None

    # The container of a field: where its options (radios, checkboxes, buttons) live.
    def container(self, f: dict, loc):
        page = self.page
        if loc is not None:
            for xp in ("xpath=ancestor::fieldset[1]", "xpath=ancestor::*[contains(@class,'field')][1]",
                       "xpath=ancestor::div[2]"):
                c = loc.first.locator(xp)
                if c.count():
                    return c.first
        label = f.get("label", "")
        if label:
            node = page.get_by_text(label, exact=True)
            if node.count():
                return node.first.locator("xpath=ancestor::*[self::fieldset or contains(@class,'field')][1]")
        return None

    def fill(self, f: dict, value) -> str:
        """Fill one field; returns a note when something was off ("" if fine)."""
        kind = f.get("kind", TEXT)
        loc = self.find(f)
        if kind == FILE:
            target = loc if loc is not None and loc.first.get_attribute("type") == "file" else None
            if target is None:
                c = self.container(f, loc)
                target = c.locator("input[type=file]") if c is not None else None
            if target is None or not target.count():
                return "no upload field found"
            path = file_path(str(value))
            if not path.exists():
                return f"file missing: {path.name}"
            target.first.set_input_files(str(path))
            return ""
        if loc is None and kind not in (BOOLEAN, MULTI, SELECT):
            return "field not found on the page"
        el = loc.first if loc is not None else None
        tag = el.evaluate("e => e.tagName.toLowerCase()") if el is not None else ""
        typ = (el.get_attribute("type") or "").lower() if el is not None else ""
        role = (el.get_attribute("role") or "").lower() if el is not None else ""
        values = value if isinstance(value, list) else [value]
        if tag == "select":
            if kind == MULTI:
                el.select_option(label=[str(v) for v in values])
            else:
                el.select_option(label=str(values[0]))
            return ""
        if typ in ("radio", "checkbox") or el is None or (kind in (BOOLEAN, SELECT, MULTI) and tag not in ("input", "textarea")):
            return self._choose(f, loc, [str(v) for v in values])
        if role == "combobox" or (kind in (SELECT, MULTI, LOCATION) and tag == "input"):
            return self._combobox(el, [str(v) for v in values], kind)
        el.fill(str(value))
        return ""

    def _choose(self, f: dict, loc, values: list[str]) -> str:
        if loc is not None and (loc.first.get_attribute("type") or "").lower() in ("radio", "checkbox"):
            # Radios and checkboxes named after the field, with the option as their value (Lever).
            by_value = [loc.locator(f"xpath=self::*[@value={_xpath_str(v)}]") for v in values]
            if all(b.count() for b in by_value):
                for b in by_value:
                    b.first.check(force=True)
                return ""
        c = self.container(f, loc)
        if c is None:
            return "options not found on the page"
        for v in values:
            done = False
            for getter in (lambda: c.get_by_label(v, exact=True), lambda: c.get_by_role("button", name=v, exact=True),
                           lambda: c.get_by_text(v, exact=True)):
                opt = getter()
                if opt.count():
                    opt.first.click()
                    done = True
                    break
            if not done:
                return f"option {v!r} not found"
        return ""

    def _combobox(self, el, values: list[str], kind: str) -> str:
        page = self.page
        for v in values:
            el.click()
            el.fill("")
            typed = v if kind != LOCATION else v.split(",")[0]
            el.type(typed, delay=30)
            option = page.get_by_role("option", name=v, exact=True)
            deadline = time.time() + (8 if kind == LOCATION else 4)
            while not option.count() and time.time() < deadline:
                page.wait_for_timeout(250)
                if kind == LOCATION:
                    option = page.get_by_role("option").filter(has_text=re.compile(re.escape(v.split(",")[0]), re.I))
            if not option.count():
                page.keyboard.press("Escape")
                if kind == LOCATION:
                    el.fill(v)      # no suggestion came up: leave the place as typed
                    continue
                return f"no option {v!r} in the list"
            option.first.click()
        return ""

    def read(self, f: dict):
        kind = f.get("kind", TEXT)
        loc = self.find(f)
        if kind == FILE:
            if loc is not None and loc.first.get_attribute("type") == "file":
                names = loc.first.evaluate("e => Array.from(e.files || []).map(x => x.name).join(', ')")
                if names:
                    return names
            c = self.container(f, loc)
            if c is None:
                return ""
            inp = c.locator("input[type=file]")
            names = inp.first.evaluate("e => Array.from(e.files || []).map(x => x.name).join(', ')") if inp.count() else ""
            return names or c.inner_text()
        if loc is None:
            c = self.container(f, None)
            return self._checked(c) if c is not None else ""
        el = loc.first
        tag = el.evaluate("e => e.tagName.toLowerCase()")
        typ = (el.get_attribute("type") or "").lower()
        if tag == "select":
            got = el.evaluate("e => Array.from(e.selectedOptions).map(o => o.textContent.trim())")
            return got if kind == MULTI else (got[0] if got else "")
        if typ in ("radio", "checkbox"):
            got = [x for x in loc.evaluate_all("els => els.filter(e => e.checked).map(e => e.value)")]
            if got:
                return got if kind == MULTI else got[0]
        if typ in ("radio", "checkbox") or tag not in ("input", "textarea"):
            return self._checked(self.container(f, loc))
        if (el.get_attribute("role") or "") == "combobox" or kind in (SELECT, MULTI, LOCATION):
            c = self.container(f, loc)
            text = c.inner_text() if c is not None else el.input_value()
            return text
        return el.input_value()

    def _checked(self, c) -> str | list[str]:
        if c is None:
            return ""
        got = c.evaluate("""c => {
          const out = [];
          c.querySelectorAll('input[type=radio]:checked, input[type=checkbox]:checked').forEach(i => {
            const l = (i.labels && i.labels[0]) ? i.labels[0].textContent : (i.getAttribute('aria-label') || i.value);
            out.push((l || '').trim());
          });
          c.querySelectorAll('[aria-pressed=true], [aria-checked=true], [data-selected=true]').forEach(b => out.push(b.textContent.trim()));
          return out;
        }""")
        return got if len(got) != 1 else got[0]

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


def _xpath_str(s: str) -> str:
    if "'" not in s:
        return f"'{s}'"
    if '"' not in s:
        return f'"{s}"'
    return "concat(" + ", \"'\", ".join(f"'{part}'" for part in s.split("'")) + ")"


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

def run_one(browser_page, p: dict, submit: bool, shots: Path, wait_for_you: int = 0, log=print,
            keep_html: bool = False) -> RunResult:
    res = RunResult(id=p["id"], company=p.get("company", ""), role=p.get("role", ""), status=FAILED,
                    at=now(), submit=submit, url=p.get("apply_url", ""))
    page = browser_page
    try:
        page.goto(p["apply_url"], wait_until="domcontentloaded", timeout=45000)
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception as e:  # noqa: BLE001
        res.problems.append(f"page didn't load: {type(e).__name__}")
        return res
    if p.get("portal") == "ashby" and not page.locator("input, textarea").count():
        tab = page.get_by_role("tab", name=re.compile("application", re.I))
        if tab.count():
            tab.first.click()
            page.wait_for_timeout(1500)
    form = Page(page, p.get("portal", ""))
    fields = [f for f in p.get("fields") or [] if wanted_value(f) is not None]
    for f in fields:
        value = wanted_value(f)
        try:
            note = form.fill(f, value)
        except Exception as e:  # noqa: BLE001
            note = f"couldn't fill: {type(e).__name__}"
        res.fields.append(FieldResult(f["key"], f.get("label", ""), value, note=note))
    page.wait_for_timeout(800)
    for f, r in zip(fields, res.fields):
        try:
            r.got = form.read(f)
        except Exception as e:  # noqa: BLE001
            r.got, r.note = "", r.note or f"couldn't read back: {type(e).__name__}"
        r.ok = not r.note and same(r.wanted, r.got, f.get("kind", TEXT))
    bad = [r for r in res.fields if not r.ok]
    if bad:
        res.problems.append(f"{len(bad)} field(s) didn't read back as approved: "
                            + "; ".join(r.label[:60] for r in bad[:6]))
    extra = unknown_required(page, p.get("fields") or [])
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
        if profile_dir:
            ctx = pw.chromium.launch_persistent_context(str(profile_dir), headless=headless,
                                                        viewport={"width": 1280, "height": 900})
        else:
            ctx = pw.chromium.launch(headless=headless).new_context(viewport={"width": 1280, "height": 900})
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
