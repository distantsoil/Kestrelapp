"""Every document preview can be read to its last line, at every window width.

A preview is a true-size page in a frame, scaled to the room it has. Wherever the room is shorter
than the document, the person must be able to get to the rest: by scrolling the page, or by
scrolling the box the preview sits in. A box that cuts the document off and cannot be scrolled
hides part of a resume with no way to reach it (the Tailor preview did that in a wide window).

One check for every screen, with no selector of its own: it takes each visible preview frame,
finds the last line of text in it, scrolls only what a person can scroll (boxes whose overflow is
auto or scroll, and the page), and then asks whether that line is inside every box around it and
inside the window. The widths come from the stylesheets themselves, one step either side of each
breakpoint they declare, plus the fixed sizes other layout tests use.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest

from tests import tailor_seed
from tests.browser import launch_sync
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.preview_reach import (
    FIXED_WIDTHS,
    REACH_JS,
    SETTLED_JS,
    breakpoints,
    wheel_to_the_last_line,
    widths_for,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

HEIGHT = 900


def _serve(long: bool):
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    ids = tailor_seed.seed_long() if long else tailor_seed.seed()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, ids
        browser.close()


@pytest.fixture(params=["long", "one-page"])
def live(request):
    yield from _serve(request.param == "long")


@pytest.fixture
def live_long():
    """The resume grown well past one page: taller than every box it is shown in."""
    yield from _serve(True)


@pytest.fixture
def live_one_page():
    """The short sample resume, which fits on one Letter page."""
    yield from _serve(False)


# True once the frame the selector names has a loaded document with text in it. Safe to ask
# while the frame is still loading: a frame with no body yet is "not yet", never an error.
_HAS_TEXT = """sel => { const f = document.querySelector(sel), d = f && f.contentDocument;
  return !!(d && d.body && d.body.innerText.trim()); }"""


def _open_tailor(page, base, ids) -> None:
    page.goto(f"{base}/renders/{ids['render']}")
    page.wait_for_function(_HAS_TEXT, arg="#tl-frame")


def _enlarge_tailor(page) -> None:
    page.click("[data-tl-enlarge]")
    page.wait_for_selector("#tl-zoom.is-open iframe")
    page.wait_for_function(_HAS_TEXT, arg="#tl-zoom.is-open iframe")


def _open_profile(page, base, ids) -> None:
    page.goto(f"{base}/documents?master_id={ids['master']}")
    page.wait_for_selector("#preview [data-pf-page][data-pf-pages] iframe")
    page.wait_for_function(_HAS_TEXT, arg="#preview iframe")


def _enlarge_profile(page) -> None:
    page.click("[data-pf-enlarge]")
    page.wait_for_selector("#pf-enlarge.is-open [data-pf-page][data-pf-pages] iframe")
    page.wait_for_function(_HAS_TEXT, arg="#pf-enlarge.is-open iframe")


def _open_role(page, base, ids) -> None:
    page.goto(f"{base}/opportunities/{ids['opp']}")
    page.wait_for_selector("#rl-body")


def _open_role_document(page) -> None:
    page.get_by_test_id("doc-open").first.click()
    page.wait_for_selector("#rl-preview.is-open iframe")
    page.wait_for_function(_HAS_TEXT, arg="#rl-preview.is-open iframe")


# name -> (the page, the dialog to open on it at each width or None for a preview on the page
# itself, the stylesheets whose breakpoints set the widths)
SCREENS = {
    "tailor": (_open_tailor, None, ("tailor.css",)),
    "tailor-enlarged": (_open_tailor, _enlarge_tailor, ("tailor.css",)),
    "profile-documents": (_open_profile, None, ("profile.css",)),
    "profile-documents-enlarged": (_open_profile, _enlarge_profile, ("profile.css",)),
    "role-document": (_open_role, _open_role_document, ("role.css",)),
}


def _settle(page) -> None:
    page.evaluate(SETTLED_JS)


def measure(page, width: int, dialog=None) -> list[dict]:
    """Resize the window, let the preview refit, and run the one reachability check. A dialog
    is closed first and opened again at the new width, the way a person meets it."""
    if dialog is not None and page.locator(".k-modal.is-open").count():
        page.keyboard.press("Escape")
        page.wait_for_function("!document.querySelector('.k-modal.is-open')")
    page.set_viewport_size({"width": width, "height": HEIGHT})
    _settle(page)
    if dialog is not None:
        dialog(page)
        _settle(page)
    return page.evaluate(REACH_JS)


def walk(live, screen: str, theme: str, widths) -> list[dict]:
    """Open one screen and measure every preview frame on it at each width."""
    base, browser, ids = live
    opener, dialog, _sheets = SCREENS[screen]
    ctx = browser.new_context(viewport={"width": widths[0], "height": HEIGHT},
                              color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    rows: list[dict] = []
    try:
        opener(page, base, ids)
        for width in widths:
            found = measure(page, width, dialog)
            rows += [dict(row, screen=screen, theme=theme, width=width) for row in found]
            if not found:
                rows.append({"screen": screen, "theme": theme, "width": width, "frame": "",
                             "reachable": False, "cut": "no preview frame is shown"})
    finally:
        ctx.close()
    assert not errors, errors
    return rows


def test_the_widths_come_from_the_stylesheets():
    assert {1150, 1550, 1551} <= set(breakpoints("tailor.css"))
    widths = widths_for("tailor.css")
    assert {390, 1149, 1150, 1151, 1280, 1549, 1550, 1551, 1552, 1680, 2000} <= set(widths)
    assert {1099, 1100, 1101, 1499, 1500, 1501} <= set(widths_for("profile.css"))


def _cut_lines(rows) -> list[str]:
    return [f"{r['screen']} {r['theme']} {r['width']}px: {r['frame']} is cut off by {r['cut']}"
            for r in rows if not r["reachable"]]


@pytest.mark.parametrize("screen", list(SCREENS))
def test_the_last_line_of_a_long_preview_can_be_reached_at_every_width(live_long, screen):
    widths = widths_for(*SCREENS[screen][2])
    rows = walk(live_long, screen, "light", widths)
    rows += walk(live_long, screen, "dark", [w for w in widths if w in FIXED_WIDTHS])
    assert len({(r["theme"], r["width"]) for r in rows}) == len(widths) + len(FIXED_WIDTHS)
    # The document must be taller than the smallest room it is shown in, at every width: one
    # that fits is in view without any scrolling and would prove nothing.
    fits = [f"{r['screen']} {r['theme']} {r['width']}px: the document is {r['docHeight']}px "
            f"tall in a room of {r['roomHeight']}px, so nothing needs scrolling"
            for r in rows if r["frame"] and not r["docHeight"] > r["roomHeight"]]
    assert fits == [], "\n".join(fits)
    cut = _cut_lines(rows)
    assert cut == [], "\n".join(cut)


@pytest.mark.parametrize("screen", list(SCREENS))
def test_a_one_page_preview_can_be_reached_at_every_width_too(live_one_page, screen):
    """The control: a document that often fits its room. It shows the check does not depend on
    a long document to pass, and it is NOT the proof that scrolling works; the long one is."""
    widths = widths_for(*SCREENS[screen][2])
    rows = walk(live_one_page, screen, "light", widths)
    rows += walk(live_one_page, screen, "dark", [w for w in widths if w in FIXED_WIDTHS])
    assert len({(r["theme"], r["width"]) for r in rows}) == len(widths) + len(FIXED_WIDTHS)
    cut = _cut_lines(rows)
    assert cut == [], "\n".join(cut)


@pytest.mark.parametrize("screen", list(SCREENS))
def test_a_mouse_wheel_reaches_the_last_line_at_the_narrowest_and_widest_width(
        live_long, screen):
    """The same journey with a real wheel over the preview, which moves only what a person can
    scroll: the narrowest and the widest window, light and dark."""
    base, browser, ids = live_long
    opener, dialog, sheets = SCREENS[screen]
    widths = widths_for(*sheets)
    seen = []
    for theme in ("light", "dark"):
        ctx = browser.new_context(viewport={"width": widths[0], "height": HEIGHT},
                                  color_scheme=theme)
        page = ctx.new_page()
        try:
            opener(page, base, ids)
            for width in (widths[0], widths[-1]):
                rows = measure(page, width, dialog)
                look = wheel_to_the_last_line(page)
                seen.append({"theme": theme, "width": width, "rows": rows, **look})
        finally:
            ctx.close()
    assert [(s["theme"], s["width"]) for s in seen] == [
        ("light", 390), ("light", 2000), ("dark", 390), ("dark", 2000)]
    # Each time the document was taller than its room, so the wheel had work to do.
    assert all(r["docHeight"] > r["roomHeight"] for s in seen for r in s["rows"]), seen
    assert all(s["turns"] >= 1 for s in seen), seen
    stuck = [f"{screen} {s['theme']} {s['width']}px: after {s['turns']} wheel turns the last "
             f"line is still cut off by {s['cut']}" for s in seen if not s["visible"]]
    assert stuck == [], "\n".join(stuck)


def test_the_long_sample_runs_past_one_page_and_the_short_one_does_not(live, request):
    long = "long" in request.node.callspec.id
    base, browser, ids = live
    ctx = browser.new_context(viewport={"width": 1680, "height": HEIGHT})
    page = ctx.new_page()
    try:
        _open_profile(page, base, ids)
        _settle(page)
        # The Profile preview counts its own Letter pages; it counts again once fonts load.
        page.wait_for_function(
            "want => (+document.querySelector('#preview [data-pf-page]')"
            ".getAttribute('data-pf-pages') > 1) === want", arg=long)
        pages = int(page.get_attribute("#preview [data-pf-page]", "data-pf-pages"))
        text = page.locator("#preview iframe").evaluate("f => f.contentDocument.body.innerText")
        rows = page.evaluate(REACH_JS)
    finally:
        ctx.close()
    assert (pages > 1) is long, pages
    assert (tailor_seed.LAST_LINE in text) is long
    assert len(rows) == 1 and rows[0]["frame"].startswith("iframe"), rows
    assert text.strip().endswith(rows[0]["text"])
