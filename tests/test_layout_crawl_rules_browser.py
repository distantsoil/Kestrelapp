"""The layout crawl's page-wide rules (issue #195, the hatches #211 lists): each case runs the
crawl's own script (`tests.test_layout_crawl_browser._CRAWL_JS`) on a small invented page via
`page.set_content` and asserts the crawl reports the defect, and that the look-alike which is not
a defect stays quiet. A case whose mechanism is switched off (one scroll stop, say) shows the
hatch it closes.

- R1 scroll stops: every check runs at stops down the page; reaching MAX_STEPS is a finding.
- Budgets: each rule stops at CAP findings with a "cap reached" finding, and never starves
  another rule.
- Rule 4 covered text: a line in view at some stop but under something at every stop (a fixed
  control over the last content, an overlay that ignores the pointer, a settled cue).
- Rule 6: a live message shown while a modal dialog is open is above its backdrop.
- Rule 7: a focused field is wholly in the window and not under anything.
- Rule 8: a control is not cut away by a box that clips it.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest

from tests.browser import launch_sync
from tests.test_layout_crawl_browser import _CRAWL_JS, CAP, MAX_STEPS, _dialog_reach

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

_PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
body {{ margin: 0; font: 14px/1.4 sans-serif; }}
p {{ margin: 0; padding: 8px 0; }}
{css}
</style></head><body>{body}</body></html>"""


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = launch_sync(p)
        yield b
        b.close()


def _crawl(browser, css: str, body: str, *, steps: int = MAX_STEPS, script: str = "",
           height: int = 600) -> list[dict]:
    ctx = browser.new_context(viewport={"width": 390, "height": height})
    try:
        page = ctx.new_page()
        page.set_content(_PAGE.format(css=css, body=body))
        if script:
            page.evaluate(script)
        return page.evaluate(_CRAWL_JS, {"maxSteps": steps})
    finally:
        ctx.close()


def _rules(found: list[dict]) -> list[str]:
    return [f["rule"] for f in found]


def _filler(n: int, word: str = "Line") -> str:
    return "".join(f"<p>{word} of page text number {i}</p>" for i in range(n))


# ------------------------------------------------------------------------- R1: scroll stops
_COLLIDE = ('<div style="position: relative; height: 40px">'
            '<span style="position: absolute; left: 10px; white-space: nowrap">'
            'Overlapping words</span>'
            '<span style="position: absolute; left: 40px; white-space: nowrap">'
            'Covering words</span>'
            '</div>')


def test_r1_an_overlap_three_screens_down_is_reported(browser):
    body = _filler(60) + _COLLIDE + _filler(5)
    assert "overlapping-text" in _rules(_crawl(browser, "", body))
    # The hatch it closes: checking the first view only never sees it (#211 hatch 8).
    assert "overlapping-text" not in _rules(_crawl(browser, "", body, steps=1))


def test_r1_a_page_longer_than_the_stops_says_so(browser):
    found = _crawl(browser, "", _filler(300), steps=3)
    assert "scroll-cap-reached" in _rules(found), found


def test_r1_the_crawl_leaves_the_page_at_the_top(browser):
    ctx = browser.new_context(viewport={"width": 390, "height": 600})
    try:
        page = ctx.new_page()
        page.set_content(_PAGE.format(css="", body=_filler(80)))
        page.evaluate(_CRAWL_JS, {"maxSteps": MAX_STEPS})
        assert page.evaluate("document.scrollingElement.scrollTop") == 0
    finally:
        ctx.close()


# ------------------------------------------------------------------------------ budgets
def test_every_rule_has_its_own_budget_and_says_when_it_is_reached(browser):
    stacked = "".join(
        f'<div id="s{i}" style="position: relative; height: 18px"><span style="position: absolute; '
        f'left: 10px; white-space: nowrap">Stacked words {i}</span><span style="position: '
        f'absolute; left: 30px; white-space: nowrap">Other words {i}</span></div>'
        for i in range(CAP + 10))
    cut = "".join(f'<div class="t" id="c{i}">A long line of text that cannot fit {i}</div>'
                  for i in range(CAP + 10))
    css = ".t { width: 80px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }"
    found = _crawl(browser, css, stacked + cut, height=4000)
    rules = _rules(found)
    assert rules.count("overlapping-text") == CAP, rules.count("overlapping-text")
    assert rules.count("clipped-text") == CAP, rules.count("clipped-text")
    capped = {f["selector"] for f in found if f["rule"] == "cap-reached"}
    assert {"overlapping-text", "clipped-text"} <= capped, capped


