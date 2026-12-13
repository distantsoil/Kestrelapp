"""Tailor resume in a real browser (parity with the locked design mockup (kept privately)).
Light and dark at 1280 and 1680: no overlap, no wrapped titles or buttons, no horizontal scroll;
then the interactions: a swap changes the card and the preview in place (the frame is never
reloaded), hover toggles attributes without re-rendering, and a line that needs a pick opens the
confirm before Download.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest

from tests import tailor_seed
from tests.browser import (
    LINES_JS,
    TIMER_PROBE_JS,
    assert_page_remounts_clean,
    launch_sync,
    wait_for_layout,
)
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.preview_reach import REACH_JS

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_LINES = LINES_JS


def _serve(config):
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = tailor_seed.seed(config=config)
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


@pytest.fixture
def live():
    yield from _serve(None)


@pytest.fixture
def live_needs():
    yield from _serve({"needs_pick": {"m_review": "alt_3"}})


def _open(live, theme: str, width: int, probe: bool = False):
    base, browser, ids = live
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    if probe:
        page.add_init_script(TIMER_PROBE_JS)
    page.goto(f"{base}/renders/{ids['render']}")
    page.wait_for_selector("#tl-frame")
    page.wait_for_function("document.querySelector('#tl-frame').contentDocument.body")
    wait_for_layout(page)
    return ctx, page, errors


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1680])
def test_no_wrapping_no_sideways_scroll_and_the_page_scales_to_its_column(live, theme, width):
    ctx, page, errors = _open(live, theme, width)
    try:
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        for sel in ("h1", ".tl-head__acts .k-btn", ".tl-ptabs .k-btn", ".tl-segx button",
                    ".tl-badge"):
            for el in page.query_selector_all(sel):
                if el.is_visible():
                    assert page.evaluate(_LINES, el) <= 1, (sel, theme, width, el.inner_text())
        wrap = page.evaluate("""() => {
            const w = document.querySelector('#tl-pwrap').getBoundingClientRect();
            const s = document.querySelector('[data-tl-scale]').getBoundingClientRect();
            return {w: w.width, s: s.width}; }""")
        assert wrap["s"] <= wrap["w"] + 1  # the scaled true page fits its frame
        assert not errors, errors
    finally:
        ctx.close()


# ------------------------------------------- a resume longer than one page (issue 293)
@pytest.fixture
def live_long():
    """The sample resume grown past one Letter page (tailor_seed.seed_long)."""
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = tailor_seed.seed_long()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


# The preview box: whether it is shorter than the document it holds, and what a person can do
# about it.
_PWRAP = """() => {
  const w = document.querySelector('#tl-pwrap'), s = getComputedStyle(w);
  const r = w.getBoundingClientRect();
  const page = document.querySelector('[data-tl-scale]').getBoundingClientRect();
  return {scrollHeight: w.scrollHeight, clientHeight: w.clientHeight, clientWidth: w.clientWidth,
          overflowY: s.overflowY, scrollTop: w.scrollTop, tabIndex: w.tabIndex,
          role: w.getAttribute('role'), name: w.getAttribute('aria-label'),
          pageWidth: page.width, pageBottom: page.bottom - r.top - w.clientTop + w.scrollTop,
          cutWithNoScroll: w.scrollHeight > w.clientHeight + 1
            && !['auto', 'scroll'].includes(s.overflowY)}; }"""
# Where the last line of the resume sits against the preview box and the window.
_LAST_LINE = """() => {
  const f = document.querySelector('#tl-frame'), d = f.contentDocument;
  const walker = d.createTreeWalker(d.body, NodeFilter.SHOW_TEXT);
  let last = null;
  for (let n = walker.nextNode(); n; n = walker.nextNode()) if (n.textContent.trim()) last = n;
  const range = d.createRange();
  range.selectNodeContents(last);
  const li = range.getBoundingClientRect();
  const fr = f.getBoundingClientRect(), k = fr.height / f.offsetHeight;
  const w = document.querySelector('#tl-pwrap').getBoundingClientRect();
  const top = fr.top + li.top * k, bottom = fr.top + li.bottom * k;
  return {top, bottom, inBox: top >= w.top - 1 && bottom <= w.bottom + 1,
          inWindow: top >= 0 && bottom <= innerHeight}; }"""


@pytest.mark.parametrize("width", [1700, 2000])
def test_a_long_resume_scrolls_inside_the_capped_preview_in_a_wide_window(live_long, width):
    ctx, page, errors = _open(live_long, "light", width)
    try:
        assert tailor_seed.LAST_LINE in page.evaluate(
            "document.querySelector('#tl-frame').contentDocument.body.innerText")
        box = page.evaluate(_PWRAP)
        # The window caps the box, so the document is taller than it: the box must scroll.
        assert box["scrollHeight"] > box["clientHeight"] + 1, box
        assert box["cutWithNoScroll"] is False, box
        assert box["overflowY"] in ("auto", "scroll"), box
        assert box["pageWidth"] <= box["clientWidth"] + 1, box  # the page clears the scrollbar
        assert page.evaluate(_LAST_LINE)["inBox"] is False  # the last line starts out of sight
        # By keyboard: the box is a named tab stop, and End scrolls it to the last line.
        assert (box["tabIndex"], box["role"], box["name"]) == (0, "region", "Preview"), box
        page.focus("#tl-pwrap")
        page.keyboard.press("End")
        page.wait_for_function("document.querySelector('#tl-pwrap').scrollTop > 0")
        page.wait_for_function(
            "(() => { const w = document.querySelector('#tl-pwrap');"
            " return w.scrollTop + w.clientHeight >= w.scrollHeight - 1; })()")
        assert page.evaluate(_LAST_LINE)["inBox"] is True
        # The scroll ends where the page ends, not in empty space below it.
        end = page.evaluate(_PWRAP)
        assert abs(end["scrollHeight"] - end["pageBottom"]) <= 2, end
        # The same answer from the check every preview screen shares, which scrolls the window
        # too (the box starts below the fold in a 900px window).
        rows = page.evaluate(REACH_JS)
        assert [r["reachable"] for r in rows] == [True], rows
        assert page.evaluate("document.querySelector('#tl-frame').contentDocument.body"
                             ".innerText").strip().endswith(rows[0]["text"])
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_a_long_resume_is_read_by_scrolling_the_page_where_the_preview_is_not_capped(
        live_long, width):
    ctx, page, errors = _open(live_long, "light", width)
    try:
        box = page.evaluate(_PWRAP)
        # No cap below 1551: the box is as tall as the document, cuts nothing and is no tab stop.
        assert box["scrollHeight"] <= box["clientHeight"] + 1, box
        assert box["cutWithNoScroll"] is False, box
        assert (box["tabIndex"], box["role"], box["name"]) == (-1, None, None), box
        rows = page.evaluate(REACH_JS)
        assert [r["reachable"] for r in rows] == [True], rows
        # The check scrolled the window to the end of the document.
        line = page.evaluate(_LAST_LINE)
        assert line["inBox"] is True and line["inWindow"] is True, line
        assert not errors, errors
    finally:
        ctx.close()


_PAGE_EDGE = """() => {
  const w = document.querySelector('#tl-pwrap');
  const r = w.getBoundingClientRect();
  const s = document.querySelector('[data-tl-scale]').getBoundingClientRect();
  return {drawnBottom: s.bottom - r.top - w.clientTop + w.scrollTop,
          contentHeight: w.clientHeight, scrollTop: w.scrollTop,
          border: w.clientTop, maxHeight: getComputedStyle(w).maxHeight}; }"""


@pytest.mark.parametrize("width", [390, 1280])
def test_the_drawn_page_ends_inside_the_boxs_content_where_the_preview_is_not_capped(
        live_long, width):
    """Platform independent (D-UI-962): the box's border is counted in its height, so the scaled
    page's bottom edge is not below the content edge by the border width (Windows rounds
    scrollHeight up and shows a 2px scroll the page does not need)."""
    ctx, page, errors = _open(live_long, "light", width)
    try:
        edge = page.evaluate(_PAGE_EDGE)
        assert edge["maxHeight"] == "none", edge
        assert edge["drawnBottom"] <= edge["contentHeight"] + 0.01, edge
        assert not errors, errors
    finally:
        ctx.close()


def test_the_drawn_page_ends_inside_the_boxs_content_where_the_cap_is_not_reached(live):
    base, browser, ids = live
    ctx = browser.new_context(viewport={"width": 1700, "height": 1500})
    page = ctx.new_page()
    try:
        page.goto(f"{base}/renders/{ids['render']}")
        page.wait_for_selector("#tl-frame")
        page.wait_for_function("document.querySelector('#tl-frame').contentDocument.body")
        wait_for_layout(page)
        edge = page.evaluate(_PAGE_EDGE)
        assert edge["maxHeight"] != "none", edge  # capped, and the page fits inside the cap
        assert edge["drawnBottom"] <= edge["contentHeight"] + 0.01, edge
    finally:
        ctx.close()


def test_a_one_page_resume_in_a_tall_wide_window_is_not_a_tab_stop(live):
    base, browser, ids = live
    ctx = browser.new_context(viewport={"width": 1700, "height": 1500})
    page = ctx.new_page()
    try:
        page.goto(f"{base}/renders/{ids['render']}")
        page.wait_for_selector("#tl-frame")
        page.wait_for_function("document.querySelector('#tl-frame').contentDocument.body")
        wait_for_layout(page)
        box = page.evaluate(_PWRAP)
        assert box["overflowY"] == "auto", box  # capped, and the page fits inside the cap
        assert box["scrollHeight"] <= box["clientHeight"] + 1, box
        assert (box["tabIndex"], box["role"], box["name"]) == (-1, None, None), box
        assert box["pageWidth"] <= box["clientWidth"] + 1, box
    finally:
        ctx.close()


def test_a_swap_updates_in_place_and_never_reloads_the_preview_frame(live):
    ctx, page, errors = _open(live, "light", 1680)
    try:
        page.evaluate("document.querySelector('#tl-frame').contentWindow.__kept = 1")
        page.evaluate("window.__same = 1")
        page.click('#tl-card-m_throughput [data-tl-more]')
        page.click('#tl-card-m_throughput label:has-text("Raised throughput")')
        page.wait_for_selector('#tl-card-m_throughput[data-state="you"]')
        assert page.evaluate("window.__same") == 1
        assert page.evaluate("document.querySelector('#tl-frame').contentWindow.__kept") == 1
        assert "Raised throughput 22%" in page.evaluate(
            "document.querySelector('#tl-frame').contentDocument.body.innerText")
        # The card stays open after the swap.
        assert "is-open" in page.get_attribute("#tl-card-m_throughput", "class")
        page.wait_for_selector(".k-toast")
        page.click(".k-toast__undo")
        page.wait_for_selector('#tl-card-m_throughput[data-state="picked"], '
                               '#tl-card-m_throughput[data-state="first"]')
        assert not errors, errors
    finally:
        ctx.close()


def test_hover_links_a_card_its_printed_line_and_what_the_role_asks_for(live):
    ctx, page, errors = _open(live, "light", 1680)
    try:
        page.hover('.tl-req[data-req="m_throughput"]')
        page.wait_for_function(
            "document.querySelector('#tl-frame').contentDocument"
            ".querySelector('[data-slot=\"m_throughput\"][data-hl]')")
        assert page.get_attribute('#tl-card-m_throughput', "data-hot") is not None
        page.hover("h1")
        page.wait_for_function(
            "!document.querySelector('#tl-frame').contentDocument.querySelector('[data-hl]')")
        assert not errors, errors
    finally:
        ctx.close()


def test_download_asks_first_while_a_line_needs_a_pick(live_needs):
    ctx, page, errors = _open(live_needs, "light", 1280)
    try:
        assert "is-err" in page.get_attribute("#tl-card-m_review", "class")
        page.click('[data-testid="tl-download"]')
        page.wait_for_selector("#tl-gate.is-open, #tl-gate[aria-hidden=\"false\"]")
        text = page.inner_text("#tl-gate")
        assert "1 line still needs your pick." in text
        assert "Kestrel used your first wording there. Download anyway?" in text
        page.click('[data-testid="tl-choose"]')
        page.wait_for_selector('#tl-gate[aria-hidden="true"]', state="attached")
        assert not errors, errors
    finally:
        ctx.close()


def test_the_posting_slide_over_opens_centered_and_closes_on_escape(live):
    ctx, page, errors = _open(live, "light", 1680)
    try:
        page.click('[data-testid="tl-view-posting"]')
        page.wait_for_selector("#tl-post[aria-hidden=\"false\"]")
        wait_for_layout(page)
        box = page.evaluate("""() => { const r = document.querySelector('#tl-post')
            .getBoundingClientRect(); return {tp: r.top, bt: r.bottom, h: innerHeight}; }""")
        assert abs((box["tp"] + box["bt"]) / 2 - box["h"] / 2) < 8
        page.keyboard.press("Escape")
        page.wait_for_selector("#tl-post[aria-hidden=\"true\"]", state="attached")
        assert not errors, errors
    finally:
        ctx.close()


def test_download_is_fetched_so_an_error_never_replaces_the_page(live):
    ctx, page, errors = _open(live, "light", 1680)
    try:
        url = page.url
        page.evaluate("window.__same = 1")
        # The server cannot make the PDF: the person sees a message and stays on this page.
        page.route("**/renders/*/download*", lambda r: r.fulfill(
            status=500, content_type="text/plain", body="No browser to make the PDF."))
        page.click('[data-testid="tl-download"]')
        page.wait_for_selector(".k-toast")
        assert "No browser to make the PDF." in page.inner_text(".k-toast")
        assert page.url == url and page.evaluate("window.__same") == 1
        # The server makes it: the browser saves a file under the suggested name.
        page.unroute("**/renders/*/download*")
        page.route("**/renders/*/download*", lambda r: r.fulfill(
            status=200, content_type="application/pdf", body=b"%PDF-1.4 test"))
        name = page.get_attribute('[data-testid="tl-download"]', "data-name")
        with page.expect_download() as info:
            page.click('[data-testid="tl-download"]')
        assert info.value.suggested_filename == (name or "resume.pdf")
        assert page.url == url and page.evaluate("window.__same") == 1
        assert not errors, errors
    finally:
        ctx.close()


def test_the_page_mounts_unmounts_and_mounts_again_with_one_set_of_everything(live):
    """The page lifecycle (D-UI-210): Tailor unmounted and mounted again in place starts exactly
    what it started on the document load (the wrap's resize observer, the preview frame's own
    hover listeners) and leaves nothing running in between. After it, one press of a card's
    "more" opens it (a doubled listener would open and close it), and a printed line in the
    preview still lights its card; once left, neither answers."""
    ctx, page, errors = _open(live, "light", 1680, probe=True)
    try:
        first = assert_page_remounts_clean(page, "tailor", "tailor.js", settle_ms=600)
        assert first["observers"] == 1 and first["timers"] == 0, first
        card = "#tl-card-m_throughput"
        page.click(f"{card} [data-tl-more]")
        assert "is-open" in page.get_attribute(card, "class")
        line = page.frame_locator("#tl-frame").locator('[data-slot="m_throughput"]').first
        line.hover()
        page.wait_for_function(f"document.querySelector('{card}').hasAttribute('data-hot')")
        page.hover("h1")
        page.wait_for_function(f"!document.querySelector('{card}').hasAttribute('data-hot')")
        page.evaluate("KUI.page.unmount()")
        page.click(f"{card} [data-tl-more]")
        assert "is-open" in page.get_attribute(card, "class")  # nobody answered the press
        line.hover()
        page.wait_for_timeout(200)
        assert not page.evaluate(f"document.querySelector('{card}').hasAttribute('data-hot')")
        assert not errors, errors
    finally:
        ctx.close()


_MID = """() => { const m = document.querySelector('.tl-mid');
  return {position: getComputedStyle(m).position, top: m.getBoundingClientRect().top,
          scrollY: Math.round(scrollY),
          room: document.documentElement.scrollHeight - innerHeight}; }"""


@pytest.mark.parametrize("width", [2000, 1680])
def test_the_preview_column_stays_in_view_in_a_wide_window_while_the_page_scrolls(
        live_long, width):
    ctx, page, errors = _open(live_long, "light", width)
    try:
        first = page.evaluate(_MID)
        assert first["room"] > 1500 and 0 < first["top"] < 700, first
        # Past where the column would have left the window: a sticky column is held at the top.
        page.evaluate("window.scrollTo(0, 1200)")
        page.wait_for_function("window.scrollY >= 1200")
        got = page.evaluate(_MID)
        assert got["position"] == "sticky" and got["scrollY"] >= 1200, got
        assert abs(got["top"]) <= 1, got
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_the_preview_column_scrolls_away_with_the_page_where_it_is_not_sticky(live_long, width):
    ctx, page, errors = _open(live_long, "light", width)
    try:
        before = page.evaluate(_MID)["top"]
        page.evaluate("window.scrollTo(0, 200)")
        page.wait_for_function("window.scrollY >= 200")
        got = page.evaluate(_MID)
        assert got["top"] <= before - 150, (before, got)
        assert not errors, errors
    finally:
        ctx.close()
