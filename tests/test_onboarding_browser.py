"""Onboarding in a real browser (UI overhaul parity check against the locked mockup,
the locked design mockup (kept privately)). Light and dark at 1280 and 1680, every one
of the six steps: no overlap, no wrapped titles, buttons or pills, no sideways scroll, the help
column beside the step, and the footer inside the window; then the interactions the mockup demos
(modes, fold, chips, the primary's gate, the near-minimum switch).

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. The browser is the Edge
already on the machine, else a Playwright Chromium (tests/browser.py). Set KESTREL_SHOT_DIR to a
folder to also save a screenshot of every case. The server runs on the test's own throwaway data
directory, never the real one."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from kestrel.llm import consent
from tests.browser import (
    LINES_JS,
    TIMER_PROBE_JS,
    assert_page_remounts_clean,
    default_timeout_ms,
    launch_sync,
    wait_for_layout,
)
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_LINES = LINES_JS

_KIDS = """el => Array.from(el.children).filter(e => e.offsetParent !== null)
  .map(e => { const b = e.getBoundingClientRect();
    return {t: (e.textContent || '').trim().slice(0, 30), l: b.left, r: b.right, tp: b.top,
            bt: b.bottom}; })"""

STEPS = ("welcome", "models", "about", "resume", "wants", "searches")


def _overlaps(a, b) -> bool:
    return a["l"] < b["r"] - 1 and b["l"] < a["r"] - 1 and a["tp"] < b["bt"] - 1 \
        and b["tp"] < a["bt"] - 1


def _seed() -> None:
    """A first-run install that has answered everything: both tracks, a name, a resume, terms
    and places, so every step shows its filled state and the searches step has real lines."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db import migrate
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import DocMaster
    from kestrel.services import onboarding as ob
    from kestrel.services import profile_edit as pe
    from kestrel.services import tracks as tracks_svc

    migrate.run_migrations(paths.db_path())
    about = {"first_name": "Jordan", "last_name": "Rivera", "email": "jordan@example.com",
             "location": "Columbus, OH"}
    for track in tracks_svc.BOTH:
        pe.save_section(track, "about", pe.section_from_form("about", about))
    pe.save_section("employment", "employment", pe.section_from_form("employment", {
        "target_titles": "Operations Analyst\nProcess Analyst", "comp_floor_usd": "65000",
        "mode_remote": "on", "seniority_floor": "", "comp_floor_margin_pct": "0"}))
    pe.save_section("consulting", "consulting", pe.section_from_form("consulting", {
        "service_lines": "Process audits\nInterim lead", "day_rate_floor": "650",
        "min_engagement_days": "20"}))
    for track in tracks_svc.BOTH:
        pe.save_section(track, "location", pe.section_from_form("location", {
            "onsite_metros": "Columbus, OH\nDublin, OH", "remote_ok": "on",
            "remote_country_allowlist": "US"}))

    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                await tracks_svc.save_enabled(s, list(tracks_svc.BOTH))
                s.add(DocMaster(track="employment", name="Imported resume", doc_kind="resume"))
                state = ob.OnboardingState(visited=list(ob.STEP_KEYS[:4]), skipped=[])
                await ob.save(s, state)
                from kestrel.db.models import Setting

                s.add(Setting(key=consent.MODE_KEY, value="local"))
                s.add(Setting(key=consent.CHOICE_KEY, value="both"))
                await s.commit()
        finally:
            await engine.dispose()

    asyncio.run(go())


