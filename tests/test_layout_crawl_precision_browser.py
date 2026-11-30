"""Issue #195: the layout crawl's overlap rule (rule 3) reports real collisions and not layout it
cannot tell from one. Each case runs the crawl's own check script
(`tests.test_layout_crawl_browser._CHECK_JS`) on a small invented page via `page.set_content`.

- Text under a fixed or sticky layer (the phone bottom bar over content not yet scrolled up) is
  covered, not overlapping, like text under a modal dialog. Whether the LAST content can scroll
  clear of a fixed bar is a separate question for a scroll-stop rule.
- Overlap is measured on the glyphs (the line box trimmed to the text's own ascent and descent),
  not on the line box: a large number set at line-height 1 over its label touches line boxes by a
  few pixels while the letters are well apart.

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


def _overlaps(browser, css: str, body: str) -> list[dict]:
    ctx = browser.new_context(viewport={"width": 390, "height": 700})
    try:
        page = ctx.new_page()
        page.set_content(_PAGE.format(css=css, body=body))
        return [f for f in page.evaluate(_CHECK_JS) if f["rule"] == "overlapping-text"]
    finally:
        ctx.close()


_FILLER = "".join(f"<p>Line of page text number {i}</p>" for i in range(40))
# A fixed layer placed so its text sits across a line of page text (the filler's lines are 34 px
# apart from 14 px; 308 px lands inside one).
_BAR = (".bar { position: fixed; left: 0; right: 0; top: 308px; height: 40px;"
        " background: #fff; display: flex; gap: 40px; }")


# ------------------------------------------------------------ fixed layer over scrolled content
def test_text_under_a_fixed_bar_is_covered_not_overlapping(browser):
    found = _overlaps(browser, _BAR,
                      _FILLER + '<nav class="bar"><a>Today</a><a>Pipeline</a></nav>')
    assert found == [], found


def test_two_texts_colliding_inside_the_fixed_bar_are_still_reported(browser):
    css = _BAR + ".bar span { position: absolute; left: 12px; top: 0; white-space: nowrap; }"
    found = _overlaps(browser, css, '<nav class="bar"><span>Applications</span>'
                      '<span style="left: 40px">Pipeline</span></nav>')
    assert found, found


def test_two_texts_colliding_in_the_page_are_still_reported(browser):
    css = ".a, .b { position: absolute; top: 40px; white-space: nowrap; } .a { left: 10px; }"
    css += " .b { left: 40px; }"
    found = _overlaps(browser, css, '<div class="a">Overlapping words here</div>'
                      '<div class="b">Covering words</div>')
    assert found, found


# -------------------------------------------------------------------- glyphs, not line boxes
_TILE = (".n { font-size: 34px; line-height: 1; font-weight: 700; display: block; }"
         ".l { font-size: 12px; line-height: 1.1; display: block; margin-top: -4px; }")


def test_a_number_set_tight_over_its_label_is_not_an_overlap(browser):
    """Line boxes touch by a few pixels; the digits and the label's letters do not."""
    found = _overlaps(browser, _TILE, '<div><span class="n">11</span>'
                      '<span class="l">Roles found</span></div>')
    assert found == [], found


def test_letters_that_really_collide_are_reported(browser):
    css = _TILE.replace("margin-top: -4px", "margin-top: -22px")
    found = _overlaps(browser, css, '<div><span class="n">11 roles</span>'
                      '<span class="l">Roles found today</span></div>')
    assert found, found


# --------------------------------------------------------- review round 1 (Codex, #195)
def test_two_fixed_controls_colliding_with_each_other_are_reported(browser):
    css = (".f { position: fixed; top: 100px; white-space: nowrap; background: #fff; }"
           " .f1 { left: 10px; } .f2 { left: 40px; }")
    found = _overlaps(browser, css, '<button class="f f1">Save these changes</button>'
                      '<button class="f f2">Discard everything</button>')
    assert found, found


def test_uppercase_painted_text_is_measured_as_painted(browser):
    """Lowercase source painted uppercase: x-height letters become cap-height ones."""
    css = (".a, .b { position: absolute; left: 10px; font: 700 20px/1 sans-serif;"
           " text-transform: uppercase; white-space: nowrap; }"
           " .a { top: 40px; } .b { top: 50px; }")
    found = _overlaps(browser, css,
                      '<div class="a">xxxxxxxxxx</div><div class="b">xxxxxxxxxx</div>')
    assert found, found
