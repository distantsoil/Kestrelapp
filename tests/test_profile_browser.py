"""Profile in a real browser (UI overhaul parity check against the locked mockup,
the locked design mockup (kept privately)). Light and dark at 1280 and 1680 on every
tab: no overlap, no wrapping titles or buttons, no horizontal scroll; then the interactions the
mockup demos (the Save bar and its tab-switch nudge, the near-floor margin stops, and the
document preview that matches Enlarge line for line).

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. The browser is the Edge
already on the machine, else a Playwright Chromium (tests/browser.py). Set KESTREL_SHOT_DIR to
also write a screenshot of each state."""

from __future__ import annotations

import os
import sys

import pytest

from tests import corrections_seed
from tests.browser import (
    G4_LISTENER_PROBE_JS,
    LINES_JS,
    TIMER_PROBE_JS,
    assert_page_remounts_clean,
    launch_sync,
    wait_for_layout,
)
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.shot_dir import save_shot

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

TABS = ("about", "documents", "employment", "consulting", "location", "stories", "corrections")

# One line of text: every client rect of the element's text sits at the same height.
_LINES = LINES_JS

_BOXES = """sel => Array.from(document.querySelectorAll(sel)).filter(e => e.offsetParent !== null)
  .map(e => { const b = e.getBoundingClientRect();
    return {t: (e.textContent || '').trim().slice(0, 30), l: b.left, r: b.right, tp: b.top,
            bt: b.bottom}; })"""


def _overlaps(a, b) -> bool:
    return a["l"] < b["r"] - 1 and b["l"] < a["r"] - 1 and a["tp"] < b["bt"] - 1 \
        and b["tp"] < a["bt"] - 1


@pytest.fixture
def live(monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    # The saved profile plus four corrections on three roles and two stories (the Corrections tab).
    ids = corrections_seed.seed()
    master_id = ids["master"]
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, master_id
        browser.close()


def _url(base: str, tab: str, master_id: int) -> str:
    if tab == "documents":
        return f"{base}/documents?master_id={master_id}"
    track = tab if tab in ("employment", "consulting") else "employment"
    return f"{base}/profile?tab={tab}&track={track}"


def _open(live, tab: str, theme: str, width: int, probe: bool = False):
    base, browser, master_id = live
    ctx = browser.new_context(viewport={"width": width, "height": 1300}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    if probe:
        page.add_init_script(TIMER_PROBE_JS)
    page.goto(_url(base, tab, master_id))
    page.wait_for_selector(".pf-tabs")
    if tab == "documents":
        page.wait_for_selector("#preview [data-pf-page] iframe")
    wait_for_layout(page)
    return ctx, page, errors


def _save_and_wait(page, selector: str = "[data-pf-savebar] button[type=submit]") -> None:
    """Click Save, then wait for the NEW saved toast and the clean form that replaced the old one
    (the toast rises with the response, ahead of the swap)."""
    page.evaluate(
        "document.querySelectorAll('.k-toast').forEach(t => t.setAttribute('data-old', ''))")
    page.click(selector)
    page.wait_for_selector(
        '.k-toast[data-testid="profile-saved"]:not([data-old]):not(.is-leaving)')
    page.wait_for_selector("form[data-pf-form]:not([data-dirty])", state="attached")


def _shot(page, name: str) -> None:
    save_shot(page, name)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1680])
@pytest.mark.parametrize("tab", TABS)
def test_no_overlap_no_wrapping_no_sideways_scroll(live, tab, theme, width):
    ctx, page, errors = _open(live, tab, theme, width)
    try:
        _shot(page, f"profile-{tab}-{theme}-{width}")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 0") is True
        assert page.evaluate("document.querySelector('.main, main').scrollWidth <= "
                             "document.querySelector('.main, main').clientWidth + 1") is True
        for sel in ("h1", ".pf-tabs a", ".k-pill", ".k-chip", ".pf-wrap .k-btn", ".pf-doccard b",
                    ".pf-doccard small", ".pf-margin .k-seg button", ".pf-track a"):
            for el in page.query_selector_all(sel):
                if el.is_visible():
                    assert page.evaluate(_LINES, el) <= 1, (
                        sel, tab, theme, width, el.inner_text()[:40])
        # Cards in a row never overlap, and the help column never sits over the main column.
        for container in (".pf-cols", ".pf-dgrid", ".pf-drow", ".pf-tb", ".pf-tabs"):
            for group in page.query_selector_all(container):
                if not group.is_visible():
                    continue
                kids = page.evaluate(
                    """el => Array.from(el.children).filter(e => e.offsetParent !== null
                        && !e.classList.contains('k-tabink'))
                      .map(e => { const b = e.getBoundingClientRect();
                        return {t: (e.textContent || '').trim().slice(0, 30), l: b.left,
                                r: b.right, tp: b.top, bt: b.bottom}; })""", group)
                for i, a in enumerate(kids):
                    for b in kids[i + 1:]:
                        assert not _overlaps(a, b), (container, a, b, tab, theme, width)
        main = page.evaluate(_BOXES, ".k-layout__main")[0]
        help_col = page.evaluate(_BOXES, ".k-help-col")[0]
        if width >= 1680:
            assert help_col["l"] >= main["r"] - 1 and help_col["tp"] <= main["tp"] + 2, (
                help_col, main)
        else:
            assert help_col["tp"] >= main["bt"] - 1, (help_col, main)
        assert not errors, errors
    finally:
        ctx.close()


def test_a_save_is_confirmed_once_by_the_toast_and_the_bar_slides_away(live):
    """#88: no "Saved to profile.yml" bar under the Saved / Undo toast."""
    ctx, page, errors = _open(live, "about", "light", 1280)
    try:
        page.fill("#pa-head", "Operations lead")
        page.click("[data-pf-savebar] button[type=submit]")
        toast = page.locator('.k-toast[data-testid="profile-saved"]')
        toast.wait_for(state="visible")
        assert "Saved" in toast.inner_text()
        page.wait_for_function(
            "() => !document.querySelector('[data-pf-savebar]').hasAttribute('data-shown')")
        page.wait_for_function(
            "() => getComputedStyle(document.querySelector('[data-pf-savebar]'))"
            ".visibility === 'hidden'")
        assert "Saved to profile.yml" not in page.inner_text("body")
        assert page.locator(".pf-saved").count() == 0
        assert page.locator(".k-toast").count() == 1
        assert not errors, errors
    finally:
        ctx.close()


_SCAN_DONE_JS = """() => {
  const sig = document.getElementById('scan-signal');
  const fire = (ev) => {
    sig.setAttribute('data-ready', '1'); sig.setAttribute('data-event', ev);
    sig.setAttribute('data-scanning', '0'); sig.setAttribute('data-new', '4');
    document.dispatchEvent(new Event('htmx:afterSettle', {bubbles: true}));
  };
  fire('1'); fire('2');
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 900])
def test_the_search_done_toast_clears_itself_pauses_on_hover_and_clears_the_save_bar(
        live, theme, width):
    """#86: it used to stay forever and sat on top of the Save bar, wrapped message or not."""
    ctx, page, errors = _open(live, "about", theme, width)
    try:
        page.fill("#pa-head", "Operations lead")  # the Save bar is up
        bar = page.locator("[data-pf-savebar]")
        assert bar.is_visible()
        # The longest message the bar says: a blocked tab switch.
        page.click('.pf-tabs a[data-tab="location"]')
        assert "Save or discard" in bar.inner_text()
        page.evaluate(_SCAN_DONE_JS)
        toast = page.locator("#kestrel-toast")
        toast.wait_for(state="visible")
        wait_for_layout(page)  # settled, not slept: the region has settled above the bar
        t = toast.bounding_box()
        b = bar.bounding_box()
        assert t["y"] + t["height"] <= b["y"] + 1, (t, b)  # never over Save
        measured = page.evaluate(
            "getComputedStyle(document.documentElement).getPropertyValue('--pf-savebar-h')")
        assert measured == f"{round(b['height'])}px", (measured, b)
        # Held while the pointer is on it, past the 9 s it would otherwise last.
        page.mouse.move(t["x"] + t["width"] / 2, t["y"] + t["height"] / 2)
        page.wait_for_timeout(9500)
        assert toast.is_visible()
        page.mouse.move(5, 5)
        toast.wait_for(state="hidden", timeout=12000)
        assert not errors, errors
    finally:
        ctx.close()


_FRAMES_JS = """() => new Promise(resolve => {
  const frames = [];
  const t0 = performance.now();
  const bar = () => document.querySelector('[data-pf-savebar]');
  let slid = false;  // the bar's own slide ran to its end, however long the save took
  document.addEventListener('transitionend', e => {
    if (e.propertyName === 'transform' && e.elapsedTime >= 0.1
        && e.target.matches('[data-pf-savebar]')) slid = true; }, true);
  const tick = () => {
    const b = bar();
    const kids = b ? Array.from(b.children) : [];
    const tf = b ? new DOMMatrix(getComputedStyle(b).transform).m42 : null;
    frames.push({t: Math.round(performance.now() - t0),
      kids: kids.map(k => +getComputedStyle(k).opacity),
      barY: tf, barOpacity: b ? +getComputedStyle(b).opacity : null,
      toasts: Array.from(document.querySelectorAll('.k-toast')).map(
        k => ({old: k.hasAttribute('data-old'), leaving: k.classList.contains('is-leaving'),
               top: Math.round(k.getBoundingClientRect().top)}))});
    // Until the slide has ended and the earlier toast is gone; 30 s only ends a broken page.
    if (!(slid && !document.querySelector('.k-toast[data-old]')) && performance.now() - t0 < 30000)
      requestAnimationFrame(tick); else resolve(frames);
  };
  requestAnimationFrame(tick);
})"""


def test_a_save_slides_the_bar_away_with_its_contents_and_the_old_toast_leaves_animated(live):
    """#88: no frame shows the bar's contents faded out before it moves, and a second save's
    earlier toast leaves with its exit animation instead of vanishing."""
    ctx, page, errors = _open(live, "about", "light", 1280)
    try:
        page.fill("#pa-head", "Operations lead")
        _save_and_wait(page)
        wait_for_layout(page)  # settled, not slept
        page.fill("#pa-head", "Operations director")
        wait_for_layout(page)  # settled, not slept: the bar has finished sliding in
        page.evaluate("document.querySelectorAll('.k-toast').forEach("
                      "t => t.setAttribute('data-old', ''))")
        page.evaluate("() => { window.__frames = (" + _FRAMES_JS + ")(); }")
        page.click("[data-pf-savebar] button[type=submit]", no_wait_after=True)
        frames = page.evaluate("window.__frames")
        shown = [f for f in frames if f["barY"] is not None]
        assert shown
        # Contents are never faded: every child of the bar is fully opaque in every frame.
        assert all(all(o == 1 for o in f["kids"]) for f in shown), shown[:3]
        # The bar did slide (translateY went from 0 to a positive offset).
        assert max(f["barY"] for f in shown) > 20
        # The old toast was seen leaving (is-leaving) at least once before it was gone.
        assert any(t["old"] and t["leaving"] for f in frames for t in f["toasts"])
        assert not errors, errors
    finally:
        ctx.close()