def _in_thread(fn, *args, **kwargs) -> None:
    """Run a sync helper that calls asyncio.run on its own thread: Playwright's sync API keeps an
    event loop running on the test thread."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(fn, *args, **kwargs).result()


@pytest.fixture
def live(monkeypatch):
    """A server on the test's own throwaway data directory (the autouse _isolate_data_home gives
    each test a fresh one) with Ollama faked as down and a 4080, and a browser."""
    from playwright.sync_api import sync_playwright

    from kestrel.llm import profiles
    from kestrel.services import setup_state as ss
    from kestrel.services import tracks as tracks_svc
    from kestrel.web.serve import running_server
    from tests.test_setup_page import HW_4080, FakeOllama

    monkeypatch.setattr(profiles, "detect_hardware", lambda: HW_4080)
    monkeypatch.setattr(ss, "OllamaClient", FakeOllama)
    FakeOllama.state = {"up": False, "tags": []}
    ss.forget_hardware()
    ss.reset_actions()
    tracks_svc.forget_cache()
    _seed()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser
        browser.close()


def _jump(step: str, **fields) -> None:
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.services import onboarding as ob

    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                state = await ob.load(s) or ob.OnboardingState()
                state.step = step
                for k, v in fields.items():
                    setattr(state, k, v)
                await ob.save(s, state)
                await s.commit()
        finally:
            await engine.dispose()

    asyncio.run(go())


_WIDE = """body => { const r = body.getBoundingClientRect(); const out = [];
  for (const e of body.querySelectorAll('*')) { const b = e.getBoundingClientRect();
    if (b.width > 0 && b.right > r.right + 1) out.push(e.tagName + '.' + e.className + ' '
      + Math.round(b.right - r.right)); }
  return [body.scrollWidth, body.clientWidth, ...out.slice(0, 8)]; }"""


def _open(live, theme: str, width: int, step: str, probe: bool = False):
    base, browser = live
    _in_thread(_jump, step)
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    page = ctx.new_page()
    page.add_init_script("window.__errs=[];addEventListener('error',e=>__errs.push(e.message))")
    if probe:
        page.add_init_script(TIMER_PROBE_JS)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{base}/onboarding")
    page.wait_for_selector(f'#ob-step[data-step="{step}"]')
    wait_for_layout(page)
    return ctx, page, errors


def _clear_chips(page, name: str) -> None:
    sel = f'[data-pf-chips="{name}"] [data-pf-chip-remove]'
    for _ in range(20):
        first = page.query_selector(sel)
        if first is None:
            return
        first.click()
    raise AssertionError(f"chips of {name} would not clear: " + str(page.evaluate("window.__errs")))


def _shot(page, theme, width, step, suffix="") -> None:
    out = os.environ.get("KESTREL_SHOT_DIR")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(out) / f"onboarding-{step}{suffix}-{theme}-{width}.png"))


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1680])
@pytest.mark.parametrize("step", STEPS)
def test_no_overlap_no_wrapping_no_sideways_scroll(live, theme, width, step):
    ctx, page, errors = _open(live, theme, width, step)
    try:
        _shot(page, theme, width, step)
        assert not errors, errors
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        body = page.query_selector(".ob-body")
        # Measure the settled layout: a spinner's rotation and the pane's slide-in change the
        # scroll box from frame to frame (clipped by overflow-x, so never visible to the operator).
        page.emulate_media(reduced_motion="reduce")
        page.wait_for_timeout(50)
        assert page.evaluate("e => e.scrollWidth <= e.clientWidth + 1", body) is True, (
            page.evaluate(_WIDE, body))
        # No sidebar and no top bar: the wizard is the whole window.
        assert page.is_visible(".side") is False and page.is_visible(".topbar") is False
        wiz = page.evaluate("""() => { const b = document.querySelector('.ob-wiz')
          .getBoundingClientRect(); return [b.left, b.right, b.top, b.bottom, innerWidth]; }""")
        assert wiz[0] <= 1 and wiz[1] >= wiz[4] - 1
        # Titles, step pill, progress labels, buttons and pills stay on one line.
        for sel in ("h1", ".ob-step", ".ob-pl", ".ob-pc", ".ob-foot .k-btn", ".ob-title p",
                    ".k-pill", ".ob-c h4", ".ob-sec", ".ob-pane .k-btn", ".k-hcard h3"):
            for el in page.query_selector_all(sel):
                if el.is_visible():
                    assert page.evaluate(_LINES, el) <= 1, (sel, theme, width, el.inner_text()[:40])
        # No two siblings in these rows overlap.
        for container in (".ob-brand", ".ob-prog", ".ob-foot", ".ob-ch", ".ob-hw", ".ob-flow",
                          ".ob-road", ".ob-keyrow", ".ob-fields", ".ob-two", ".ob-srch"):
            for group in page.query_selector_all(container):
                if not group.is_visible():
                    continue
                kids = page.evaluate(_KIDS, group)
                for i, a in enumerate(kids):
                    for b in kids[i + 1:]:
                        assert not _overlaps(a, b), (container, a, b, theme, width)
        # The help column sits beside the step at both widths (310px or 360px wide), top-aligned
        # with the first card, and the footer is inside the window.
        main = page.evaluate(_KIDS, page.query_selector(".ob-pane"))
        main_box = page.evaluate("""() => { const b = document.querySelector('.ob-main')
          .getBoundingClientRect(); const h = document.querySelector('.ob-help')
          .getBoundingClientRect(); return {ml: b.left, mr: b.right, mt: b.top, hl: h.left,
          hr: h.right, ht: h.top, hw: h.width}; }""")
        assert main_box["hl"] >= main_box["mr"] - 1, main_box
        assert main_box["hw"] <= 365 and main_box["ht"] <= main_box["mt"] + 4, main_box
        assert main
        foot = page.evaluate("""() => { const b = document.querySelector('.ob-foot')
          .getBoundingClientRect(); return [b.top, b.bottom, innerHeight]; }""")
        assert foot[1] <= foot[2] + 1 and foot[0] >= 0
        # Progress row: six items, one current, with the step pill agreeing.
        items = page.query_selector_all(".ob-pi")
        assert len(items) == 6
        assert page.inner_text(".ob-step") == f"Step {STEPS.index(step) + 1} of 6"
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_models_cards_fold_open_and_the_online_card_gates_connect(live, theme):
    ctx, page, errors = _open(live, theme, 1280, "models")
    try:
        # Both is chosen in the seed: the local box, the online card and the flow card are shown.
        for tid in ("ob-local-card", "ob-online-card", "ob-flow"):
            assert page.is_visible(f'[data-testid="{tid}"]'), tid
        _shot(page, theme, 1280, "models", "-both")
        connect = page.query_selector("#ob-connect-btn")
        assert connect.is_disabled()
        assert "Paste your key first" in page.inner_text("[data-ob-connect-hint]")
        page.fill("#ob-key", "sk-or-test-key")
        assert "Tick the box first" in page.inner_text("[data-ob-connect-hint]")
        page.check("#ob-ack")
        assert page.query_selector("#ob-connect-btn").is_enabled()
        # The key link follows the chosen service.
        page.check('input[name="provider"][value="openai"]', force=True)
        shown = page.evaluate("""() => Array.from(document.querySelectorAll('.ob-keylinks li'))
          .filter(l => !l.hidden).map(l => l.dataset.provider)""")
        assert shown == ["openai"]
        # The primary waits for a connected key on Both.
        assert page.query_selector('[data-testid="ob-next"]').is_disabled()
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_free_only_needs_the_training_tick_and_a_refusal_scrolls_into_view(live, theme):
    ctx, page, errors = _open(live, theme, 1280, "models")
    try:
        page.check('input[name="provider"][value="openrouter"]', force=True)
        page.fill("#ob-key", "sk-or-test-key")
        page.check("#ob-ack")
        page.evaluate("document.querySelector('[data-ob-more]').open = true")
        page.check('input[name="free_only"]')
        # Free-only without the training tick is refused by the server: say so before the click.
        assert page.query_selector("#ob-connect-btn").is_disabled()
        assert "Allow providers that may train" in page.inner_text("[data-ob-connect-hint]")
        page.check('input[name="allow_training"]')
        assert page.query_selector("#ob-connect-btn").is_enabled()
        # Force the refused pair past the hint: the result is brought into view, and what was
        # ticked stays ticked, so the redraw never looks like nothing happened.
        page.uncheck('input[name="allow_training"]')
        page.evaluate("document.querySelector('[data-ob-connect]').requestSubmit()")
        page.wait_for_selector('[data-testid="ob-connect-message"][data-connect-ok="false"]')
        wait_for_layout(page)
        in_view = page.evaluate("""() => {
          const m = document.querySelector('[data-testid="ob-connect-message"]');
          const r = m.getBoundingClientRect();
          return r.top >= 0 && r.bottom <= innerHeight;
        }""")
        assert in_view
        assert page.is_checked("#ob-ack") and page.is_checked('input[name="free_only"]')
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_a_pasted_sentence_as_the_key_is_stopped_before_and_refused_after(live, theme):
    """#62: a paragraph of prose pasted as the key. The button says why it will not send; a
    submit forced past that gets a visible plain refusal from the server, nothing technical."""
    ctx, page, errors = _open(live, theme, 1280, "models")
    try:
        page.check('input[name="provider"][value="openrouter"]', force=True)
        sentence = "Half a paragraph of written prose, with spaces and an em dash \u2014 in it."
        page.fill("#ob-key", sentence)
        page.check("#ob-ack")
        assert page.query_selector("#ob-connect-btn").is_disabled()
        assert "not a key" in page.inner_text("[data-ob-connect-hint]")
        page.evaluate("document.querySelector('[data-ob-connect]').requestSubmit()")
        page.wait_for_selector('[data-testid="ob-connect-message"][data-connect-ok="false"]')
        wait_for_layout(page)
        box = page.inner_text('[data-testid="ob-connect-message"]')
        assert "Not connected to OpenRouter." in box and "does not look like an API key" in box
        assert "Error" not in box and "paragraph" not in box
        assert page.is_visible('[data-testid="ob-connect-message"]')
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_about_you_gate_tracks_summary_and_the_more_details_fold(live, theme):
    ctx, page, errors = _open(live, theme, 1280, "about")
    try:
        assert page.query_selector('[data-testid="ob-next"]').is_enabled()  # a name is saved
        page.fill("#ob-first", "")
        assert page.query_selector('[data-testid="ob-next"]').is_disabled()
        assert "Add your first name first" in page.inner_text("[data-ob-hint]")
        page.fill("#ob-first", "Jordan")
        assert page.query_selector('[data-testid="ob-next"]').is_enabled()
        # Both tracks are on in the seed; untick one and the summary follows.
        page.uncheck('[data-testid="ob-track-consulting"]', force=True)
        assert "Jobs only" in page.inner_text("[data-ob-tsum]")
        page.uncheck('[data-testid="ob-track-employment"]', force=True)
        assert page.query_selector('[data-testid="ob-next"]').is_disabled()
        assert "Pick at least one" in page.inner_text("[data-ob-hint]")
        page.check('[data-testid="ob-track-employment"]', force=True)
        # Add more details unfolds Headline, Phone and the disabled LinkedIn field.
        assert not page.is_visible("#ob-head")
        page.click('[data-ob-fold="ob-more-about"]')
        page.wait_for_selector("#ob-head")
        wait_for_layout(page)
        assert page.is_visible("#ob-head") and page.is_visible("#ob-li")
        assert page.is_enabled("#ob-li")  # a real field since D-REL-26
        _shot(page, theme, 1280, "about", "-open")
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_a_dirty_setup_form_never_lifts_the_toasts(live, theme):
    """A setup step's save row has no data-pf-savebar, so a dirty profile form there must leave
    the toast region where it was (the lift is for the Profile save bar only). No setup step
    renders a pf-form today, so the dirty form is put on the step the way profile.js marks one."""
    ctx, page, errors = _open(live, theme, 1280, "wants")
    try:
        assert page.locator("[data-pf-savebar]").count() == 0
        bottom = "getComputedStyle(document.querySelector('.k-toasts')).bottom"
        before = page.evaluate(bottom)
        page.evaluate(
            "document.body.insertAdjacentHTML('beforeend',"
            "'<form class=\"pf-form\" data-pf-form data-dirty hidden></form>')")
        page.wait_for_selector("form.pf-form[data-dirty]", state="attached")
        wait_for_layout(page)  # settled, not slept: past the .3s bottom transition
        assert page.evaluate(bottom) == before
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_wants_chips_gate_switch_and_the_live_preview(live, theme):
    ctx, page, errors = _open(live, theme, 1280, "wants")
    try:
        assert page.query_selector('[data-testid="ob-next"]').is_enabled()  # seeded answers
        page.click('[data-ob-fold="ob-more-jobs"]')
        page.click('[data-ob-fold="ob-more-cons"]')
        page.wait_for_selector("#ob-more-jobs")
        page.wait_for_selector("#ob-more-cons")
        wait_for_layout(page)
        _shot(page, theme, 1280, "wants", "-open")
        # Remove every title: the gate closes with the server's hint.
        _clear_chips(page, "target_titles")
        assert page.query_selector('[data-testid="ob-next"]').is_disabled()
        assert "Add a job title first" in page.inner_text("[data-ob-hint]")
        page.fill("#ob-titles", "Operations Analyst")
        page.press("#ob-titles", "Enter")
        assert page.query_selector('[data-testid="ob-next"]').is_enabled()
        assert "Operations Analyst" in page.inner_text("[data-ob-preview]")
        # The near-minimum choice unfolds with the switch.
        assert not page.is_visible("#ob-margin .k-seg")
        page.check("#ob-under", force=True)
        page.wait_for_selector("#ob-margin .k-seg")
        wait_for_layout(page)
        assert page.is_visible("#ob-margin .k-seg")
        # Places or remote: with neither the gate closes.
        _clear_chips(page, "onsite_metros")
        page.uncheck("#ob-remote", force=True)
        assert page.query_selector('[data-testid="ob-next"]').is_disabled()
        assert "Add a place or turn on remote first" in page.inner_text("[data-ob-hint]")
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_searches_lists_the_plain_lines_and_start_is_the_only_primary(live, theme):
    ctx, page, errors = _open(live, theme, 1680, "searches")
    try:
        assert page.is_visible('[data-testid="ob-search-list"]')
        assert len(page.query_selector_all(".ob-srch")) >= 3
        assert page.inner_text('[data-testid="ob-start-searching"]') == "Start searching"
        assert len(page.query_selector_all(".k-btn--primary")) == 1
        assert "Nothing is searching yet" in page.inner_text('[data-testid="ob-search-state"]')
        _shot(page, theme, 1680, "searches", "-full")
        # Edit opens the step it came from, and the footer says where Save goes.
        page.click('[data-testid="ob-edit"]')
        page.wait_for_selector('#ob-step[data-step="wants"]')
        assert "Save and go back to searches" in page.inner_text('[data-testid="ob-next"]')
        assert not errors, errors
    finally:
        ctx.close()


def test_a_start_that_never_answers_offers_a_close_after_the_quiet_period(live):
    """A stalled event loop left the starting overlay up for good (issue #303). The request is
    held and never answered; after the quiet period the card shows a Close, and Close lets the
    person back to the wizard."""
    ctx, page, errors = _open(live, "light", 1280, "searches")
    try:
        held: list = []
        page.route("**/onboarding/searches/start", lambda route: held.append(route))
        page.evaluate("document.getElementById('ob-start').dataset.quietMs = '300'")
        assert not page.is_visible("[data-ob-start-stuck]")
        page.click('[data-testid="ob-start-searching"]')
        page.wait_for_selector("#ob-start.on")
        page.wait_for_selector("[data-ob-start-stuck]", state="visible", timeout=5000)
        page.click('[data-testid="ob-start-close"]')
        page.wait_for_selector("#ob-start", state="hidden", timeout=5000)
        assert page.is_enabled('[data-testid="ob-start-searching"]')
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("step", ["about", "resume", "wants"])
def test_the_page_mounts_unmounts_and_mounts_again_with_one_set_of_everything(live, step):
    """The page lifecycle (D-UI-210): onboarding mounts Profile's form behavior and its own as one
    page. Unmounted and mounted again in place it starts exactly what it started on the document
    load (chip observers, the drop zone, the leave guard) and leaves nothing running in between.
    After it a fold opens with one press (a doubled listener would open and close it) and the
    leave guard is the page's again."""
    ctx, page, errors = _open(live, "light", 1280, step, probe=True)
    try:
        first = assert_page_remounts_clean(page, "onboarding", "onboarding.js", settle_ms=800)
        assert first["observers"] >= 2  # Profile's preview fit and the chip pop at least
        assert page.evaluate("typeof window.kLeaveGuard") == "function"
        fold = {"about": "ob-more-about", "resume": "ob-paste", "wants": "ob-more-jobs"}[step]
        page.click(f'[data-ob-fold="{fold}"]')
        page.wait_for_selector(f"#{fold}.on")
        assert page.get_attribute(f'[data-ob-fold="{fold}"]', "aria-expanded") == "true"
        page.evaluate("KUI.page.unmount()")
        assert page.evaluate("typeof window.kLeaveGuard") == "undefined"
        assert not errors, errors
    finally:
        ctx.close()


# Every animation frame from the press until 1.2 s after the swap (by the clock, never a frame
# count: 75 frames last 1.25 s at 60 Hz but only 0.5 s at 144 Hz, which ends the sampling before
# the 0.36 s slide's copy is gone on a fast display). The window counts from the swap, the first
# frame with a new step or a leaving copy, not from the press: the swap is an htmx round trip,
# and under load its latency alone used the margin of a window counted from the press
# (D-TEST-798). The 10 s cap only ends a sampler whose swap never came; the test waits for
# the sampler's own end (window.__done), never a fixed sleep. How long the two panes are on screen
# together is read from timestamps (window.__t: the copy added and removed, each pane's
# animationstart), never from a frame count, which a slow machine lowers. The moment the copy is
# added is sampled too, before any frame can pass. Each frame holds the most visible
# step pane's opacity, how many panes are in the frame, the arriving pane's own opacity, and how
# many animations run inside the leaving copy (its own slide only).
_PANE_FRAMES = """() => { window.__f = []; window.__done = false;
  const start = performance.now(); let t0 = null;
  const step0 = document.querySelector('#ob-step').getAttribute('data-step');
  const seen = p => { let o = 1;
    for (let e = p; e && e !== document.body; e = e.parentElement)
      o *= +getComputedStyle(e).opacity;
    return o; };
  const t = window.__t = {added: null, removed: null, fresh: null, copy: null, opacity: null,
                          freshPlayed: null, freshRan: null, copyPlayed: 0};
  let first = null;  // the first frame after the swap
  const sample = () => {
    const panes = [...document.querySelectorAll('#ob-step .ob-pane')];
    const fresh = document.querySelector('#ob-step .ob-pane:not(.ob-leaving)');
    const copy = document.querySelector('#ob-step .ob-leaving');
    window.__f.push([panes.length ? Math.max(...panes.map(seen)) : 0, panes.length,
                     fresh ? seen(fresh) : 0,
                     copy ? copy.getAnimations({subtree: true}).length : 0]);
    return [fresh ? seen(fresh) : null, copy]; };
  const isCopy = n => n.classList && n.classList.contains('ob-leaving');
  const watch = new MutationObserver(records => { for (const r of records) {
    if (t.added === null && [...r.addedNodes].some(isCopy)) {
      t.added = performance.now(); t.opacity = sample()[0];
      requestAnimationFrame(at => { first = at; }); }
    if (t.removed === null && [...r.removedNodes].some(isCopy)) t.removed = performance.now(); } });
  watch.observe(document.body, {childList: true, subtree: true});
  const started = e => { const p = e.target;
    if (t.added === null || !p.classList.contains('ob-pane')) return;
    const which = isCopy(p) ? 'copy' : 'fresh';
    if (t[which] === null) t[which] = e.timeStamp; };
  document.addEventListener('animationstart', started, true);
  const ended = e => { const p = e.target;
    if (t.added === null || !p.classList.contains('ob-pane')) return;
    if (isCopy(p)) t.copyPlayed = e.elapsedTime;
    else if (t.freshPlayed === null) {
      t.freshRan = first === null ? 0 : e.timeStamp - first; t.freshPlayed = e.elapsedTime; } };
  document.addEventListener('animationend', ended, true);
  const tick = () => {
    const copy = sample()[1];
    const now = performance.now();
    if (t0 === null && (copy || document.querySelector('#ob-step').getAttribute('data-step')
                                  !== step0)) t0 = now;
    if (t0 === null ? now - start < 10000 : now - t0 < 1200) requestAnimationFrame(tick);
    else { window.__done = true; watch.disconnect(); } };
  requestAnimationFrame(tick); }"""


def test_a_step_change_never_leaves_the_wizard_blank(live):
    """Owner, 2026-10-30 (videos on macOS and Windows): between steps the content area went blank.
    The old pane faded fully out (htmx "swap:360ms") before the new one faded in from nothing.
    The mockup (go(), obOutF/obInF) runs both at once: the old pane leaves on top while the new
    one arrives. Sampled every frame, Next and then Back: some pane is always well visible, both
    are on screen together for most of the slide, the new one really fades in, nothing inside
    the leaving copy animates again (a chip's pop), and once the slide ends one pane is left."""
    ctx, page, errors = _open(live, "light", 1400, "welcome")
    try:
        for button, step in (("ob-next", "models"), ("ob-back", "welcome")):
            # An animated chip in the old pane: in the leaving copy it must stay still.
            page.evaluate("""() => { const c = document.createElement('span');
              c.className = 'chip ob-pop'; c.textContent = 'x';
              document.querySelector('#ob-step .ob-main').appendChild(c); }""")
            page.evaluate(_PANE_FRAMES)
            page.click(f'[data-testid="{button}"]')
            page.wait_for_selector(f'#ob-step[data-step="{step}"]')
            page.wait_for_function("window.__done === true")
            frames = page.evaluate("window.__f")
            page.wait_for_function("window.__t.freshPlayed !== null")
            t = page.evaluate("window.__t")
            assert None not in t.values(), (button, t)  # both panes animated, the copy left
            assert t["freshPlayed"] >= 0.1, (button, t)  # it really played, start to end
            assert t["freshRan"] >= 100, (button, t)  # over frames, not finished at once
            # The copy ends its slide too; only the product's 600 ms backstop may drop it first,
            # and then it has lain there longer than the whole slide.
            assert t["copyPlayed"] >= 0.1 or t["removed"] - t["added"] >= 590, (button, t)
            dimmest = min(f[0] for f in frames)
            assert dimmest >= 0.5, (button, [round(f[0], 2) for f in frames[:40]])
            # Together: the copy lies there for its whole 0.36 s slide, both panes starting at once.
            assert t["removed"] - t["added"] >= 300, (button, t)
            assert abs(t["fresh"] - t["copy"]) < 150, (button, t)
            assert t["fresh"] < t["removed"] and t["copy"] < t["removed"], (button, t)
            assert t["opacity"] < 0.6, (button, t, frames[:20])  # the new pane really fades in
            assert max(f[3] for f in frames) <= 1, (button, [f[3] for f in frames[:40]])
            # The end state is read after the product's own drop (animationend, or the 600 ms
            # cx.after in onboarding.js), not from the sampler's last frame: a frame's timing is
            # not the product's state, and under load the last sampled frame held two panes
            # (D-TEST-798). A copy that never leaves fails here as a timeout; one that leaves
            # but leaves two panes fails the count.
            page.wait_for_selector("#ob-step .ob-leaving", state="detached")
            panes = page.evaluate("document.querySelectorAll('#ob-step .ob-pane').length")
            assert panes == 1, (button, panes, frames[-6:])
            assert page.evaluate("document.querySelectorAll('[id=\"ob-step\"]').length") == 1
        assert not errors, errors
    finally:
        ctx.close()


def test_an_edit_link_from_searches_slides_back(live):
    """The mockup's Edit on the Searches step goes back to that step (goto: go(g, -1))."""
    ctx, page, errors = _open(live, "light", 1400, "searches")
    try:
        edit = page.locator('form[action^="/onboarding/edit/"] button').first
        edit.click()
        page.wait_for_function(
            "document.querySelector('#ob-step').getAttribute('data-step') !== 'searches'")
        assert page.get_attribute("#ob-step", "data-ob-dir") == "b"
        assert not errors, errors
    finally:
        ctx.close()


def test_with_reduced_motion_a_step_change_is_instant_and_leaves_one_pane(live):
    """Reduced motion stops every animation, so the leaving pane must not linger over the new
    one."""
    base, browser = live
    _in_thread(_jump, "welcome")
    ctx = browser.new_context(viewport={"width": 1400, "height": 900}, reduced_motion="reduce")
    try:
        page = ctx.new_page()
        page.goto(f"{base}/onboarding")
        page.wait_for_selector('#ob-step[data-step="welcome"]')
        page.click('[data-testid="ob-next"]')
        page.wait_for_selector('#ob-step[data-step="models"]')
        assert page.evaluate("document.querySelectorAll('#ob-step .ob-pane').length") == 1
    finally:
        ctx.close()


_STYLE = "e => [getComputedStyle(e).fontWeight, getComputedStyle(e).fontSize]"


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1280])
def test_a_chosen_resume_name_is_bold_and_larger_and_resets(live, tmp_path, theme, width):
    """Owner, 2026-11-17: once a resume is chosen it was not obvious. Its name shows bold and
    two points larger (13 px to 15 px); Start over puts the plain hint back."""
    ctx, page, errors = _open(live, theme, width, "resume")
    try:
        name = page.locator("[data-ob-filename]")
        assert name.evaluate(_STYLE) == ["400", "13px"]
        resume = tmp_path / "invented-resume.md"
        resume.write_text("# Pat Example\n\n- Ran an invented depot.\n", encoding="utf-8")
        page.set_input_files("#ob-imp-file", str(resume))
        page.wait_for_function(
            "() => document.querySelector('[data-ob-filename]').classList.contains('is-chosen')")
        wait_for_layout(page)
        assert name.inner_text() == "invented-resume.md"
        weight, size = name.evaluate(_STYLE)
        assert int(weight) >= 600 and size == "15px"
        _shot(page, theme, width, "resume", "-chosen")
        page.set_input_files("#ob-imp-file", [])
        page.wait_for_function(
            "() => !document.querySelector('[data-ob-filename]').classList.contains('is-chosen')")
        assert "invented-resume.md" not in name.inner_text()
        assert not errors, errors
    finally:
        ctx.close()


