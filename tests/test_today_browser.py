"""Today in a real browser (UI overhaul parity check against the locked mockup,
the locked design mockup (kept privately)). Light and dark at 1280 and 1680: no overlap,
no wrapping titles or buttons, no sideways scroll, the carousel's peek and fixed card height, the
strip stacked below 1300px of content; then the interactions the mockup demos (Shortlist and Save
remove a card, Review slides the summary in centered, a new match opens a gap at its ranked
position, the walkthrough over the real sidebar, Undo brings a card back).

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1. The browser is the Edge
already on the machine, else a Playwright Chromium (tests/browser.py). Set KESTREL_SHOT_DIR to a
folder to also save a screenshot per case."""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.db.engine import forget_engine, make_async_engine
from kestrel.db.models import Evaluation, Opportunity
from tests import today_seed
from tests.browser import (
    LINES_JS,
    TIMER_PROBE_JS,
    TITLE_RIGHT_JS,
    art_visible_left,
    assert_page_remounts_clean,
    launch_sync,
    wait_for_layout,
)
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_layout_crawl_browser import _CHECK_JS

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_LINES = LINES_JS

_BOX1 = """sel => { const b = document.querySelector(sel).getBoundingClientRect();
  return {l: b.left, r: b.right, tp: b.top, bt: b.bottom, w: b.width, h: b.height}; }"""

_BOXES = """sel => Array.from(document.querySelectorAll(sel)).filter(e => e.offsetParent !== null)
  .map(e => { const b = e.getBoundingClientRect();
    return {t: (e.textContent || '').trim().slice(0, 30), l: b.left, r: b.right, tp: b.top,
            bt: b.bottom, w: b.width, h: b.height}; })"""


def _overlaps(a, b) -> bool:
    return a["l"] < b["r"] - 1 and b["l"] < a["r"] - 1 and a["tp"] < b["bt"] - 1 \
        and b["tp"] < a["bt"] - 1


@pytest.fixture
def live(monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    today_seed.pin_today(monkeypatch)  # the page's "today" is the seed's day (D-TEST-876)
    ids = asyncio.run(today_seed.seed())
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


# D-TEST-814: a backstop for a condition the page must reach, not a claim about speed. A loaded
# machine measured 7.8 s and 8.9 s for the decisions panel and a card removal (96 timed waits,
# median 0.9 s); a 5 s bound failed them. The wait still ends the moment the condition holds.
SETTLE_MS = 30_000


def _page(live, theme: str, width: int, path: str = "/", height: int = 1000):
    base, browser, _ids = live
    ctx = browser.new_context(viewport={"width": width, "height": height}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{base}{path}")
    page.wait_for_selector('[data-testid="td-card"], .td-empty')
    wait_for_layout(page)
    return ctx, page, errors


def _shot(page, name: str) -> None:
    out = os.environ.get("KESTREL_SHOT_DIR")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(out) / f"{name}.png"), full_page=False)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1680])
def test_no_overlap_no_wrapping_no_sideways_scroll(live, theme, width):
    ctx, page, errors = _page(live, theme, width)
    try:
        _shot(page, f"today-{theme}-{width}")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        assert page.evaluate("document.querySelector('.main, main').scrollWidth <= "
                             "document.querySelector('.main, main').clientWidth + 1") is True
        # One line each: the heading, the strip's words, pills, buttons, the card's lines.
        for sel in ("h1", ".td-lede", ".td-k", ".k-pill", ".td-btns .k-btn",
                    ".td-item .k-btn", ".td-seg .k-link", ".td-arr"):
            for el in page.query_selector_all(sel):
                if el.is_visible():
                    assert page.evaluate(_LINES, el) <= 1, (sel, theme, width, el.inner_text()[:40])
        # A score and a pay line are one line tall (their number and unit differ in size).
        for sel in (".td-score", ".td-pay"):
            for box in page.evaluate(_BOXES, sel):
                assert box["h"] <= 28, (sel, box, theme, width)
        # The section heading and its count line share one line (a taller box means it wrapped).
        assert page.evaluate(_BOXES, ".td-head h3")[0]["h"] <= 34
        # No two siblings overlap in a row of controls, a card's header or the strip.
        for container in (".td-strip", ".td-arrows", ".td-btns", ".td-row", ".td-item"):
            for group in page.query_selector_all(container):
                if not group.is_visible():
                    continue
                kids = page.evaluate(
                    """el => Array.from(el.children).filter(e => e.offsetParent !== null)
                      .map(e => { const b = e.getBoundingClientRect();
                        return {t: (e.textContent || '').trim().slice(0, 30), l: b.left,
                                r: b.right, tp: b.top, bt: b.bottom}; })""", group)
                for i, a in enumerate(kids):
                    for b in kids[i + 1:]:
                        assert not _overlaps(a, b), (container, a, b, theme, width)
        # The strip: three columns on a wide window, stacked at 1300px of content or less.
        segs = page.evaluate(_BOXES, ".td-seg")
        assert len(segs) == 3
        if width >= 1680:
            assert abs(segs[0]["tp"] - segs[1]["tp"]) < 2 and segs[1]["l"] >= segs[0]["r"] - 1
        else:
            assert segs[1]["tp"] >= segs[0]["bt"] - 1 and abs(segs[0]["l"] - segs[1]["l"]) < 2
        # The lower panels sit side by side at both widths (the mockup's 1100px step).
        lower = page.evaluate(_BOXES, ".td-panel")
        assert len(lower) == 2 and abs(lower[0]["tp"] - lower[1]["tp"]) < 2
        # The scene art stays inside the band and the greeting does not sit on it.
        title = page.evaluate(_BOXES, ".k-scene__title")[0]
        drawn = art_visible_left(page)
        if drawn is not None:
            assert page.evaluate(TITLE_RIGHT_JS) <= drawn, (title, drawn)
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("width", [1280, 1680])
def test_the_carousel_shows_whole_cards_with_the_next_one_peeking(live, width):
    ctx, page, _ = _page(live, "light", width)
    try:
        vp = page.evaluate(_BOXES, "#td-vp")[0]
        cards = page.evaluate(_BOXES, ".td-card")
        assert len(cards) == 5
        # Every card has one height and a width of about 270 to 300 px.
        assert len({round(c["h"]) for c in cards}) == 1, [c["h"] for c in cards]
        assert all(255 <= c["w"] <= 320 for c in cards), [c["w"] for c in cards]
        inside = [c for c in cards if c["l"] >= vp["l"] - 1 and c["r"] <= vp["r"] + 1]
        peeking = [c for c in cards if c["r"] > vp["r"] + 1 and c["l"] < vp["r"]]
        assert inside and peeking, (width, len(inside), len(peeking))
        # A wider window shows more cards.
        assert len(inside) == (4 if width == 1680 else 3), (width, len(inside))
        # Arrows, keys and the page dots move it; the previous arrow starts disabled.
        assert page.get_by_test_id("td-prev").is_disabled()
        first = cards[0]["l"]
        page.get_by_test_id("td-next").click()
        wait_for_layout(page)
        assert page.evaluate(_BOXES, ".td-card")[0]["l"] < first - 100
        page.keyboard.press("ArrowLeft")
        wait_for_layout(page)
        assert abs(page.evaluate(_BOXES, ".td-card")[0]["l"] - first) < 2
        dots = page.query_selector_all("#td-dots i")
        assert len(dots) >= 2
        dots[1].click()
        wait_for_layout(page)
        assert page.evaluate(_BOXES, ".td-card")[0]["l"] < first - 100
        # The last dot is the end of the strip: Next is disabled there and Previous is not.
        dots[-1].click()
        wait_for_layout(page)
        assert page.get_by_test_id("td-next").is_disabled()
        assert not page.get_by_test_id("td-prev").is_disabled()
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_a_card_on_a_320_window_is_wide_enough_and_the_next_still_peeks(live, theme):
    """Issue 300: the fixed 60 px peek on each side left a 136 px card at 320."""
    ctx, page, errors = _page(live, theme, 320, height=900)
    try:
        _shot(page, f"today-{theme}-320")
        vp = page.evaluate(_BOXES, "#td-vp")[0]
        first, second = page.evaluate(_BOXES, ".td-card")[:2]
        assert first["w"] >= 220, (first, vp)
        assert first["r"] <= vp["r"] + 1 and second["l"] < vp["r"] - 8, (first, second, vp)
        page.get_by_test_id("td-next").click()
        wait_for_layout(page)
        one, two, three = page.evaluate(_BOXES, ".td-card")[:3]
        assert two["l"] >= vp["l"] - 1 and two["r"] <= vp["r"] + 1, (two, vp)
        assert one["r"] > vp["l"] + 8 and three["l"] < vp["r"] - 8, (one, three, vp)
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize("width", [1920, 2200, 2560])
def test_a_wide_window_shares_its_width_between_the_cards_it_has(live, width):
    """#128: when every card fits, no peek margin is held back and no wide empty strip is left
    beside the cards: they are recomputed from the width, up to the card cap."""
    ctx, page, errors = _page(live, "light", width)
    try:
        vp = page.evaluate(_BOXES, "#td-vp")[0]
        cards = page.evaluate(_BOXES, ".td-card")
        assert len(cards) == 5
        assert all(c["l"] >= vp["l"] - 1 and c["r"] <= vp["r"] + 1 for c in cards)
        assert all(c["w"] <= 421 for c in cards), [c["w"] for c in cards]
        spare = vp["r"] - max(c["r"] for c in cards)
        # Left over only once the cap is reached: less than one more card's width.
        assert spare < 421, spare
        assert page.get_by_test_id("td-next").is_disabled()
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize("keep", [5, 3, 1])
def test_card_width_never_shrinks_as_the_window_grows(live, keep):
    """Top matches card width is monotonic in the window width: a wider window never makes a card
    narrower (it used to drop back each time one more card fitted)."""
    ctx, page, errors = _page(live, "light", 700)
    try:
        page.evaluate(
            "n => Array.from(document.querySelectorAll('#td-track > .td-card'))"
            ".slice(n).forEach(e => e.remove())", keep)
        widths = []
        for w in range(700, 2601, 50):
            page.set_viewport_size({"width": w, "height": 1000})
            wait_for_layout(page)
            widths.append((w, round(page.evaluate(_BOXES, ".td-card")[0]["w"], 1)))
        drops = [(a, b) for a, b in zip(widths, widths[1:], strict=False) if b[1] < a[1] - 0.5]
        assert drops == [], drops
        assert errors == []
    finally:
        ctx.close()