def test_save_bar_appears_on_an_edit_and_a_blocked_tab_switch_nudges(live):
    ctx, page, errors = _open(live, "about", "light", 1680)
    try:
        bar = page.locator("[data-pf-savebar]")
        assert not bar.is_visible()
        page.fill("#pa-head", "Operations lead")
        assert bar.is_visible() and "Unsaved changes" in bar.inner_text()
        _shot(page, "profile-savebar")
        page.click('.pf-tabs a[data-tab="location"]')
        # Blocked with a nudge, not a modal: still on About you, the message says why.
        assert "tab=about" in page.url or page.url.endswith("/profile")
        assert "Save or discard" in bar.inner_text()
        assert not page.query_selector(".k-modal.is-open")
        _save_and_wait(page)
        page.click('.pf-tabs a[data-tab="location"]')
        page.wait_for_selector('[data-testid="profile-location"]')
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("width", [1280, 700])
@pytest.mark.parametrize("tab", ["about", "employment"])
def test_the_save_bar_never_covers_the_last_hint_at_the_foot_of_the_page(live, tab, width):
    """With the form dirty and the page scrolled to the bottom, the lowest hint on the page is
    fully above the Save bar (the bar used to sit over it: the page had no room below)."""
    ctx, page, errors = _open(live, tab, "light", width)
    try:
        page.set_viewport_size({"width": width, "height": 700})
        wait_for_layout(page)
        page.evaluate("""() => { const f = document.querySelector('form[data-pf-form]');
          const i = f.querySelector('input[type=text], input:not([type]), textarea');
          i.value = i.value + ' '; i.dispatchEvent(new Event('input', {bubbles: true})); }""")
        page.wait_for_selector("[data-pf-savebar]", state="visible")
        wait_for_layout(page)  # settled, not slept: the bar slides in and the room below eases open
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        wait_for_layout(page)  # settled, not slept
        got = page.evaluate("""() => {
          const bar = document.querySelector('[data-pf-savebar]').getBoundingClientRect();
          // The lowest text on the page column: its last hint or note, whatever card holds it.
          const hints = Array.from(document.querySelectorAll('.pf-wrap *')).filter(h =>
            h.offsetParent !== null && !h.closest('[data-pf-savebar]') && !h.children.length &&
            (h.textContent || '').trim() && getComputedStyle(h).visibility === 'visible');
          const low = hints.map(h => h.getBoundingClientRect())
            .sort((a, b) => b.bottom - a.bottom)[0];
          return {barTop: bar.top, barBottom: bar.bottom, hintBottom: low ? low.bottom : null,
                  hintTop: low ? low.top : null, inView: low ? low.bottom <= innerHeight : null};
        }""")
        assert got["hintBottom"] is not None, "no hint on the tab"
        assert got["inView"], got
        # Clear of the bar: either wholly above it, or (phone width, sticky bar in the flow) not
        # overlapping it.
        # and with breathing room, so the last line never sits hard against the bar.
        assert got["hintBottom"] <= got["barTop"] - 8 or got["hintTop"] >= got["barBottom"], got
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("name", ["target_titles", "anti_titles"])
def test_chip_remove_updates_saved_titles_before_and_after_swap(live, name):
    from playwright.sync_api import expect

    ctx, page, errors = _open(live, "employment", "light", 1680)
    try:
        box = page.locator(f'[data-pf-chips="{name}"]')
        field = box.locator('[data-pf-chip-input]')
        for title in ("Lane F first", "Lane F middle", "Lane F last"):
            field.fill(title)
            field.press("Enter")
        _save_and_wait(page)
        box.get_by_role("button", name="Remove Lane F middle", exact=True).locator("svg").click()
        expect(box.get_by_text("Lane F middle", exact=True)).to_have_count(0)
        assert "Lane F middle" not in box.locator("textarea").input_value()
        expect(page.locator('[data-pf-savebar]')).to_be_visible()
        field.fill("Lane F new")
        field.press("Enter")
        box.get_by_role("button", name="Remove Lane F new", exact=True).click()
        expect(box.get_by_text("Lane F new", exact=True)).to_have_count(0)
        _save_and_wait(page)
        page.reload()
        values = box.locator("textarea").input_value().splitlines()
        assert "Lane F first" in values and "Lane F last" in values
        assert "Lane F middle" not in values and "Lane F new" not in values
        assert not errors
    finally:
        ctx.close()


def test_refused_save_keeps_edits_and_can_be_corrected(live):
    from playwright.sync_api import expect

    ctx, page, errors = _open(live, "employment", "light", 1680)
    try:
        page.fill("#pe-ctarget", "175000")
        page.fill("#pe-cfloor", "abc")
        page.fill("#pe-titles", "Unsaved title")
        page.press("#pe-titles", "Enter")
        page.click('[data-pf-savebar] button[type=submit]')
        expect(page.locator('[data-testid="profile-problem"]')).to_contain_text("whole number")
        expect(page.locator("#pe-cfloor")).to_have_value("abc")
        expect(page.locator("#pe-ctarget")).to_have_value("175000")
        expect(page.get_by_text("Unsaved title", exact=True)).to_be_visible()
        page.click('.pf-tabs a[data-tab="location"]')
        expect(page.locator('[data-pf-msg]')).to_contain_text("Save or discard")
        page.fill("#pe-cfloor", "120000")
        _save_and_wait(page)
        page.reload()
        expect(page.locator("#pe-ctarget")).to_have_value("175000")
        expect(page.get_by_text("Unsaved title", exact=True)).to_be_visible()
        assert not errors
    finally:
        ctx.close()


def _seed_title_suggestion(title):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import TitleSuggestion

    async def seed():
        engine = make_async_engine(paths.db_path())
        async with async_sessionmaker(engine)() as s:
            s.add(TitleSuggestion(title=title, why="Matches your resume", evidence=[],
                                  status="suggested", prompt_version="v"))
            await s.commit()
        await engine.dispose()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(lambda: asyncio.run(seed())).result()


def test_accept_title_preserves_unsaved_edits(live):
    from playwright.sync_api import expect

    _seed_title_suggestion("Suggested new title")
    ctx, page, errors = _open(live, "employment", "light", 1680)
    try:
        page.fill("#pe-ctarget", "175000")
        page.fill("#pe-titles", "Unsaved title")
        page.press("#pe-titles", "Enter")
        page.click('[data-testid="title-accept"]')
        expect(page.locator('[data-pf-chips="target_titles"]')
               .get_by_text("Suggested new title", exact=True)).to_be_visible()
        expect(page.locator("#pe-ctarget")).to_have_value("175000")
        expect(page.get_by_text("Unsaved title", exact=True)).to_be_visible()
        _save_and_wait(page)
        page.reload()
        expect(page.locator("#pe-ctarget")).to_have_value("175000")
        expect(page.get_by_text("Unsaved title", exact=True)).to_be_visible()
        expect(page.get_by_text("Suggested new title", exact=True)).to_be_visible()
        assert not errors
    finally:
        ctx.close()


def test_background_title_suggestions_appear_without_reloading_edits(live):
    from playwright.sync_api import expect

    ctx, page, errors = _open(live, "employment", "light", 1680)
    try:
        # The box starts closed (D-UI-199); a suggestion that arrives opens it.
        expect(page.locator(
            '#title-suggestions [data-testid="title-suggest-again"]')).to_be_attached()
        page.fill("#pe-ctarget", "175000")
        _seed_title_suggestion("Background title")
        expect(page.locator('[data-testid="title-suggestion"]')
               .get_by_text("Background title", exact=True)).to_be_visible()
        expect(page.locator("#pe-ctarget")).to_have_value("175000")
        assert not errors
    finally:
        ctx.close()