# ---- #174 batch D: the wizard shows a refused save's code under its sentence (DAT-006)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [420, 1280])
def test_a_refused_about_you_save_shows_its_code(live, theme, width, monkeypatch):
    from playwright.sync_api import expect

    from kestrel.services import profile_edit as pe
    from tests.error_code_layout import assert_code_under, shot

    ctx, page, errors = _open(live, theme, width, "about")
    try:
        def refuse(*_a, **_k):
            raise pe.ProfileEditError("Kestrel could not save that change. Try again.")

        monkeypatch.setattr(pe, "save_section", refuse)
        page.locator("#ob-about").evaluate("f => f.requestSubmit()")
        problem = page.locator('[data-testid="ob-nav-problem"]')
        expect(problem.locator('[data-testid="error-code"]')).to_have_text("Code DAT-006")
        problem.scroll_into_view_if_needed()
        wait_for_layout(page)
        assert_code_under(page, '[data-testid="ob-nav-problem"] > span', "DAT-006")
        shot(page, f"onboarding-about-dat006-{theme}-{width}")
        assert not errors
    finally:
        ctx.close()


@pytest.mark.parametrize("width,stacked,max_height", [
    (390, True, float("inf")),
    (1100, False, float("inf")),
    (1280, False, float("inf")),
    (2046, False, 63),
], ids=["390", "1100", "1280", "2046"])
def test_subscription_choices_in_the_wizard_are_separate_and_off_by_default(
    live, width, stacked, max_height,
):
    theme = "dark" if width >= 1280 else "light"
    ctx, page, errors = _open(live, theme, width, "models")
    try:
        if width == 2046:
            page.set_viewport_size({"width": width, "height": 1248})
        page.locator('[data-testid="ob-mode-hosted"]').click()
        page.locator('[data-testid="ob-mode-hosted"][aria-checked=true]').wait_for()
        accounts = page.locator('[data-testid="ob-accounts"]')
        accounts.wait_for()
        privacy = accounts.locator('[data-testid="subscription-privacy"]')
        assert privacy.count() == 1
        text = privacy.inner_text()
        assert "suggest job titles, tailor your resume and draft cover letters" in text
        assert "your full resume text" in text and "API key" not in text
        wait_for_layout(page)
        chatgpt = page.locator("#ob-pick-chatgpt")
        claude = page.locator("#ob-pick-claude")
        byok = page.locator('[data-testid="ob-online-card"]')
        assert accounts.locator("[data-ob-account]").first.get_attribute("id") == "ob-pick-claude"
        cards = accounts.locator(".ob-account")
        assert cards.count() == 2
        for dim in ("width", "height"):
            size = cards.last.bounding_box()[dim]
            assert cards.first.bounding_box()[dim] == pytest.approx(size, abs=1)
        # Wrapped descriptions must not shift one provider's title down.
        height = cards.first.bounding_box()["height"]
        assert 62 <= height <= max_height
        titles = cards.locator("b")
        assert titles.evaluate_all("""els => els.every(el =>
            getComputedStyle(el).fontSize === '16px' &&
            Number(getComputedStyle(el).fontWeight) >= 700)""")
        card_gap = cards.last.bounding_box()["y"] - cards.first.bounding_box()["y"]
        title_gap = titles.last.bounding_box()["y"] - titles.first.bounding_box()["y"]
        assert (card_gap > 0.5) is stacked
        assert title_gap == pytest.approx(card_gap, abs=0.5)
        captions = cards.locator(".ob-dsm")
        assert captions.all_inner_texts() == ["Sign in with Claude", "Sign in with ChatGPT"]
        original = captions.last.inner_text()
        original_height = captions.last.bounding_box()["height"]
        wrap_caption = width == 1100
        if wrap_caption:
            captions.last.evaluate("el => el.textContent += ' ' + el.textContent")
        # Keep the unequal wrap regression even with matching, short captions.
        wrapped_height = captions.last.bounding_box()["height"]
        expected_base = captions.first.bounding_box()["height"] if wrap_caption else original_height
        assert (wrapped_height > expected_base) is wrap_caption
        assert titles.last.bounding_box()["y"] - titles.first.bounding_box()["y"] == pytest.approx(
            cards.last.bounding_box()["y"] - cards.first.bounding_box()["y"], abs=0.5
        )
        captions.last.evaluate("(el, text) => el.textContent = text", original)
        assert cards.evaluate_all(
            "els => els.every(el => el.scrollHeight <= el.clientHeight + 1)"
        )
        for button in (claude, chatgpt):
            assert button.get_attribute("type") == "radio"
            assert not button.is_checked()
            assert button.bounding_box()["y"] < byok.bounding_box()["y"]
        assert accounts.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        if width < 2046:
            accounts.scroll_into_view_if_needed()
        _shot(page, theme, width, "models", "-accounts")
        cards.last.locator("b").click()
        assert chatgpt.is_checked() and not claude.is_checked()
        plan = page.locator('[data-testid="ob-chatgpt"] #models-chatgpt')
        plan.wait_for()
        assert "Continue with ChatGPT" in plan.inner_text()
        assert "No job or resume is sent." in plan.inner_text()
        assert "signing in selects this plan for all online steps" in plan.inner_text()
        assert "operating system version" not in plan.inner_text()
        assert not plan.locator('input[type="password"]').count()
        plan.scroll_into_view_if_needed()
        wait_for_layout(page)
        start = plan.get_by_role("button", name="Continue with ChatGPT").bounding_box()
        usage = plan.get_by_role("link", name="Manage usage in ChatGPT").bounding_box()
        assert (usage["x"] >= start["x"] + start["width"] + 8
                or usage["y"] >= start["y"] + start["height"] + 8)
        assert plan.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        _shot(page, theme, width, "models", "-chatgpt")
        chatgpt.press("ArrowLeft")
        assert claude.is_checked() and not chatgpt.is_checked()
        assert not plan.is_visible()
        panel = page.locator('[data-testid="ob-claude"] .mo-claude')
        panel.wait_for()
        assert "Sign in with Claude" in cards.first.inner_text()
        assert "Continue with Claude" in panel.inner_text()
        assert "Claude plan" in panel.inner_text()
        assert "scoring stays off" not in panel.inner_text()
        assert "signing in selects this plan for all online steps" in panel.inner_text()
        assert "operating system version" in panel.inner_text()
        assert "temporary folder outside your user profile" in panel.inner_text()
        assert not panel.locator('#st-mcp, input[type="password"], [hx-get]').count()
        assert "claude mcp add" not in panel.inner_text()
        panel.scroll_into_view_if_needed()
        _shot(page, theme, width, "models", "-claude")
        claude.press("ArrowRight")
        assert chatgpt.is_checked() and not panel.is_visible()
        assert plan.is_visible()
        assert page.locator('[data-testid="ob-next"]').is_disabled()
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("width", [390, 1280, 2046])
def test_go_notice_stays_above_the_key_until_provider_changes(live, width):
    from kestrel.llm.opencode_go import NOTICE

    theme = "light" if width == 390 else "dark"
    ctx, page, errors = _open(live, theme, width, "models")
    try:
        if width == 2046:
            page.set_viewport_size({"width": width, "height": 1248})
        page.locator('[data-testid="ob-mode-hosted"]').click()
        page.locator('[data-testid="ob-mode-hosted"][aria-checked=true]').wait_for()
        wait_for_layout(page)
        card = page.locator('[data-testid="ob-online-card"]')
        notice = card.locator('[data-ob-notice="opencode-go"]')
        assert not notice.is_visible()
        go = card.locator('.ob-sv:has([value="opencode-go"])')
        ribbon = card.locator(".ob-new")
        assert ribbon.count() == 1 and ribbon.is_visible()
        assert ribbon.text_content() == "New"
        title = go.locator(".ob-svname").bounding_box()
        assert go.locator(".ob-svname").evaluate("""el => {
            const word = document.createRange();
            word.setStart(el.firstChild, 0);
            word.setEnd(el.firstChild, 'OpenCode'.length);
            return word.toString() === 'OpenCode' && word.getClientRects().length === 1;
        }""")
        assert title["x"] + title["width"] <= ribbon.bounding_box()["x"]
        go.locator(".ob-svname").click()
        notice.wait_for()
        assert NOTICE in notice.inner_text()
        key = card.locator("#ob-key")
        key.focus()
        assert notice.is_visible() and not key.input_value()
        assert notice.bounding_box()["y"] < key.bounding_box()["y"]
        assert card.locator("#ob-ack").is_visible() and not card.locator("#ob-ack").is_checked()
        assert card.locator("#ob-connect-btn").is_disabled()
        assert card.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        card.evaluate("el => el.scrollIntoView({block:'end', behavior:'instant'})")
        wait_for_layout(page)
        go.scroll_into_view_if_needed()
        _shot(page, theme, width, "models", "-go")
        key.fill("oc_sk_ExampleOnly")
        card.locator('.ob-svname').first.click()
        assert not key.input_value()
        assert not notice.is_visible()
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("entry", ["models", "wizard"])
def test_one_click_begins_the_selected_browser_login(live, monkeypatch, entry):
    from unittest.mock import Mock

    from kestrel.llm import chatgpt_auth
    from kestrel.services import claude_login

    opened = []
    monkeypatch.setattr(chatgpt_auth.webbrowser, "open", lambda url: opened.append(url) or True)
    from kestrel.llm import claude_plan

    monkeypatch.setattr(claude_plan, "current", lambda: None)
    monkeypatch.setattr(claude_login, "session", claude_login.Login())
    monkeypatch.setattr(claude_login, "_executable", lambda: Path("/synthetic/claude"))
    process = Mock()
    process.wait.return_value = 0
    start = Mock(return_value=process)
    monkeypatch.setattr(claude_login, "_spawn", start)
    ctx, page, errors = _open(live, "dark", 1280, "models")
    page.set_default_timeout(default_timeout_ms())
    try:
        if entry == "wizard":
            page.locator('[data-testid="ob-mode-hosted"]').click()
            page.locator('[data-testid="ob-mode-hosted"][aria-checked=true]').wait_for()
            page.locator(".ob-account--claude b").click()
            claude = page.locator("#ob-panel-claude")
        else:
            page.goto(live[0] + "/models")
            claude = page.locator('[data-testid="models-claude"]')
        button = claude.get_by_role("button", name="Continue with Claude")
        button.wait_for()
        assert not opened and not start.called
        button.click()
        claude.get_by_text("Claude Code reported a successful sign-in.").wait_for()
        assert start.call_count == 1 and not opened
        assert page.locator('[data-testid="ob-next"]:disabled').count() == int(entry == "wizard")
        if entry == "wizard":
            page.locator(".ob-account--chatgpt b").click()
            chatgpt = page.locator("#ob-panel-chatgpt")
        else:
            chatgpt = page.locator('[data-testid="models-plan"]')
        chatgpt.get_by_role("button", name="Continue with ChatGPT").click()
        page.get_by_role("button", name="Cancel sign-in").wait_for()
        assert len(opened) == 1 and opened[0].startswith("https://auth.openai.com/")
        assert "agent_name_hint=Kestrel" in opened[0] and start.call_count == 1
        page.get_by_role("button", name="Cancel sign-in").click()
        page.locator("#models-chatgpt").get_by_text("Sign-in canceled.").wait_for()
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("scenario,width", [
    ("current-approval", 1280), ("first-approval", 390), ("leave-during-catalog", 1280),
])
def test_account_return_chooses_model_without_a_second_scope_choice(
    live, monkeypatch, scenario, width,
):
    import asyncio
    import threading
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from kestrel.config import HostedMode
    from kestrel.llm import chatgpt_auth, chatgpt_plan
    from kestrel.web.pages import models_ui
    from tests.test_models_chatgpt import ACCOUNT, ACK, CATALOG, _assert_all_steps
    from tests.test_models_chatgpt import _seed as seed_rows

    approved = scenario != "first-approval"
    login = SimpleNamespace(account=None, status="idle")

    async def start():
        login.status = "pending"
        return "signed-in-generation"

    monkeypatch.setattr(chatgpt_auth, "start", start)
    monkeypatch.setattr(chatgpt_auth, "current", lambda: login.account)
    monkeypatch.setattr(chatgpt_auth, "pending", lambda: login.status == "pending")
    monkeypatch.setattr(chatgpt_auth, "generation", lambda: login.status)
    monkeypatch.setattr(chatgpt_auth, "connected",
                        lambda key: key == getattr(login.account, "id", None))
    started, release = threading.Event(), threading.Event()

    async def delayed_catalog(_account):
        started.set()
        assert await asyncio.to_thread(release.wait, 12)
        return CATALOG

    catalog = AsyncMock(
        side_effect=delayed_catalog if scenario == "leave-during-catalog" else None,
        return_value=CATALOG,
    )
    monkeypatch.setattr(chatgpt_plan, "list_models", catalog)
    monkeypatch.setattr(models_ui, "_chatgpt_catalog", None)
    if approved:
        _in_thread(seed_rows, {consent.ENABLED_KEY: True, consent.ACKED_AT_KEY: ACK,
                               consent.ACKED_TERMS_KEY: HostedMode().disclosure_terms()})
    theme = "dark" if approved else "light"
    ctx, page, errors = _open(live, theme, width, "models")
    page.set_default_timeout(default_timeout_ms())
    try:
        page.locator('[data-testid="ob-mode-hosted"]').click()
        page.locator('[data-testid="ob-mode-hosted"][aria-checked=true]').wait_for()
        page.locator(".ob-account--chatgpt b").click()
        card = page.locator("#ob-panel-chatgpt")
        card.get_by_role("button", name="Continue with ChatGPT").click()
        card.get_by_role("button", name="Cancel sign-in").wait_for()
        assert not catalog.called
        check = card.get_by_role("button", name="Check sign-in")
        assert check.is_visible()
        # The browser login can take several polls. A pending reply must not
        # stop the next check or lose the originating panel's finish stamp.
        for _ in range(2):
            page.wait_for_event("response", predicate=lambda r:
                                r.url.endswith("/models/online/chatgpt") and r.status == 204)
        assert not catalog.called
        with page.expect_response(lambda r: r.url.endswith("/models/online/chatgpt")
                                  and r.status == 204):
            check.click()
        def restart_sign_in():
            # An abandoned browser handoff must not silently choose a plan.
            page.locator(".ob-account--claude b").click()
            page.locator("#ob-panel-claude .mo-claude").wait_for()
            assert not card.locator("[data-plan-finish]").count()
            page.locator(".ob-account--chatgpt b").click()
            card.get_by_role("button", name="Check sign-in").wait_for()
            assert not catalog.called
            login.status = "idle"
            card.get_by_role("button", name="Check sign-in").click()
            card.get_by_role("button", name="Continue with ChatGPT").click()
            card.get_by_role("button", name="Cancel sign-in").wait_for()

        def leave_during_catalog():
            from tests.test_models_chatgpt import _rows

            restart_sign_in()
            before = {}
            _in_thread(lambda: before.update(_rows()))
            with page.expect_response(lambda r: r.url.endswith("/models/online/chatgpt")
                                      and "op=finish" in (r.request.post_data or "")
                                      and r.status == 200) as late:
                login.account, login.status = ACCOUNT, "signed-in-generation"
                assert started.wait(8)
                card.get_by_text("Signed in to ChatGPT as", exact=False).wait_for()
                assert "Waiting for ChatGPT sign-in" not in card.inner_text()
                assert card.get_by_role("button", name="Load models").is_disabled()
                _shot(page, theme, width, "models", "-catalog-pending")
                page.locator(".ob-account--claude b").click()
                page.locator("#ob-panel-claude .mo-claude").wait_for()
                release.set()
            assert "chatgpt-models-saved" not in late.value.headers.get("hx-trigger-after-swap", "")
            wait_for_layout(page)
            assert page.locator("#ob-pick-claude").is_checked()
            assert page.locator('[data-testid="ob-next"]').is_disabled()
            # Checking the old sign-in again may show models. Only an explicit
            # save may now select one, even after returning to the old panel.
            page.locator(".ob-account--chatgpt b").click()
            card.get_by_role("button", name="Check sign-in").click()
            card.get_by_role("button", name="Save model choice").wait_for()
            assert not card.locator("[data-plan-apply]").count()
            assert catalog.await_count == 1
            after = {}
            _in_thread(lambda: after.update(_rows()))
            assert before == after

        def verify_selected_plan():
            page.locator('[data-testid="ob-next"]:enabled').wait_for()
            _in_thread(_assert_all_steps, next(iter(CATALOG)))
            assert catalog.await_count == 1
            wait_for_layout(page)
            notice = page.locator('[data-testid="ob-models-status"]')
            assert "ChatGPT plan for all online steps" in notice.inner_text()
            notice.evaluate("el => el.scrollIntoView({block:'center'})")
            wait_for_layout(page)
            _shot(page, theme, width, "models", "-signed-in")

        def complete_with_current_approval():
            restart_sign_in()
            login.account, login.status = ACCOUNT, "signed-in-generation"
            verify_selected_plan()

        def complete_with_first_approval():
            login.account, login.status = ACCOUNT, "signed-in-generation"
            select = card.locator("#models-chatgpt-model")
            select.wait_for()
            assert select.input_value() == next(iter(CATALOG))
            assert page.locator('[data-testid="ob-next"]').is_disabled()
            assert card.locator('input[name="ack"]').count() == 0
            assert card.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            accept = card.get_by_role("button", name="Accept and turn on online models")
            accept.evaluate("el => el.scrollIntoView({block:'center'})")
            wait_for_layout(page)
            turn_on = accept.bounding_box()
            usage = card.get_by_role("link", name="Manage usage in ChatGPT").bounding_box()
            assert usage["y"] >= turn_on["y"] + turn_on["height"] + 8
            _shot(page, theme, width, "models", "-first-approval")
            assert card.get_by_role("checkbox").count() == 0
            accept.click()
            verify_selected_plan()

        complete = {
            "current-approval": complete_with_current_approval,
            "first-approval": complete_with_first_approval,
            "leave-during-catalog": leave_during_catalog,
        }
        complete[scenario]()
        assert not errors, errors
    finally:
        release.set()
        ctx.close()


