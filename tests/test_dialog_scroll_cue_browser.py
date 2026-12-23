"""The scroll cue in a short window (#306, D-UI-3307). The 960x640 minimum window
(kestrel/desktop/shell.py MIN_SIZE) at 200% zoom is 480x320 CSS px. There every dialog.sf-dialog
built on .sf-form scrolls as one column with its button row pinned (D-UI-3306), so a dialog that
holds more than fits looked cut off. The rule, for each of the five dialogs (Run now, Score again,
the update dialog, What's new, the first-run break):

- it opens at the top, its title in view, whatever control it focuses first;
- the app's own scroll cue (KUI.cue, kestrel-ui.js; .k-cue in components.css) shows in its button
  row while there is more below, and goes away at the end and comes back when scrolled up again;
- the cue covers no text and no control, keyboard scrolling drives it like the wheel does, and
  a click on it pages the dialog down;
- under reduced motion it neither bobs nor fades; light and dark take its colors from the tokens;
- a dialog with nothing more to show never shows one, and a tall window never shows one.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. Chromium (Edge first) and
WebKit, the engine closest to the macOS app's WKWebView. KESTREL_SHOT_DIR saves each dialog at the
top and scrolled to its end."""

from __future__ import annotations

import asyncio
import os

import pytest

from tests.browser import _wrap_browser, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.shot_dir import save_shot

pytestmark = [
    pytest.mark.usefixtures("example_operator_profile"),
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
]

NEWER = "99.0.0"
SHORT = {"width": 480, "height": 320}

# Each dialog: the page it opens from, and its selector.
DIALOGS = {
    "run-now": ("/", "[data-testid=run-now-dialog]"),
    "score-again": ("/", "[data-testid=score-again-dialog]"),
    "update": ("/help", "[data-testid=update-dialog]"),
    "whats-new": ("/", "[data-testid=whats-new-card]"),
    "first-run-break": ("/", "[data-testid=first-run-break]"),
}
# With these invented notes every one of the five holds more than fits at 480x320.
LONGER = ("run-now", "score-again", "update", "whats-new", "first-run-break")


def _feed() -> dict:
    """Invented release notes: one newer release for the update dialog, and one for this version
    so What's new has something to show."""
    import kestrel

    notes = ("### Changed\n- **Searches start faster** when a board answers slowly\n"
             "- A longer line of notes that wraps inside the dialog at the smallest window\n"
             "- The bell panel keeps its place when it reloads\n")
    return {
        "schema": 1, "version": NEWER, "published_at": "2026-10-01T00:00:00Z",
        "download_page": "https://kestrelapp.co/download", "downloads": {},
        "releases": [{"version": NEWER, "date": "2026-10-01", "notes_md": notes},
                     {"version": kestrel.__version__, "date": "2026-09-01", "notes_md": notes}],
    }


def _seed(which: str) -> int:
    """This test's own throwaway database (conftest gives every test a fresh data home): three
    searches, one scored opening, an update on offer, and the dialog-specific state."""
    from kestrel.db import migrate
    from kestrel.db.engine import forget_engine, get_sessionmaker, reset_engine
    from kestrel.db.models import Opportunity, Source
    from kestrel.services import onboarding as ob
    from kestrel.services import updater

    async def go() -> int:
        await reset_engine()
        migrate.run_migrations()
        async with get_sessionmaker()() as s:
            o = Opportunity(track="employment", opp_type="job_posting",
                            title="Senior Operations Analyst", org_name="Pinecrest Clinics",
                            stage="t2_done")
            s.add(o)
            s.add_all([Source(track="employment", kind="greenhouse", name=n, enabled=True)
                       for n in ("Meridian board", "Harbor board", "Larkspur board")])
            if which == "first-run-break":
                await ob.mark_first_run_break(s)
            await s.commit()
            oid = o.id
            state = updater.UpdateState(
                disclosure_shown=True, latest_version=NEWER,
                download_page=updater.DOWNLOAD_PAGE, cached_feed=_feed(),
                upgraded_from="0.0.1" if which == "whats-new" else None)
            await updater.save_state(s, state)
        forget_engine()
        return oid

    return asyncio.run(go())


@pytest.fixture(params=["chromium", "webkit"])
def engine(request):
    return request.param