# ----------------------------------------------------------------- rule 4: covered text
_BOTTOM_BAR = (".bar {{ position: fixed; left: 0; bottom: 0; width: {w}px; height: 60px; "
               "background: #fff; {extra} }}")


def test_rule4_a_narrow_fixed_footer_over_the_last_content_is_reported(browser):
    """#211 hatch 4: a 150 px fixed bottom control that covers the last line of the page."""
    css = _BOTTOM_BAR.format(w=150, extra="")
    body = _filler(40) + "<p>The very last words</p><div class='bar'></div>"
    found = _crawl(browser, css, body)
    assert any(f["rule"] == "covered-text" and "last words" in f["detail"] for f in found), found


def test_rule4_content_that_scrolls_clear_of_a_fixed_bar_is_not_covered(browser):
    css = _BOTTOM_BAR.format(w=390, extra="") + " body { padding-bottom: 70px; }"
    body = _filler(40) + "<p>The very last words</p><div class='bar'></div>"
    found = _crawl(browser, css, body)
    assert "covered-text" not in _rules(found), found


def test_rule4_an_overlay_that_ignores_the_pointer_still_covers(browser):
    """#211 hatch 3: an opaque overlay with pointer-events: none over a line on a short page."""
    css = (".veil { position: fixed; left: 0; right: 0; top: 0; height: 120px; background: #fff;"
           " pointer-events: none; }")
    body = "<p>Words under the veil</p><p>More words</p><div class='veil'></div>"
    found = _crawl(browser, css, body)
    assert any(f["rule"] == "covered-text" and "under the veil" in f["detail"]
               for f in found), found


def test_rule4_a_settled_cue_over_the_last_line_is_reported(browser):
    """#211 hatch 5: a scroll cue that settled over text the person can never scroll clear."""
    css = (".cue { position: fixed; left: 0; bottom: 0; width: 220px; height: 44px; "
           "background: #eee; border-radius: 22px; }")
    body = _filler(30) + "<p>Final line of the page</p><div class='cue'></div>"
    found = _crawl(browser, css, body)
    assert any(f["rule"] == "covered-text" and "Final line" in f["detail"]
               for f in found), found


# ------------------------------------------------------------- rule 6: live message vs modal
_DIALOG = "<dialog id='d'><p>Inside the dialog</p></dialog>"
_TOAST = ("<div role='status' style='position: fixed; bottom: 20px; left: 20px; "
          "background: #333; color: #fff; padding: 8px'>Saved your changes</div>")


def test_rule6_a_toast_under_an_open_dialog_is_reported(browser):
    """#211 hatch 2: a toast raised while a dialog is open sits under the backdrop."""
    found = _crawl(browser, "", _filler(3) + _DIALOG + _TOAST,
                   script="document.getElementById('d').showModal()")
    assert "live-message-under-modal" in _rules(found), found


def test_rule6_a_toast_inside_the_open_dialog_is_fine(browser):
    dialog = "<dialog id='d'><p>Inside the dialog</p>" + _TOAST + "</dialog>"
    found = _crawl(browser, "", _filler(3) + dialog,
                   script="document.getElementById('d').showModal()")
    assert "live-message-under-modal" not in _rules(found), found


# -------------------------------------------------------------- rule 7: focused field
def test_rule7_a_focused_field_under_a_fixed_bar_is_reported(browser):
    """#211 hatch 6: the last field sits under a fixed bottom bar when focused."""
    css = _BOTTOM_BAR.format(w=390, extra="")
    body = _filler(40) + "<input aria-label='Note' style='display:block; width: 200px'>"
    found = _crawl(browser, css, body + "<div class='bar'></div>")
    assert "focused-field-hidden" in _rules(found), found