@pytest.mark.parametrize("width,theme,approved", [
    (1280, "dark", True), (390, "light", False),
])
def test_claude_account_applies_current_approval_from_setup(
    live, monkeypatch, width, theme, approved,
):
    from pathlib import Path
    from unittest.mock import Mock

    from kestrel.config import HostedMode
    from kestrel.llm import claude_plan, providers
    from kestrel.services import claude_login
    from tests.test_hosted_mode import _db_settings
    from tests.test_models_chatgpt import ACK, _seed

    account = "c" * 24
    monkeypatch.setattr(claude_login, "session", claude_login.Login())
    proc = Mock()
    proc.wait.return_value = 0
    start = Mock(return_value=proc)
    monkeypatch.setattr(claude_login, "_executable", lambda: Path("/synthetic/claude"))
    monkeypatch.setattr(claude_login, "_spawn", start)
    monkeypatch.setattr(claude_plan, "current",
                        lambda: account if approved or start.called else None)
    if approved:
        _in_thread(_seed, {consent.ENABLED_KEY: True, consent.ACKED_AT_KEY: ACK,
                           consent.ACKED_TERMS_KEY: HostedMode().disclosure_terms()})

    def verify():
        settings = _db_settings()
        assert consent.tick_current(settings)
        assert set(providers.online_assignments(settings)) == {
            (claude_plan.backend_name(account), "sonnet" if approved else "opus")}
        assert settings.llm.mode == "hosted"

    ctx, page, errors = _open(live, theme, width, "models")
    page.set_default_timeout(default_timeout_ms())
    try:
        page.locator('[data-testid="ob-mode-hosted"]').click()
        page.locator('[data-testid="ob-mode-hosted"][aria-checked=true]').wait_for()
        page.locator(".ob-account--claude b").click()
        panel = page.locator('#ob-panel-claude')
        panel.get_by_role("button", name="Continue with Claude").click()
        approval = panel.get_by_role("button", name="Accept and turn on online models")
        next_step = page.get_by_test_id("ob-next")
        ready = page.locator('[data-testid="ob-next"]:enabled')
        (ready if approved else approval).wait_for()
        assert start.call_count == 1
        assert panel.get_by_role("checkbox").count() == 0
        assert panel.locator('input[name="ack"]').count() == 0
        assert next_step.is_disabled() is (not approved)
        if not approved:
            panel.locator('select[name="model"]').select_option("opus")
            _shot(page, theme, width, "models", "-claude-approval")
            approval.click()
        status = page.locator('[data-testid="ob-models-status"]')
        ready.wait_for()
        _in_thread(verify)
        start.assert_called_once()
        assert "Claude plan for all online steps" in status.inner_text()
        assert page.locator('[data-testid="ob-next"]').is_enabled()
        status.evaluate("el => el.scrollIntoView({block:'center'})")
        wait_for_layout(page)
        _shot(page, theme, width, "models", "-claude-connected")
        assert not errors, errors
    finally:
        ctx.close()