def _seed_pass_state(*, last: dict | None = None, queue: bool = False) -> None:
    """Record how the last title pass ended and/or queue a pass, straight in the database."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Setting, Task
    from kestrel.services import title_suggest as ts

    async def seed():
        engine = make_async_engine(paths.db_path())
        async with async_sessionmaker(engine)() as s:
            if last is not None:
                row = await s.get(Setting, ts.LAST_RUN_KEY)
                if row is None:
                    s.add(Setting(key=ts.LAST_RUN_KEY, value=last))
                else:
                    row.value = last
            if queue:
                s.add(Task(type=ts.TASK_TYPE, payload={"reason": "manual"}, max_attempts=3))
            await s.commit()
        await engine.dispose()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(lambda: asyncio.run(seed())).result()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 390)])
def test_title_card_says_what_the_last_pass_did_and_when_it_is_reading(live, theme, width):
    """#135: with suggestions on screen the card still states the last result, and a queued pass
    shows "Reading your resume." beside the list. No overlap, no clipped text, no sideways
    scroll."""
    from playwright.sync_api import expect

    _seed_title_suggestion("Operations Analyst")
    _seed_pass_state(last={
        "at": "2026-11-02T21:28:00+00:00", "applied_count": 0, "added": 0, "status": "ok",
        "seen": 3, "expired": 1})
    ctx, page, errors = _open(live, "employment", theme, width)
    try:
        # A waiting suggestion opens the box on its own (D-UI-199).
        last = page.locator('[data-testid="title-suggestions-last"]')
        expect(last).to_be_visible()
        expect(last).to_contain_text("Nothing new. 3 titles proposed were already seen")
        expect(page.locator('[data-testid="title-suggestion"]')).to_have_count(1)
        wait_for_layout(page)
        _shot(page, f"title-last-{theme}-{width}")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        box = page.locator("#title-suggestions").bounding_box()
        text = last.bounding_box()
        assert text["x"] >= box["x"] - 1
        assert text["x"] + text["width"] <= box["x"] + box["width"] + 1
        _seed_pass_state(queue=True)
        reading = page.locator('[data-testid="title-suggestions-pending"]')
        expect(reading).to_be_visible()  # the poll shows it, list still on screen
        expect(page.locator('[data-testid="title-suggestion"]')).to_have_count(1)
        expect(last).to_have_count(0)
        wait_for_layout(page)
        _shot(page, f"title-reading-{theme}-{width}")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors
    finally:
        ctx.close()


def test_hosted_title_refresh_preserves_explicit_consent_fields(live, monkeypatch):
    from unittest.mock import AsyncMock
    from urllib.parse import parse_qs

    from playwright.sync_api import expect

    from kestrel.web.pages import profile

    monkeypatch.setattr(profile, "_suggest_route", AsyncMock(return_value={
        "online": True, "provider": "Test provider", "model": "test-model",
        "dest": "test-destination", "sends": "resume text", "employer": "hidden",
        "hosted_active": True,  # online_route reports it; consent_problem requires it (D-UI-182)
    }))
    ctx, page, errors = _open(live, "employment", "light", 1680)
    try:
        page.click('[data-testid="title-suggest-toggle"]')  # the box opens from the card (D-UI-199)
        form = page.locator('[data-testid="title-suggest-online"]')
        # Unticked (D-UI-240): the press sends nothing and shows the hint beside the box.
        form.get_by_role("button", name="Suggest", exact=True).click()
        expect(form.locator("[data-consent-hint]")).to_be_visible()
        expect(page.locator('[data-testid="title-suggestions-note"]')).to_have_count(0)
        form.locator('[name="confirmed"]').check()
        with page.expect_request("**/title-suggestions/refresh") as sent:
            form.get_by_role("button", name="Suggest", exact=True).click()
        assert parse_qs(sent.value.post_data or "") == {
            "confirmed": ["1"], "model": ["test-model"], "dest": ["test-destination"],
        }
        expect(page.locator('[data-testid="title-suggestions-note"]')).to_contain_text(
            "Queued.")
        assert not errors
    finally:
        ctx.close()


def test_near_floor_switch_off_saves_exact_and_on_defaults_to_five(live):
    ctx, page, errors = _open(live, "employment", "light", 1680)
    try:
        seg = page.locator(".pf-margin .k-seg").first
        labels = [t.strip() for t in seg.locator("button").all_inner_texts()]
        assert labels == ["2%", "5%", "10%", "15%"], labels
        assert seg.locator("button.is-on").inner_text().strip() == "5%"
        page.locator(".pf-margin__sw").first.click()
        _save_and_wait(page)
        assert not page.locator(".pf-margin [data-pf-margin-on]").first.is_checked()
        assert page.locator(".pf-margin [data-pf-margin-value]").first.input_value() == "0"
        assert "set aside" in page.locator('[data-testid="near-floor-hint"]').first.inner_text()
        assert not errors, errors
    finally:
        ctx.close()


def test_the_preview_is_a_scaled_true_page_and_enlarge_matches_it(live):
    """One page laid out at 816 px, scaled with a transform: the lines in the card and in
    Enlarge are the same lines, because neither is re-flowed."""
    ctx, page, errors = _open(live, "documents", "light", 1680)
    try:
        card = page.locator("#preview [data-pf-page]")
        frame = card.locator("iframe")
        # Laid out at 816 px whatever the scale: the transform shrinks it, nothing re-flows.
        assert frame.evaluate("f => f.offsetWidth") == 816
        k_card = float(card.get_attribute("data-pf-scale-k"))
        assert 0.3 < k_card < 1.0
        _shot(page, "profile-documents-preview")
        page.click("[data-pf-enlarge]")
        page.wait_for_selector("#pf-enlarge.is-open")
        wait_for_layout(page)
        big = page.locator("#pf-enlarge-body [data-pf-page]")
        k_big = float(big.get_attribute("data-pf-scale-k"))
        assert k_big > k_card

        def lines(scope: str) -> list[str]:
            return page.evaluate(
                """sel => { const d = document.querySelector(sel + ' iframe').contentDocument;
                  const out = [];
                  const w = d.createTreeWalker(d.body, NodeFilter.SHOW_TEXT);
                  let last = null, cur = '';
                  for (let n = w.nextNode(); n; n = w.nextNode()) {
                    if (!n.textContent.trim()) continue;
                    const r = d.createRange(); r.selectNodeContents(n);
                    for (const x of r.getClientRects()) {
                      const top = Math.round(x.top);
                      if (last !== null && top !== last) { out.push(cur); cur = ''; }
                      last = top; cur += '|';
                    }
                    cur += n.textContent.trim();
                  }
                  out.push(cur); return out; }""", scope)

        assert lines("#preview [data-pf-page]") == lines("#pf-enlarge-body [data-pf-page]")
        _shot(page, "profile-documents-enlarged")
        assert not errors, errors
    finally:
        ctx.close()


# --------------------------------------------------------------------- O17: US Letter pages
def _grow_resume(master_id: int, bullets: int = 46) -> None:
    """Many long bullets on the seeded role, so the document runs past one Letter page. Written
    straight to the database file: the running server owns the event loop."""
    import json
    import sqlite3

    from kestrel import paths

    conn = sqlite3.connect(str(paths.db_path()))
    try:
        sec = conn.execute("SELECT id FROM doc_section WHERE doc_master_id=?",
                           (master_id,)).fetchone()[0]
        for i in range(3, bullets + 3):
            cur = conn.execute(
                "INSERT INTO doc_slot (doc_section_id, key, sort_order, optional,"
                " default_variant_key) VALUES (?,?,?,0,'original')", (sec, f"r1_b{i}", i))
            conn.execute(
                "INSERT INTO doc_variant (doc_slot_id, key, text, tags, derived)"
                " VALUES (?,?,?,?,0)",
                (cur.lastrowid, "original",
                 f"Bullet {i}: ran the weekly operations review across four sites and "
                 "tracked every open action to closure with the site managers.",
                 json.dumps(["operations"])))
        conn.commit()
    finally:
        conn.close()


def test_a_long_resume_preview_is_paginated_into_letter_pages(live):
    base, browser, master_id = live
    _grow_resume(master_id)
    ctx, page, errors = _open(live, "documents", "light", 1680)
    try:
        card = page.locator("#preview [data-pf-page]")
        page.wait_for_function(
            "() => +document.querySelector('#preview [data-pf-page]')"
            ".getAttribute('data-pf-pages') > 1")
        pages = int(card.get_attribute("data-pf-pages"))
        assert pages >= 2
        assert card.locator("iframe").evaluate("f => f.offsetHeight") == pages * 1056
        assert card.locator(".pf-page__gap").count() == pages - 1
        # Every line of text sits inside one sheet's margins: nothing is cut by a page break.
        bad = card.locator("iframe").evaluate(
            """f => { const d = f.contentDocument, m = parseFloat(
                getComputedStyle(d.body).paddingTop), bad = [];
              d.querySelectorAll('ul.bullets > li, h2.section-heading, .role .row').forEach(e => {
                const r = e.getBoundingClientRect();
                const pg = Math.floor(r.top / 1056);
                if (r.bottom > (pg + 1) * 1056 - m + 0.5) bad.push(e.textContent.trim()
                    .slice(0, 30));
                if (r.top < pg * 1056 + m - 0.5 && pg > 0) bad.push('top ' + e.textContent);
              });
              return bad; }""")
        assert bad == [], bad
        # The heading is never left alone at the foot of a sheet.
        orphan = card.locator("iframe").evaluate(
            """f => { const d = f.contentDocument;
              return Array.from(d.querySelectorAll('h2.section-heading')).filter(h => {
                const nx = d.elementFromPoint(40, h.getBoundingClientRect().bottom + 4);
                return nx && Math.floor(h.getBoundingClientRect().top / 1056)
                  !== Math.floor((h.getBoundingClientRect().bottom + 4) / 1056); }).length; }""")
        assert orphan == 0
        # The resume text itself is untouched by the paging.
        text = card.locator("iframe").evaluate("f => f.contentDocument.body.innerText")
        assert "Bullet 3: ran the weekly operations review" in text
        _shot(page, "profile-documents-preview-pages")
        # Enlarge shows the same pages.
        page.click("[data-pf-enlarge]")
        page.wait_for_selector("#pf-enlarge.is-open")
        wait_for_layout(page)
        page.wait_for_function(
            "() => document.querySelector('#pf-enlarge-body [data-pf-page]')"
            ".getAttribute('data-pf-pages')")
        big = page.locator("#pf-enlarge-body [data-pf-page]")
        assert int(big.get_attribute("data-pf-pages")) == pages
        assert not errors, errors
    finally:
        ctx.close()


def test_a_short_resume_preview_is_one_page_with_no_break(live):
    ctx, page, errors = _open(live, "documents", "light", 1680)
    try:
        card = page.locator("#preview [data-pf-page]")
        page.wait_for_function(
            "() => document.querySelector('#preview [data-pf-page]')"
            ".getAttribute('data-pf-pages')")
        assert card.get_attribute("data-pf-pages") == "1"
        assert card.locator(".pf-page__gap").count() == 0
    finally:
        ctx.close()


# ----------------------------------------------------------------- O18: the avatar in place
def test_uploading_a_photo_updates_both_avatars_without_leaving_the_page(live, tmp_path):
    from tests.test_profile_review_fixes import _png

    base, browser, master_id = live
    ctx, page, errors = _open(live, "about", "light", 1280)
    try:
        page.evaluate("window.__stay = 1")
        assert page.locator("#k-topavatar img").count() == 0
        shot = tmp_path / "me.png"
        shot.write_bytes(_png())
        page.set_input_files("#pf-photo-file", str(shot))
        page.wait_for_selector("#pf-photo .pf-avatar img")
        page.wait_for_selector("#k-topavatar img")
        assert page.evaluate("window.__stay") == 1  # no navigation, no reload
        assert page.locator("#k-topavatar").get_attribute("data-avatar") == "photo"
        assert page.locator("#k-topavatar img").get_attribute("src").startswith(
            "/profile/photo?v=")
        page.click("[data-pf-photo-remove]")
        page.wait_for_function("() => !document.querySelector('#k-topavatar img')")
        assert page.locator("#k-topavatar").get_attribute("data-avatar") == "initial"
        assert not errors, errors
    finally:
        ctx.close()


def test_choosing_a_picture_in_settings_updates_the_top_bar_at_once(live):
    base, browser, _master = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 1000})
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/settings#preferences")
        page.wait_for_selector('[data-testid="st-av-star"]')
        page.evaluate("window.__stay = 1")
        page.click('[data-testid="st-av-star"]')
        page.wait_for_function(
            "() => document.querySelector('#k-topavatar').dataset.avatar === 'star'")
        assert page.locator("#k-topavatar svg").count() == 1
        assert page.evaluate("window.__stay") == 1
        assert not errors, errors
    finally:
        ctx.close()


def test_work_mode_and_location_agree_both_ways(live):
    """D-UI-214: Hybrid in Work mode ticks the metro rule on Location (and Remote ticks Remote);
    unticking Remote on Location drops it from Work mode. The two never contradict."""
    ctx, page, errors = _open(live, "employment", "light", 1680)
    try:
        def modes() -> dict:
            return page.evaluate(
                """() => Object.fromEntries(Array.from(document.querySelectorAll(
                  '[data-testid=work-mode] input')).map(i => [i.name, i.checked]))""")

        def geo() -> dict:
            return page.evaluate(
                """() => Object.fromEntries(['remote_ok', 'hybrid_requires_metro'].map(
                  n => [n, document.querySelector('[name=' + n + ']').checked]))""")

        def save() -> None:
            _save_and_wait(page)

        # Start from On-site only, saved.
        for key in ("remote", "hybrid"):
            if modes()[f"mode_{key}"]:
                page.click(f'[data-testid=work-mode] label:has(input[name=mode_{key}])')
        if not modes()["mode_onsite"]:
            page.click('[data-testid=work-mode] label:has(input[name=mode_onsite])')
        save()
        page.click('.pf-tabs a[data-tab="location"]')
        page.wait_for_selector('[data-testid="profile-location"]')
        assert geo() == {"remote_ok": False, "hybrid_requires_metro": False}

        # Choose Remote and Hybrid in Work mode: Location shows both ticked.
        page.click('.pf-tabs a[data-tab="employment"]')
        page.wait_for_selector('[data-testid="work-mode"]')
        for key in ("remote", "hybrid"):
            page.click(f'[data-testid=work-mode] label:has(input[name=mode_{key}])')
        save()
        page.click('.pf-tabs a[data-tab="location"]')
        page.wait_for_selector('[data-testid="profile-location"]')
        assert geo() == {"remote_ok": True, "hybrid_requires_metro": True}

        # Untick Remote on Location: Work mode loses Remote, keeps Hybrid and On-site.
        page.click("label[for=pl-remote]")
        save()
        page.click('.pf-tabs a[data-tab="employment"]')
        page.wait_for_selector('[data-testid="work-mode"]')
        assert modes() == {"mode_remote": False, "mode_hybrid": True, "mode_onsite": True}
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("tab", ["about", "employment", "documents"])
def test_the_page_mounts_unmounts_and_mounts_again_with_one_set_of_everything(live, tab):
    """The page lifecycle (D-UI-210): Profile unmounted and mounted again in place starts exactly
    what it started on the document load (the chips, the Save bar, the preview's observers and
    frames) and leaves nothing running in between."""
    ctx, page, errors = _open(live, tab, "light", 1680, probe=True)
    try:
        first = assert_page_remounts_clean(page, "profile", "profile.js", settle_ms=800)
        assert first["observers"] == 1  # the preview fit
        if tab == "documents":
            # After the second mount a refreshed preview's new frame is heard and paginated.
            page.evaluate("document.querySelector('#preview [data-pf-page]').dataset.old = '1';"
                          "htmx.trigger('#preview', 'pf-refresh')")
            page.wait_for_selector("#preview [data-pf-page][data-pf-pages]:not([data-old])")
        assert not errors, errors
    finally:
        ctx.close()


_RO_PROBE_JS = """(() => {
  const seen = new Set();
  const obs = ResizeObserver.prototype.observe;
  const unobs = ResizeObserver.prototype.unobserve;
  ResizeObserver.prototype.observe = function (t, o) { seen.add(t); return obs.call(this, t, o); };
  ResizeObserver.prototype.unobserve = function (t) { seen.delete(t); return unobs.call(this, t); };
  window.__roBars = () => Array.from(seen).filter(e => e.hasAttribute &&
    e.hasAttribute('data-pf-savebar')).map(e => e.isConnected);
})();"""


def test_the_save_bar_watcher_lets_go_of_swapped_out_bars(live):
    """Each save swaps the form and its bar; the observer must not keep every old bar."""
    base, browser, master_id = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 1300})
    page = ctx.new_page()
    page.add_init_script(_RO_PROBE_JS)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(_url(base, "about", master_id))
        page.wait_for_selector(".pf-tabs")
        wait_for_layout(page)
        for i in range(3):
            page.fill("#pa-head", f"Operations lead {i}")
            _save_and_wait(page)
            wait_for_layout(page)  # settled, not slept
            assert page.evaluate("window.__roBars()") == [True], i
        assert not errors, errors
    finally:
        ctx.close()


def test_the_leave_guard_holds_after_a_remount_and_is_released_at_unmount(live):
    """window.kLeaveGuard is the page's while it is mounted: after an unmount and a mount again it
    still holds a link with unsaved changes (one nudge, the page stays); after an unmount it is
    gone, and the same link leaves."""
    ctx, page, errors = _open(live, "about", "light", 1680)
    try:
        page.evaluate("KUI.page.unmount()")
        assert page.evaluate("typeof window.kLeaveGuard") == "undefined"
        assert page.evaluate("KUI.page.mount()") is True
        assert page.evaluate("typeof window.kLeaveGuard") == "function"
        page.fill("#pa-head", "Operations lead")
        bar = page.locator("[data-pf-savebar]")
        assert bar.is_visible() and "Unsaved changes" in bar.inner_text()
        assert page.evaluate("window.kLeaveGuard()") is False
        page.click('#sidebar a[href="/opportunities"]')
        page.wait_for_timeout(400)
        assert "/profile" in page.url
        assert "before you leave this page" in bar.inner_text()
        page.evaluate("KUI.page.unmount()")
        assert page.evaluate("typeof window.kLeaveGuard") == "undefined"
        page.click('#sidebar a[href="/opportunities"]')
        page.wait_for_url("**/opportunities**")
        assert not errors, errors
    finally:
        ctx.close()


def test_the_documents_scripts_run_again_without_doubling_their_listeners(live):
    """D-UI-210: the Documents tab brings two inline scripts with its markup (the test render's
    link following the Look, and the import status). When a swap runs them again over the same
    markup, each control and the import section hold one set, nothing sits on the document, and
    one import request starts one seconds counter, which stops when its line leaves the page."""
    base, browser, master_id = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 1300}, color_scheme="light")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(G4_LISTENER_PROBE_JS)
    page.add_init_script("""(() => {  // the one-second timers running now
      const live = new Set(), set = window.setInterval, clear = window.clearInterval;
      window.setInterval = function (fn, ms, ...args) {
        const id = set.call(window, fn, ms, ...args);
        if (ms === 1000) live.add(id);
        return id;
      };
      window.clearInterval = function (id) { live.delete(id); return clear.call(window, id); };
      window.__seconds = () => live.size;
    })();""")
    try:
        page.goto(_url(base, "documents", master_id))
        page.wait_for_selector("#pf-import")
        wait_for_layout(page)
        look = "#layout, #font, #header_align, #accent, #accent_custom"
        live_look = "sel => window.__g4Listeners.live(sel)"
        before = page.evaluate(live_look, look)
        assert before == 10, before  # change and input on each of the five controls
        assert page.evaluate("sel => window.__g4Listeners.live(sel, 'htmx:beforeRequest')",
                             "#pf-import") == 1

        def run_scripts_again() -> None:
            page.evaluate("""() => {
              for (const old of document.querySelectorAll('.pf-tb script, #pf-import + script')) {
                const again = document.createElement('script');
                again.textContent = old.textContent;
                old.after(again);
                old.remove();
              }
            }""")

        run_scripts_again()
        run_scripts_again()
        assert page.evaluate(live_look, look) == before
        assert page.evaluate("sel => window.__g4Listeners.live(sel, 'htmx:beforeRequest')",
                             "#pf-import") == 1
        assert page.evaluate("sel => window.__g4Listeners.live(sel, 'htmx:afterRequest')",
                             "#pf-import") == 1
        # The link still follows the Look once.
        page.evaluate("""() => { const f = document.getElementById('font');
          f.value = f.options[f.options.length - 1].value;
          f.dispatchEvent(new Event('change', { bubbles: true })); }""")
        href = page.get_attribute("#test-render", "href")
        assert href.count("&font=") == 1, href
        # One import request, one seconds counter; the answer ends it.
        fire = """([type, make]) => {
          let el = document.querySelector('.import-processing');
          if (make) {
            const box = document.getElementById('import-proposal');
            box.innerHTML = '<form class="import-processing"><span class="import-elapsed"></span>'
              + '</form>';
            el = box.firstElementChild;
          }
          el.dispatchEvent(new CustomEvent(type, { bubbles: true, detail: { elt: el } }));
        }"""
        assert page.evaluate("window.__seconds()") == 0
        page.evaluate(fire, ["htmx:beforeRequest", True])
        assert page.evaluate("window.__seconds()") == 1
        page.evaluate(fire, ["htmx:afterRequest", False])
        assert page.evaluate("window.__seconds()") == 0
        # A counter whose line left the page stops by itself on its next beat.
        page.evaluate(fire, ["htmx:beforeRequest", True])
        assert page.evaluate("window.__seconds()") == 1
        page.evaluate("document.getElementById('import-proposal').innerHTML = ''")
        page.wait_for_function("window.__seconds() === 0", timeout=3000)
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1200, 1280])
def test_documents_editor_and_preview_stay_side_by_side(live, theme, width):
    """D-UI-230: editor left, live preview right at 1200 and 1280; the delete action is a small
    danger button in the header row, not bare text; nothing scrolls sideways."""
    ctx, page, errors = _open(live, "documents", theme, width)
    try:
        _shot(page, f"docs-{width}-{theme}")
        m = page.evaluate("""() => {
          const r = s => document.querySelector(s).getBoundingClientRect();
          const del = document.querySelector('[data-testid=doc-delete-btn]');
          const d = del.getBoundingClientRect(), cs = getComputedStyle(del);
          return {main: r('.pf-dmain'), prev: r('.pf-dprev'), del: [d.width, d.height],
                  border: cs.borderTopWidth, bg: cs.backgroundColor,
                  sx: document.documentElement.scrollWidth - innerWidth}; }""")
        assert m["prev"]["left"] >= m["main"]["right"]
        assert abs(m["prev"]["top"] - m["main"]["top"]) <= 4
        label = page.query_selector(".pf-tb b")  # "Live preview" is not squeezed under a button
        assert label.evaluate("e => e.getBoundingClientRect().width >= e.scrollWidth - 1")
        boxes = page.evaluate(_BOXES, ".pf-tb > b, .pf-tb > .k-btn")
        assert not any(_overlaps(a, b) for i, a in enumerate(boxes) for b in boxes[i + 1:])
        assert m["sx"] <= 0 and m["del"][1] <= 40 and m["border"] == "1px"
        assert m["bg"] not in ("rgba(0, 0, 0, 0)", "transparent")
        assert errors == []
    finally:
        ctx.close()


_TEXT_UNDER_CUE_JS = """() => {
  const cues = Array.from(document.querySelectorAll('.k-cue--fixed.is-show'));
  const hits = [], rg = document.createRange();
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = w.nextNode(); n; n = w.nextNode()) {
    const t = n.nodeValue.trim(), el = n.parentElement;
    if (!t || !el || el.closest('.k-cue, script, style, noscript, [hidden]')) continue;
    rg.selectNodeContents(n);
    for (const b of rg.getClientRects()) {
      for (const c of cues) {
        const q = c.getBoundingClientRect();
        if (b.width < 1 || b.right <= q.left || b.left >= q.right || b.bottom <= q.top
            || b.top >= q.bottom) continue;
        const x = Math.max(b.left, q.left) + 1, y = Math.max(b.top, q.top) + 1;
        const seen = document.elementsFromPoint(
          Math.min(x, q.right - 1), Math.min(y, q.bottom - 1));
        if (seen.includes(el)) hits.push(t.slice(0, 30));
      }
    }
  }
  // A control or image under a shown cue is covered content too, not only text.
  const sel = 'a, button, input, select, textarea, label, img, svg, video, iframe, '
    + '[role="button"]';
  for (const el of document.querySelectorAll(sel)) {
    if (el.closest('.k-cue, [hidden]')) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.pointerEvents === 'none') {
      continue;
    }
    for (const b of el.getClientRects()) {
      for (const c of cues) {
        const q = c.getBoundingClientRect();
        if (b.width < 1 || b.height < 1 || b.right <= q.left || b.left >= q.right
            || b.bottom <= q.top || b.top >= q.bottom) continue;
        const x = Math.min(Math.max(b.left, q.left) + 1, q.right - 1);
        const y = Math.min(Math.max(b.top, q.top) + 1, q.bottom - 1);
        if (document.elementsFromPoint(x, y).includes(el)) {
          hits.push('<' + el.tagName.toLowerCase() + '> ' + (el.className.baseVal
            ?? el.className ?? '').toString().slice(0, 30));
        }
      }
    }
  }
  return {shown: cues.length, hits};
}"""


def test_the_scroll_cue_never_sits_over_text_or_a_control_on_documents(live):
    """The shared fixed scroll cue steps aside (or stays hidden) where text, a button, a field,
    a link or an image sits under it: at 1280 it used to cover a role card's "2 bullets" line."""
    base, browser, master_id = live
    _grow_resume(master_id, 12)
    ctx = browser.new_context(viewport={"width": 1280, "height": 760})
    page = ctx.new_page()
    try:
        page.goto(_url(base, "documents", master_id))
        page.wait_for_selector("#preview [data-pf-page] iframe")
        wait_for_layout(page)
        total = page.evaluate("document.documentElement.scrollHeight - innerHeight")
        assert total > 600
        seen_cue = 0
        for y in range(0, int(total) + 1, 120):
            page.evaluate("y => window.scrollTo(0, y)", y)
            page.wait_for_timeout(900)  # the cue shows again once the page has been still
            got = page.evaluate(_TEXT_UNDER_CUE_JS)
            seen_cue += got["shown"]
            assert got["hits"] == [], (y, got)
        assert seen_cue > 0, "the cue never showed, so the check proved nothing"
    finally:
        ctx.close()