def test_rule7_a_field_with_room_above_the_bar_is_fine(browser):
    css = _BOTTOM_BAR.format(w=390, extra="") + " body { padding-bottom: 80px; }"
    body = _filler(40) + "<input aria-label='Note' style='display:block; width: 200px'>"
    found = _crawl(browser, css, body + "<div class='bar'></div>")
    assert "focused-field-hidden" not in _rules(found), found


# ------------------------------------------------------------- rule 8: clipped control
_CLIP_BOX = ".box { position: relative; width: 200px; height: 60px; overflow: hidden; }"


def test_rule8_a_control_cut_away_by_its_box_is_reported(browser):
    """#211 hatch 9: a button pushed out of a box that clips it."""
    body = ("<div class='box'><button style='position: absolute; left: 180px; top: 10px; "
            "width: 120px'>Save changes</button></div>")
    assert "clipped-control" in _rules(_crawl(browser, _CLIP_BOX, body))


def test_rule8_a_drawer_parked_by_a_transform_is_not_cut(browser):
    body = ("<div class='box'><div style='transform: translateX(-300px)'>"
            "<button>Close panel</button></div></div>")
    assert "clipped-control" not in _rules(_crawl(browser, _CLIP_BOX, body))


def test_rule8_a_collapsed_fold_is_not_cut(browser):
    css = ".fold { display: grid; grid-template-rows: 0fr; } .fold > div { overflow: clip; }"
    body = "<div class='fold'><div><button>Hidden action</button></div></div>"
    assert "clipped-control" not in _rules(_crawl(browser, css, body))


def test_rule8_a_control_in_a_scrolling_box_is_reachable(browser):
    css = ".sc { width: 200px; overflow-x: auto; white-space: nowrap; }"
    body = ("<div class='sc'><span style='display:inline-block; width: 300px'></span>"
            "<button>Far</button></div>")
    assert "clipped-control" not in _rules(_crawl(browser, css, body))


# ------------------------------------------------- precision: line-clamp and scrollers (#195)
_CLAMP = (".card { width: 240px; } .clamp { display: -webkit-box; -webkit-line-clamp: 2;"
          " -webkit-box-orient: vertical; overflow: hidden; margin: 0; }"
          ".meta { display: block; }")
_LONG = " ".join(["A sentence that runs on well past two lines of this narrow card."] * 4)


def test_lines_past_a_line_clamp_overlap_nothing_and_cover_nothing(browser):
    found = _crawl(browser, _CLAMP, f'<div class="card"><p class="clamp">{_LONG}</p>'
                   '<span class="meta">influence without authority</span>'
                   '<span class="meta">Used in 4 roles</span></div>')
    rules = _rules(found)
    assert "overlapping-text" not in rules and "covered-text" not in rules, found


def test_a_real_collision_next_to_a_clamped_card_is_still_reported(browser):
    body = (f'<div class="card"><p class="clamp">{_LONG}</p></div>' + _COLLIDE)
    assert "overlapping-text" in _rules(_crawl(browser, _CLAMP, body))


def test_rule8_a_control_in_a_scroller_inside_a_clipping_box_is_reachable(browser):
    css = (".main { overflow: hidden; width: 300px; } .tabs { overflow-x: auto; white-space:"
           " nowrap; } .tabs a { display: inline-block; width: 120px; }")
    body = ("<div class='main'><nav class='tabs'><a href='#a'>Evaluation</a><a href='#b'>Posting"
            "</a><a href='#c'>Organization</a><a href='#d'>History</a></nav></div>")
    assert "clipped-control" not in _rules(_crawl(browser, css, body))


def test_rule8_padding_past_a_clipping_edge_with_its_text_inside_is_not_cut(browser):
    """#195: a link in the scene band at 390 whose padding runs past the band's bottom edge
    while its words are inside."""
    css = (".band { overflow: hidden; height: 40px; width: 300px; }"
           " .band a { display: inline-block; padding: 6px 4px 120px; }")
    assert "clipped-control" not in _rules(_crawl(
        browser, css, "<div class='band'><a href='#f'>2 need a follow-up</a></div>"))