def test_chatgpt_browser_callback_after_wait_and_retry(live, monkeypatch):
    """Two real browser tabs, the actual loopback listener, synthetic provider endpoints."""
    from unittest.mock import AsyncMock

    import httpx
    from cryptography.hazmat.primitives.asymmetric import rsa

    from kestrel.config import HostedMode
    from kestrel.llm import chatgpt_auth as auth
    from kestrel.llm import chatgpt_plan
    from kestrel.web.pages import models_ui
    from tests.test_chatgpt_auth import _callback, _Provider
    from tests.test_models_chatgpt import ACK, CATALOG, _seed

    issuer = _Provider((rsa.generate_private_key(public_exponent=65537, key_size=2048),))

    async def provider(url, form=None):
        return await issuer.serve(httpx.Request("POST" if form else "GET", url, data=form))

    catalog = AsyncMock(return_value=CATALOG)
    monkeypatch.setattr(auth, "_http", provider)
    monkeypatch.setattr(auth.webbrowser, "open", issuer.browser)
    monkeypatch.setattr(chatgpt_plan, "list_models", catalog)
    monkeypatch.setattr(models_ui, "_chatgpt_catalog", None)
    _in_thread(_seed, {consent.ENABLED_KEY: True, consent.ACKED_AT_KEY: ACK,
                       consent.ACKED_TERMS_KEY: HostedMode().disclosure_terms()})
    ctx, page, errors = _open(live, "dark", 1280, "models")
    page.set_default_timeout(default_timeout_ms())
    try:
        page.locator('[data-testid="ob-mode-hosted"]').click()
        page.locator('[data-testid="ob-mode-hosted"][aria-checked=true]').wait_for()
        page.locator(".ob-account--chatgpt b").click()
        card = page.locator("#ob-panel-chatgpt")
        for status, expected_message, expected_calls in (
            (503, "(CG-05)", 0), (200, "ChatGPT sign-in finished", 1),
        ):
            issuer.form_status = status
            card.get_by_role("button", name="Continue with ChatGPT").click()
            card.get_by_role("button", name="Cancel sign-in").wait_for()
            login = issuer.authorization[-1]
            url = login["redirect_uri"][0]
            assert url.startswith("http://127.0.0.1:")
            tab = ctx.new_page()
            page.wait_for_event("response", predicate=lambda r:
                                r.url.endswith("/models/online/chatgpt") and r.status == 204)
            tab.goto(url + "?" + _callback(login, scope=login["scope"][0]))
            message = tab.locator("body").inner_text()
            tab.close()
            page.bring_to_front()
            assert expected_message in message
            if status == 503:
                card.get_by_text("ChatGPT sign-in could not be completed.", exact=False).wait_for()
            else:
                page.locator('[data-testid="ob-models-status"]').get_by_text(
                    "ChatGPT plan for all online steps", exact=False,
                ).wait_for()
            assert catalog.call_count == expected_calls
            assert catalog.await_count == expected_calls
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme,width", [("dark", 1280), ("light", 390)])
def test_claude_switch_back_reads_status_without_applying_a_late_login(
    live, monkeypatch, theme, width,
):
    import threading
    from unittest.mock import Mock

    from kestrel.llm import claude_plan
    from kestrel.services import claude_login
    from kestrel.web.pages import models_ui

    signed_in, checking, release = (threading.Event() for _ in range(3))

    def current():
        checking.set()
        assert release.wait(12)
        return "c" * 24

    proc = Mock()
    proc.wait.side_effect = lambda timeout: 0 if signed_in.wait(timeout) else 1
    proc.kill.side_effect = signed_in.set
    launch = Mock(return_value=proc)
    monkeypatch.setattr(claude_login, "session", claude_login.Login())
    monkeypatch.setattr(claude_login, "_executable", lambda: Path("/synthetic/claude"))
    monkeypatch.setattr(claude_login, "_spawn", launch)
    monkeypatch.setattr(claude_plan, "current", current)
    monkeypatch.setattr(models_ui, "_claude_link", None)
    ctx, page, errors = _open(live, theme, width, "models")
    page.set_default_timeout(default_timeout_ms())
    try:
        page.locator('[data-testid="ob-mode-hosted"]').click()
        page.locator('[data-testid="ob-mode-hosted"][aria-checked=true]').wait_for()
        choose = page.locator(".ob-account--claude b")
        choose.click()
        card = page.locator("#ob-panel-claude")
        card.get_by_role("button", name="Continue with Claude").click()
        card.get_by_role("button", name="Cancel sign-in").wait_for()
        signed_in.set()
        assert checking.wait(8)
        with page.expect_response(lambda r: r.url.endswith("/models/online/claude")
                                  and r.status == 200):
            page.locator(".ob-account--chatgpt b").click()
            assert card.is_hidden()
            assert not card.locator("[data-plan-finish]").count()
            release.set()
        choose.click()
        check = card.get_by_role("button", name="Check sign-in")
        check.wait_for()
        assert not card.get_by_role("button", name="Cancel sign-in").count()
        assert not card.locator("[data-plan-apply]").count()
        assert claude_plan.binding() is None
        assert page.locator('[data-testid="ob-next"]').is_disabled()
        check.evaluate("el => el.scrollIntoView({block:'center'})")
        wait_for_layout(page)
        _shot(page, theme, width, "models", "-claude-return")
        check.click()
        card.get_by_role("button", name="Accept and turn on online models").wait_for()
        assert card.locator('input[name="ack"]').count() == 0
        assert claude_plan.binding() == "c" * 24
        launch.assert_called_once()
        assert not errors, errors
    finally:
        release.set()
        signed_in.set()
        ctx.close()