_COUNT_SCANS_JS = """() => {
  window.__cueScans = 0;
  const real = Document.prototype.elementsFromPoint;
  document.elementsFromPoint = function (...a) { window.__cueScans++; return real.apply(this, a); };
}"""
# True once the scan count has held still for 1.5 s: one look's scans are all in, none is pending.
_CUE_QUIET_JS = """() => {
  if (window.__cueScans !== window.__cueSeen) {
    window.__cueSeen = window.__cueScans; window.__cueSince = performance.now(); }
  return performance.now() - window.__cueSince >= 1500;
}"""


def _wait_cue_quiet(page):
    page.evaluate("window.__cueSeen = undefined")  # each wait counts its own quiet time
    page.wait_for_function(_CUE_QUIET_JS)


def test_the_scroll_cue_does_not_rescan_while_the_page_is_idle(live):
    """The cue looks under itself only after a scroll ends, a resize or a change to the content
    (the spy counts elementsFromPoint, which every look uses): seven idle seconds cost none."""
    base, browser, master_id = live
    _grow_resume(master_id, 12)
    ctx = browser.new_context(viewport={"width": 1280, "height": 760})
    page = ctx.new_page()
    try:
        page.goto(_url(base, "documents", master_id))
        page.wait_for_selector("#preview [data-pf-page] iframe")
        wait_for_layout(page)
        page.evaluate(_COUNT_SCANS_JS)
        page.evaluate("window.scrollTo(0, 200)")  # both cues may show: the scan has work to do
        # The settle's own look has happened and finished, so it cannot land in the idle count.
        page.wait_for_function("window.__cueScans > 0")
        _wait_cue_quiet(page)
        page.evaluate("window.__cueScans = 0")
        page.wait_for_timeout(7000)
        assert page.evaluate("window.__cueScans") == 0, "the cue rescanned on a timer"
        # It still looks when something real happens, so the zero above means something.
        page.evaluate("window.scrollTo(0, 320)")
        page.wait_for_function("window.__cueScans > 0")
        _wait_cue_quiet(page)
        after_scroll = page.evaluate("window.__cueScans")
        assert after_scroll > 0, "no look after a scroll"
        page.evaluate("""() => { const p = document.createElement('p'); p.textContent = 'new';
                        document.querySelector('.k-main').appendChild(p); }""")
        page.wait_for_function("n => window.__cueScans > n", arg=after_scroll)
        assert page.evaluate("window.__cueScans") > after_scroll, "no look after a content change"
    finally:
        ctx.close()


# ---------------------------------------------------------- Profile > Corrections (D-UI-291)
def _card(page, requirement: str):
    return page.locator(".pf-cr", has=page.locator(".pf-cr__req", has_text=requirement))


def _shown(page) -> list[str]:
    return page.evaluate("""() => Array.from(document.querySelectorAll('.pf-cr'))
      .filter(c => !c.classList.contains('is-filtered'))
      .map(c => c.querySelector('.pf-cr__req').textContent)""")