def test_rule8_words_cut_by_a_clipping_edge_are_still_reported(browser):
    css = (".band { overflow: hidden; height: 20px; width: 300px; position: relative; }"
           " .band a { position: absolute; top: 14px; display: inline-block; padding: 2px; }")
    assert "clipped-control" in _rules(_crawl(
        browser, css, "<div class='band'><a href='#f'>2 need a follow-up</a></div>"))


# ---------------------------------------------------- review round 1 (Codex, w4-ui6)
def test_a_partly_painted_label_that_overlaps_is_still_reported(browser):
    """A label half cut by its box still paints its other half over its neighbour."""
    css = (".box { position: absolute; top: 20px; left: 0; width: 150px; height: 26px;"
           " overflow: hidden; } .lab { position: absolute; top: 4px; left: 60px;"
           " white-space: nowrap; font-size: 16px; } .other { position: absolute; top: 24px;"
           " left: 70px; white-space: nowrap; font-size: 16px; }")
    body = ("<div class='box'><span class='lab'>A long label that runs on past the box</span>"
            "</div><span class='other'>Neighbour words here</span>")
    assert "overlapping-text" in _rules(_crawl(browser, css, body))


def test_two_equal_lines_where_only_one_is_covered_report_the_covered_one(browser):
    css = (".veil { position: fixed; left: 0; right: 0; top: 0; height: 40px;"
           " background: #fff; } p { margin: 0; padding: 14px 0; }")
    body = "<p>Same words</p><p>Same words</p><div class='veil'></div>"
    found = _crawl(browser, css, body)
    assert "covered-text" in _rules(found), found


def test_fields_past_the_check_limit_are_never_silent(browser):
    body = "".join(f"<input aria-label='F{i}' id='f{i}'>" for i in range(35))
    found = _crawl(browser, "input { display: block; margin: 4px; }", body)
    assert any(f["rule"] == "cap-reached" and f["selector"] == "focused-field-hidden"
               for f in found), found


def test_rule8_a_horizontal_scroller_does_not_save_a_control_cut_off_vertically(browser):
    css = (".outer { overflow: hidden; height: 43px; } .sc { overflow-x: auto; height: 120px;"
           " white-space: nowrap; } .sc span { display: inline-block; width: 600px; }"
           " .sc button { margin-top: 70px; }")
    body = ("<div class='outer'><div class='sc'><span></span><button>Far away</button></div>"
            "</div>")
    assert "clipped-control" in _rules(_crawl(browser, css, body))


# ------------------------------------------- review round 2 (Codex, w4-ui6; owner item 75)
_TRACK = (".clip {{ overflow: hidden; width: {clip}px; }} .sc {{ overflow-x: auto; width: 400px;"
          " white-space: nowrap; }} .sc span {{ display: inline-block; width: {lead}px; }}"
          " .sc button {{ width: 80px; }} .sc i {{ display: inline-block; width: 300px; }}")


def test_rule8_a_control_reachable_only_by_scrolling_is_not_cut(browser):
    """The scroller shows 0 to 400; the button starts at 600, so it is cut now, but scrolling the
    scroller brings it into view."""
    css = _TRACK.format(clip=400, lead=600)
    body = "<div class='clip'><div class='sc'><span></span><button>Tail</button><i></i></div></div>"
    found = _crawl(browser, css, body)
    assert "clipped-control" not in _rules(found), found


def test_rule8_a_control_behind_an_outer_clip_that_no_scroll_reaches_is_cut(browser):
    """An outer box cuts the row off at 65 px; the button sits at 120 to 200 in a row that cannot
    scroll (no overflow past its own width), so nothing brings it into view."""
    css = (".clip { overflow: hidden; width: 65px; } .row { width: 400px; white-space: nowrap; }"
           " .row span { display: inline-block; width: 120px; } .row button { width: 80px; }")
    body = "<div class='clip'><div class='row'><span></span><button>Tail</button></div></div>"
    found = _crawl(browser, css, body)
    assert "clipped-control" in _rules(found), found