@pytest.mark.parametrize("close", [False, True])
def test_models_refreshes_active_plan_after_save_and_signout(live, monkeypatch, close):
    import asyncio
    import threading
    from types import SimpleNamespace

    from playwright.sync_api import expect

    from kestrel.config import HostedMode
    from kestrel.llm import chatgpt_auth, chatgpt_plan, claude_plan, providers
    from kestrel.web.pages import models_ui
    from tests.browser import wait_for_app_ready
    from tests.test_hosted_mode import _db_settings
    from tests.test_models_chatgpt import ACK, CATALOG
    from tests.test_models_chatgpt import _seed as seed_rows

    chatgpt = chatgpt_auth.Account("3" * 24, "Synthetic ChatGPT account")
    claude = "4" * 24
    auth = SimpleNamespace(account=None if close else chatgpt, pending=False)
    claude_name = claude_plan.backend_name(claude)
    chatgpt_name = chatgpt_plan.backend_name(chatgpt.id)

    entered, release = threading.Event(), threading.Event()

    async def start():
        auth.pending = True
        return "signed-in"

    async def catalog(_account):
        if close:
            entered.set()
            await asyncio.to_thread(release.wait, 12)
        return CATALOG

    async def sign_out():
        auth.account = None

    monkeypatch.setattr(chatgpt_auth, "current", lambda: auth.account)
    monkeypatch.setattr(chatgpt_auth, "start", start)
    monkeypatch.setattr(chatgpt_auth, "pending", lambda: auth.pending)
    monkeypatch.setattr(chatgpt_auth, "connected", lambda key: auth.account == chatgpt)
    monkeypatch.setattr(chatgpt_auth, "generation", lambda: "signed-in" if auth.account else "out")
    monkeypatch.setattr(chatgpt_auth, "sign_out", sign_out)
    monkeypatch.setattr(chatgpt_plan, "list_models", catalog)
    monkeypatch.setattr(claude_plan, "binding", lambda: claude)
    monkeypatch.setattr(models_ui, "_chatgpt_catalog", None)

    data = {
        consent.CHOICE_KEY: "hosted",
        consent.MODE_KEY: "hosted",
        consent.ENABLED_KEY: True,
        consent.ACKED_AT_KEY: ACK,
        consent.ACKED_TERMS_KEY: HostedMode().disclosure_terms(),
        f"llm.backends.{claude_name}": claude_plan.backend(claude).model_dump(by_alias=True),
    }
    for tier in providers.HOSTED_TIERS:
        data.update(consent.assign_step_rows(tier, claude_name, "opus", online=True))
    _in_thread(seed_rows, data)

    context = live[1].new_context(viewport={"width": 1280, "height": 900})
    try:
        page = context.new_page()
        page.set_default_timeout(default_timeout_ms())
        page.goto(live[0] + "/models")
        wait_for_app_ready(page)
        table = page.get_by_test_id("mo-where-tier1")
        claude_status = page.get_by_test_id("models-claude").get_by_text(
            "Using Claude for all online steps", exact=False)
        entry = page.get_by_test_id("mo-chatgpt-open")
        expect(table).to_contain_text("Claude plan")
        if close:
            expect(claude_status).to_be_visible()
        else:
            expect(page.get_by_test_id("mo-use-claude")).to_have_attribute("aria-current", "true")
        drawer = page.locator("#mo-online-body #models-chatgpt")
        inline_panel = page.locator("#models-chatgpt-inline")

        def close_during_catalog():
            expect(entry).to_have_text("Continue with ChatGPT")
            entry.click()
            drawer.get_by_role("button", name="Cancel sign-in").wait_for()
            auth.account, auth.pending = chatgpt, False
            assert entered.wait(8)
            overlay = page.locator("#mo-online-so")
            overlay.get_by_role("button", name="Close", exact=True).click()
            expect(overlay).to_be_hidden()
            with page.expect_response(
                lambda r: r.url.split("?", 1)[0].endswith("/models/online/chatgpt")
                and "op=finish" in (r.request.post_data or ""),
            ):
                release.set()
            expect(inline_panel).to_be_visible()
            expect(table).to_contain_text("Claude plan")
            expect(page.get_by_test_id("mo-use-claude")).to_have_attribute("aria-current", "true")

            def verify_unchanged():
                assert set(providers.online_assignments(_db_settings())) == {(claude_name, "opus")}

            _in_thread(verify_unchanged)

        def load_for_existing_account():
            expect(inline_panel).to_be_visible()

        open_model_choices = close_during_catalog if close else load_for_existing_account
        open_model_choices()
        details = inline_panel.locator("[data-mo-plan-details]")
        if inline_panel.locator('select[name="model"]').count():
            details.locator("summary").click()
        inline_panel.get_by_role("button", name=re.compile(r"^(?:Re)?[Ll]oad models$")).click()
        inline_panel.locator('select[name="model"]').select_option("synthetic-a")
        with page.expect_response(lambda r: "/models/online/chatgpt?" in r.url
                                  and "op=save" in (r.request.post_data or "")) as save:
            inline_panel.get_by_role("button", name="Save model choice").click()
        assert "Model saved for all online steps." in save.value.text()

        def verify_save():
            assert providers.online_assignments(_db_settings()) == [
                (chatgpt_name, "synthetic-a")] * len(providers.HOSTED_TIERS)

        _in_thread(verify_save)
        expect(table).to_contain_text("ChatGPT plan")
        expect(claude_status).to_have_count(0)

        details.locator("summary").click()
        with page.expect_response(lambda r: "/models/online/chatgpt?" in r.url
                                  and "op=disconnect" in (r.request.post_data or "")) as signout:
            inline_panel.get_by_role("button", name="Sign out").click()
        assert "Signed out of ChatGPT." in signout.value.text()
        expect(entry).to_have_text("Continue with ChatGPT")
        expect(inline_panel).to_have_count(0)
    finally:
        release.set()
        context.close()