@pytest.fixture
def served(request, monkeypatch, engine):
    """This test's dialog state seeded first, then a server on the throwaway data home and a
    browser of the requested engine. The dialog comes from the test's own "which" parameter."""
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server

    async def no_hosted(_settings):
        return ("", None, [], [], {}, None)

    monkeypatch.setattr("kestrel.web.pages.rescore._local_models",
                        lambda settings: (["kestrel-tier3:latest"], None))
    monkeypatch.setattr("kestrel.web.pages.rescore._hosted_models", no_hosted)
    which = request.node.callspec.params["which"]
    oid = _seed(which)
    with running_server(worker=False) as base, sync_playwright() as p:
        if engine == "webkit":
            try:
                browser = _wrap_browser(p.webkit.launch())
            except Error as exc:  # not installed: say so, never pass silently
                pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")
        else:
            browser = launch_sync(p)
        yield base, browser, oid
        browser.close()


def _shot(page, name: str) -> None:
    save_shot(page, name, full_page=False)


def _open(page, base: str, which: str, oid: int) -> str:
    path, sel = DIALOGS[which]
    page.goto(f"{base}{path}")
    if which == "run-now":
        page.wait_for_selector("[data-testid=scan-now]")
        wait_for_layout(page)
        page.get_by_test_id("scan-now").click()
    elif which == "score-again":
        page.wait_for_selector("[data-testid=scan-now]")
        wait_for_layout(page)
        page.evaluate("""oid => {
          const box = document.createElement('span');
          box.className = 'score-again';
          box.innerHTML = '<button class="score-again-btn" type="button">Score again</button>'
            + '<span class="score-again-slot" id="g4-slot"></span>';
          document.body.appendChild(box);
          htmx.ajax('GET', '/rescore/choose?opp_ids=' + oid, {target: '#g4-slot',
                                                             swap: 'innerHTML'});
        }""", oid)
    elif which == "update":
        page.wait_for_selector("[data-testid=update-banner]")
        wait_for_layout(page)
        page.get_by_test_id("update-details-toggle").click()
        page.get_by_test_id("update-whats-new").click()
    page.wait_for_function(f"(document.querySelector('{sel}') || {{}}).open === true")
    wait_for_layout(page)
    return sel


# Where the dialog is scrolled to, where its title sits, and the state of its cue.
STATE_JS = """(sel) => {
  const d = document.querySelector(sel);
  const h = d.querySelector('h2'), c = d.querySelector('.k-cue--down');
  const r = d.getBoundingClientRect(), t = h.getBoundingClientRect();
  const cue = c && {show: c.classList.contains('is-show'),
                    opacity: +getComputedStyle(c).opacity, display: getComputedStyle(c).display,
                    inFoot: !!c.closest('.sf-foot'), rect: c.getBoundingClientRect().toJSON()};
  return {top: d.scrollTop, max: d.scrollHeight - d.clientHeight,
          titleTop: t.top, titleBottom: t.bottom, dlgTop: r.top, dlgBottom: r.bottom, cue}; }"""
# A shown cue, at rest: the class, and a fade that has finished.
SHOWN_JS = """(sel) => { const c = document.querySelector(sel + ' .k-cue--down');
  return !!c && c.classList.contains('is-show') && +getComputedStyle(c).opacity > 0.9; }"""
HIDDEN_JS = """(sel) => { const c = document.querySelector(sel + ' .k-cue--down');
  return !c || getComputedStyle(c).display === 'none'
    || (!c.classList.contains('is-show') && +getComputedStyle(c).opacity < 0.05); }"""