def test_dragging_moves_the_carousel_and_never_presses_the_button_under_it(live):
    ctx, page, _ = _page(live, "light", 1680)
    try:
        before = page.evaluate(_BOXES, ".td-card")[0]["l"]
        btn = page.query_selector(".td-card .td-sl")
        box = btn.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        # Start the drag on the card's body (not on a button), end it over a button.
        card = page.query_selector(".td-card").bounding_box()
        sx, sy = card["x"] + 40, card["y"] + 60
        page.mouse.move(sx, sy)
        page.mouse.down()
        page.mouse.move(sx - 120, sy, steps=6)
        page.mouse.move(x - 500, y, steps=6)
        page.mouse.up()
        wait_for_layout(page)
        assert page.evaluate(_BOXES, ".td-card")[0]["l"] < before - 100
        assert page.locator(".td-card").count() == 5  # nothing was pressed
    finally:
        ctx.close()


def test_shortlist_and_save_remove_the_card_and_the_list_catches_up(live):
    ctx, page, errors = _page(live, "light", 1680)
    try:
        first = page.query_selector(".td-card").get_attribute("data-id")
        page.locator(f'.td-card[data-id="{first}"] .td-sl').click()
        page.wait_for_function(
            f"!document.querySelector('.td-card[data-id=\"{first}\"]')", timeout=SETTLE_MS)
        assert page.locator(".td-card").count() == 4
        # The shortlisted role shows in Decisions waiting without a page reload.
        page.wait_for_function(
            "document.querySelector('#td-decisions').textContent.includes("
            "'Senior Operations Analyst')", timeout=SETTLE_MS)
        assert page.get_by_test_id("dw-count").inner_text() == "3"
        # Save for later removes the next card too (it is not a decision).
        second = page.query_selector(".td-card").get_attribute("data-id")
        page.locator(f'.td-card[data-id="{second}"] .td-save').click()
        page.wait_for_function(
            f"!document.querySelector('.td-card[data-id=\"{second}\"]')", timeout=SETTLE_MS)
        assert page.get_by_test_id("dw-count").inner_text() == "3"
        # The toast offers Undo; it brings the card back.
        page.get_by_text("Undo").first.click()
        page.wait_for_function(
            "document.querySelectorAll('.td-card').length >= 4", timeout=SETTLE_MS)
        assert not errors, errors
    finally:
        ctx.close()


def test_review_slides_the_summary_in_centered_and_never_decides(live):
    ctx, page, _ = _page(live, "light", 1680)
    try:
        first = page.query_selector(".td-card").get_attribute("data-id")
        page.locator(f'.td-card[data-id="{first}"] [data-td-review]').click()
        page.wait_for_selector("#td-drawer.is-open", timeout=SETTLE_MS)
        wait_for_layout(page)
        _shot(page, "today-drawer")
        d = page.evaluate(_BOX1, "#td-drawer")
        mid = d["tp"] + d["h"] / 2
        assert abs(mid - 500) < 30, d  # vertically centered in the window, never pinned to the top
        assert d["r"] >= 1679 and 480 <= d["w"] <= 540
        assert "role summary" in page.locator("#td-drawer").inner_text().lower()
        # The footer's three actions sit on one line each.
        for b in page.query_selector_all("#td-drawer .k-slideover__foot .k-btn"):
            assert page.evaluate(_LINES, b) <= 1
        page.keyboard.press("Escape")
        page.wait_for_function("!document.querySelector('#td-drawer.is-open')", timeout=SETTLE_MS)
        assert page.locator(".td-card").count() == 5  # Review alone did not remove it
    finally:
        ctx.close()


# ------------------------------------------------------- tap or click the card (D-UI-223)
_DRAWER_OPEN = "!!document.querySelector('#td-drawer.is-open')"
_COUNT_FETCHES = """() => { window.__sumFetches = 0; const f = window.fetch;
  window.fetch = function (u) { if (String(u).includes('/summary')) window.__sumFetches++;
    return f.apply(this, arguments); }; }"""


def _body_point(page, card_sel: str = ".td-card:not(.is-peek)"):
    """A point on the card's body: the title, never a button, link or the pay tooltip."""
    t = page.query_selector(f"{card_sel} .td-t").bounding_box()
    return t["x"] + 20, t["y"] + t["height"] / 2


def test_clicking_the_card_body_opens_its_summary_once(live):
    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.evaluate(_COUNT_FETCHES)
        first = page.query_selector(".td-card").get_attribute("data-id")
        x, y = _body_point(page)
        assert page.evaluate(
            "([x, y]) => getComputedStyle(document.elementFromPoint(x, y)"
            ".closest('.td-card')).cursor", [x, y]) == "pointer"
        page.mouse.dblclick(x, y)  # a double click asks for the summary once
        page.wait_for_function(_DRAWER_OPEN, timeout=SETTLE_MS)
        assert page.evaluate("window.__sumFetches") == 1
        page.keyboard.press("Escape")
        page.wait_for_function(f"!({_DRAWER_OPEN})", timeout=SETTLE_MS)
        # Focus goes back to that card's Review button; nothing was decided.
        assert page.evaluate("document.activeElement && document.activeElement"
                             ".getAttribute('data-td-review')") == first
        assert page.locator(".td-card").count() == 5
        assert not errors, errors
    finally:
        ctx.close()


