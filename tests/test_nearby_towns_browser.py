"""Include nearby towns in a real browser (issue 287, slice 2a): the switch, its help and the place
messages on the Add a job board search sheet and in the source drawer, at phone width (390) and
desktop (1280), light and dark. No overlap, no clipped text, no sideways scroll; the messages
appear and clear as the place and the switch change; the states are checked frame to frame by
waiting on the element, never on a time.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1 (tests/browser.py)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.browser import wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_sources_browser import _overlaps, _page, live  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

UNKNOWN_ZIP = "Kestrel does not know the ZIP code 00000. It searches 00000 as you typed it."
NOT_US = ("Kestrel's place list covers the United States only, so it searches Toronto, ON as "
          "you typed it.")
AMBIGUOUS = ("More than one metro area matches Portland metro. Add the state, such as Portland, "
             "OR. It searches Portland metro as you typed it.")
SHOTS = Path(os.environ.get("KESTREL_SHOT_DIR", "")) if os.environ.get("KESTREL_SHOT_DIR") else None

_BOXES = """(root) => [...document.querySelectorAll(root + ' input:not([type=hidden]), ' + root +
  ' small, ' + root + ' label, ' + root + ' .src-place-note')].filter(e => e.offsetParent)
  .map(e => { const r = e.getBoundingClientRect();
    return {l: r.left, r: r.right, tp: r.top, bt: r.bottom, sw: e.scrollWidth, cw: e.clientWidth,
            tag: e.tagName, t: (e.textContent || '').trim().slice(0, 30)}; })"""


def _open_boards_sheet(page):
    page.get_by_test_id("add-source").click()
    sheet = page.locator("#src-sheet")
    sheet.wait_for(state="visible")
    sheet.get_by_text("Job board search").first.click()
    page.wait_for_selector('#src-sheet[data-kind="boards"].is-open[aria-hidden="false"]')
    wait_for_layout(page)
    return sheet


def _no_collisions(page, root: str, where: str):
    boxes = page.evaluate(_BOXES, root)
    leaves = [b for b in boxes if b["tag"] in ("INPUT", "SMALL")]
    for i, a in enumerate(leaves):
        for b in leaves[i + 1:]:
            assert not _overlaps(a, b), (a, b, where)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True, where
    for b in boxes:
        if b["tag"] == "SMALL":
            assert b["sw"] <= b["cw"] + 1, (b, where)  # help text not clipped


def _shot(page, name: str):
    if SHOTS:
        SHOTS.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SHOTS / f"{name}.png"))


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1280])
def test_the_sheet_switch_help_and_messages(live, theme, width):  # noqa: F811
    ctx, page, errors = _page(live, theme, width)
    try:
        sheet = _open_boards_sheet(page)
        toggle = page.get_by_test_id("nearby-toggle")
        note = page.get_by_test_id("place-note")
        assert toggle.is_visible() and toggle.is_checked()
        assert "Include nearby towns" in sheet.inner_text()
        assert "Search the largest towns around this place too." in sheet.inner_text()
        assert "Kestrel also searches up to four of the biggest towns nearby." in sheet.inner_text()
        assert note.inner_text().strip() == ""
        _no_collisions(page, "#src-sheet", ("start", theme, width))
        _shot(page, f"sheet-start-{theme}-{width}")
        place = page.locator("#sh-place")
        for text, want in (("00000", UNKNOWN_ZIP), ("Toronto, ON", NOT_US),
                           ("Portland metro", AMBIGUOUS)):
            place.fill(text)
            place.blur()
            page.wait_for_function(
                "t => document.querySelector('#sh-place-note').textContent.trim() === t", arg=want)
            wait_for_layout(page)
            _no_collisions(page, "#src-sheet", (text, theme, width))
            _shot(page, f"sheet-{text.split(',')[0].replace(' ', '-')}-{theme}-{width}")
        toggle.click()  # off: the sentence goes
        page.wait_for_function(
            "() => document.querySelector('#sh-place-note').textContent.trim() === ''")
        assert not toggle.is_checked()
        toggle.click()  # back on: it returns for the place still typed
        page.wait_for_function(
            "t => document.querySelector('#sh-place-note').textContent.trim() === t", arg=AMBIGUOUS)
        place.fill("Dallas")
        place.blur()
        page.wait_for_function(
            "() => document.querySelector('#sh-place-note').textContent.trim() === ''")
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1280])
def test_the_drawer_switch_saves_and_fits(live, theme, width):  # noqa: F811
    ctx, page, errors = _page(live, theme, width)
    try:
        row = page.locator('[data-testid="source-row"]').filter(has_text="Remote roles")
        row.locator('[data-testid="source-details"]').click()
        page.wait_for_selector("text=Last 10 checks")
        page.locator('[data-testid="drawer-details"] summary').click()
        toggle = page.get_by_test_id("nearby-toggle")
        toggle.scroll_into_view_if_needed()
        assert toggle.is_visible() and toggle.is_checked()
        wait_for_layout(page)
        _no_collisions(page, '[data-testid="edit-form"]', ("drawer", theme, width))
        _shot(page, f"drawer-{theme}-{width}")
        toggle.click()
        page.get_by_test_id("edit-form").get_by_role("button", name="Save").click()
        page.wait_for_selector("text=Saved.")
        page.locator('[data-testid="drawer-details"] summary').click()
        assert not page.get_by_test_id("nearby-toggle").is_checked()
        assert not errors, errors
    finally:
        ctx.close()