def test_corrections_search_filters_as_you_type_and_says_when_nothing_matches(live):
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        assert len(_shown(page)) == 4
        page.fill("#pf-crq", "carrier")
        page.wait_for_function("() => document.querySelectorAll('.pf-cr.is-filtered').length === 3")
        assert _shown(page) == [corrections_seed.REQ_CARRIER]
        page.fill("#pf-crq", "zzzz")
        page.wait_for_selector("#pf-cr-nomatch:not([hidden])")
        assert page.inner_text("#pf-cr-nomatch") == "No corrections match “zzzz”."
        page.fill("#pf-crq", "")
        page.wait_for_function("() => document.querySelectorAll('.pf-cr.is-filtered').length === 0")
        assert len(_shown(page)) == 4
        assert not errors, errors
    finally:
        ctx.close()


def test_a_correction_save_gives_the_keyboard_back_to_its_pencil(live):
    """Fable C4: the Save replaces the card; focus must not fall to the page."""
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        card = _card(page, corrections_seed.REQ_CARRIER)
        card.locator("[data-pf-cr-edit]").click()
        page.wait_for_selector(".pf-cr.is-open .pf-cr__chip")
        card.get_by_text("Met", exact=True).click()
        card.locator('[data-testid="pf-cr-save"]').focus()
        page.keyboard.press("Enter")
        page.wait_for_selector('.k-toast[data-testid="pf-cr-toast"]')
        page.wait_for_function("document.activeElement.hasAttribute('data-pf-cr-edit')")
        page.wait_for_timeout(300)  # and it stays there
        assert page.evaluate("document.activeElement.hasAttribute('data-pf-cr-edit')") is True
        assert not errors, errors
    finally:
        ctx.close()


def test_the_pencil_saves_a_change_with_undo_and_offers_the_rescore_dialog(live):
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        card = _card(page, corrections_seed.REQ_CARRIER)
        card.locator("[data-pf-cr-edit]").click()
        page.wait_for_selector(".pf-cr.is-open .pf-cr__chip")
        card.get_by_text("Met", exact=True).click()
        card.locator("textarea").fill("Ran two reviews.")
        card.locator('[data-testid="pf-cr-save"]').click()
        page.wait_for_selector('.k-toast[data-testid="pf-cr-toast"]')
        # The Save swaps the card in through htmx, which keeps the old card's classes (is-open
        # among them) on the new one until the swap settles, so the panel can animate closed.
        # The toast comes before that settle, so read the card only once it has settled.
        page.wait_for_function(
            "() => !document.querySelector('.pf-cr.htmx-added, .pf-cr.htmx-settling, "
            ".pf-cr.htmx-swapping')")
        card = _card(page, corrections_seed.REQ_CARRIER)
        assert card.locator(".pf-cr__y").inner_text() == "You: Met"
        assert "Ran two reviews." in card.locator(".pf-cr__note").inner_text()
        assert not card.evaluate("c => c.classList.contains('is-open')")
        offer = page.locator('[data-testid="pf-cr-offer"]')
        offer.wait_for()
        assert offer.locator("a").get_attribute("href").startswith("/rescore/choose?")
        page.locator(".k-toast__undo").click()
        page.wait_for_function(
            "() => document.querySelector('.pf-cr .pf-cr__y').textContent === 'You: Not met'")
        assert page.locator('[data-testid="pf-cr-offer"]').count() == 0
        assert not errors, errors
    finally:
        ctx.close()


def test_remove_folds_the_card_away_and_undo_puts_it_back_in_place(live):
    ctx, page, errors = _open(live, "corrections", "dark", 1280)
    try:
        order = _shown(page)
        victim = corrections_seed.REQ_LEAN
        card = _card(page, victim)
        card.locator("[data-pf-cr-edit]").click()
        card.locator('[data-testid="pf-cr-remove"]').click()
        page.wait_for_function("() => document.querySelectorAll('.pf-cr').length === 3")
        assert page.inner_text('.pf-tabs a[data-tab="corrections"] .pf-tabs__n') == "3"
        page.locator(".k-toast__undo").click()
        page.wait_for_function("() => document.querySelectorAll('.pf-cr').length === 4")
        assert _shown(page) == order
        assert page.inner_text('.pf-tabs a[data-tab="corrections"] .pf-tabs__n') == "4"
        assert not errors, errors
    finally:
        ctx.close()


def test_remove_is_sent_even_when_the_page_is_left_at_once(live):
    """#229: Remove sent its request from the fold's 420 ms page timer, and leaving the page
    clears every page timer, so a Remove followed at once by another page folded the card and
    removed nothing. The request now goes with the click."""
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        card = _card(page, corrections_seed.REQ_LEAN)
        card.locator("[data-pf-cr-edit]").click()
        card.locator('[data-testid="pf-cr-remove"]').wait_for()
        with page.expect_response(lambda r: r.url.endswith("/remove")) as answer:
            sent = card.evaluate("""c => {
              let began = false;
              const seen = () => { began = true; };
              document.addEventListener('htmx:beforeRequest', seen);
              c.querySelector('[data-pf-cr-remove]').click();
              KUI.page.unmount();  // what an in-place page change does, in the same task
              document.removeEventListener('htmx:beforeRequest', seen);
              return began;
            }""")
            assert sent, "Remove sent nothing before the page was left"
        assert answer.value.status == 200
        page.reload()
        page.wait_for_selector(".pf-tabs")
        assert page.evaluate("document.querySelectorAll('.pf-cr').length") == 3
        assert corrections_seed.REQ_LEAN not in _shown(page)
        assert not errors, errors
    finally:
        ctx.close()


def test_remove_is_sent_once_however_often_it_is_pressed(live):
    """#229 review: two Enter presses while the card folded sent two removals (200, then 404 with
    a "Could not remove it" toast for a correction that was removed). Remove is one-shot per
    card."""
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        sent: list[str] = []
        page.on("request", lambda r: sent.append(r.url) if r.url.endswith("/remove") else None)
        card = _card(page, corrections_seed.REQ_LEAN)
        card.locator("[data-pf-cr-edit]").click()
        rm = card.locator('[data-testid="pf-cr-remove"]')
        rm.focus()
        with page.expect_response(lambda r: r.url.endswith("/remove")) as first:
            page.keyboard.press("Enter")
            page.keyboard.press("Enter")
        assert first.value.status == 200
        page.wait_for_function("() => document.querySelectorAll('.pf-cr').length === 3")
        page.wait_for_selector(".k-toast__undo")
        assert len(sent) == 1, sent
        toasts = page.evaluate(
            "Array.from(document.querySelectorAll('.k-toast')).map(t => t.textContent)")
        assert not any("Could not remove" in t for t in toasts), toasts
        assert not errors, errors
    finally:
        ctx.close()


def _leave_in_place_for_help(page) -> None:
    """Go to Help with the in-place page change (D-UI-210) and check that it stayed in place. The
    window falls back to a full page load when the next page's stylesheets and scripts are not
    ready within 8 s (kestrel-ui.js navigate), which on a loaded machine can happen; a new
    document keeps no toast by design, so a test of the Undo needs the in-place path and says so
    plainly instead of failing on a page that is still loading."""
    page.evaluate("window.__kSameDoc = 1")
    page.click('#sidebar a[href="/help"]')
    page.wait_for_function(
        "() => !window.__kSameDoc || (window.KUI && KUI.page.current() === 'help')")
    assert page.evaluate("window.__kSameDoc === 1"), (
        "the page change fell back to a full page load (the 8 s safety timeout in kestrel-ui.js "
        "navigate); this test needs the in-place page change")


def test_remove_keeps_its_undo_when_the_page_is_left_while_it_is_answered(live):
    """#229 review: a Remove still on its way when the person moves to another page was cancelled
    with the page, after the server had removed the correction, so no Undo was shown anywhere.
    A toast and its Undo belong to the window, not the page (D-UI-210)."""
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        held = []
        page.route("**/profile/corrections/*/remove", lambda route: held.append(route))
        card = _card(page, corrections_seed.REQ_LEAN)
        card.locator("[data-pf-cr-edit]").click()
        card.locator('[data-testid="pf-cr-remove"]').click()
        page.wait_for_function("() => document.querySelector('[data-pf-cr-remove][disabled]')"
                               " !== null || document.querySelector('.pf-cr.is-out') !== null")
        _leave_in_place_for_help(page)
        assert len(held) == 1
        held[0].continue_()  # the answer arrives after the page it was sent from has gone
        page.wait_for_selector(".k-toast__undo")
        page.click(".k-toast__undo")
        page.wait_for_selector('.k-toast:has-text("Undone. It is back as it was.")')
        page.goto(_url(live[0], "corrections", live[2]))
        page.wait_for_selector(".pf-tabs")
        assert page.evaluate("document.querySelectorAll('.pf-cr').length") == 4
        assert not errors, errors
    finally:
        ctx.close()


def test_remove_keeps_its_undo_when_the_page_is_left_before_its_card_is_swapped(live):
    """#229 review round 2: the answer arrived while Profile was still there, and the page was
    left while the swap still waited for the fold; the event htmx raised after the swap went to a
    page that had gone, so no Undo showed anywhere. The toast now comes with the answer."""
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        held = []
        page.route("**/profile/corrections/*/remove", lambda route: held.append(route))
        card = _card(page, corrections_seed.REQ_LEAN)
        card.locator("[data-pf-cr-edit]").click()
        card.locator('[data-testid="pf-cr-remove"]').click()
        page.wait_for_function("() => document.querySelector('.pf-cr.is-out') !== null")
        # The fold's end, pushed out so the page change surely comes before the swap.
        card.evaluate("c => c.setAttribute('data-fold-end', String(performance.now() + 8000))")
        assert len(held) == 1
        held[0].continue_()
        page.wait_for_function(  # the answer is in: htmx marks the card while the swap waits
            "() => document.querySelector('.pf-cr.htmx-swapping') !== null")
        _leave_in_place_for_help(page)
        page.wait_for_selector(".k-toast__undo")
        page.click(".k-toast__undo")
        page.wait_for_selector('.k-toast:has-text("Undone. It is back as it was.")')
        page.goto(_url(live[0], "corrections", live[2]))
        page.wait_for_selector(".pf-tabs")
        assert page.evaluate("document.querySelectorAll('.pf-cr').length") == 4
        assert not errors, errors
    finally:
        ctx.close()


def test_a_remove_shows_its_toast_exactly_once(live):
    """The answer shows the toast and the event after the swap must not show it again."""
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        page.evaluate("""() => { window.__toasts = 0;
          new MutationObserver(recs => recs.forEach(r => r.addedNodes.forEach(n => {
            if (n.classList && n.classList.contains('k-toast')
                && n.textContent.indexOf('Correction removed') >= 0) window.__toasts += 1;
          }))).observe(document.body, { childList: true, subtree: true }); }""")
        card = _card(page, corrections_seed.REQ_LEAN)
        card.locator("[data-pf-cr-edit]").click()
        card.locator('[data-testid="pf-cr-remove"]').click()
        page.wait_for_function("() => document.querySelectorAll('.pf-cr').length === 3")
        page.wait_for_selector(".k-toast__undo")
        assert page.inner_text('.pf-tabs a[data-tab="corrections"] .pf-tabs__n') == "3"
        assert page.evaluate("window.__toasts") == 1
        assert not errors, errors
    finally:
        ctx.close()


def test_remove_card_leaves_only_after_its_fold(live):
    """#229: the request goes at the click, but the card stays in place until its fold has
    run, however fast the answer comes, so it never vanishes mid-motion."""
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        card = _card(page, corrections_seed.REQ_LEAN)
        card.locator("[data-pf-cr-edit]").click()
        card.locator('[data-testid="pf-cr-remove"]').wait_for()
        card.evaluate("""c => {
          window.__rm = {};
          const list = c.parentNode;
          document.addEventListener('htmx:beforeRequest', () => {
            window.__rm.folding = c.classList.contains('is-folding'); }, { once: true });
          new MutationObserver((recs, obs) => {
            if (!c.isConnected) { window.__rm.gone = performance.now(); obs.disconnect(); }
          }).observe(list, { childList: true });
          window.__rm.click = performance.now();
          c.querySelector('[data-pf-cr-remove]').click();
        }""")
        page.wait_for_function("() => window.__rm.gone !== undefined")
        rm = page.evaluate("window.__rm")
        assert rm["folding"] is True, rm  # sent with the click, while the card still folds
        assert rm["gone"] - rm["click"] >= 400, rm  # the 420 ms fold ran before the swap
        assert page.evaluate("document.querySelectorAll('.pf-cr').length") == 3
        assert not errors, errors
    finally:
        ctx.close()