def test_dragging_a_card_never_opens_its_summary(live):
    ctx, page, _ = _page(live, "light", 1680)
    try:
        before = page.evaluate(_BOXES, ".td-card")[0]["l"]
        x, y = _body_point(page)
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x - 160, y, steps=8)
        page.mouse.up()
        wait_for_layout(page)
        assert page.evaluate(_BOXES, ".td-card")[0]["l"] < before - 100
        page.wait_for_timeout(400)
        assert not page.evaluate(_DRAWER_OPEN)
    finally:
        ctx.close()


def test_a_peek_card_moves_there_and_the_cards_own_controls_do_only_their_job(live):
    ctx, page, _ = _page(live, "light", 1680)
    try:
        before = page.evaluate(_BOXES, ".td-card")[0]["l"]
        x, y = _body_point(page, ".td-card.is-peek")
        page.mouse.click(x, y)
        wait_for_layout(page)
        assert page.evaluate(_BOXES, ".td-card")[0]["l"] < before - 100
        page.wait_for_timeout(400)
        assert not page.evaluate(_DRAWER_OPEN)
        # The pay estimate's tooltip and Save for later open nothing.
        est = page.query_selector(".td-card:not(.is-peek) .td-est")
        if est is not None:
            est.click()
            page.wait_for_timeout(300)
            assert not page.evaluate(_DRAWER_OPEN)
        card = page.query_selector(".td-card:not(.is-peek)")
        cid = card.get_attribute("data-id")
        card.query_selector(".td-save").click()
        page.wait_for_function(
            f"!document.querySelector('.td-card[data-id=\"{cid}\"]')", timeout=SETTLE_MS)
        assert not page.evaluate(_DRAWER_OPEN)
    finally:
        ctx.close()


def test_selecting_text_on_a_card_does_not_open_its_summary(live):
    """Reviewer finding (D-UI-223): a short, mostly vertical mouse drag that selects text never
    becomes a carousel drag, and its click must not open the summary either."""
    ctx, page, _ = _page(live, "light", 1680)
    try:
        page.evaluate("""() => { window.__sel = ''; document.addEventListener('mouseup',
          () => { window.__sel = String(getSelection()); }, true); }""")
        # A loaded machine can miss the selection on one drag; try up to three, then fail.
        for _ in range(3):
            page.evaluate("getSelection().removeAllRanges()")
            t = page.query_selector(".td-card:not(.is-peek) .td-t").bounding_box()
            page.mouse.move(t["x"] + 2, t["y"] + 4)
            page.mouse.down()
            page.mouse.move(t["x"] + 5, t["y"] + t["height"] + 30, steps=12)
            page.mouse.up()
            page.wait_for_timeout(400)
            assert not page.evaluate(_DRAWER_OPEN)
            if page.evaluate("window.__sel"):
                break
        assert page.evaluate("window.__sel"), "no drag selected the card text"
    finally:
        ctx.close()


def _touch(cdp, kind: str, x: float, y: float, at: float | None = None) -> None:
    pts = [] if kind == "touchEnd" else [{"x": x, "y": y}]
    params: dict = {"type": kind, "touchPoints": pts}
    if at is not None:
        params["timestamp"] = at
    cdp.send("Input.dispatchTouchEvent", params)


def test_on_touch_a_tap_opens_the_summary_and_a_swipe_only_moves(live):
    base, browser, _ids = live
    ctx = browser.new_context(viewport={"width": 1680, "height": 1000}, has_touch=True)
    try:
        page = ctx.new_page()
        page.goto(f"{base}/")
        page.wait_for_selector('[data-testid="td-card"]')
        wait_for_layout(page)
        cdp = ctx.new_cdp_session(page)
        # A horizontal swipe moves the carousel and opens nothing. Its events carry the times a
        # finger would give them (16 ms apart): sent back to back with no times, the browser read
        # the swipe as an impossibly fast flick and, for about a second after it, turned a tap
        # into pointer events but no click, so the tap below opened nothing (D-TEST-875, #279).
        before = page.evaluate(_BOXES, ".td-card")[0]["l"]
        x, y = _body_point(page)
        t0 = page.evaluate("Date.now() / 1000")  # the browser's own clock, not the test's
        _touch(cdp, "touchStart", x, y, t0)
        for i in range(1, 11):
            _touch(cdp, "touchMove", x - 18 * i, y, t0 + 0.016 * i)
        _touch(cdp, "touchEnd", x - 180, y, t0 + 0.016 * 11)
        wait_for_layout(page)
        page.wait_for_timeout(400)
        assert page.evaluate(_BOXES, ".td-card")[0]["l"] < before - 100
        assert not page.evaluate(_DRAWER_OPEN)
        # A tap on the active card opens its summary. Under a loaded machine the tap itself can
        # be lost by the browser's input pipeline: no touch events reach the page, no click is
        # synthesized, and the drawer then stays closed for the whole budget (seen once in a
        # full gate on Chromium, and reproduced here by dropping the first tap: the same 30 s
        # timeout). The page counts the gestures it actually receives; only a tap that arrived
        # as nothing at all is tapped again. A tap the page saw and did not answer gets the
        # full budget once and fails there: it is never retried.
        x, y = _body_point(page)
        page.evaluate("""() => { window.__taps = 0; const mark = () => { window.__taps += 1; };
          document.addEventListener('pointerdown', mark, { capture: true, passive: true });
          document.addEventListener('click', mark, { capture: true, passive: true }); }""")
        for _attempt in range(5):
            page.touchscreen.tap(x, y)
            try:
                # Three seconds of total silence and a closed drawer mean the tap never
                # arrived; anything else gets the full budget below.
                page.wait_for_function(
                    f"({_DRAWER_OPEN}) || window.__taps > 0", timeout=3_000)
            except PlaywrightTimeoutError:
                continue
            page.wait_for_function(_DRAWER_OPEN, timeout=SETTLE_MS)
            break
        else:
            page.touchscreen.tap(x, y)
            page.wait_for_function(_DRAWER_OPEN, timeout=SETTLE_MS)
    finally:
        ctx.close()


def test_the_card_press_shows_briefly_and_not_at_all_under_reduced_motion(live):
    base, browser, _ids = live
    for motion, expect in (("no-preference", True), ("reduce", False)):
        ctx = browser.new_context(viewport={"width": 1680, "height": 1000},
                                  reduced_motion=motion)
        try:
            page = ctx.new_page()
            page.goto(f"{base}/")
            page.wait_for_selector('[data-testid="td-card"]')
            wait_for_layout(page)
            page.evaluate("""() => { window.__pressed = false;
              new MutationObserver(() => { if (document.querySelector('.td-card.is-pressed'))
                window.__pressed = true; }).observe(document.getElementById('td-track'),
                {subtree: true, attributes: true, attributeFilter: ['class']}); }""")
            x, y = _body_point(page)
            page.mouse.click(x, y)
            page.wait_for_function(_DRAWER_OPEN, timeout=SETTLE_MS)
            assert page.evaluate("window.__pressed") is expect, motion
            page.wait_for_timeout(300)
            assert page.locator(".td-card.is-pressed").count() == 0
        finally:
            ctx.close()


