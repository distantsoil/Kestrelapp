"""Red cases for the layout crawl's escape hatches (issue #211). Each case runs the crawl's own
check script (`tests.test_layout_crawl_browser._CHECK_JS`) on a small invented page set with
`page.set_content`, no server and no seed, and asserts the crawl reports the defect. A hatch that
hid the defect turns its case red, so every hatch is shown able to fail.

Only hatch 1 exists on main today: rule 2 (clipped text) skipped every element inside an
overflow-x auto or scroll container. The other hatches #211 lists belong to the extended crawl of
issue #195, which has not merged; their cases join this file with it (DECISIONS D-UI-914).

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest

from tests.browser import launch_sync
from tests.test_layout_crawl_browser import _CHECK_JS

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
body {{ margin: 0; font: 14px/1.4 sans-serif; }}
{css}
</style></head><body>{body}</body></html>"""


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = launch_sync(p)
        yield b
        b.close()


def _found(browser, css: str, body: str, width: int = 420) -> list[dict]:
    ctx = browser.new_context(viewport={"width": width, "height": 700})
    try:
        page = ctx.new_page()
        page.set_content(_PAGE.format(css=css, body=body))
        return page.evaluate(_CHECK_JS)
    finally:
        ctx.close()


def _rules(found: list[dict]) -> list[str]:
    return [f["rule"] for f in found]


# ------------------------------------------------------------------- hatch 1: rule 2 scrollable
_SCROLL_BOX = ".scroller { overflow: auto; max-height: 200px; width: 300px; }"
_ELLIPSIS = ".t { width: 120px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }"
_LONG = "A long release note title that cannot fit in its line"


def test_hatch1_ellipsized_text_inside_a_scrolling_box_is_reported(browser):
    """#211 item 1: an ellipsized line (like .sf-t in .sf-body) inside an overflow:auto box."""
    found = _found(browser, _SCROLL_BOX + _ELLIPSIS,
                   f'<div class="scroller"><div class="t">{_LONG}</div></div>')
    assert "clipped-text" in _rules(found), found


def test_hatch1_hidden_overflow_inside_a_scrolling_box_is_reported(browser):
    css = _SCROLL_BOX + ".t { width: 120px; white-space: nowrap; overflow: hidden; }"
    found = _found(browser, css, f'<div class="scroller"><div class="t">{_LONG}</div></div>')
    assert "clipped-text" in _rules(found), found


def test_hatch1_text_that_scrolls_with_its_box_is_not_clipped(browser):
    """The other side: a long line that the scrolling box lets the reader scroll to is reachable,
    so it is not clipped text (and a wide box inside it is not page overflow, rule 1)."""
    css = ".scroller { overflow-x: auto; width: 200px; } .t { white-space: nowrap; }"
    found = _found(browser, css, f'<div class="scroller"><div class="t">{_LONG}</div></div>')
    assert found == [], found


def test_hatch1_clipped_text_outside_any_scrolling_box_is_reported(browser):
    """The baseline the hatch never touched: the same line, no scrolling ancestor."""
    found = _found(browser, _ELLIPSIS, f'<div class="t">{_LONG}</div>')
    assert "clipped-text" in _rules(found), found


# ------------------------------------------------ review round 1 (Codex): one rule never starves
def test_many_clipped_lines_never_starve_the_overlap_rule(browser):
    """Rule 3 had a cap on the shared findings list: forty clipped lines (rule 2) used it up and a
    visible overlap went unreported. Each rule has its own budget."""
    lines = "".join(f'<div class="t">{_LONG} {i}</div>' for i in range(40))
    css = _SCROLL_BOX + _ELLIPSIS + (
        ".a, .b { position: absolute; top: 260px; left: 10px; white-space: nowrap; }"
        ".b { left: 30px; }")
    found = _found(browser, css, f'<div class="scroller">{lines}</div>'
                   '<div class="a">Overlapping words here</div><div class="b">Covering words</div>')
    assert _rules(found).count("clipped-text") == 40, _rules(found)
    assert "overlapping-text" in _rules(found), _rules(found)