def test_remove_holds_still_while_the_panel_opens(live):
    """#229: the panel's clip box must not scroll. Bringing Remove into view while the panel is
    still opening (as a click or a Tab does) once scrolled that box, so the button slid down with
    the growing panel and a click that started on it ended on the form: Remove never ran."""
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        card = _card(page, corrections_seed.REQ_LEAN)
        moves = card.evaluate("""c => new Promise(done => {
          const panel = c.querySelector('.pf-cr__panel');
          const clip = panel.firstElementChild;
          const rm = c.querySelector('[data-pf-cr-remove]');
          const seen = [];
          let open = true;
          const end = e => { if (e.target === panel) open = false; };
          panel.addEventListener('transitionend', end);
          panel.addEventListener('transitioncancel', end);
          c.querySelector('[data-pf-cr-edit]').click();
          rm.scrollIntoView({ block: 'nearest' });
          (function frame() {
            seen.push([Math.round(rm.getBoundingClientRect().top), clip.scrollTop]);
            if (open) requestAnimationFrame(frame); else done(seen);
          })();
        })""")
        assert len(moves) > 2, moves  # it was sampled while the panel opened
        assert {top for top, _ in moves} == {moves[-1][0]}, moves
        assert {scrolled for _, scrolled in moves} == {0}, moves
        assert not errors, errors
    finally:
        ctx.close()


def test_corrections_work_from_the_keyboard(live):
    ctx, page, errors = _open(live, "corrections", "light", 1280)
    try:
        pen = _card(page, corrections_seed.REQ_CARRIER).locator("[data-pf-cr-edit]")
        pen.focus()
        page.keyboard.press("Enter")
        page.wait_for_function("() => document.activeElement.matches('.pf-cr__chip input')")
        page.keyboard.press("ArrowLeft")  # Not met to Partly met, as a radio group does
        assert page.evaluate("document.activeElement.value") == "part"
        page.keyboard.press("Escape")
        page.wait_for_function(
            "() => document.activeElement.matches('[data-pf-cr-edit]')")
        assert pen.get_attribute("aria-expanded") == "false"
        # Escape dropped the edit: reopened, the saved state is chosen again.
        page.keyboard.press("Enter")
        assert page.evaluate("document.activeElement.value") == "gap"
        assert not errors, errors
    finally:
        ctx.close()


def test_corrections_motion_is_off_under_reduced_motion(live):
    base, browser, master_id = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 1300}, reduced_motion="reduce")
    page = ctx.new_page()
    try:
        page.goto(f"{base}/profile?tab=corrections")
        page.wait_for_selector(".pf-cr")
        for sel in (".pf-cr", ".pf-cr__panel", ".pf-cr__chip span", ".pf-cr__pen"):
            assert page.eval_on_selector(
                sel, "e => getComputedStyle(e).transitionDuration") in ("0s", "0s, 0s"), sel
        card = _card(page, corrections_seed.REQ_PLAN)
        card.locator("[data-pf-cr-edit]").click()
        assert card.evaluate("c => c.classList.contains('is-open')")
        page.fill("#pf-crq", "carrier")
        assert len(_shown(page)) == 1  # at once, with no fold
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1024])
def test_corrections_panel_open_no_overlap_and_screenshots(live, theme, width):
    ctx, page, errors = _open(live, "corrections", theme, width)
    try:
        suffix = f"{theme}" if width == 1280 else f"narrow-{theme}"
        _shot(page, f"profile-corrections-{suffix}")
        card = _card(page, corrections_seed.REQ_TEAMS)
        card.locator("[data-pf-cr-edit]").click()
        wait_for_layout(page)
        page.wait_for_timeout(450)
        _shot(page, f"profile-corrections-{suffix}-editing")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        boxes = page.evaluate(_BOXES, ".pf-cr")
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                assert not _overlaps(a, b), (a, b)
        for sel in (".pf-cr__y", ".pf-cr__k", ".pf-cr__ag", ".pf-cr__chip span",
                    ".pf-cr__ft .k-btn", ".pf-cr__rm"):
            for el in [e for e in page.query_selector_all(sel) if e.is_visible()]:
                assert page.evaluate(_LINES, el) <= 1, (sel, el.inner_text())
        card.locator('[data-testid="pf-cr-save"]').click()
        page.wait_for_selector('[data-testid="pf-cr-offer"]')
        wait_for_layout(page)
        _shot(page, f"profile-corrections-{suffix}-offer")
        page.fill("#pf-crq", "zzzz")
        page.wait_for_selector("#pf-cr-nomatch:not([hidden])")
        page.wait_for_timeout(450)
        _shot(page, f"profile-corrections-{suffix}-nomatch")
        assert not errors, errors
    finally:
        ctx.close()


# ---- #174 batch D: the code under a refused save's sentence (DAT-006)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [420, 1280])
def test_a_refused_save_shows_its_code_under_the_sentence(live, theme, width):
    from playwright.sync_api import expect

    from tests.error_code_layout import assert_code_under, shot

    ctx, page, errors = _open(live, "employment", theme, width)
    try:
        page.fill("#pe-cfloor", "abc")
        page.click('[data-pf-savebar] button[type=submit]')
        problem = page.locator('[data-testid="profile-problem"]')
        expect(problem).to_contain_text("whole number")
        expect(problem.locator('[data-testid="error-code"]')).to_have_text("Code DAT-006")
        problem.scroll_into_view_if_needed()
        wait_for_layout(page)
        assert_code_under(page, '[data-testid="profile-problem"]', "DAT-006")
        shot(page, f"profile-save-dat006-{theme}-{width}")
        assert not errors
    finally:
        ctx.close()



@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [420, 1280])
def test_a_refused_photo_shows_its_code_under_the_sentence(live, theme, width, tmp_path):
    from playwright.sync_api import expect

    from tests.error_code_layout import assert_code_under, shot

    ctx, page, errors = _open(live, "about", theme, width)
    try:
        bad = tmp_path / "me.png"
        bad.write_bytes(b"not a picture")
        page.set_input_files("#pf-photo-file", str(bad))
        problem = page.locator('[data-testid="photo-problem"]')
        expect(problem.locator('[data-testid="error-code"]')).to_have_text("Code IMP-011")
        problem.scroll_into_view_if_needed()
        wait_for_layout(page)
        assert_code_under(page, '[data-testid="photo-problem"]', "IMP-011")
        shot(page, f"profile-photo-imp011-{theme}-{width}")
        assert not errors
    finally:
        ctx.close()


# ---------------------------------------------------------------- the Save bar and focus (#318)
# The Save bar is fixed to the window foot: above the phone navigation at phone width, 14 px up
# from the edge on a wider window. Checked in Chromium (or Edge) and in WebKit (the desktop app's
# engine on macOS), at the three short windows where the bar is a large share of the height.
_SHORT_WINDOWS = [(390, 500), (390, 600), (740, 360)]
_PHONE_WINDOWS = [(390, 500), (390, 600)]


@pytest.fixture(params=["chromium", "webkit"])
def live_engine(request):
    """The seeded Profile in each engine. WebKit is required here, not optional: a missing
    WebKit fails with the install command instead of passing quietly."""
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server
    from tests.browser import _wrap_browser

    ids = corrections_seed.seed()
    with running_server(worker=False) as base, sync_playwright() as p:
        if request.param == "webkit":
            if sys.platform == "win32":
                pytest.skip("WebKit is not run on Windows in this file (D-TEST-3327, #355)")
            try:
                browser = _wrap_browser(p.webkit.launch())
            except Error as exc:
                pytest.fail(
                    "WebKit is required for the Save bar checks and did not start; install it "
                    f"with `uv run playwright install webkit`. ({str(exc).splitlines()[0][:160]})",
                    pytrace=False,
                )
        else:
            browser = launch_sync(p)
        yield base, browser, ids["master"]
        browser.close()


# A stand-in visualViewport, installed before the page's scripts: window.__vv(height, offsetTop)
# shrinks the visible area the way an on-screen keyboard does (the layout viewport keeps its size)
# and fires resize; window.__vv(null) puts it back.
_FAKE_VV = """(() => {
  const t = new EventTarget(); let h = null, off = 0;
  const vv = {
    get height() { return h === null ? innerHeight : h; }, get width() { return innerWidth; },
    get offsetTop() { return h === null ? 0 : off; }, offsetLeft: 0, scale: 1,
    get pageTop() { return scrollY + this.offsetTop; }, pageLeft: 0,
    addEventListener: t.addEventListener.bind(t),
    removeEventListener: t.removeEventListener.bind(t), dispatchEvent: t.dispatchEvent.bind(t)};
  Object.defineProperty(window, 'visualViewport', {configurable: true, get() { return vv; }});
  window.__vv = (nh, no) => { h = nh; off = no || 0; t.dispatchEvent(new Event('resize')); };
})();"""

# Every Save bar button inside the window, and whether its center is the button itself (nothing,
# such as the phone navigation or a card, lies over it).
_BAR_HITS = """() => {
  const out = [];
  for (const b of document.querySelectorAll('[data-pf-savebar] button')) {
    const r = b.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    const inside = y >= 0 && y <= innerHeight && x >= 0 && x <= innerWidth;
    const hit = inside ? document.elementFromPoint(x, y) : null;
    out.push({name: (b.textContent || '').trim().slice(0, 20), y: Math.round(y), inside,
              covered: inside && !(hit && (hit === b || b.contains(hit)))});
  }
  return out; }"""

# The phone navigation's top edge, or the window's foot where there is none.
_NAV_TOP = """() => { const n = document.querySelector('.bottombar');
  const r = n && n.getBoundingClientRect();
  return r && r.height > 0 && getComputedStyle(n).display !== 'none' ? r.top : innerHeight; }"""

# The focused control's whole box against the room it may use: from the top of what is visible
# to the Save bar's top (or, for the bar's own buttons, the navigation and the visible foot),
# all of it inside the window; a control taller than that room needs only its top in view. Its
# center must also be the control itself (or its label), so nothing lies over it.
_FOCUS_HIT = """() => {
  const e = document.activeElement;
  if (!e || e === document.body) return null;
  const r = e.getBoundingClientRect();
  const id = e.id || e.name || (e.textContent || '').trim().slice(0, 20) || e.tagName;
  if (r.width === 0 || r.height === 0) return {id, skip: true};
  const vv = window.visualViewport;
  const top = vv ? vv.offsetTop : 0, foot = vv ? vv.offsetTop + vv.height : innerHeight;
  const nav = document.querySelector('.bottombar');
  const nr = nav && getComputedStyle(nav).display !== 'none' ? nav.getBoundingClientRect() : null;
  const bar = document.querySelector('[data-pf-savebar]');
  const inBar = !!(bar && bar.contains(e));
  let limit = Math.min(foot, nr && nr.height > 0 ? nr.top : foot);
  if (bar && !inBar) limit = Math.min(limit, bar.getBoundingClientRect().top);
  const whole = r.top >= top - 1 && r.left >= -1 && r.right <= innerWidth + 1
    && (r.bottom <= limit + 1 || (r.height > limit - top - 16 && r.top <= top + 16));
  const x = r.left + Math.min(r.width / 2, 20), y = r.top + Math.min(r.height / 2, 20);
  const hit = document.elementFromPoint(x, y);
  return {id, top: Math.round(r.top), bottom: Math.round(r.bottom), limit: Math.round(limit),
          inForm: !!e.closest('[data-pf-form]'), inBar, whole,
          key: e.type === 'radio' ? 'radio:' + e.name : (e.getAttribute('data-walk') || ''),
          reached: !!hit && (hit === e || e.contains(hit) || hit.contains(e)
                             || (e.labels && Array.from(e.labels).some(l => l.contains(hit))))};
}"""