# What the glide check below catches, and how. Each case was run as a product mutation (#325).
# - Any script call or write on the glide or its effect (finish, cancel, pause, play, reverse,
#   playback rate, current or start time, effect, timeline, timing, keyframes, target, composite):
#   recorded when it is made, whatever the machine's load.
# - A cancel by style, class, stylesheet, display or tree change before the glide has the allowed
#   jump left: found by the test's own timer, without waiting for the cancel event.
# - A move the timeline does not explain (margin, max height, another animation): the frames.
# Not an end or a change, so not failed: a new transition duration or timing function while the
# glide runs (it keeps its own), a class that styles nothing, commitStyles() and persist().
# Limits: a style cancel made after the test's timer on a machine so stalled that the glide has
# not got that far looks like the page's own 460 ms cleanup and passes if no frame records the
# jump (the frame-step check before #325 failed that stall with or without the cancel).
# Frames are the only guard against a move that is not the glide's, so one shorter than a frame
# can be missed.
def _assert_the_move_is_height_glides(frames, glides):
    """The lower panels move only as the track's height transitions say, at every recorded frame,
    and no transition is cut while much of its distance is left. A late frame is not a fault: it
    is compared with where the transition stood at that frame's own time."""
    assert glides, "the track's height changed without a transition"
    for glide in glides:
        tops = glide["tops"]  # 97 points over the transition's own timeline
        eighths = tops[::12]
        steps = [abs(b - a) for a, b in zip(eighths, eighths[1:], strict=False)]
        assert glide["duration"] >= 150, glide
        assert max(steps) <= 0.4 * abs(tops[-1] - tops[0]) + 0.5, glide
        assert not glide["cut"], "the glide was cut with most of its distance left"
        assert not glide["driven"], ("a script drove the glide", glide["driven"])
    off = []
    for frame in frames:
        number, at = frame[3], frame[4]
        glide = glides[max(number, 0)]
        tops = glide["tops"]
        if at is None:  # no transition running: not started yet, or over
            expected = tops[0] if number < 0 else tops[-1]
        else:
            x = min(max(at / glide["end"], 0), 1) * (len(tops) - 1)
            i = min(int(x), len(tops) - 2)
            expected = tops[i] + (tops[i + 1] - tops[i]) * (x - i)
        if abs(frame[1] - expected) >= 1:
            off.append((frame, expected))
    assert not off, off


@pytest.mark.parametrize("theme,width", [("light", 1680), ("dark", 1680), ("light", 1280)])
@pytest.mark.parametrize("only_pending,batch", [
    (False, False), (False, True), (True, False), (True, True),
])
def test_a_finished_review_arrives_at_its_ranked_position_without_page_jumps(
    live, theme, width, only_pending, batch,
):
    base, browser, ids = live
    if only_pending:
        async def earlier():
            engine = make_async_engine(paths.db_path())
            sm = async_sessionmaker(engine, expire_on_commit=False)
            async with sm() as s:
                quick = await s.get(Opportunity, ids["quick"])
                first_seen = quick.first_seen_at
                for key in ("strong", "good", "est", "maybe", "nofit", "rule", "quick"):
                    opp = await s.get(Opportunity, ids[key])
                    opp.first_seen_at = "2020-01-01T00:00:00+00:00"
                await s.commit()
            await engine.dispose()
            forget_engine()
            return first_seen

        with ThreadPoolExecutor(1) as pool:
            first_seen = pool.submit(asyncio.run, earlier()).result()
    ctx, page, errors = _page(live, theme, width)
    try:
        assert page.locator(f'.td-card[data-id="{ids["quick"]}"]').count() == 0
        # With every role an earlier day's, and only then, today has nothing yet. The seeded run
        # found seven roles itself, so the line makes no claim about it (item 126).
        nothing_new = page.locator("#td-sub").inner_text() == "No new roles today yet"
        assert nothing_new is only_pending
        if only_pending:
            assert page.get_by_test_id("td-pending").inner_text() == ""

            async def found():
                engine = make_async_engine(paths.db_path())
                sm = async_sessionmaker(engine, expire_on_commit=False)
                async with sm() as s:
                    opp = await s.get(Opportunity, ids["quick"])
                    opp.first_seen_at = first_seen
                    await s.commit()
                await engine.dispose()
                forget_engine()

            with ThreadPoolExecutor(1) as pool:
                pool.submit(asyncio.run, found()).result()
            page.evaluate("window.TodayPage.pollNew()")
            page.wait_for_function(
                "document.querySelector('#td-pending').textContent === '1 more being reviewed'")
            assert page.locator(".td-card").count() == 0
        assert page.get_by_test_id("td-pending").inner_text() == "1 more being reviewed"
        if not only_pending:
            page.get_by_test_id("td-next").click()
        else:
            assert page.locator("#td-sub").inner_text() == "1 new role found today"
        page.wait_for_function("!document.querySelector('.td-launch')")
        wait_for_layout(page)
        page.evaluate("""() => {
          window.reviewFrames = [];
          window.recordReview = true;
          window.heightGlides = [];
          const tr = document.getElementById('td-track');
          const lower = document.querySelector('.td-lower');
          const found = [], effects = [];
          // The page leaves the glide to CSS: any scripted call or write on it is recorded.
          const watch = (type, names, list) => names.forEach(name => {
            const own = Object.getOwnPropertyDescriptor(type.prototype, name);
            const key = own.set ? 'set' : 'value', real = own[key];
            Object.defineProperty(type.prototype, name, {...own, [key]: function (...args) {
              const i = list.indexOf(this);
              if (i >= 0) window.heightGlides[i].driven.push(name);
              return real.apply(this, args);
            }});
          });
          watch(Animation, ['cancel', 'finish', 'pause', 'play', 'reverse', 'updatePlaybackRate',
            'currentTime', 'startTime', 'playbackRate', 'effect', 'timeline'], found);
          watch(AnimationEffect, ['updateTiming'], effects);
          watch(KeyframeEffect, ['setKeyframes', 'target', 'composite', 'pseudoElement'], effects);
          function sample() {
            const running = found.findIndex(a => !['idle', 'finished'].includes(a.playState));
            window.reviewFrames.push(['#td-vp', '.td-lower'].map(selector =>
              document.querySelector(selector).getBoundingClientRect().top).concat(
                performance.now(), running < 0 ? found.length - 1 : running,
                running < 0 ? null : found[running].currentTime));
            if (window.recordReview) requestAnimationFrame(sample);
          }
          sample();
          // Read each height glide of the track off its own timeline, not off frame cadence:
          // the observer runs right after the script that set the height, so the transition is
          // seeked through and put back in the same task, before a paint or a timer.
          // "Cut too early" is decided by timer order, which load cannot change: a test timer
          // comes due when the glide has no more than the allowed jump left, so anything the
          // page does to end the glide on a shorter timer runs before it. A glide that is
          // cancelled when that timer runs was cut.
          new MutationObserver(() => {
            for (const a of tr.getAnimations()) {
              if (a.transitionProperty !== 'height' || found.includes(a)) continue;
              const started = performance.now(), held = a.currentTime;
              const timing = a.effect.getComputedTiming();
              const tops = [];
              for (let k = 0; k <= 96; k++) {
                a.currentTime = timing.endTime * k / 96;
                tops.push(lower.getBoundingClientRect().top);
              }
              a.currentTime = held;
              const glide = {duration: timing.duration, end: timing.endTime, tops,
                             cut: false, due: false, driven: []};
              found.push(a);
              effects.push(a.effect);
              window.heightGlides.push(glide);
              const allowed = 0.4 * Math.abs(tops[96] - tops[0]) + 0.5;
              const near = tops.findIndex(t => Math.abs(tops[96] - t) <= allowed);
              const safe = timing.endTime * near / 96;
              setTimeout(() => {
                document.getAnimations();  // flushes styles, so a pending cancel has happened
                glide.cut = a.playState === 'idle';
                glide.due = true;
              }, safe - (performance.now() - started));
            }
          }).observe(tr, {attributes: true, attributeFilter: ['style', 'class']});
        }""")
        # The card at the viewport's left edge is the one the operator is looking at.
        anchor = None if only_pending else page.evaluate(
            """() => { const vp = document.querySelector('#td-vp').getBoundingClientRect();
              return [...document.querySelectorAll('.td-card')].find(
                c => c.getBoundingClientRect().left >= vp.left - 1).dataset.id; }""")
        left = None if only_pending else page.evaluate(
            f"document.querySelector('.td-card[data-id=\"{anchor}\"]').getBoundingClientRect().left")

        async def add():
            engine = make_async_engine(paths.db_path())
            sm = async_sessionmaker(engine, expire_on_commit=False)
            async with sm() as s:
                opp = await s.get(Opportunity, ids["quick"])
                opp.stage = "t2_done"
                s.add(Evaluation(opportunity_id=opp.id, tier=2, track="employment",
                                 verdict="apply", verdict_model="apply", score=4.5,
                                 weighted_score=4.5, blocks={}))
                if batch:
                    # One poll may bring several reviews, including a taller card with tags.
                    second = await s.get(Opportunity, ids["good" if only_pending else "backlog"])
                    second.first_seen_at = opp.first_seen_at
                    if not only_pending:
                        ev = (await s.execute(select(Evaluation).where(
                            Evaluation.opportunity_id == second.id))).scalar_one()
                        ev.score = ev.weighted_score = 4.45
                await s.commit()
            await engine.dispose()
            forget_engine()

        with ThreadPoolExecutor(1) as pool:  # Playwright's sync API owns this thread's loop
            pool.submit(asyncio.run, add()).result()
        page.evaluate("window.TodayPage.pollNew()")
        page.wait_for_selector('.td-card:has-text("Business Analyst II")', timeout=SETTLE_MS)
        page.wait_for_function("!document.querySelector('.td-card.is-grow')")
        wait_for_layout(page)
        order = page.eval_on_selector_all(".td-t", "els => els.map(e => e.textContent.trim())")
        # 4.5 ranks below 4.6 and above 4.4: second from the left.
        names = [x.removesuffix("NEW") for x in order]
        assert names.index("Business Analyst II") == (0 if only_pending else 1), order
        assert page.locator(".td-new").count() == (2 if batch else 1)
        assert page.get_by_test_id("td-pending").inner_text() == ""
        frames = page.evaluate("window.recordReview = false; window.reviewFrames")
        assert len(frames) > 2
        page.wait_for_function("window.heightGlides.every(g => g.due)", timeout=SETTLE_MS)
        ranges = [max(frame[column] for frame in frames) - min(frame[column] for frame in frames)
                  for column in (0, 1)]
        assert ranges[0] < 1, ranges
        # Replacing the empty state can change height, but it must glide, not snap. Frame
        # steps are not the measure (a busy machine delivers one late frame that covers half the
        # glide), so each frame is held to the height transition's own timeline.
        if only_pending:
            _assert_the_move_is_height_glides(frames, page.evaluate("window.heightGlides"))
        assert only_pending or max(ranges) < 1, (
            frames[0], min(frames, key=lambda f: f[1]), max(frames, key=lambda f: f[1]),
            frames[-1], ranges)
        # The card the operator was looking at did not move.
        if anchor:
            assert abs(page.evaluate(
                f"document.querySelector('.td-card[data-id=\"{anchor}\"]').getBoundingClientRect().left"
            ) - left) < 2
        assert "found today" in page.locator("#td-sub").inner_text()
        assert not errors, errors
    finally:
        ctx.close()