def test_rule8_measuring_reachability_leaves_every_scroll_where_it_was(browser):
    css = _TRACK.format(clip=400, lead=600)
    ctx = browser.new_context(viewport={"width": 390, "height": 600})
    try:
        page = ctx.new_page()
        page.set_content(_PAGE.format(css=css, body="<div class='clip'><div class='sc'>"
                                      "<span></span><button>Tail</button><i></i></div></div>"))
        page.evaluate(_CRAWL_JS, {"maxSteps": MAX_STEPS})
        assert page.evaluate("document.querySelector('.sc').scrollLeft") == 0
        assert page.evaluate("document.scrollingElement.scrollTop") == 0
    finally:
        ctx.close()


# Codex's two fixtures (round 2), as sent: a flex scroller x 0..200 (scrollWidth 500, so it
# scrolls 0..300) with the button at 420..500 in its content, inside an outer clip box.
_CODEX_CSS = (".outer { overflow: clip; height: 40px; } .sc { display: flex; overflow-x: auto;"
              " width: 200px; height: 40px; } .spacer { flex: 0 0 420px; }"
              " button { flex: 0 0 80px; height: 23px; }")
_CODEX_BODY = ("<div class='outer'><div class='sc'><span class='spacer'></span>"
               "<button id='tail'>Open</button></div></div>")


def test_rule8_codex_left_a_clip_the_scroll_range_never_reaches_is_cut(browser):
    """Clip x 0..65. Scrolling moves the button from 420..500 at most to 120..200 (scrollLeft
    300), so no offset puts any of it inside 0..65: it is unreachable and is reported."""
    found = _crawl(browser, _CODEX_CSS + " .outer { width: 65px; }", _CODEX_BODY)
    assert "clipped-control" in _rules(found), found


def test_rule8_codex_right_a_control_visible_at_the_end_of_the_scroll_is_not_cut(browser):
    """Clip x 100..200. At scrollLeft 300 the button sits at 120..200, inside the clip."""
    css = _CODEX_CSS + " .outer { margin-left: 100px; width: 100px; } .sc { margin-left: -100px; }"
    found = _crawl(browser, css, _CODEX_BODY)
    assert "clipped-control" not in _rules(found), found


def test_rule8_a_control_a_snapping_scroller_shows_at_its_column_start_is_reachable(browser):
    """#195, the Applications board at 390: columns 228 px wide snap to their start in a 342 px
    box. A "nearest" scroll to the second column's right-hand button lands between snap points
    and snaps back to the first column; a swipe to the second column shows the button whole."""
    css = (".board { display: grid; grid-template-columns: repeat(4, minmax(228px, 1fr));"
           " gap: 12px; width: 342px; margin-left: 24px; overflow-x: auto; padding-bottom: 6px;"
           " align-items: start; scroll-snap-type: x proximity;"
           " overscroll-behavior-x: contain; }"
           " .col { scroll-snap-align: start; padding: 12px 10px 10px; min-width: 0; }"
           " .card { display: flex; gap: 9px; } .card b { flex: 1; } .card button { width: 26px;"
           " height: 26px; }")
    body = ("<div class='board'>" + "".join(
        f"<section class='col'><div class='card'><b>Role {i}</b>"
        f"<button aria-label='More {i}'>x</button></div></section>"
        for i in range(4)) + "</div>")
    found = _crawl(browser, css, body)
    assert "clipped-control" not in _rules(found), found


# ------------------------------------------------------------- issue 300: blind spots
_MIXED = (".sc { width: 200px; height: 43px; overflow-x: auto; overflow-y: hidden;"
          " white-space: nowrap; } .sc span { display: inline-block; width: 600px; }")


def test_rule8_a_mixed_axis_scroller_does_not_save_a_control_cut_off_vertically(browser):
    css = _MIXED + " .sc button { margin-top: 30px; height: 40px; }"
    body = "<div class='sc'><span></span><button>Far away</button></div>"
    found = _crawl(browser, css, body)
    assert "clipped-control" in _rules(found), found