# Tag every control in the About form a keyboard can reach (one per radio group) and return the
# keys, so a walk can be checked for completeness, not only for where it stopped.
_TABBABLES = """() => {
  const form = document.querySelector('form[data-pf-form]');
  const sel = 'input:not([type=hidden]), select, textarea, button, a[href], [tabindex]';
  const keys = []; let i = 0;
  for (const e of form.querySelectorAll(sel)) {
    if (e.disabled || e.tabIndex < 0 || e.closest('[inert]')) continue;
    const r = e.getBoundingClientRect(), cs = getComputedStyle(e);
    if (r.width === 0 || r.height === 0 || cs.visibility !== 'visible') continue;
    if (e.type === 'radio') { const k = 'radio:' + e.name; if (!keys.includes(k)) keys.push(k);
      continue; }
    e.setAttribute('data-walk', 'w' + (i++)); keys.push(e.getAttribute('data-walk'));
  }
  return keys; }"""


def _walk_key(live_engine, key: str) -> str:
    """The key that moves focus to every control. WebKit on macOS follows the system, where Tab
    alone skips buttons and tick boxes unless full keyboard access is on, and Option+Tab reaches
    them all. Everywhere else (Chromium, and WebKit on Linux or Windows, which this suite has not
    been run on) plain Tab is used; if Tab skips controls there, the walk test fails naming the
    controls it never reached."""
    mac_webkit = live_engine[1].browser_type.name == "webkit" and sys.platform == "darwin"
    return ("Alt+" + key) if mac_webkit else key


def _dirty_about(live_engine, size, init=None):
    base, browser, master_id = live_engine
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
    if init:
        ctx.add_init_script(init)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(_url(base, "about", master_id))
    page.wait_for_selector("#pa-head")
    wait_for_layout(page)
    page.fill("#pa-head", "Operations lead")  # the Save bar comes up
    page.wait_for_selector("[data-pf-savebar] button[type=submit]", state="visible")
    wait_for_layout(page)
    return ctx, page, errors


@pytest.mark.parametrize("size", _SHORT_WINDOWS, ids=lambda s: f"{s[0]}x{s[1]}")
def test_the_save_buttons_are_never_covered_while_the_page_scrolls(live_engine, size):
    ctx, page, errors = _dirty_about(live_engine, size)
    try:
        room = page.evaluate("document.documentElement.scrollHeight - innerHeight")
        assert room > 600, room
        checked = 0
        for y in range(0, room + 100, 50):
            page.evaluate(f"window.scrollTo(0, {y})")
            page.wait_for_function(f"Math.abs(window.scrollY - {min(y, room)}) <= 1")
            wait_for_layout(page)
            found = page.evaluate(_BAR_HITS)
            assert len(found) == 2, found
            # The bar is fixed to the window: both buttons are inside it at every scroll position.
            assert all(f["inside"] for f in found), (y, found)
            assert [f for f in found if f["covered"]] == [], (y, found)
            checked += 1
        assert checked > 12, checked
        assert not errors, errors
    finally:
        ctx.close()


# The bar's slide, sampled: its running transitions are paused and stepped through, and at every
# step its foot is measured against the navigation's top. Then the hidden state it slides from and
# back to (on Discard or after a save) is measured with transitions off.
_SLIDE = """() => {
  const form = document.querySelector('form[data-pf-form]');
  const bar = form.querySelector('[data-pf-savebar]');
  const field = document.getElementById('pa-head');
  field.value = field.value + ' x';
  field.dispatchEvent(new Event('input', {bubbles: true}));
  getComputedStyle(bar).transform;
  const anims = bar.getAnimations().filter(a => a.transitionProperty === 'transform');
  const feet = [];
  for (const a of anims) a.pause();
  for (const f of [0, 0.05, 0.1, 0.2, 0.3, 0.5, 0.7, 0.9, 1]) {
    for (const a of anims) a.currentTime = a.effect.getComputedTiming().duration * f;
    feet.push(Math.round(bar.getBoundingClientRect().bottom * 10) / 10);
  }
  for (const a of anims) a.finish();
  bar.style.transition = 'none';
  form.removeAttribute('data-dirty'); bar.removeAttribute('data-shown');
  const hidden = bar.getBoundingClientRect().bottom;
  form.setAttribute('data-dirty', '');
  bar.style.transition = '';
  return {n: anims.length, feet, hidden: Math.round(hidden * 10) / 10}; }"""


@pytest.mark.parametrize("size", _PHONE_WINDOWS, ids=lambda s: f"{s[0]}x{s[1]}")
def test_the_phone_bar_never_crosses_the_navigation_while_it_slides(live_engine, size):
    base, browser, master_id = live_engine
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(_url(base, "about", master_id))
        page.wait_for_selector("#pa-head")
        wait_for_layout(page)
        nav_top = page.evaluate(_NAV_TOP)
        assert nav_top < size[1], nav_top  # the phone navigation is there
        got = page.evaluate(_SLIDE)
        assert got["n"] >= 1, got  # a slide was caught and sampled, not skipped
        assert len(got["feet"]) == 9, got
        assert max(got["feet"]) <= nav_top, (nav_top, got)
        assert got["hidden"] <= nav_top, (nav_top, got)
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("key", ["Tab", "Shift+Tab"])
@pytest.mark.parametrize("size", _SHORT_WINDOWS, ids=lambda s: f"{s[0]}x{s[1]}")
def test_tabbing_through_the_profile_form_never_focuses_a_control_under_the_bar(
        live_engine, size, key):
    """Tab walks the About form down from its first field; Shift+Tab walks it up from Save
    changes. Every control focused on the way is wholly inside the room above the Save bar (the
    bar's own buttons: above the navigation) and is what the window shows, the walk leaves the
    form at its end rather than running out of steps, and it visits every control a keyboard
    can reach there."""
    ctx, page, errors = _dirty_about(live_engine, size)
    try:
        expected = page.evaluate(_TABBABLES)
        assert len(expected) >= 12, expected
        start = expected[0] if key == "Tab" else expected[-1]
        page.evaluate(f"document.querySelector('[data-walk=\"{start}\"]').focus()")
        wait_for_layout(page)
        seen, left, press = [start], False, _walk_key(live_engine, key)
        for step in range(len(expected) + 20):
            page.keyboard.press(press)
            wait_for_layout(page)
            got = page.evaluate(_FOCUS_HIT)
            if got is None or (not got.get("skip") and not got["inForm"]):
                left = True
                break
            if got.get("skip"):
                continue
            seen.append(got["key"])
            assert got["whole"] and got["reached"], (step, got, seen[-4:])
        assert left, ("the walk never left the form", seen[-6:])
        assert set(expected) <= set(seen), sorted(set(expected) - set(seen))
        assert not errors, errors
    finally:
        ctx.close()


# The last About field before the Save bar, and the first one: what the guard tests focus.
_LAST_FIELD = """() => {
  const all = Array.from(document.querySelectorAll(
    '[data-pf-form] input:not([type=hidden]), [data-pf-form] textarea, [data-pf-form] select'))
    .filter(e => !e.closest('[data-pf-savebar]') && e.getBoundingClientRect().height > 0);
  const e = all[all.length - 1];
  return e.id || null; }"""


@pytest.mark.parametrize("where", ["below", "above"])
@pytest.mark.parametrize("size", _SHORT_WINDOWS, ids=lambda s: f"{s[0]}x{s[1]}")
def test_a_field_focused_without_the_browser_scrolling_is_brought_above_the_bar(
        live_engine, size, where):
    """WebKit at times focuses a Tab target without scrolling to it. focus({preventScroll})
    is that case made certain: Profile itself must bring the field into the window and above
    the bar, from below the window and from above it."""
    ctx, page, errors = _dirty_about(live_engine, size)
    try:
        target = page.evaluate(_LAST_FIELD) if where == "below" else "pa-head"
        assert target, "no field to focus"
        room = page.evaluate("document.documentElement.scrollHeight - innerHeight")
        start = 0 if where == "below" else room
        page.evaluate("document.activeElement.blur()")  # the walk starts with nothing focused
        page.evaluate(f"window.scrollTo(0, {start})")
        page.wait_for_function(f"Math.abs(window.scrollY - {start}) <= 1")
        wait_for_layout(page)
        before = page.evaluate(
            f"document.getElementById('{target}').getBoundingClientRect().top")
        # The field starts outside the window on the side named, so nothing passes by accident.
        below = where == "below"
        assert (before > size[1]) is below, (where, before)
        assert (before < 0) is not below, (where, before)
        page.evaluate(f"document.getElementById('{target}').focus({{preventScroll: true}})")
        page.wait_for_timeout(100)
        wait_for_layout(page)
        got = page.evaluate(_FOCUS_HIT)
        assert got["id"] == target, got
        assert got["whole"] and got["reached"], got
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("size", _SHORT_WINDOWS, ids=lambda s: f"{s[0]}x{s[1]}")
def test_the_rising_bar_never_covers_the_field_being_typed_in(live_engine, size):
    base, browser, master_id = live_engine
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(_url(base, "about", master_id))
        page.wait_for_selector("#pa-loc")
        wait_for_layout(page)
        # The home location's foot sits 10 px above the window's foot: where the bar will rise.
        page.evaluate("""() => { const r = document.getElementById('pa-loc')
            .getBoundingClientRect(); window.scrollBy(0, r.bottom - innerHeight + 10); }""")
        wait_for_layout(page)
        # Focused where it is: the bar is not up yet, so nothing may move it before the typing.
        page.evaluate("document.getElementById('pa-loc').focus({preventScroll: true})")
        wait_for_layout(page)
        assert page.evaluate(
            "document.getElementById('pa-loc').getBoundingClientRect().bottom") \
            > size[1] - 80
        page.keyboard.type("x")  # the form goes unsaved and the bar rises
        page.wait_for_selector("[data-pf-savebar] button[type=submit]", state="visible")
        page.wait_for_timeout(700)  # the bar's slide and the page's eased scroll
        wait_for_layout(page)
        got = page.evaluate(_FOCUS_HIT)
        assert got["id"] == "pa-loc", got
        assert got["whole"] and got["reached"], got
        assert not errors, errors
    finally:
        ctx.close()


_BAR_AND_TOASTS = """() => {
  const b = document.querySelector('[data-pf-savebar]').getBoundingClientRect();
  const t = document.querySelector('.k-toasts');
  return {top: b.top, bottom: b.bottom, scrollY: scrollY,
          toastFoot: innerHeight - parseFloat(getComputedStyle(t).bottom)}; }"""


@pytest.mark.parametrize("keyboard", [120, 270])
@pytest.mark.parametrize("size", _SHORT_WINDOWS, ids=lambda s: f"{s[0]}x{s[1]}")
def test_a_shrunken_visible_area_never_moves_the_bar_or_its_toasts(live_engine, size, keyboard):
    """An on-screen keyboard (stood in for: only the visual viewport shrinks) is left to the
    browser: the bar keeps its place, the toasts keep their gap above it, and nothing scrolls.
    Moving the bar with the keyboard was tried and parked (D-UI-996 amendment 2026-12-06): a
    wrong offset put the bar over the toasts and the fields."""
    ctx, page, errors = _dirty_about(live_engine, size, init=_FAKE_VV)
    try:
        before = page.evaluate(_BAR_AND_TOASTS)
        assert before["toastFoot"] <= before["top"] - 8, before
        page.evaluate(f"window.__vv({size[1] - keyboard}, 0)")
        page.wait_for_timeout(100)
        wait_for_layout(page)
        during = page.evaluate(_BAR_AND_TOASTS)
        assert during == before, (before, during)
        page.evaluate("window.__vv(null)")
        page.wait_for_timeout(100)
        wait_for_layout(page)
        assert page.evaluate(_BAR_AND_TOASTS) == before
        assert not errors, errors
    finally:
        ctx.close()