def test_the_walkthrough_spotlights_the_real_sidebar_and_cards(live):
    ctx, page, errors = _page(live, "light", 1680, "/?tour=1")
    try:
        page.wait_for_selector("#td-tour.is-on", timeout=SETTLE_MS)
        seen = []
        for _ in range(6):
            seen.append(page.locator("#td-tc h4").inner_text())
            spot = page.evaluate(_BOXES, "#td-spot")
            page.locator('#td-tc [data-td-tour="next"]').click()
            wait_for_layout(page)
            box = spot[0] if spot else None
            assert box and box["r"] - box["l"] > 20 and box["bt"] - box["tp"] > 20, \
                ("the spotlight has no box", seen[-1], spot)
        assert seen == ["Today is your daily start", "Every role Kestrel finds",
                        "Your top matches", "See why a role fits", "Teach Kestrel your taste",
                        "Track what you applied to"]
        assert page.locator("#td-tc h4").inner_text() == "That's it"
        _shot(page, "today-tour-last")
        page.locator('#td-tc [data-td-tour="next"]').click()
        page.wait_for_function("document.querySelector('#td-tour').hidden", timeout=SETTLE_MS)
        assert not errors, errors
        # Step two highlights the REAL Pipeline link in the sidebar.
        page.evaluate("window.KTour.start(1)")
        wait_for_layout(page)
        spot = page.evaluate(_BOXES, "#td-spot")[0]
        link = page.evaluate(_BOXES, 'nav.mainnav a[href="/opportunities"]')[0]
        assert abs(spot["l"] - (link["l"] - 6)) < 3 and abs(spot["tp"] - (link["tp"] - 6)) < 3
    finally:
        ctx.close()


def test_the_strip_hover_follows_the_strip_corner_and_keeps_inner_edges_square(live):
    ctx, page, _ = _page(live, "light", 1680)
    try:
        strip_r = page.evaluate(
            "parseFloat(getComputedStyle(document.querySelector('.td-strip')).borderTopLeftRadius)")
        assert strip_r >= 12
        for seg in page.query_selector_all(".td-seg"):
            radii = page.evaluate(
                "e => { const s = getComputedStyle(e); return [s.borderTopLeftRadius, "
                "s.borderTopRightRadius, s.borderBottomLeftRadius, s.borderBottomRightRadius]; }",
                seg)
            assert all(float(r.replace("px", "")) == 0 for r in radii), radii
        assert page.evaluate(
            "getComputedStyle(document.querySelector('.td-strip')).overflow") == "hidden"
        page.hover('[data-seg="found"]')
        wait_for_layout(page)
        assert page.evaluate(
            "getComputedStyle(document.querySelector('[data-seg=\"found\"]')).backgroundColor"
        ) != "rgba(0, 0, 0, 0)"
    finally:
        ctx.close()


def test_the_estimate_label_shows_its_disclaimer_on_hover(live):
    ctx, page, _ = _page(live, "light", 1680)
    try:
        est = page.locator('[data-testid="td-est"]').first
        est.scroll_into_view_if_needed()
        est.hover()
        page.wait_for_function("""() => [...document.querySelectorAll('.td-tip')].some(
            element => Number(getComputedStyle(element).opacity) > 0.9)""")
        tip = est.locator(".td-tip")
        assert float(tip.evaluate("e => getComputedStyle(e).opacity")) > 0.9
        assert "may be wrong" in tip.inner_text()
    finally:
        ctx.close()


def test_undo_of_a_shortlist_takes_the_role_out_of_decisions_again(live):
    ctx, page, errors = _page(live, "light", 1680)
    try:
        first = page.query_selector(".td-card").get_attribute("data-id")
        page.locator(f'.td-card[data-id="{first}"] .td-sl').click()
        page.wait_for_function(
            "document.querySelector('#td-decisions').textContent.includes("
            "'Senior Operations Analyst')", timeout=SETTLE_MS)
        page.get_by_text("Undo").first.click()
        page.wait_for_function(
            "!document.querySelector('#td-decisions').textContent.includes("
            "'Senior Operations Analyst')", timeout=SETTLE_MS)
        assert not errors, errors
    finally:
        ctx.close()


def test_a_slow_decisions_panel_still_catches_up_after_a_shortlist(live):
    """D-TEST-814: hold the panel's refresh requests back by 6 s, longer than the old 5 s bound; the
    role must still appear in Decisions waiting and Undo must still take it out. The delay is a
    timer in the page, so nothing else waits on it (a sleep in a Playwright route handler would
    freeze the whole test)."""
    ctx, page, errors = _page(live, "light", 1680)
    try:
        page.evaluate(
            """() => {
              const open = XMLHttpRequest.prototype.open;
              const send = XMLHttpRequest.prototype.send;
              XMLHttpRequest.prototype.open = function (m, u) {
                this.__slow = String(u).includes('/today/decisions');
                return open.apply(this, arguments);
              };
              XMLHttpRequest.prototype.send = function () {
                const args = arguments;
                if (this.__slow) setTimeout(() => send.apply(this, args), 6000);
                else send.apply(this, args);
              };
            }"""
        )
        first = page.query_selector(".td-card").get_attribute("data-id")
        page.locator(f'.td-card[data-id="{first}"] .td-sl').click()
        page.wait_for_function(
            "document.querySelector('#td-decisions').textContent.includes("
            "'Senior Operations Analyst')", timeout=SETTLE_MS)
        page.get_by_text("Undo").first.click()
        page.wait_for_function(
            "!document.querySelector('#td-decisions').textContent.includes("
            "'Senior Operations Analyst')", timeout=SETTLE_MS)
        assert not errors, errors
    finally:
        ctx.close()