# Text or a control under a shown cue in the dialog (the page cue's own check,
# tests/test_profile_browser.py _TEXT_UNDER_CUE_JS, scoped to the dialog). Only what would be seen
# there without the cue counts: content scrolled behind the pinned button row is the row's, not
# the cue's, so a point counts when the first thing under the cue there is that content.
COVERED_JS = """(sel) => {
  const d = document.querySelector(sel);
  const cues = [...d.querySelectorAll('.k-cue.is-show')].map(c => c.getBoundingClientRect());
  const hits = [], rg = document.createRange();
  const seen = (el, b) => cues.some(q => {
    if (b.width < 1 || b.height < 1 || b.right <= q.left || b.left >= q.right
        || b.bottom <= q.top || b.top >= q.bottom) return false;
    const x = (Math.max(b.left, q.left) + Math.min(b.right, q.right)) / 2;
    const y = (Math.max(b.top, q.top) + Math.min(b.bottom, q.bottom)) / 2;
    const under = document.elementsFromPoint(x, y).find(e => !e.closest('.k-cue'));
    return !!under && (under === el || el.contains(under) || under.contains(el)); });
  const w = document.createTreeWalker(d, NodeFilter.SHOW_TEXT);
  for (let n = w.nextNode(); n; n = w.nextNode()) {
    const el = n.parentElement;
    if (!n.nodeValue.trim() || !el || el.closest('.k-cue, [hidden]')) continue;
    rg.selectNodeContents(n);
    for (const b of rg.getClientRects()) {
      if (seen(el, b)) hits.push(n.nodeValue.trim().slice(0, 30));
    }
  }
  const ctl = 'a, button, input, select, textarea, label, img, svg, video, iframe, [role=button]';
  for (const el of d.querySelectorAll(ctl)) {
    if (el.closest('.k-cue, [hidden]') || !el.getClientRects().length) continue;
    if (getComputedStyle(el).visibility === 'hidden') continue;
    for (const b of el.getClientRects()) if (seen(el, b)) hits.push(el.outerHTML.slice(0, 40));
  }
  return hits; }"""
SETTLED_JS = """(sel) => { const t = document.querySelector(sel).scrollTop;
  const w = window.__kSettle || (window.__kSettle = {t: NaN, n: 0});
  if (t === w.t) { w.n += 1; } else { w.t = t; w.n = 0; }
  return w.n >= 5; }"""


def _settled(page, sel: str) -> None:
    page.evaluate("window.__kSettle = null")
    page.wait_for_function(SETTLED_JS, arg=sel, polling="raf")
    wait_for_layout(page)


def _to_end(page, sel: str) -> None:
    page.mouse.move(240, 120)
    for _ in range(15):
        page.mouse.wheel(0, 400)
    _settled(page, sel)


def _context(browser, theme: str = "light", reduced: str = "no-preference", size=SHORT):
    return browser.new_context(viewport=size, device_scale_factor=2, color_scheme=theme,
                               reduced_motion=reduced)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("which", sorted(DIALOGS))
def test_each_short_window_dialog_opens_at_its_title(served, engine, which, theme):
    """Run now focuses its chosen option and the first-run break its button, and both used to
    open scrolled with the title out of sight. Every dialog opens at scrollTop 0, title in view."""
    base, browser, oid = served
    ctx = _context(browser, theme)
    try:
        page = ctx.new_page()
        sel = _open(page, base, which, oid)
        _settled(page, sel)
        _shot(page, f"{which}-{engine}-{theme}-top")
        m = page.evaluate(STATE_JS, sel)
        _to_end(page, sel)
        _shot(page, f"{which}-{engine}-{theme}-end")
        assert m["top"] == 0, (which, m)
        assert m["titleTop"] >= m["dlgTop"] and m["titleBottom"] <= m["dlgBottom"], (which, m)
        assert m["max"] > 40, (which, m)  # each of the five holds more than fits here
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("which", LONGER)
def test_the_cue_shows_while_more_is_below_and_goes_at_the_end(served, engine, which, theme):
    """At the top the cue shows in the button row and covers nothing; scrolled to the end it goes;
    scrolled back up it returns. Its colors are the theme's tokens."""
    base, browser, oid = served
    ctx = _context(browser, theme)
    try:
        page = ctx.new_page()
        sel = _open(page, base, which, oid)
        page.wait_for_function(SHOWN_JS, arg=sel)
        m = page.evaluate(STATE_JS, sel)
        assert m["cue"]["inFoot"], m
        assert m["cue"]["rect"]["top"] >= m["dlgTop"], m
        assert m["cue"]["rect"]["bottom"] <= m["dlgBottom"], m
        assert page.evaluate(COVERED_JS, sel) == []
        colors = page.evaluate("""(sel) => {
          const c = document.querySelector(sel + ' .k-cue--down'), s = getComputedStyle(c);
          const probe = document.createElement('i');
          c.parentElement.appendChild(probe);
          probe.style.color = 'var(--brand)'; probe.style.background = 'var(--paper)';
          const p = getComputedStyle(probe), out = [s.color, p.color, s.backgroundColor,
                                                   p.backgroundColor];
          probe.remove(); return out; }""", sel)
        assert colors[0] == colors[1] and colors[2] == colors[3], colors
        _to_end(page, sel)
        page.wait_for_function(HIDDEN_JS, arg=sel)
        assert page.evaluate(COVERED_JS, sel) == []
        page.mouse.wheel(0, -200)
        _settled(page, sel)
        page.wait_for_function(SHOWN_JS, arg=sel)
        assert page.evaluate(COVERED_JS, sel) == []
    finally:
        ctx.close()