@pytest.mark.parametrize("top", [20, 60], ids=["partly-cut", "focus-scrolls-to-it"])
def test_rule7_a_text_box_cut_off_in_a_mixed_axis_scroller_is_reported(browser, top):
    css = _MIXED + f" .sc textarea {{ margin-top: {top}px; height: 90px; vertical-align: top; }}"
    body = "<div class='sc'><textarea aria-label='Notes'></textarea><span></span></div>"
    found = _crawl(browser, css, body)
    assert "focused-field-hidden" in _rules(found), found


_HEADER = (".head {{ position: sticky; top: 0; z-index: {z}; background: #fff; height: 40px; }}"
           " .dlg {{ position: relative; z-index: 1; margin-top: -48px; height: 80px;"
           " background: #eee; }}")
_STACK = ("<div class='head'>Header words here</div>"
          "<div class='dlg' role='dialog' aria-modal='true'><p>Dialog words here</p></div>")


def test_rule3_a_sticky_header_over_a_mis_stacked_modal_is_reported(browser):
    found = _crawl(browser, _HEADER.format(z=5), _STACK)
    assert "overlapping-text" in _rules(found), found


def test_rule3_a_modal_above_a_sticky_header_is_fine(browser):
    found = _crawl(browser, _HEADER.format(z=0), _STACK)
    assert "overlapping-text" not in _rules(found), found


def test_rule4_text_under_the_scroll_cue_of_its_own_box_is_reported(browser):
    """#300 spot 3 is in the unmerged crawl branch's retry; this holds main to not excusing it."""
    css = (".step { position: relative; width: 300px; } .sc { height: 120px; overflow-y: auto; }"
           " .cue { position: absolute; left: 0; bottom: 0; width: 200px; height: 50px;"
           " background: #eee; }")
    lines = "".join(f"<p>Setup step words {i}</p>" for i in range(12))
    body = f"<div class='step'><div class='sc'>{lines}</div><div class='cue'></div></div>"
    found = _crawl(browser, css, body)
    assert "covered-text" in _rules(found), found


# The dialog rule (issue 309): the collapsed "pill" of issue 306, where the body is a sliver.
_PILL = """<style>body { margin: 0; } dialog { padding: 0; } .body { overflow: auto; %s }
  label { display: block; height: 40px; }</style>
<dialog id="d" open><div class="body"><label><input type="radio" name="m" checked> Invented one
</label><label><input type="radio" name="m"> Invented two</label></div>
<button id="a">Start</button><button id="b">Cancel</button></dialog>%s"""
_TRAP = """<script>document.addEventListener('keydown', e => {
  if (e.key === 'Tab' && document.activeElement.id === 'a') e.preventDefault(); });</script>"""
_REDRAW = """<script>document.addEventListener('keydown', () => {
  const d = document.querySelector('#d');
  d.innerHTML = d.innerHTML.replace(/ data-crawl-i="\\d+"/g, ''); });</script>"""


@pytest.mark.parametrize("css,script,rule", [
    ("height: 80px;", "", None),
    ("height: 12px;", "", "dialog-mouse-unreachable"),
    ("height: 80px;", _TRAP, "dialog-keyboard-unreachable"),
    ("height: 80px;", _REDRAW, "dialog-redrawn"),
])
def test_the_dialog_rule_sees_a_collapsed_body_and_a_keyboard_trap(browser, css, script, rule):
    page = browser.new_page(viewport={"width": 800, "height": 600})
    try:
        page.set_content(_PILL % (css, script))
        found = _dialog_reach(page, "#d")
    finally:
        page.close()
    assert any(rule in f for f in found) if rule else found == [], found


def test_the_dialog_rule_ignores_clipping_boxes_around_a_modal_dialog(browser):
    page = browser.new_page(viewport={"width": 800, "height": 600})
    try:
        page.set_content('<div style="height: 10px; overflow: hidden"><dialog id="d">'
                         '<button>Start</button></dialog></div>')
        page.evaluate("document.getElementById('d').showModal()")
        assert _dialog_reach(page, "#d") == []
    finally:
        page.close()