def test_a_one_line_title_leaves_three_lines_for_the_why_text(live):
    ctx, page, _ = _page(live, "light", 1680)
    try:
        wl = page.evaluate(
            "[...document.querySelectorAll('.td-card')].map(c => ["
            "c.querySelector('.td-t').scrollHeight, c.style.getPropertyValue('--wl')])")
        assert wl and all(v == "3" for _h, v in wl), wl
        # Cards that are off screen cannot take focus (the viewport scrolls natively otherwise).
        assert page.locator(".td-card[inert]").count() >= 1
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("size", [(1680, 1000), (1000, 800)])
def test_tour_footer_buttons_stay_inside_the_popover(live, theme, size):
    """Every step: Skip, Back and Next sit inside the popover's box, with no sideways scroll."""
    ctx, page, errors = _page(live, theme, size[0], "/?tour=1", height=size[1])
    try:
        page.wait_for_selector("#td-tour.is-on", timeout=SETTLE_MS)
        for step in range(6):
            page.evaluate(f"window.KTour.start({step})")
            wait_for_layout(page)
            wait_for_layout(page)  # settled, not slept: the popover glides to its place
            tc = page.evaluate(_BOX1, "#td-tc")
            for b in page.evaluate(_BOXES, "#td-tc .k-btn"):
                assert tc["l"] - 1 <= b["l"] and b["r"] <= tc["r"] + 1, (step, b, tc)
                assert tc["tp"] - 1 <= b["tp"] and b["bt"] <= tc["bt"] + 1, (step, b, tc)
            assert tc["l"] >= 0 and tc["r"] <= size[0] and tc["tp"] >= 0 and tc["bt"] <= size[1]
        assert not errors, errors
    finally:
        ctx.close()


_IDLE_POLL_MS = 30_000  # today.js startPoll: the period between polls when no run is active


def _empty_run(status: str) -> None:
    """Every seeded role becomes an earlier day's, and the seeded run becomes the app's own run
    in `status`, with a search that found nothing."""
    from kestrel.db.base import utcnow_iso
    from kestrel.db.models import Run, ScrapeRun
    from kestrel.pipeline.runlog import APP_RUN_NAME

    async def change():
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as s:
            for opp in (await s.execute(select(Opportunity))).scalars():
                opp.first_seen_at = "2020-01-01T00:00:00+00:00"
            for run in (await s.execute(select(Run))).scalars():
                run.name = APP_RUN_NAME
                run.status = status
                run.finished_at = utcnow_iso() if status == "done" else None
            for scrape in (await s.execute(select(ScrapeRun))).scalars():
                scrape.counts = {"fetched": 0, "new": 0, "reseen": 0}
            await s.commit()
        await engine.dispose()
        forget_engine()

    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, change()).result()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1280])
def test_a_day_with_nothing_new_reads_as_the_last_run_not_as_a_failure(live, theme, width):
    """Item 126: under a header showing the previous run (a green Finished pill, "All sources
    checked"), the line beside "Top matches today" said "Nothing found yet today". After a run
    that finished and found nothing it now says so, on one line, inside the window, clear of
    the arrows."""
    _empty_run("done")
    ctx, page, errors = _page(live, theme, width)
    try:
        _shot(page, f"today-nothing-new-{theme}-{width}")
        assert page.get_by_test_id("run-status").first.inner_text().strip() == "Finished"
        assert page.get_by_test_id("run-detail").first.inner_text().strip() == "All sources checked"
        assert page.get_by_test_id("found-title").inner_text().strip() == "0 new roles found"
        assert page.locator("#td-sub").inner_text() == "Nothing new since the last run"
        assert page.get_by_test_id("td-none").count() == 1
        sub = page.evaluate(_BOX1, "#td-sub")
        assert sub["l"] >= 0 and sub["r"] <= width, sub
        assert page.evaluate(_LINES, page.query_selector("#td-sub")) == 1
        for arrows in page.evaluate(_BOXES, ".td-arrows"):
            assert not _overlaps(sub, arrows), (sub, arrows)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 390),
                                         ("dark", 390)])
def test_the_empty_matches_list_item_keeps_its_text_and_scan_button(live, theme, width):
    _empty_run("done")
    ctx, page, errors = _page(live, theme, width)
    try:
        card = page.get_by_role("list").get_by_role("listitem").and_(
            page.get_by_test_id("td-none"))
        assert card.count() == 1
        assert card.get_by_role("heading").count() == 0
        assert card.get_by_text("New roles appear here after today's run.", exact=True).is_visible()
        assert card.get_by_role("button", name="Run a scan", exact=True).is_enabled()
        box = page.evaluate(_BOX1, '[data-testid="td-none"]')
        copy, action = page.evaluate(_BOXES, '[data-testid="td-none"] :is(p, button)')
        assert 0 <= box["l"] < box["r"] <= width
        assert not _overlaps(copy, action), (copy, action)
        for content in (copy, action):
            assert box["l"] <= content["l"] < content["r"] <= box["r"]
            assert box["tp"] <= content["tp"] < content["bt"] <= box["bt"]
        card.scroll_into_view_if_needed()
        assert page.evaluate(_CHECK_JS) == []  # overlap, clipping, sideways scroll (issue 314)
        _shot(page, f"today-empty-card-{theme}-{width}")
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 390),
                                         ("dark", 390)])
def test_a_run_that_stopped_early_does_not_claim_every_source(live, theme, width):
    """#316: under a Stopped early pill the detail line read "All sources checked". It now
    agrees with the pill, on one line, unclipped and clear of the pill and the scan button."""
    _empty_run("interrupted")
    ctx, page, errors = _page(live, theme, width)
    try:
        _shot(page, f"today-stopped-early-{theme}-{width}")
        assert page.get_by_test_id("run-status").first.inner_text().strip() == "Stopped early"
        detail = page.get_by_test_id("run-detail").first
        assert detail.inner_text().strip() == "Not every source was checked"
        assert page.evaluate(_LINES, detail.element_handle()) == 1
        assert detail.evaluate("e => e.scrollWidth <= e.clientWidth + 1") is True
        box = page.evaluate(_BOX1, '[data-testid="run-detail"]')
        assert box["l"] >= 0 and box["r"] <= width, box
        for other in ('[data-testid="run-status"]', "#scan-btn"):
            assert not _overlaps(box, page.evaluate(_BOX1, other)), (other, box)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        assert not errors, errors
    finally:
        ctx.close()


def _fail_scrapes() -> None:
    """Every seeded search failed (the seed's source is a Greenhouse board)."""
    from kestrel.db.models import ScrapeRun

    async def change():
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as s:
            for scrape in (await s.execute(select(ScrapeRun))).scalars():
                scrape.status, scrape.error = "failed", "HTTP 500"
            await s.commit()
        await engine.dispose()
        forget_engine()

    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, change()).result()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 390),
                                         ("dark", 390)])