@pytest.mark.parametrize("which", ["run-now", "update"])
def test_keyboard_scrolling_drives_the_cue_and_a_click_pages_down(served, engine, which):
    """End (from the focused button row) takes the dialog to its end and the cue goes; Home brings
    it back with the cue. A click on the cue pages the dialog down. The cue never takes focus."""
    base, browser, oid = served
    ctx = _context(browser)
    try:
        page = ctx.new_page()
        sel = _open(page, base, which, oid)
        page.wait_for_function(SHOWN_JS, arg=sel)
        page.locator(f"{sel} .sf-foot .k-btn").last.focus()
        page.keyboard.press("End")
        _settled(page, sel)
        m = page.evaluate(STATE_JS, sel)
        assert m["top"] >= m["max"] - 1, m
        page.wait_for_function(HIDDEN_JS, arg=sel)
        page.keyboard.press("Home")
        _settled(page, sel)
        assert page.evaluate(STATE_JS, sel)["top"] == 0
        page.wait_for_function(SHOWN_JS, arg=sel)
        focused = page.evaluate("document.activeElement.className")
        page.locator(f"{sel} .k-cue--down").click()
        _settled(page, sel)
        assert page.evaluate(STATE_JS, sel)["top"] > 40
        assert page.evaluate("document.activeElement.className") == focused
        assert page.evaluate(
            f"document.querySelector('{sel} .k-cue--down').tabIndex") == -1
    finally:
        ctx.close()


@pytest.mark.parametrize("which", ["run-now"])
def test_under_reduced_motion_the_cue_neither_bobs_nor_fades(served, engine, which):
    base, browser, oid = served
    ctx = _context(browser, reduced="reduce")
    try:
        page = ctx.new_page()
        sel = _open(page, base, which, oid)
        page.wait_for_function(SHOWN_JS, arg=sel)
        m = page.evaluate("""(sel) => {
          const c = document.querySelector(sel + ' .k-cue--down');
          return [getComputedStyle(c).transitionDuration,
                  getComputedStyle(c.querySelector('svg')).animationName,
                  c.getAnimations({subtree: true}).length]; }""", sel)
        assert m[0] == "0s" and m[1] == "none" and m[2] == 0, m
    finally:
        ctx.close()


# The cue's verdict is written on every update (data-k-cue-checked counts them), so "no cue" is
# read after the dialog has been checked at rest, not after a sleep.
CHECKED_JS = """(sel) => { const d = document.querySelector(sel);
  return !!d && +(d.dataset.kCueChecked || 0) > 0; }"""


@pytest.mark.parametrize("which", ["whats-new"])
def test_no_cue_when_the_dialog_holds_no_more(served, engine, which):
    """At 480x470 the short-window rule still holds (under 480 px tall) and What's new fits
    whole: it is checked, and no cue shows."""
    base, browser, oid = served
    ctx = _context(browser, size={"width": 480, "height": 470})
    try:
        page = ctx.new_page()
        sel = _open(page, base, which, oid)
        _settled(page, sel)
        page.wait_for_function(CHECKED_JS, arg=sel)
        m = page.evaluate(STATE_JS, sel)
        assert m["max"] <= 4, m
        assert page.evaluate(HIDDEN_JS, sel), m
    finally:
        ctx.close()


@pytest.mark.parametrize("which", ["run-now"])
def test_no_cue_in_a_tall_window(served, engine, which):
    """In a tall window the dialog does not scroll as one column, and no cue shows."""
    base, browser, oid = served
    ctx = _context(browser, size={"width": 1280, "height": 900})
    try:
        page = ctx.new_page()
        sel = _open(page, base, which, oid)
        _settled(page, sel)
        page.wait_for_function(CHECKED_JS, arg=sel)
        assert page.evaluate(HIDDEN_JS, sel), page.evaluate(STATE_JS, sel)
    finally:
        ctx.close()
