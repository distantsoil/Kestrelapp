"""Issue #255 in a real browser: in the bell panel, Dismiss from an item's menu slides that item
out (it paints a leaving state with a real transition while htmx waits), the panel answers
without it, the bell count drops, and the Dismissed tab lists it with Restore, which slides it out
of Dismissed and back into All. At 420 and 1280, light and dark, the three tabs fit on one row
without overlapping.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from tests.browser import launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

PANEL = '[data-testid="notifications-panel"]'

# Watches the item with this id: whether the leaving state has a real transition, and when the
# item left the page. The slide lasts .18 s, too short to sample by frame: the moment the panel
# starts swapping, the item's transition is paused and read half way through.
_WATCH_JS = """(id) => {
  const item = document.querySelector('[data-note-id="' + id + '"]');
  window.__leave = {faded: false, removed: false, duration: 0, held: false};
  let read = false, slide = null;
  // The item stays long enough to slide. This timer is set before htmx sets its own (180 ms) to
  // remove the item, so at any speed this one fires first, unless htmx waits under .1 s.
  document.addEventListener('htmx:beforeSwap', e => {
    if (e.detail.target.contains(item)) setTimeout(() => {
      window.__leave.held = item.isConnected && !!slide && slide.playState !== 'idle'; }, 100); });
  new MutationObserver((_, seen) => {
    if (!item.isConnected) { window.__leave.removed = true; seen.disconnect(); return; }
    if (read || !item.closest('.htmx-swapping')) return;
    read = true;
    getComputedStyle(item).opacity;  // the style update that starts the transition
    for (const a of item.getAnimations().filter(a => a.transitionProperty === 'opacity')) {
      const ms = a.effect.getComputedTiming().duration;
      a.pause();
      a.currentTime = ms / 2;
      const o = parseFloat(getComputedStyle(item).opacity);
      window.__leave.faded = o > 0 && o < 1;
      window.__leave.duration = ms / 1000;
      a.play();
      slide = a;
    }
  }).observe(document.body, {subtree: true, childList: true, attributeFilter: ['class']});
}"""


def _seed() -> dict[str, int]:
    from kestrel.db import migrate
    from kestrel.db.engine import forget_engine, get_sessionmaker, reset_engine
    from kestrel.db.models import Notification

    async def go():
        await reset_engine()
        migrate.run_migrations()
        now = datetime.now(UTC)
        async with get_sessionmaker()() as s:
            src = Notification(kind="source_disabled", severity="warning",
                               title="Harbor board stopped after three failures")
            done = Notification(kind="run_finished", severity="success",
                                title="Run finished: 4 new",
                                created_at=(now - timedelta(days=2)).isoformat())
            s.add_all([src, done])
            await s.commit()
            out = {"src": src.id, "done": done.id}
        forget_engine()
        return out

    return asyncio.run(go())


@pytest.fixture
def live():
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = _seed()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


def _leave(page, note_id: int, testid: str) -> dict:
    item = page.locator(f'[data-note-id="{note_id}"]')
    item.locator("summary").click()
    page.evaluate(_WATCH_JS, note_id)
    item.get_by_test_id(testid).click()
    page.wait_for_function("window.__leave.removed === true")
    return page.evaluate("window.__leave")


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [420, 1280])
def test_dismiss_slides_the_item_to_dismissed_and_restore_brings_it_back(live, theme, width):
    base, browser, ids = live
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    try:
        page = ctx.new_page()
        page.goto(f"{base}/help")
        wait_for_layout(page)
        page.locator('[data-testid="bell"]').click()
        page.wait_for_selector(f'{PANEL} [data-note-id="{ids["src"]}"]')
        tabs = page.evaluate("""() => Array.from(document.querySelectorAll('.sf-tab')).map(e => {
          const b = e.getBoundingClientRect(); return {l: b.left, r: b.right, h: b.height}; })""")
        assert len(tabs) == 3, tabs
        for a, b in zip(tabs, tabs[1:], strict=False):
            assert a["r"] <= b["l"] + 1, tabs
        assert all(t["h"] < 44 for t in tabs), tabs
        assert page.inner_text("#bellcount") == "2"

        leave = _leave(page, ids["src"], "notif-dismiss")
        assert leave["faded"] and leave["duration"] >= 0.1 and leave["held"], leave
        page.wait_for_function("document.querySelector('#bellcount').textContent.trim() === '1'")
        assert page.locator(f'[data-note-id="{ids["src"]}"]').count() == 0

        page.get_by_test_id("notif-tab-dismissed").click()
        page.wait_for_selector(f'{PANEL}[data-tab="dismissed"] [data-note-id="{ids["src"]}"]')
        leave = _leave(page, ids["src"], "notif-restore")
        assert leave["faded"] and leave["duration"] >= 0.1 and leave["held"], leave
        page.wait_for_selector(f'{PANEL}[data-tab="dismissed"] [data-testid="notif-empty"]')
        assert "No dismissed notifications." in page.inner_text('[data-testid="notif-empty"]')

        page.get_by_test_id("notif-tab-all").click()
        page.wait_for_selector(f'{PANEL}[data-tab="all"] [data-note-id="{ids["src"]}"]')
    finally:
        ctx.close()


def _on_white(rgb: str) -> float:
    """WCAG contrast of white against a computed "rgb(r, g, b)"."""
    def lin(v: str) -> float:
        c = int(v) / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(v) for v in rgb[rgb.index("(") + 1:-1].split(","))
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 420),
                                         ("dark", 420)])
def test_an_info_item_shows_a_round_i_in_theme_colors_and_no_pill(live, theme, width):
    """#354: the "For your information" pill is a small round "i" named "Info"; the other
    severities keep their words."""
    from kestrel.db.engine import forget_engine, get_sessionmaker, reset_engine
    from kestrel.db.models import Notification

    async def add():
        await reset_engine()
        async with get_sessionmaker()() as s:
            s.add(Notification(kind="high_score", severity="info",
                               title="4 new roles worth a look"))
            await s.commit()
        forget_engine()

    with ThreadPoolExecutor(1) as pool:  # this thread already runs Playwright's loop
        pool.submit(asyncio.run, add()).result()
    base, browser, _ids = live
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    try:
        page = ctx.new_page()
        page.goto(f"{base}/help")
        wait_for_layout(page)
        page.locator('[data-testid="bell"]').click()
        page.wait_for_selector(f'{PANEL} [data-kind="high_score"]')
        item = page.locator(f'{PANEL} [data-kind="high_score"]')
        mark = item.get_by_role("img", name="Info", exact=True)
        assert mark.count() == 1 and mark.inner_text() == "i"
        assert item.locator(".k-pill").count() == 0
        assert "For your information" not in page.inner_text(PANEL)
        assert "Needs attention" in page.inner_text(PANEL)
        got = mark.evaluate("""e => {
          const cs = getComputedStyle(e), b = e.getBoundingClientRect();
          const out = {w: b.width, h: b.height, radius: cs.borderTopLeftRadius,
                       bg: cs.backgroundColor, ink: cs.color,
                       right: b.right,
                       next: e.nextElementSibling.getBoundingClientRect().left};
          return out; }""")
        assert round(got["w"]) == round(got["h"]) == 16 and got["radius"] == "50%", got
        # White in every color scheme, light and dark (owner), and readable on its circle.
        for scheme in ("indigo", "teal", "plum", "graphite", "contrast"):
            page.evaluate("s => document.documentElement.setAttribute('data-scheme', s)", scheme)
            ink, bg = mark.evaluate(
                "e => [getComputedStyle(e).color, getComputedStyle(e).backgroundColor]")
            assert ink == "rgb(255, 255, 255)", (scheme, ink)
            assert _on_white(bg) >= 4.5, (scheme, bg, _on_white(bg))
        page.evaluate("document.documentElement.setAttribute('data-scheme', 'indigo')")
        assert got["right"] <= got["next"], got
        out = os.environ.get("KESTREL_SHOT_DIR")
        if out:
            page.wait_for_timeout(400)  # the panel's slide, for the picture only
            page.screenshot(path=os.path.join(out, f"notif-info-{theme}-{width}.png"))
    finally:
        ctx.close()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 420),
                                         ("dark", 420)])
def test_a_finished_item_shows_a_round_check_named_complete_and_no_pill(live, theme, width):
    """A success item is a white check in a circle named "Complete", built like the info "i"."""
    from kestrel.db.engine import forget_engine, get_sessionmaker, reset_engine
    from kestrel.db.models import Notification

    async def add():
        await reset_engine()
        async with get_sessionmaker()() as s:
            for kind, severity, title in (
                    ("source_disabled", "warning", "Harbor board stopped"),
                    ("run_finished", "success", "Run finished: 4 new"),
                    ("high_score", "info", "4 new roles worth a look")):
                s.add(Notification(kind=kind, severity=severity, title=title))
            await s.commit()
        forget_engine()

    with ThreadPoolExecutor(1) as pool:  # this thread already runs Playwright's loop
        pool.submit(asyncio.run, add()).result()
    base, browser, _ids = live
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    try:
        page = ctx.new_page()
        page.goto(f"{base}/help")
        wait_for_layout(page)
        page.locator('[data-testid="bell"]').click()
        page.wait_for_selector(f'{PANEL} [data-kind="run_finished"]')
        item = page.locator(f'{PANEL} [data-kind="run_finished"]').first
        mark = item.get_by_role("img", name="Complete", exact=True)
        assert mark.count() == 1
        # The shell turns a native title into its own tooltip (data-k-tip) on htmx:load. Read both
        # in one page call: two reads can straddle that move and see neither (D-TEST-35302).
        tip = mark.evaluate("e => e.getAttribute('data-k-tip') || e.getAttribute('title')")
        assert tip == "Complete"
        assert item.locator(".k-pill").count() == 0 and mark.locator("svg").count() == 1
        assert "Good news" not in page.inner_text(PANEL)
        assert "Needs attention" in page.inner_text(PANEL)
        size = mark.evaluate("""e => { const b = e.getBoundingClientRect(),
          s = e.querySelector('svg').getBoundingClientRect();
          return [b.width, b.height, getComputedStyle(e).borderTopLeftRadius, s.width]; }""")
        assert round(size[0]) == round(size[1]) == 16 and size[2] == "50%", size
        assert 0 < size[3] < 16, size
        for scheme in ("indigo", "teal", "plum", "graphite", "contrast"):
            page.evaluate("s => document.documentElement.setAttribute('data-scheme', s)", scheme)
            ink, bg = mark.evaluate("""e => [getComputedStyle(e.querySelector('svg')).stroke,
              getComputedStyle(e).backgroundColor]""")
            assert ink == "rgb(255, 255, 255)", (scheme, ink)
            assert _on_white(bg) >= 3, (scheme, bg, _on_white(bg))  # a graphic, WCAG 1.4.11
        page.evaluate("document.documentElement.setAttribute('data-scheme', 'indigo')")
        out = os.environ.get("KESTREL_SHOT_DIR")
        if out:
            page.wait_for_timeout(400)  # the panel's slide, for the picture only
            page.screenshot(path=os.path.join(out, f"notif-complete-{theme}-{width}.png"))
    finally:
        ctx.close()


def test_the_panel_needs_no_stylesheet_the_page_has_not_loaded(live):
    """The bell opened on Help painted square, unstyled marks until surfaces.css arrived with the
    list. Every sheet asked for after the page has loaded is refused here, so a panel that still
    needs one is seen without it (D-UI-40278)."""
    base, browser, ids = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 900},
                              service_workers="block")  # else a sheet can skip the route below
    try:
        page = ctx.new_page()
        page.goto(f"{base}/help")
        wait_for_layout(page)
        page.route("**/*.css*", lambda route: route.abort())
        page.locator('[data-testid="bell"]').click()
        item = f'{PANEL} [data-note-id="{ids["done"]}"]'
        page.wait_for_selector(item)
        look = page.locator(item).get_by_role("img", name="Complete", exact=True).evaluate(
            "e => [Math.round(e.getBoundingClientRect().width), getComputedStyle(e).borderRadius]")
        assert look == [16, "50%"]
    finally:
        ctx.close()