def test_the_tour_hides_a_problem_without_claiming_a_finished_run(live, theme, width):
    """#316 round 1: with a done run whose Greenhouse search failed, the tour's strip hid the
    problem and said Finished and All sources checked. It now shows no pill and the cautious
    line, on one line, unclipped, with nothing overlapping."""
    _empty_run("done")
    _fail_scrapes()
    ctx, page, errors = _page(live, theme, width, "/?tour=1")
    try:
        _shot(page, f"today-tour-hidden-problem-{theme}-{width}")
        assert page.get_by_test_id("run-status").count() == 0
        detail = page.get_by_test_id("run-detail").first
        assert detail.inner_text().strip() == "Not every source was checked"
        assert page.evaluate(_LINES, detail.element_handle()) == 1
        assert detail.evaluate("e => e.scrollWidth <= e.clientWidth + 1") is True
        box = page.evaluate(_BOX1, '[data-testid="run-detail"]')
        assert box["l"] >= 0 and box["r"] <= width, box
        head = page.evaluate(_BOX1, '[data-testid="run-headline"]')
        assert not _overlaps(box, head), (box, head)
        assert not _overlaps(box, page.evaluate(_BOX1, "#scan-btn")), box
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390)])
def test_the_line_follows_the_run_when_it_ends_with_the_page_open(live, theme, width):
    """The review's live repro (item 126): a run ends with nothing new while Today is open. The
    strip turned to Finished and the line beside "Top matches today" kept "No new roles today
    yet" until the next load. The line now changes with the strip, with no reload and no card."""
    _empty_run("running")
    ctx, page, errors = _page(live, theme, width)
    try:
        assert page.locator("#td-top").get_attribute("data-state") == "active"
        assert page.locator("#td-sub").inner_text() == "No new roles today yet"
        _empty_run("done")
        page.evaluate("document.body.dispatchEvent(new CustomEvent('run-refresh'))")
        page.wait_for_selector('#td-top[data-state="last"]')
        assert page.get_by_test_id("run-status").first.inner_text().strip() == "Finished"
        # Well inside the page's 30 s idle poll: the change of strip state asks, not the timer.
        page.wait_for_function(
            "() => document.querySelector('#td-sub').textContent"
            " === 'Nothing new since the last run'",
            timeout=_IDLE_POLL_MS * 2 // 3)
        _shot(page, f"today-run-ended-{theme}-{width}")
        assert page.get_by_test_id("td-none").count() == 1
        assert page.locator(".td-card").count() == 0
        assert not errors, errors
    finally:
        ctx.close()


def test_the_done_card_keeps_all_caught_up_when_the_run_state_changes(live):
    """The page's own "All caught up" (the last card was just actioned) is not replaced by a
    line from a poll that a change of run state starts: only the empty matches card takes
    the server's line. Here the server has no card to send and would say "Nothing new since the
    last run"."""
    _empty_run("done")
    ctx, page, errors = _page(live, "light", 1280)
    try:
        assert page.get_by_test_id("td-none").count() == 1
        page.evaluate("""() => {
          document.querySelector('#td-track').innerHTML =
            document.querySelector('#td-done-tpl').innerHTML;
          document.querySelector('#td-sub').textContent = 'All caught up';
        }""")
        assert page.get_by_test_id("td-done").count() == 1
        with page.expect_response(lambda r: "/today/matches/new?" in r.url) as reply:
            page.evaluate("window.TodayPage.pollNew()")
        assert reply.value.json()["found_line"] == "Nothing new since the last run"
        page.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        assert page.locator("#td-sub").inner_text() == "All caught up"
        assert not errors, errors
    finally:
        ctx.close()


def test_the_seeded_matches_stay_today_when_local_midnight_passes_during_a_test(live,
                                                                                monkeypatch):
    """A test that started at 23:59:57 and read Today at 00:00:10 found no matches: the roles
    seeded as found today had become yesterday's, and the page showed the empty card with no
    dots (the remount test, under load, D-TEST-876). The page's "today" is the seed's day."""
    from datetime import datetime as real_datetime
    from datetime import timedelta

    from kestrel.web import queries

    class AfterMidnight(real_datetime):  # the queries module's own clock alias (D-TEST-2)
        @classmethod
        def now(cls, tz=None):
            local = real_datetime.now().astimezone()
            nxt = (local + timedelta(days=1)).replace(hour=0, minute=0, second=10, microsecond=0)
            return nxt.astimezone(tz) if tz else nxt.replace(tzinfo=None)

    monkeypatch.setattr(queries, "datetime", AfterMidnight)
    ctx, page, errors = _page(live, "light", 1280)
    try:
        assert page.query_selector_all('[data-testid="td-card"]'), "no matches after midnight"
        assert len(page.query_selector_all("#td-dots i")) >= 3
        assert not errors, errors
    finally:
        ctx.close()


def test_the_page_mounts_unmounts_and_mounts_again_with_one_set_of_everything(live):
    """The page lifecycle (D-UI-210): Today unmounted and mounted again in place starts exactly
    what it started on the document load, leaves no timer running in between (the strip's fade,
    the new-match poll, the entrance), and still works after it: one arrow press moves the
    carousel by one page, not two, and the tour opens once."""
    base, browser, _ids = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 1000}, color_scheme="light")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(TIMER_PROBE_JS)
    try:
        page.goto(f"{base}/")
        page.wait_for_selector('[data-testid="td-card"], .td-empty')
        wait_for_layout(page)
        first = assert_page_remounts_clean(page, "today", "today.js")
        assert first["timers"] >= 1  # the new-match poll at least
        assert page.evaluate("typeof window.TodayPage.pollNew") == "function"
        wait_for_layout(page)
        dots = page.query_selector_all("#td-dots i")
        assert len(dots) >= 3, len(dots)  # room for a doubled press to show
        page.get_by_test_id("td-next").click()
        wait_for_layout(page)
        on = page.evaluate("[...document.querySelectorAll('#td-dots i')]"
                           ".findIndex(d => d.classList.contains('is-on'))")
        assert on == 1, on
        page.evaluate("window.KTour.start(0)")
        page.wait_for_selector("#td-tour.is-on")
        page.keyboard.press("ArrowRight")
        assert page.inner_text("#td-tc .td-tc__cnt") == "2 of 6"
        page.keyboard.press("Escape")
        page.wait_for_selector("#td-tour", state="hidden")
        # Unmounting during the tour closes it, and the page's globals go with it.
        page.evaluate("window.KTour.start(0)")
        page.evaluate("KUI.page.unmount()")
        assert page.is_hidden("#td-tour")
        assert page.evaluate("[typeof window.TodayPage, typeof window.KTour]") == [
            "undefined", "undefined"]
        assert not errors, errors
    finally:
        ctx.close()


def _queue_first_run_break() -> None:
    from kestrel.services import onboarding as ob

    async def go():
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as s:
            await ob.mark_first_run_break(s)
            await s.commit()
        await engine.dispose()
        forget_engine()

    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, go()).result()


@pytest.mark.parametrize("theme,width,height", [("light", 1280, 900), ("dark", 1280, 900),
                                                ("light", 390, 760)])