def test_a_tick_box_mostly_behind_the_bar_is_ticked_by_one_click(live_engine):
    """#329: the focus guard scrolled between mousedown and mouseup, so the box slid out from
    under the pointer and stayed unticked. The page holds still until the pointer is released,
    then brings the box above the bar."""
    ctx, page, errors = _dirty_about(live_engine, (390, 500))
    try:
        # 6 px of the box show above the Save bar.
        page.evaluate("""() => { const top = document.querySelector('[data-pf-savebar]')
            .getBoundingClientRect().top;
          window.scrollBy(0, document.getElementById('pa-spon').getBoundingClientRect().top
            - top + 6); }""")
        wait_for_layout(page)
        box = page.locator("#pa-spon")
        was, at = box.is_checked(), box.bounding_box()
        y = page.evaluate("scrollY")
        page.mouse.move(at["x"] + at["width"] / 2, at["y"] + 3)
        page.mouse.down()
        wait_for_layout(page)
        assert page.evaluate("scrollY") == y
        page.mouse.up()
        page.evaluate("new Promise(r => requestAnimationFrame(r))")
        wait_for_layout(page)
        assert box.is_checked() is not was
        got = page.evaluate(_FOCUS_HIT)
        assert got["id"] == "pa-spon" and got["whole"] and got["reached"], got
        for theme in ("light", "dark"):
            page.emulate_media(color_scheme=theme)
            wait_for_layout(page)
            _shot(page, f"profile-tick-{theme}-390x500")
        assert not errors, errors
    finally:
        ctx.close()


def test_a_click_in_the_focused_field_never_moves_the_page(live_engine):
    """#329 review: only a press that moved focus reveals its control. A click in the field
    already focused, scrolled partly above the window, leaves the page where it was."""
    ctx, page, errors = _dirty_about(live_engine, (390, 500))
    try:
        field = page.locator("#pa-head")
        assert page.evaluate("document.activeElement.id") == "pa-head"
        page.evaluate("""() => window.scrollBy(0,
            document.getElementById('pa-head').getBoundingClientRect().top + 10)""")
        wait_for_layout(page)
        at = field.bounding_box()
        assert at["y"] < 0, at
        y = page.evaluate("scrollY")
        page.mouse.click(at["x"] + at["width"] / 2, at["y"] + at["height"] - 6)
        page.evaluate("new Promise(r => requestAnimationFrame(r))")
        wait_for_layout(page)
        assert page.evaluate("scrollY") == y
        assert not errors, errors
    finally:
        ctx.close()


def test_a_help_flyout_taking_focus_never_scrolls_the_page_behind_it(live_engine):
    """The focus guard is for the form's own controls: a Profile help flyout opened (and so
    focused) while the bar shows leaves the page where it was."""
    ctx, page, errors = _dirty_about(live_engine, (390, 600))
    try:
        page.evaluate("window.scrollTo(0, 400)")
        page.wait_for_function("Math.abs(window.scrollY - 400) <= 1")
        wait_for_layout(page)
        # Opened in place: a pointer click would first scroll the page to the button.
        page.evaluate("document.querySelector('[data-testid=pf-how]').click()")
        page.wait_for_selector("#pf-how-fly", state="visible")
        wait_for_layout(page)
        assert abs(page.evaluate("window.scrollY") - 400) <= 1
        page.keyboard.press(_walk_key(live_engine, "Tab"))
        wait_for_layout(page)
        inside = page.evaluate("!!document.activeElement.closest('#pf-how-fly')")
        assert inside, page.evaluate("document.activeElement.outerHTML.slice(0, 120)")
        assert abs(page.evaluate("window.scrollY") - 400) <= 1
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("size", _SHORT_WINDOWS, ids=lambda s: f"{s[0]}x{s[1]}")
def test_the_rising_bar_never_covers_a_box_ticked_at_the_foot(live_engine, size):
    """A tick box has no caret for the browser to reveal: ticking one that sits where the bar
    will rise must still leave it above the bar."""
    base, browser, master_id = live_engine
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(_url(base, "about", master_id))
        page.wait_for_selector("#pa-spon")
        wait_for_layout(page)
        page.evaluate("""() => { const r = document.getElementById('pa-spon')
            .getBoundingClientRect(); window.scrollBy(0, r.bottom - innerHeight + 10); }""")
        wait_for_layout(page)
        page.evaluate("document.getElementById('pa-spon').focus({preventScroll: true})")
        wait_for_layout(page)
        assert page.evaluate(
            "document.getElementById('pa-spon').getBoundingClientRect().bottom") \
            > size[1] - 80
        page.keyboard.press("Space")  # ticked: the form goes unsaved and the bar rises
        page.wait_for_selector("[data-pf-savebar] button[type=submit]", state="visible")
        page.wait_for_timeout(700)  # the bar's slide and the page's eased scroll
        wait_for_layout(page)
        assert page.evaluate("document.getElementById('pa-spon').checked")
        got = page.evaluate(_FOCUS_HIT)
        assert got["id"] == "pa-spon", got
        assert got["whole"] and got["reached"], got
        assert not errors, errors
    finally:
        ctx.close()


def test_the_phone_toasts_rise_clear_of_the_bar_with_a_gap(live_engine):
    ctx, page, errors = _dirty_about(live_engine, (390, 600))
    try:
        got = page.evaluate("""() => {
          const bar = document.querySelector('[data-pf-savebar]').getBoundingClientRect();
          const t = document.querySelector('.k-toasts');
          return {barTop: bar.top, toastFoot: innerHeight - parseFloat(getComputedStyle(t).bottom)};
        }""")
        assert got["toastFoot"] <= got["barTop"] - 8, got
        assert not errors, errors
    finally:
        ctx.close()


_PAD = "parseFloat(getComputedStyle(document.documentElement).scrollPaddingBottom) || 0"


def test_the_bars_scroll_room_goes_after_save_discard_and_leaving(live_engine):
    """While the bar shows, a focused field rests above it (scroll padding); once the bar is
    gone, after Save, after Discard and after leaving Profile, the page's padding is back to
    the navigation's 72 px."""
    base, browser, master_id = live_engine
    ctx, page, errors = _dirty_about(live_engine, (390, 600))
    try:
        assert page.evaluate(_PAD) > 72 + 40
        page.click("[data-pf-savebar] button[type=submit]")
        page.wait_for_function(
            "!document.querySelector('[data-pf-savebar][data-shown], .pf-form[data-dirty]')")
        wait_for_layout(page)
        assert page.evaluate(_PAD) == 72
        page.fill("#pa-head", "Operations lead two")
        wait_for_layout(page)
        assert page.evaluate(_PAD) > 72 + 40
        page.click("[data-pf-discard]")
        page.wait_for_load_state("load")
        page.wait_for_selector("#pa-head")
        wait_for_layout(page)
        assert page.evaluate(_PAD) == 72
        page.fill("#pa-head", "Operations lead three")
        page.click("[data-pf-savebar] button[type=submit]")
        page.wait_for_function(
            "!document.querySelector('[data-pf-savebar][data-shown], .pf-form[data-dirty]')")
        page.evaluate("window.KUI.navigate('/')")
        page.wait_for_function("!document.querySelector('[data-pf-savebar]')")
        wait_for_layout(page)
        assert page.evaluate(_PAD) == 72
        assert not errors, errors
    finally:
        ctx.close()


# The same measure as _FOCUS_HIT, for a control named by id whether or not it has focus (a mouse
# click on a tick box leaves focus on the page in WebKit on macOS).
_EL_HIT = _FOCUS_HIT.replace(
    "() => {\n  const e = document.activeElement;\n  if (!e || e === document.body) return null;",
    "elId => {\n  const e = document.getElementById(elId);\n  if (!e) return null;")


@pytest.mark.parametrize("size", _SHORT_WINDOWS, ids=lambda s: f"{s[0]}x{s[1]}")
def test_a_box_clicked_at_the_foot_stays_above_the_rising_bar(live_engine, size):
    """A pointer click ticks the box where it is; the bar that rises for it must not cover it,
    whatever the click did with focus."""
    assert _EL_HIT != _FOCUS_HIT  # the id form was made, not the focus form copied
    base, browser, master_id = live_engine
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(_url(base, "about", master_id))
        page.wait_for_selector("#pa-spon")
        wait_for_layout(page)
        # The box's foot 20 px above the navigation (the window's foot where there is none):
        # clear for the pointer, and where the bar will rise.
        nav_top = page.evaluate(_NAV_TOP)
        page.evaluate(f"""() => {{ const r = document.getElementById('pa-spon')
            .getBoundingClientRect(); window.scrollBy(0, r.bottom - {nav_top} + 20); }}""")
        wait_for_layout(page)
        box = page.evaluate("""() => { const r = document.getElementById('pa-spon')
            .getBoundingClientRect(); return {x: r.left + r.width / 2, y: r.top + r.height / 2,
            bottom: r.bottom}; }""")
        assert nav_top - 40 < box["bottom"] < nav_top, (nav_top, box)
        page.mouse.click(box["x"], box["y"])  # where it is: no scroll to it first
        page.wait_for_selector("[data-pf-savebar] button[type=submit]", state="visible")
        page.wait_for_timeout(700)
        wait_for_layout(page)
        assert page.evaluate("document.getElementById('pa-spon').checked")
        got = page.evaluate(_EL_HIT, "pa-spon")
        assert got["whole"] and got["reached"], got
        assert not errors, errors
    finally:
        ctx.close()


def test_a_focused_list_stays_above_the_bar_when_another_field_dirties_the_form(live):
    """Issue 362: leaving the phone field formats the number, so the Save bar rises for a field
    that no longer has focus. The focused control is the one that must stay clear."""
    ctx, page, errors = _open(live, "about", "light", 390)
    try:
        page.set_viewport_size({"width": 390, "height": 844})
        wait_for_layout(page)
        page.evaluate("""() => { const s = document.querySelector('.ph-country');
          s.focus({preventScroll: true});
          window.scrollBy(0, s.getBoundingClientRect().bottom - (innerHeight - 90)); }""")
        wait_for_layout(page)  # the focus event's own frame has passed; only the edit is left
        page.evaluate("""() => { const i = document.querySelector('[data-phone-input]');
          i.dispatchEvent(new Event('input', {bubbles: true})); }""")
        page.wait_for_selector("[data-pf-savebar]", state="visible")
        wait_for_layout(page)
        got = page.evaluate("""() => ({
          list: document.querySelector('.ph-country').getBoundingClientRect().bottom,
          bar: document.querySelector('[data-pf-savebar]').getBoundingClientRect().top,
          on: document.activeElement.className})""")
        assert "ph-country" in got["on"], got
        assert got["list"] <= got["bar"], got
        assert not errors, errors
    finally:
        ctx.close()


def test_a_tick_box_that_takes_no_focus_from_the_click_is_still_brought_above_the_bar(live_engine):
    """WebKit on macOS gives a clicked tick box no focus; the refused mousedown stands in for
    that in every engine."""
    ctx, page, errors = _dirty_about(live_engine, (390, 500))
    try:
        page.evaluate("""() => { const box = document.getElementById('pa-spon');
          box.addEventListener('mousedown', e => e.preventDefault());
          const top = document.querySelector('[data-pf-savebar]').getBoundingClientRect().top;
          window.scrollBy(0, box.getBoundingClientRect().top - top + 6); }""")
        wait_for_layout(page)
        box = page.locator("#pa-spon")
        was, at = box.is_checked(), box.bounding_box()
        page.mouse.click(at["x"] + at["width"] / 2, at["y"] + 3)
        wait_for_layout(page)
        assert box.is_checked() is not was
        got = page.evaluate(_FOCUS_HIT)
        assert got and got["id"] == "pa-spon" and got["whole"] and got["reached"], got
        assert not errors, errors
    finally:
        ctx.close()


def test_a_form_turned_dirty_while_the_pointer_is_held_does_not_move_the_page(live):
    """A scroll mid-press slides the control out from under the pointer and the click is lost
    (a phone number formatted as its field is left turns the form dirty then)."""
    ctx, page, errors = _open(live, "about", "light", 390)
    try:
        page.set_viewport_size({"width": 390, "height": 844})
        wait_for_layout(page)
        page.evaluate("""() => { const s = document.querySelector('.ph-country');
          s.focus({preventScroll: true});
          window.scrollBy(0, s.getBoundingClientRect().bottom - (innerHeight - 90)); }""")
        page.evaluate("new Promise(r => requestAnimationFrame(r))")  # the focus reveal
        wait_for_layout(page)
        y = page.evaluate("scrollY")
        page.evaluate("""() => {
          document.body.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
          document.querySelector('[data-phone-input]')
            .dispatchEvent(new Event('input', {bubbles: true})); }""")
        page.wait_for_selector("[data-pf-savebar]", state="visible")
        wait_for_layout(page)
        assert page.evaluate("scrollY") == y
        assert not errors, errors
    finally:
        ctx.close()