def test_first_run_break_opens_before_the_tour_and_animates_out(live, theme, width, height):
    """D-UI-249: on the first Today after the wizard, the notice is the open modal and the tour
    waits; "Got it, show me around" sinks it out (an animation, not a snap), the tour starts, and
    the notice does not come back on reload. Nothing in it overlaps or is clipped."""
    _queue_first_run_break()
    ctx, page, errors = _page(live, theme, width, "/?tour=1", height=height)
    try:
        page.wait_for_function("document.querySelector('#td-break') && "
                               "document.querySelector('#td-break').open", timeout=SETTLE_MS)
        page.wait_for_timeout(700)  # the rise-in and the staggered steps have played
        # A local Tier 2 will queue the first-run story build, so the fourth step is shown.
        assert page.locator("#td-break .sf-break__steps li").count() == 4
        assert page.get_by_test_id("first-run-stories-step").inner_text().endswith(
            "Drafting interview stories from your best matches")
        _shot(page, f"first-run-break-{theme}-{width}")
        # The illustration is drawn and moving: its posed elements change between two moments.
        assert page.evaluate("document.querySelectorAll('#td-break .sf-break__art *').length") > 50
        assert page.evaluate("document.querySelector('#td-break').__art.running()") is True
        arm = "document.querySelector('#td-break [data-fra=arm]')"
        first = page.evaluate(f"{arm}.getAttribute('points')")
        # D-TEST-812: the pose only moves when a frame is drawn, so wait for it to change
        # (bounded) instead of a fixed 1800 ms that a starved page can miss.
        page.wait_for_function(
            f"(t) => {arm}.getAttribute('points') !== t", arg=first, timeout=15000)
        assert page.evaluate(f"{arm}.getAttribute('points')") != first
        assert page.evaluate("document.querySelector('#td-tour').hidden") is True
        box = page.evaluate(_BOX1, "#td-break")
        assert box["l"] >= 0 and box["r"] <= width and box["tp"] >= 0 and box["bt"] <= height
        parts = page.evaluate(_BOXES, "#td-break h2, #td-break .sf-sub, #td-break li, "
                                      "#td-break .sf-muted, #td-break .k-btn")
        assert len(parts) == 8
        for i, a in enumerate(parts):
            assert box["l"] <= a["l"] and a["r"] <= box["r"] + 0.5, a
            for b in parts[i + 1:]:
                assert not _overlaps(a, b), (a, b)
        assert page.evaluate("[...document.querySelectorAll('#td-break *')].every("
                             "e => e.scrollWidth <= e.clientWidth + 1 || "
                             "getComputedStyle(e).overflow === 'visible')") is True
        # D-TEST-24522: the is-closing window lasts about 200 ms, shorter than a starved
        # click-then-evaluate round trip, so record it in the page when the class lands.
        page.evaluate("""() => {
            const d = document.querySelector('#td-break');
            window.__closing = [];
            new MutationObserver(() => window.__closing.push(
                [d.classList.contains('is-closing'), d.open])).observe(
                d, {attributes: true, attributeFilter: ['class']});
        }""")
        page.get_by_test_id("first-run-break-dismiss").click()
        # It animates out rather than vanishing in the same frame: the class went on while the
        # dialog was still open.
        page.wait_for_function("window.__closing.length > 0", timeout=SETTLE_MS)
        assert page.evaluate("window.__closing[0]") == [True, True]
        page.wait_for_function("!document.querySelector('#td-break').open", timeout=SETTLE_MS)
        # The close event follows the close itself; the loop stops on it.
        page.wait_for_function("!document.querySelector('#td-break').__art.running()",
                               timeout=2000)
        page.wait_for_selector("#td-tour.is-on", timeout=SETTLE_MS)
        page.reload()
        page.wait_for_selector('[data-testid="td-card"], .td-empty')
        page.wait_for_selector("#td-tour.is-on", timeout=SETTLE_MS)
        assert page.locator("#td-break").count() == 0
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize("how", ["escape", "app_reduce_motion"])
def test_first_run_break_closes_by_escape_and_under_the_app_reduce_motion_setting(live, how):
    """Escape dismisses it for good (the POST is sent even where the browser closes the dialog
    at once), and with Settings > Reduce motion on, Got it closes it immediately instead of
    waiting for an animation that never runs. Either way the tour starts."""
    _queue_first_run_break()
    ctx, page, errors = _page(live, "light", 1280, "/?tour=1")
    try:
        page.wait_for_function("document.querySelector('#td-break')?.open", timeout=SETTLE_MS)
        posts = []
        page.on("request", lambda r: r.method == "POST" and "first-run-break" in r.url
                and posts.append(r.url))
        still = closed_at_once = None
        if how == "escape":
            page.keyboard.press("Escape")
        else:
            # With the app's Reduce motion on from the start, the art is one still pose: no loop.
            page.evaluate("document.documentElement.setAttribute('data-reduce-motion', '1')")
            still = page.evaluate("window.KestrelFirstRunArt.mount(document.querySelector("
                                  "'#td-break .sf-break__art').cloneNode()).running()")
            page.get_by_test_id("first-run-break-dismiss").click()
            closed_at_once = page.evaluate("document.querySelector('#td-break').open") is False
        # Escape measures neither; reduce motion must show a still art and an instant close.
        assert (still, closed_at_once) == ((None, None) if how == "escape" else (False, True))
        page.wait_for_function("!document.querySelector('#td-break').open", timeout=SETTLE_MS)
        page.wait_for_selector("#td-tour.is-on", timeout=SETTLE_MS)
        page.evaluate("document.querySelector('[data-testid=first-run-break-dismiss]').click()")
        page.wait_for_timeout(300)
        assert len(posts) == 1
        page.reload()
        page.wait_for_selector('[data-testid="td-card"], .td-empty')
        assert page.locator("#td-break").count() == 0
        assert errors == []
    finally:
        ctx.close()


def _seeded_run_start():
    """The seeded run's start, timezone-aware, read from the throwaway database."""
    from datetime import UTC, datetime

    from kestrel.db.models import Run

    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            async with engine.connect() as conn:
                return (await conn.execute(select(Run.started_at))).scalar_one()
        finally:
            await engine.dispose()
            forget_engine()

    with ThreadPoolExecutor(1) as pool:  # sync Playwright holds this thread's loop
        dt = datetime.fromisoformat(pool.submit(asyncio.run, go()).result())
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1680, 900])
def test_the_sleep_note_sits_under_the_strip_whole_and_clear(live, theme, width):
    """Issue 303: the note that the run paused while the Mac slept shows under the strip, its
    moon badge beside the sentence (never on it), inside the strip's width, no sideways scroll."""
    from datetime import timedelta

    from kestrel.services import app_activity

    app_activity.clear_sleeps()
    app_activity.note_sleep(17 * 60, _seeded_run_start() + timedelta(minutes=30))
    ctx, page, errors = _page(live, theme, width)
    try:
        note = page.get_by_test_id("td-slept")
        note.wait_for(state="visible", timeout=SETTLE_MS)
        wait_for_layout(page)
        _shot(page, f"today-slept-{theme}-{width}")
        assert note.inner_text().strip() == (
            "This run paused for 17 minutes while this Mac was asleep.")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        badge, text = page.evaluate(
            """() => Array.from(document.querySelectorAll('#td-slept > *')).map(e => {
                 const b = e.getBoundingClientRect();
                 return {l: b.left, r: b.right, tp: b.top, bt: b.bottom}; })""")
        assert not _overlaps(badge, text), (badge, text, theme, width)
        strip = page.evaluate(_BOX1, "#td-strip")
        box = page.evaluate(_BOX1, "#td-slept")
        assert box["tp"] >= strip["bt"] - 1, (strip, box)
        assert strip["l"] - 1 <= box["l"] and box["r"] <= strip["r"] + 1, (strip, box)
        # The sentence is not clipped: its box holds all of its text.
        assert page.evaluate(
            "el => el.scrollWidth <= el.clientWidth + 1",
            page.query_selector("#td-slept .k-grow")) is True
        assert not errors, errors
    finally:
        ctx.close()
        app_activity.clear_sleeps()


@pytest.mark.parametrize(("theme", "width"), [("light", 1280), ("dark", 1280), ("dark", 390)])
def test_paused_online_models_say_so_and_open_the_approval(live, theme, width):
    """D-UI-40513: online models are on, and what they send must be approved again."""
    from tests.test_today_run_model_240 import _online_rows, _store

    with ThreadPoolExecutor(1) as pool:  # the browser holds this thread's event loop
        pool.submit(_store, _online_rows(terms={"invented": "older terms"})).result()
    ctx, page, errors = _page(live, theme, width)
    try:
        card = page.locator('[data-testid="seg-model"]')
        card.scroll_into_view_if_needed()
        _shot(page, f"today-paused-{theme}-{width}")
        assert card.locator('[data-testid="model-title"]').inner_text() == (
            "Online models are paused")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        over = page.evaluate("""() => { const d = document.querySelector(
            '[data-testid="model-detail"]'), s = d.closest('.td-seg');
          const a = d.getBoundingClientRect(), b = s.getBoundingClientRect();
          return a.top >= b.top && a.bottom <= b.bottom && a.right <= b.right; }""")
        assert over is True
        card.click()
        page.wait_for_url("**/settings/hosted/review", timeout=SETTLE_MS)
        assert errors == []
    finally:
        ctx.close()
