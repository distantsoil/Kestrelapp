"""What a person types, presses or saves while the page redraws itself (D-UI-37501).

INVARIANT: what a person typed is sent once or they are told it was not. A press takes effect once
on exactly the item that was pressed, or the person is told nothing was sent: never on another
item, never twice, never without the confirmation or consent its control asks for. Real pages and
routes in Chromium and WebKit; the press rules that need a consent box or a question use invented
controls placed on a real page and drawn again by htmx itself.
Threat model: accidents by a future contributor. Invented text only.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os
import sys
import time
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from tests import test_applications_browser as board
from tests import test_calibrate_browser as calibrate
from tests import test_consent_lines_browser as lines
from tests import test_offers_browser as offers
from tests import test_prep_browser as prep
from tests import test_profile_browser as profile
from tests import test_settings_browser as settings
from tests import test_sources_browser as sources
from tests.browser import default_timeout_ms, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_dialog_late_answer_browser import OPEN, VIEW, Held, _until
from tests.test_dialog_late_answer_browser import live as late_live  # noqa: F401
from tests.test_press_after_swap_browser import _live, launch  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

TOLD = ".k-toast"
NOT_SENT = "The page changed while you were pressing, so nothing was sent."
# Long enough, on a slow computer too, to type and press before htmx binds the new content.
SLOW_SETTLE_MS = 10_000
SLOW_SETTLE = f"() => {{ htmx.config.defaultSettleDelay = {SLOW_SETTLE_MS}; }}"
MOTION = pytest.mark.parametrize("motion", ["no-preference", "reduce"])


def _sends(page, path):
    """The form fields of every POST to `path`, in order."""
    out = []
    page.on("request", lambda r: out.append(parse_qs(r.post_data or "", keep_blank_values=True))
            if r.method == "POST" and r.url.split("?")[0].endswith(path) else None)
    return out


def _new(browser, url, wait, **kw):
    page = browser.new_context(**VIEW, **kw).new_page()
    page.goto(url)
    page.wait_for_selector(wait, state="attached")
    wait_for_layout(page)
    page.evaluate("window.kSame = 1")
    return page


def _poll(page, done):
    """Until `done()` or the default timeout; the caller's own assert says what was wrong."""
    end = time.monotonic() + default_timeout_ms() / 1000
    while not done() and time.monotonic() < end:
        page.wait_for_timeout(50)


def _settled(page, added):
    """Until htmx has bound what `added` names. Named, because the sidebar's own polls settle
    just as slowly under SLOW_SETTLE, so something is always being added."""
    page.wait_for_selector(added, state="detached")


# ---------------------------------------------------------------- typing around a redraw

@pytest.fixture
def prep_live(launch, monkeypatch):  # noqa: F811
    with _live(prep, launch, monkeypatch) as (base, browser, ids):
        yield base, browser, ids["Larkspur Logistics"]["opp"]


def _pack(prep_live, **kw):
    base, browser, opp = prep_live
    page = _new(browser, f"{base}/prep/{opp}?tab=pack", ".pp-notes", **kw)
    return page, _sends(page, f"/prep/{opp}/notes")


def _redraw_pack(page):
    """Another tab and back, so the notes box is new and not bound yet."""
    page.get_by_test_id("pp-tab-practice").click()
    page.wait_for_selector(".pp-notes", state="detached")
    page.wait_for_timeout(300)
    page.evaluate(SLOW_SETTLE)
    page.get_by_test_id("pp-tab-pack").click()
    page.wait_for_selector(".pp-notes")
    assert page.locator(".htmx-added .pp-notes").count() == 1


@MOTION
def test_a_note_typed_as_its_box_arrives_is_saved_once(prep_live, motion):
    page, sent = _pack(prep_live, reduced_motion=motion)
    _redraw_pack(page)
    page.locator(".pp-notes").focus()
    page.keyboard.type("Quiet lantern")
    assert page.locator(".htmx-added .pp-notes").count() == 1, "settled before the typing ended"
    _poll(page, lambda: sent)
    _settled(page, ".htmx-added .pp-notes")
    page.wait_for_timeout(1000)  # nothing more once htmx has bound it
    assert sent == [{"notes": ["Quiet lantern"]}]
    page.locator(".pp-notes").press_sequentially(" two")
    _poll(page, lambda: len(sent) >= 2)
    page.wait_for_timeout(1000)
    assert sent[1:] == [{"notes": ["Quiet lantern two"]}]


def test_a_note_composed_by_an_input_method_as_its_box_arrives_is_saved(prep_live):
    page, sent = _pack(prep_live)
    if prep_live[1].browser_type.name != "chromium":
        pytest.skip("only Chromium's test protocol can compose text")
    _redraw_pack(page)
    page.locator(".pp-notes").focus()
    ime = page.context.new_cdp_session(page)
    for text in ("ni", "niho"):
        ime.send("Input.imeSetComposition",
                 {"text": text, "selectionStart": len(text), "selectionEnd": len(text)})
    ime.send("Input.insertText", {"text": "日本"})
    assert page.locator(".htmx-added .pp-notes").count() == 1
    _poll(page, lambda: sent)
    _settled(page, ".htmx-added .pp-notes")
    page.wait_for_timeout(1000)
    assert page.locator(".pp-notes").input_value() == "日本"
    assert sent == [{"notes": ["日本"]}]


def test_a_note_is_saved_when_its_box_goes_before_the_wait_ends(prep_live):
    """The box waits 700 ms after the last letter; another tab takes it away before that."""
    page, sent = _pack(prep_live)
    with page.expect_response(lambda r: r.url.endswith("/notes") and r.request.method == "POST"):
        page.locator(".pp-notes").press_sequentially("Quick lantern")
        page.get_by_test_id("pp-tab-practice").click()
    page.wait_for_selector(".pp-notes", state="detached")
    page.wait_for_timeout(1500)  # past the box's own 700 ms: sent once
    assert sent == [{"notes": ["Quick lantern"]}]
    page.get_by_test_id("pp-tab-pack").click()
    page.wait_for_selector(".pp-notes")
    assert page.locator(".pp-notes").input_value() == "Quick lantern"


def test_a_saved_note_is_not_sent_again_when_its_box_is_left(prep_live):
    page, sent = _pack(prep_live)
    with page.expect_response(lambda r: r.url.endswith("/notes") and r.request.method == "POST"):
        page.locator(".pp-notes").press_sequentially("Calm lantern")
    page.wait_for_function("() => !document.querySelector('.htmx-request')")
    page.locator(".pp-notes").blur()
    page.wait_for_timeout(1200)
    assert sent == [{"notes": ["Calm lantern"]}]


def test_a_note_that_fails_as_its_box_is_left_is_told(prep_live):
    page, sent = _pack(prep_live)
    page.route("**/notes", lambda r: r.fulfill(status=500, body="invented failure"))
    page.locator(".pp-notes").press_sequentially("Lost lantern")
    page.get_by_test_id("pp-tab-practice").click()
    page.wait_for_selector(TOLD)
    assert "That did not go through" in page.locator(TOLD).inner_text()
    assert len(sent) == 1


@pytest.fixture
def offers_live(launch, monkeypatch):  # noqa: F811
    with _live(offers, launch, monkeypatch, monkeypatch) as live:
        yield live


def test_a_weight_moved_as_the_comparison_arrives_is_saved_once(offers_live):
    base, browser, _ids = offers_live
    page = _new(browser, f"{base}/offers", ".of-w")
    sent = _sends(page, "/offers/weights")
    page.evaluate(SLOW_SETTLE)
    page.locator("#of-matrix .of-stars button").first.click()
    page.wait_for_selector(".of-matrix.htmx-added")
    slider = page.locator(".of-w").first
    name, was = slider.get_attribute("name"), slider.input_value()
    slider.focus()
    page.keyboard.press("ArrowLeft")
    now = slider.input_value()
    assert now != was
    assert page.locator(".of-matrix.htmx-added").count() == 1
    _poll(page, lambda: sent)
    _settled(page, ".of-matrix.htmx-added")
    page.wait_for_timeout(1000)
    assert [s[name] for s in sent] == [[now]]


def test_a_weight_moved_just_before_a_star_is_saved(offers_live):
    base, browser, _ids = offers_live
    page = _new(browser, f"{base}/offers", ".of-w")
    sent = _sends(page, "/offers/weights")
    slider = page.locator(".of-w").first
    name = slider.get_attribute("name")
    # In one go, so the redraw cannot come later than the 250 ms the slider waits.
    now = page.evaluate("""() => { const w = document.querySelector('.of-w'); w.focus();
      w.value = w.value === '1' ? '2' : '1';
      w.dispatchEvent(new Event('input', {bubbles: true}));
      const star = document.querySelector('#of-matrix .of-stars button');
      star.focus(); star.click(); return w.value; }""")
    _poll(page, lambda: sent)
    page.wait_for_timeout(1500)
    assert [s[name] for s in sent] == [[now]]


# -------------------------------------------------- Enter in a form that saves on its own

@pytest.fixture
def settings_live(launch, monkeypatch):  # noqa: F811
    with _live(settings, launch, monkeypatch) as live:
        yield live


# The section, the field, what is typed, and where it is sent.
ENTER = [
    ("st-page-limit-input", "3", "/settings/prefs/page-limit"),
    ("st-cut-strong", "4.2", "/settings/roles/cutoffs"),
    ("st-num-", "33", "/settings/roles/number"),
    ("mcp-port", "8799", "/settings/privacy/mcp/port"),
]


@pytest.mark.timeout(240)  # four cards, each drawn again with the slow settle
@pytest.mark.parametrize("gap", [False, True], ids=["settled", "as it arrives"])
def test_enter_in_a_field_that_saves_on_its_own_saves_and_stays(settings_live, gap):
    base, browser = settings_live
    seen = {}
    for testid, typed, path in ENTER:
        page = _new(browser, f"{base}/settings", '[data-testid="st-nav-computer"]')
        try:
            page.wait_for_timeout(800)  # the sections that load quietly are in
            if gap:
                page.evaluate(SLOW_SETTLE)
            field = page.locator(f'form[hx-post="{path}"] input[data-testid^="{testid}"]').first
            where = field.evaluate("""n => { const s = n.closest('[data-st-sec]');
              return s.getAttribute('data-st-sec'); }""")
            page.evaluate("s => { location.hash = '#' + s; }", where)
            field.evaluate("""n => { for (let p = n; p; p = p.parentElement) {
              if (p.nodeName === 'DETAILS') p.open = true; } }""")
            field.wait_for(state="visible")
            if gap:  # draw the card again as it stands
                field.evaluate("""(n, ms) => { const c = n.closest('section, .k-card');
                  htmx.swap(c, c.outerHTML, {swapStyle: 'outerHTML', settleDelay: ms}); }""",
                               SLOW_SETTLE_MS)
            # So the wait for htmx to bind it below waits for something.
            arriving = page.locator(f'.htmx-added form[hx-post="{path}"]').count()
            assert bool(arriving) is gap
            sent = _sends(page, path)
            urls = []
            page.on("framenavigated", lambda f, u=urls: u.append(f.url))
            field.fill(typed)
            field.press("Enter")
            _poll(page, lambda s=sent: s)
            _settled(page, f'.htmx-added form[hx-post="{path}"]')
            page.wait_for_timeout(1000)  # sent once, and the page stayed
            seen[testid] = ([s.get("value", s.get("port")) for s in sent],
                            page.evaluate("window.kSame"), urls)
        finally:
            page.context.close()
    assert seen == {testid: ([[typed]], 1, []) for testid, typed, _p in ENTER}


# --------------------------------------------- the preview that loads and follows a change

def test_a_look_chosen_as_the_document_arrives_is_drawn_and_saved(launch, monkeypatch):  # noqa: F811
    with _live(profile, launch, monkeypatch, monkeypatch) as (base, browser, master):
        page = _new(browser, f"{base}/documents?master_id={master}", "#preview")
        page.wait_for_selector("#preview [data-pf-page] iframe")
        look = _sends(page, f"/documents/{master}/look")
        drawn = _sends(page, f"/documents/{master}/preview")
        page.evaluate("""async (ms) => { const r = await fetch(location.href);
          const d = new DOMParser().parseFromString(await r.text(), 'text/html');
          const p = '#main main.container';
          htmx.swap(p, d.querySelector(p).innerHTML,
                    {swapStyle: 'innerHTML', settleDelay: ms}); }""", SLOW_SETTLE_MS)
        assert page.locator("#main main.container > .htmx-added").count() > 0
        page.evaluate("""() => { document.getElementById('pf-look').open = true;
          document.querySelector('[aria-labelledby=look-align-l] button[value=center]').click();
        }""")
        _poll(page, lambda: look and drawn and drawn[-1].get("header_align") == ["center"])
        _settled(page, "#main main.container > .htmx-added")
        page.wait_for_timeout(1000)  # saved once
        assert [s["header_align"] for s in look] == [["center"]]
        assert drawn, "the preview was never drawn"
        assert drawn[-1]["header_align"] == ["center"]


# ------------------------------------------------------- a press held while it is redrawn

# Invented controls on a real page; the answers belong to the test.
FORM = ('<form hx-post="/invented" hx-swap="none"{form}><input type="hidden" name="n" value="1">'
        '<label><input type="checkbox" name="ok" value="on" {tick}> I agree</label>'
        '<button {attrs}><i>{text}</i></button></form>')


def _form(text="Send it", attrs='type="submit"', tick="checked", form=""):
    return FORM.format(text=text, attrs=attrs, tick=tick, form=form)


@pytest.fixture
def pressing(settings_live):
    base, browser = settings_live

    def start(html, **kw):
        page = _new(browser, f"{base}/settings", '[data-testid="st-nav-computer"]', **kw)
        page.wait_for_timeout(500)
        page.route("**/invented*", lambda r: r.fulfill(status=200, body=""))
        page.evaluate("""html => { const b = document.createElement('div'); b.id = 'lost';
          document.querySelector('#main main.container').prepend(b);
          b.innerHTML = html; htmx.process(b); window.scrollTo(0, 0); }""", html)
        return page, _sends(page, "/invented")
    return start


def _redraw(page, html):
    page.evaluate("html => htmx.swap('#lost', html, {swapStyle: 'innerHTML', settleDelay: 20})",
                  html)


def _hold(page, how="mouse", sel="#lost button"):
    if how == "mouse":
        page.locator(sel).scroll_into_view_if_needed()
        box = page.locator(sel).bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
    else:
        page.locator(sel).focus()
        page.keyboard.down("Space")


def _release(page, how="mouse", until=None):
    """Lets go, waits for `until` where something should happen, then long enough for anything
    that should not."""
    if how == "mouse":
        page.mouse.up()
    else:
        page.keyboard.up("Space")
    if until:
        _poll(page, until)
    page.wait_for_timeout(700)


def _told(page):
    return [NOT_SENT in t for t in page.locator(TOLD).all_inner_texts()]


def _not_sent_shown(page):
    return lambda: True in _told(page)


@MOTION
@pytest.mark.parametrize("wait", [0, 200], ids=["as drawn", "settled"])
@pytest.mark.parametrize("how", ["mouse", "space"])
def test_a_press_held_over_a_redraw_is_told(pressing, how, wait, motion):
    page, sent = pressing(_form(), reduced_motion=motion)
    _hold(page, how)
    _redraw(page, _form())
    page.wait_for_timeout(wait)
    _release(page, how, _not_sent_shown(page))
    assert sent == []
    assert _told(page) == [True]
    assert page.evaluate("window.kSame") == 1


def test_a_press_on_a_button_that_sends_a_form_elsewhere_is_told(pressing):
    html = ('<form id="far" hx-post="/invented" hx-swap="none"><input name="n" value="1"></form>'
            '<button type="submit" form="far">Send it</button>')
    page, sent = pressing(html)
    _hold(page)
    _redraw(page, html)
    _release(page, until=_not_sent_shown(page))
    assert sent == []
    assert _told(page) == [True]


def test_only_the_words_in_the_button_are_redrawn(pressing):
    page, sent = pressing(_form())
    _hold(page)
    page.evaluate("document.querySelector('#lost button').innerHTML = '<i>Send it</i>'")
    _release(page, until=_not_sent_shown(page))
    assert sent == []
    assert _told(page) == [True]


CHANGED = {
    "another action": _form(text="Delete it"),
    "gone": "<p>Nothing here</p>",
    "disabled": _form(attrs='type="submit" disabled'),
    "consent no longer ticked": _form(tick=""),
    "now asks first": _form(attrs='type="submit" hx-confirm="Sure?"'),
}


@pytest.mark.parametrize("how", ["mouse", "space"])
@pytest.mark.parametrize("what", list(CHANGED))
def test_a_press_on_something_that_changed_is_not_sent_and_told(pressing, what, how):
    page, sent = pressing(_form())
    _hold(page, how)
    _redraw(page, CHANGED[what])
    page.wait_for_timeout(100)
    _release(page, how, _not_sent_shown(page))
    assert sent == []
    assert _told(page) == [True]


def test_a_held_press_that_asks_first_is_told_and_asks_nothing(pressing):
    html = '<button hx-post="/invented" hx-swap="none" hx-confirm="Sure?">Remove</button>'
    page, sent = pressing(html)
    asked = []
    page.on("dialog", lambda d: (asked.append(d.message), d.accept()))
    _hold(page)
    _redraw(page, html)
    _release(page, until=_not_sent_shown(page))
    assert asked == []
    assert sent == []
    assert _told(page) == [True]


SWITCH = ('<label class="k-switch"><input type="checkbox" role="switch" hx-post="/invented" '
          'hx-trigger="change" hx-swap="none" name="{name}" value="1">'
          '<span class="k-switch__track"></span></label>')
TICK = '<input type="checkbox" hx-post="/invented" hx-trigger="change" name="{name}">'
CONTROLS = {
    "switch": (SWITCH.format(name="a"), SWITCH.format(name="b"), ".k-switch__track"),
    "tick box": (TICK.format(name="a"), TICK.format(name="b"), "input"),
    "link": ('<a href="/invented?n=1">Open</a>', '<a href="/invented?n=2">Open</a>', "a"),
    "included value": tuple(
        f'<input id="out" name="n" value="{v}"><button type="button" hx-post="/invented" '
        'hx-swap="none" hx-include="#out">Send it</button>' for v in (1, 2)) + ("button",),
}


@pytest.mark.parametrize("how", ["mouse", "touch"])
@pytest.mark.parametrize("what", list(CONTROLS))
def test_a_press_never_acts_on_what_took_its_place(pressing, what, how):
    before, after, sel = CONTROLS[what]
    page, sent = pressing(before, has_touch=True)
    url = page.url
    finger = _finger(page) if how == "touch" else None
    box = page.locator(f"#lost {sel}").bounding_box()
    at = {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
    if finger:
        finger("touchStart", [at])
    else:
        _hold(page, sel=f"#lost {sel}")
    _redraw(page, after)
    page.wait_for_timeout(100)
    if finger:
        finger("touchEnd", [])
        _poll(page, _not_sent_shown(page))
        page.wait_for_timeout(900)
    else:
        _release(page, until=_not_sent_shown(page))
    assert sent == []
    assert page.url == url
    assert page.locator("#lost input:checked").count() == 0
    assert _told(page) == [True]


def _finger(page):
    if page.context.browser.browser_type.name != "chromium":
        pytest.skip("only Chromium's test protocol can hold a finger down")
    cdp = page.context.new_cdp_session(page)
    return lambda kind, points: cdp.send("Input.dispatchTouchEvent",
                                         {"type": kind, "touchPoints": points})


def test_a_tap_acts_once_and_says_nothing(pressing):
    page, sent = pressing(_form(), has_touch=True)
    page.locator("#lost button").tap()
    _poll(page, lambda: sent)
    page.wait_for_timeout(900)
    assert sent == [{"n": ["1"], "ok": ["on"]}]
    assert _told(page) == []


def test_a_tap_on_a_row_drawn_again_still_opens_it(pressing):
    """A row or card is no control: its tap stays as the browser has it, never swallowed."""
    row = '<div class="row" hx-post="/invented" hx-swap="none">Larkspur</div>'
    page, sent = pressing(row, has_touch=True)
    finger = _finger(page)
    box = page.locator("#lost .row").bounding_box()
    finger("touchStart", [{"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}])
    page.evaluate("window.kRow = document.querySelector('#lost .row')")
    _redraw(page, row)
    page.wait_for_function("() => document.querySelector('#lost .row') !== window.kRow")
    page.wait_for_timeout(100)
    finger("touchEnd", [])
    _poll(page, lambda: sent)
    page.wait_for_timeout(900)
    assert (len(sent), _told(page)) == (1, [])


# The label stays; its tick box is drawn again elsewhere, or goes.
@pytest.mark.parametrize("left", ["box", "nothing"])
def test_a_label_that_stays_acts_or_is_told(pressing, left):
    box = '<input type="checkbox" id="far" hx-post="/invented" hx-trigger="change" hx-swap="none">'
    page, sent = pressing(f'<span id="there">{box}</span><label for="far">Agree</label>')
    _hold(page, sel="#lost label")
    page.evaluate("html => htmx.swap('#there', html, {swapStyle: 'innerHTML', settleDelay: 20})",
                  box if left == "box" else "")
    page.wait_for_timeout(100)
    _release(page, until=lambda: sent or True in _told(page))
    assert (len(sent), _told(page)) == ((1, []) if left == "box" else (0, [True]))


QUIET = {
    "plain text": ("<p>Nothing to press</p>", "p"),
    "a chosen choice": ('<input type="radio" name="r" checked>', "input"),
    "the right button": (_form(), "button"),
    "text selected": ('<label><input type="checkbox"> <b>Words to select</b></label>', "b"),
}


@pytest.mark.parametrize("what", list(QUIET))
def test_what_was_not_a_press_says_nothing(pressing, what):
    html, sel = QUIET[what]
    page, sent = pressing(html)
    page.locator(f"#lost {sel}").evaluate("n => { n.style.userSelect = 'text'; }")
    box = page.locator(f"#lost {sel}").bounding_box()
    y = box["y"] + box["height"] / 2
    button = "right" if what == "the right button" else "left"
    page.mouse.move(box["x"] + 5, y)
    page.mouse.down(button=button)
    if what == "text selected":
        page.mouse.move(box["x"] + box["width"] - 5, y, steps=5)
    selected = page.evaluate("getSelection().toString()") != ""
    assert selected == (what == "text selected")
    _redraw(page, html)
    page.mouse.up(button=button)
    page.wait_for_timeout(700)
    assert sent == []
    assert _told(page) == []


def test_undo_never_undoes_another_toast(pressing):
    """The real toast: a fifth one drops the first while its Undo is held."""
    page, _sent = pressing("<p>Invented</p>")
    page.evaluate("""() => { window.kUndone = [];
      document.querySelectorAll('.k-toast').forEach(t => t.remove());
      ['A', 'B', 'C', 'D'].forEach(
        n => KUI.toast('Removed ' + n, {undo: () => kUndone.push(n)})); }""")
    page.wait_for_timeout(500)
    page.evaluate("window.kFirst = document.querySelector('.k-toast__undo')")
    _hold(page, sel=".k-toast__undo >> nth=0")
    page.evaluate("KUI.toast('Removed E', {undo: () => kUndone.push('E')})")
    page.wait_for_function("() => !kFirst.isConnected")
    _release(page, until=_not_sent_shown(page))
    assert page.evaluate("kUndone") == []
    assert _told(page).count(True) == 1


def test_a_source_switch_never_works_another_source(launch, monkeypatch, request):  # noqa: F811
    """The real page: one source is turned on, and its answer redraws the list under the press."""
    node = SimpleNamespace(node=request.node)
    with _live(sources, launch, monkeypatch, monkeypatch, node) as live:
        _ctx, page, _errors = sources._page(live, "light", 1440)
        on = page.evaluate("""() => [...document.querySelectorAll('#src-list .src-grp')]
          .map(g => [...g.querySelectorAll('.src-row')].filter(
            r => g.dataset.g !== 'paused' && r.querySelector('[data-src-toggle]').checked)
            .map(r => r.dataset.id)).sort((a, b) => b.length - a.length)[0]""")
        first, last = on[0], on[-1]
        assert first != last
        page.locator(f"#src-row-{first} .k-switch__track").click()
        page.wait_for_selector(f".src-grp[data-g=paused] #src-row-{first}", state="attached")
        page.wait_for_timeout(800)
        page.evaluate("() => document.querySelectorAll('.k-toast').forEach(t => t.remove())")
        posts = []
        page.on("request", lambda r: posts.append(r.url.rsplit("/sources/", 1)[1])
                if r.method == "POST" else None)
        page.locator(f"#src-row-{last} .k-switch__track").scroll_into_view_if_needed()
        page.evaluate("""([first, last]) => {
          window.kHeld = document.querySelector(`#src-row-${last} [data-src-toggle]`);
          addEventListener('pointerdown', () => {
            document.querySelector(`#src-row-${first} [data-src-toggle]`).click();
          }, {once: true}); }""",
                      [first, last])
        _hold(page, sel=f"#src-row-{last} .k-switch__track")
        page.wait_for_function("() => !kHeld.isConnected")
        page.wait_for_timeout(200)
        _release(page, until=lambda: posts and True in _told(page))
        page.wait_for_timeout(800)
        assert posts == [f"{first}/toggle"]
        assert _told(page).count(True) == 1


def test_a_disabled_control_held_over_a_redraw_sends_and_says_nothing(pressing):
    html = _form(attrs='type="submit" disabled')
    page, sent = pressing(html)
    _hold(page)
    _redraw(page, html)
    _release(page)
    assert sent == []
    assert _told(page) == []


def test_a_press_is_not_sent_through_a_dialog_that_opened_meanwhile(pressing):
    page, sent = pressing(_form())
    _hold(page)
    _redraw(page, _form())
    page.evaluate("""() => { const d = document.createElement('dialog'); d.textContent = 'Invented';
      document.body.append(d); d.showModal(); }""")
    _release(page, until=_not_sent_shown(page))
    assert sent == []
    assert _told(page) == [True]


def test_a_press_let_go_elsewhere_sends_and_says_nothing(pressing):
    page, sent = pressing(_form())
    _hold(page)
    _redraw(page, _form())
    page.mouse.move(5, 500)
    _release(page)
    assert sent == []
    assert _told(page) == []


def test_a_double_press_is_not_sent_twice(pressing):
    """The first press is sent; its answer draws the button again while the second is held."""
    page, sent = pressing(_form())
    box = page.locator("#lost button").bounding_box()
    at = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.click(*at)
    page.mouse.down(click_count=2)
    _redraw(page, _form())
    page.mouse.up(click_count=2)
    _poll(page, lambda: sent)
    page.wait_for_timeout(700)
    assert len(sent) == 1
    assert _told(page) == []


def test_a_second_press_held_as_the_first_is_answered_is_not_sent(pressing):
    page, sent = pressing(_form())
    held = Held(page, "**/invented", {1})
    page.locator("#lost button").click()
    _until(page, held, 1)
    page.wait_for_timeout(700)  # not a double press
    _hold(page)
    held.held[0].fulfill(status=200, body="")
    _redraw(page, _form())
    _release(page)
    assert len(sent) == 1
    assert _told(page) == []


# Two buttons of one form, whose answer draws the form again: the key forms work this way.
TWO = ('<form hx-post="/invented" hx-target="#lost" hx-swap="innerHTML"{more}>'
       '<button name="op" value="test">Test</button><button name="op" value="save">Save</button>'
       '<input name="a"><input name="b"></form>')


@pytest.mark.parametrize("other", [True, False], ids=["another button", "the same button"])
@pytest.mark.parametrize("how", ["held", "clicked"])
def test_a_press_while_its_form_is_being_sent_is_told_when_the_form_goes(pressing, how, other):
    html = TWO.format(more="")
    page, sent = pressing(html)
    held = Held(page, "**/invented", {1})
    page.locator("#lost button").first.click()
    _until(page, held, 1)
    page.wait_for_timeout(700)  # not a double press
    sel = f"#lost button >> nth={int(other)}"
    if how == "held":
        _hold(page, sel=sel)
    else:
        page.locator(sel).click()
    page.evaluate("window.kOld = document.querySelector('#lost form')")
    held.held[0].fulfill(status=200, body=html, content_type="text/html")
    page.wait_for_function("() => !kOld.isConnected")
    if how == "held":
        page.mouse.up()
    _poll(page, lambda: not other or True in _told(page))
    page.wait_for_timeout(900)
    assert [s["op"] for s in sent] == [["test"]]
    # The same button again: its first press is the press.
    assert _told(page) == ([True] if other else [])


def test_a_press_while_its_form_is_being_sent_is_sent_when_the_form_stays(pressing):
    page, sent = pressing(TWO.format(more="").replace('innerHTML', 'none'))
    held = Held(page, "**/invented", {1})
    page.locator("#lost button").first.click()
    _until(page, held, 1)
    page.locator("#lost button").nth(1).click()
    held.held[0].fulfill(status=200, body="")
    _poll(page, lambda: len(sent) >= 2)
    page.wait_for_timeout(900)
    assert [s["op"] for s in sent] == [["test"], ["save"]]
    assert True not in _told(page)  # the second one's own answer is a 404, which is told


def test_a_second_field_changed_while_the_first_is_saved_is_told_when_the_form_goes(pressing):
    html = TWO.format(more=' hx-trigger="change"')
    page, sent = pressing(html)
    held = Held(page, "**/invented", {1})
    for name in ("a", "b"):
        page.fill(f"#lost [name={name}]", "Invented")
        page.locator(f"#lost [name={name}]").press("Tab")
        _until(page, held, 1)
    held.held[0].fulfill(status=200, body=html, content_type="text/html")
    _poll(page, _not_sent_shown(page))
    page.wait_for_timeout(900)
    assert [(s["a"], s["b"]) for s in sent] == [(["Invented"], [""])]
    assert _told(page) == [True]


def test_a_button_held_as_the_field_beside_it_is_saved_is_told(settings_live):
    """The real one: the step buttons sit in the form of the cutoff they change."""
    base, browser = settings_live
    page = _new(browser, f"{base}/settings#scoring", '[data-testid="st-nav-computer"]')
    field = page.get_by_test_id("st-cut-strong")
    where = field.evaluate("n => n.closest('[data-st-sec]').getAttribute('data-st-sec')")
    page.evaluate("s => { location.hash = '#' + s; }", where)
    field.wait_for(state="visible")
    sent = _sends(page, "/settings/roles/cutoffs")
    held = Held(page, "**/settings/roles/cutoffs", {1})
    field.fill("4.2")
    field.press("Tab")
    _until(page, held, 1)
    page.evaluate("window.kCard = document.getElementById('st-cut')")
    _hold(page, sel='[data-testid="st-cut-strong-up"]')
    held.release()
    page.wait_for_function("() => document.getElementById('st-cut') !== window.kCard")
    page.wait_for_timeout(200)
    _release(page, until=_not_sent_shown(page))
    assert [s.get("delta") for s in sent] == [None]
    assert _told(page).count(True) == 1


def test_a_control_that_acts_on_space_going_down_acts_once(pressing):
    """Not a browser button: its page script presses it on key down, and that draws it again."""
    html = '<div role="button" tabindex="0" hx-post="/invented" hx-swap="none">Send it</div>'
    page, sent = pressing(html)
    page.evaluate("""html => document.addEventListener('keydown', (e) => {
      if (e.key !== ' ') return;
      e.preventDefault(); e.target.click();
      setTimeout(() => htmx.swap('#lost', html, {swapStyle: 'innerHTML', settleDelay: 20}), 50);
    }, {once: true})""", html)
    page.locator("#lost [role=button]").focus()
    page.keyboard.down("Space")
    page.wait_for_timeout(300)
    _release(page, "space", lambda: sent)
    assert len(sent) == 1
    assert _told(page) == []


def test_enter_held_over_a_redraw_is_sent_once(pressing):
    page, sent = pressing(_form())
    page.locator("#lost button").focus()
    page.keyboard.down("Enter")
    _redraw(page, _form())
    page.keyboard.up("Enter")
    _poll(page, lambda: sent)
    page.wait_for_timeout(500)
    assert len(sent) == 1
    assert _told(page) == []


def test_a_button_pressed_out_of_a_changed_field_is_told(settings_live):
    """The real one: leaving the field saves it, and the answer draws the button again before the
    mouse is let go."""
    base, browser = settings_live
    page = _new(browser, f"{base}/settings#scoring", '[data-testid="st-nav-computer"]')
    field = page.locator('form[hx-post="/settings/roles/cutoffs"] input[inputmode=decimal]').first
    where = field.evaluate("n => n.closest('[data-st-sec]').getAttribute('data-st-sec')")
    page.evaluate("s => { location.hash = '#' + s; }", where)
    field.wait_for(state="visible")
    was = field.input_value()
    sent = _sends(page, "/settings/roles/cutoffs")
    field.fill("2.2")
    page.evaluate("window.kCard = document.getElementById('st-cut')")
    _hold(page, sel='[data-testid="st-cut-restore"]')
    page.wait_for_function("() => document.getElementById('st-cut') !== window.kCard")
    page.wait_for_timeout(200)
    _release(page, until=_not_sent_shown(page))
    assert [s.get("restore") for s in sent] == [None]
    assert _told(page).count(True) == 1
    page.locator('[data-testid="st-cut-restore"]').click()  # pressed again, it is sent
    _poll(page, lambda: len(sent) >= 2 and field.input_value() == was)
    page.wait_for_timeout(700)
    assert [s.get("restore") for s in sent] == [None, ["1"]]
    assert field.input_value() == was


# --------------------------------------------- an accepted save and a sheet opened since

def _sheet(page, title):
    page.evaluate("() => { htmx.ajax('GET', '/sources/add/boards',"
                  " {target: '#src-sheet-slot', swap: 'innerHTML'}); }")
    page.wait_for_selector("#src-sheet.is-open #sh-title")
    page.fill("#sh-title", title)


@pytest.mark.parametrize("how", ["page", "escape"])
def test_an_accepted_add_leaves_a_sheet_opened_since_alone(late_live, how):  # noqa: F811
    base, browser, _ids = late_live
    # The animated page change crashes the test WebKit on Windows (D-TEST-37102).
    still = sys.platform == "win32" and browser.browser_type.name == "webkit"
    page = _new(browser, f"{base}/sources", "#src-sheet-slot",
                reduced_motion="reduce" if still else "no-preference")
    _sheet(page, "Invented Lantern Keeper")
    held = Held(page, "**/sources/add/boards", {1})
    page.locator("#src-sheet.is-open [data-testid=add-go]").click()
    _until(page, held, 1)
    if how == "page":
        for to, there in (("/runs", "#rn-dialog"), ("/sources", "#src-sheet-slot")):
            page.evaluate("to => document.querySelector(`a[href='${to}']`).click()", to)
            page.wait_for_selector(there, state="attached")
    else:
        page.keyboard.press("Escape")
    page.wait_for_function("s => !document.querySelector(s)", arg=OPEN)
    page.wait_for_timeout(500)
    _sheet(page, "Invented Second Lantern")
    held.release()
    page.wait_for_selector(TOLD)
    page.wait_for_timeout(700)
    assert page.locator("#src-sheet.is-open #sh-title").count() == 1, "the new sheet was closed"
    assert page.locator("#sh-title").input_value() == "Invented Second Lantern"
    assert not page.evaluate("document.body.classList.contains('busy')"), "the bar still runs"
    page.evaluate("() => document.querySelectorAll('.k-toast').forEach(t => t.remove())")
    page.locator("#src-sheet.is-open [data-testid=add-go]").click()  # its own save still closes it
    page.wait_for_selector("#src-sheet.is-open", state="detached")


@pytest.fixture
def board_live(launch, monkeypatch):  # noqa: F811
    with _live(board, launch, monkeypatch, SimpleNamespace(param="employment")) as live:
        yield live


TITLE = "#ap-add-form [name=title]"


@pytest.mark.parametrize(
    "what", ["opened again", "only opened", "typed on", "failed", "left alone"])
def test_an_answered_add_never_takes_newer_words_from_its_sheet(board_live, what):
    """Applications has one add sheet, so the next role is typed into the form being sent."""
    base, browser, track, _ids = board_live
    page = _new(browser, f"{base}/pursuits?track={track}", '[data-testid="pcard"]')
    page.get_by_test_id("add-role").click()
    page.wait_for_selector("#ap-add.is-open")
    page.fill(TITLE, "Invented Lantern Keeper")
    page.fill("#ap-add-form [name=text]", "An invented posting about keeping lanterns lit. " * 5)
    held = Held(page, "**/pursuits/add", {1})
    page.locator('#ap-add-form button[type="submit"]').click()
    _until(page, held, 1)
    if what in ("opened again", "only opened"):
        page.keyboard.press("Escape")
        page.wait_for_selector("#ap-add.is-open", state="detached")
        page.wait_for_timeout(500)
        page.get_by_test_id("add-role").click()
        page.wait_for_selector("#ap-add.is-open")
    if what in ("opened again", "typed on"):
        page.fill(TITLE, "Invented Second Lantern")
    if what == "failed":
        held.held[0].fulfill(status=500, body="invented failure")
    else:
        held.release()
    page.wait_for_selector(TOLD)
    page.wait_for_timeout(700)
    kept = {"failed": "Invented Lantern Keeper", "left alone": "", "only opened": ""}
    assert page.locator(TITLE).input_value() == kept.get(what, "Invented Second Lantern")
    assert page.locator("#ap-add.is-open").count() == (0 if what == "left alone" else 1)


@pytest.mark.parametrize("how", ["double click", "second click", "enter", "newer words"])
def test_add_pressed_twice_adds_each_role_once(board_live, how):
    base, browser, track, _ids = board_live
    page = _new(browser, f"{base}/pursuits?track={track}", '[data-testid="pcard"]')
    page.get_by_test_id("add-role").click()
    page.wait_for_selector("#ap-add.is-open")
    page.fill(TITLE, "Invented Lantern Keeper")
    page.fill("#ap-add-form [name=text]", "An invented posting about keeping lanterns lit. " * 5)
    sent = _sends(page, "/pursuits/add")
    held = Held(page, "**/pursuits/add", {1})
    go = page.locator('#ap-add-form button[type="submit"]')
    if how == "double click":
        go.dblclick()
    else:
        go.click()
        _until(page, held, 1)
        page.wait_for_timeout(800)
        if how == "newer words":
            page.fill(TITLE, "Invented Second Lantern")
        if how == "enter":
            page.focus(TITLE)
            page.keyboard.press("Enter")
        else:
            go.click()
    _until(page, held, 1)
    page.wait_for_timeout(300)
    held.release()
    page.wait_for_selector("#ap-add.is-open", state="detached")
    page.wait_for_timeout(1500)
    second = [["Invented Second Lantern"]] if how == "newer words" else []
    assert [s.get("title") for s in sent] == [["Invented Lantern Keeper"], *second]
    assert page.locator("#apps-board .ap-notice").count() == 0
    assert page.locator("#ap-add-err").text_content() == ""
    assert page.locator(TITLE).input_value() == ""


# ------------------------------------------------ the page after a dialog has gone

LEFT = """() => ({inert: document.querySelectorAll('[data-k-inert]').length,
  open: document.querySelectorAll('.is-open[role=dialog]').length,
  held: document.documentElement.classList.contains('k-scroll-held')})"""
FREE = {"inert": 0, "open": 0, "held": False}


def test_undo_in_the_scene_manager_leaves_the_page_usable(settings_live):
    """Undo reloads the section the manager came from, and nothing opens the new one."""
    base, browser = settings_live
    page = _new(browser, f"{base}/settings#preferences", '[data-testid="st-manage-scenes"]')
    page.wait_for_timeout(800)
    page.get_by_test_id("st-manage-scenes").click()
    page.locator("#st-mg-scenes.is-open [data-mgcb]").nth(1).click()
    page.locator(".k-toast__undo").last.click()
    page.wait_for_timeout(2000)
    left = page.evaluate(LEFT)  # held only by a dialog that can be seen
    assert (left["inert"] > 0, left["held"]) == (left["open"] > 0, left["open"] > 0)


@pytest.mark.parametrize("after", ["the same dialog, closed", "something else"])
def test_a_swap_that_takes_an_open_dialog_away_leaves_the_page_usable(pressing, after):
    modal = ('<div class="k-modal" id="inv" role="dialog" aria-hidden="true">'
             '<button type="button">One</button></div>')
    page, _sent = pressing(f'<button id="op" data-k-modal="#inv">Open</button>{modal}')
    page.locator("#op").click()
    page.wait_for_selector("#inv.is-open")
    assert page.evaluate(LEFT)["inert"] > 0
    page.evaluate("html => htmx.swap('#inv', html, {swapStyle: 'outerHTML', settleDelay: 20})",
                  modal if after.startswith("the same") else "<p>Invented</p>")
    _poll(page, lambda: page.evaluate(LEFT) == FREE
          and page.evaluate("document.activeElement.id") == "op")
    assert page.evaluate(LEFT) == FREE
    assert page.evaluate("document.activeElement.id") == "op"
    page.wait_for_timeout(1000)  # and nothing takes it away afterwards
    assert page.evaluate(LEFT) == FREE
    assert page.evaluate("document.activeElement.id") == "op"


@pytest.fixture
def retry_live(launch, monkeypatch):  # noqa: F811
    with _live(lines, launch, monkeypatch, monkeypatch) as live:
        yield live


def _press(page, sel, how):
    page.locator(sel).first.wait_for()
    page.wait_for_timeout(500)  # settled
    if how == "mouse":
        page.locator(sel).first.click()
    else:
        page.locator(sel).first.focus()
        page.keyboard.press("Enter")


@pytest.mark.parametrize("how", ["mouse", "keys"])
def test_the_online_try_gives_focus_back_to_its_role(retry_live, how):
    """The menu entry that opened the dialog is gone by then: its menu closed."""
    base, browser, _ids = retry_live
    page = _new(browser, f"{base}/quarantine", '[data-testid="rt-row"]')
    _press(page, "[data-testid=rt-model]", how)
    _press(page, "[data-testid=rt-online]", how)
    page.wait_for_selector("#rt-online-dialog.is-open")
    _press(page, "#rt-online-dialog [data-k-close]", how)
    page.wait_for_selector("#rt-online-dialog.is-open", state="detached")
    _poll(page, lambda: page.evaluate("document.activeElement.dataset.testid") == "rt-model")
    page.wait_for_timeout(600)
    assert page.evaluate("document.activeElement.dataset.testid") == "rt-model"


@pytest.mark.parametrize("how", ["mouse", "keys"])
def test_deciding_not_to_delete_a_story_gives_focus_back_to_it(prep_live, how):
    base, browser, opp = prep_live
    page = _new(browser, f"{base}/prep/{opp}?tab=bank", ".pp-scard__open")
    page.locator(".pp-scard__open").nth(1).click()
    page.wait_for_selector("#pp-story-sheet.is-open")
    _press(page, "[data-testid=delete-story]", how)
    page.wait_for_selector("#pp-delete.is-open")
    _press(page, "#pp-delete [data-k-close]", how)
    page.wait_for_selector("#pp-delete.is-open", state="detached")
    at = """() => [...document.querySelectorAll('.pp-scard__open')]
      .indexOf(document.activeElement)"""
    _poll(page, lambda: page.evaluate(at) == 1)
    page.wait_for_timeout(600)
    assert page.evaluate(at) == 1


def test_a_flyout_taken_away_leaves_the_field_being_typed_in(pressing):
    page, _sent = pressing('<input id="typ"><button id="op" data-k-flyout="#fl">Open</button>'
                           '<div id="reg"><div class="k-flyout" id="fl" role="dialog"'
                           ' aria-hidden="true"><button type="button">In</button></div></div>')
    page.locator("#op").click()
    page.wait_for_selector("#fl.is-open")
    page.evaluate("document.getElementById('typ').focus()")
    page.keyboard.type("lan")
    page.evaluate("htmx.swap('#reg', '<p>Invented</p>', {swapStyle: 'innerHTML', settleDelay: 20})")
    page.wait_for_timeout(300)
    page.keyboard.type("tern")
    assert page.locator("#typ").input_value() == "lantern"


def test_a_tab_opened_by_keys_keeps_focus_when_the_help_goes_with_the_old_one(prep_live):
    base, browser, opp = prep_live
    page = _new(browser, f"{base}/prep/{opp}?tab=pack", ".pp-notes")
    _press(page, "[data-testid=pp-how]", "keys")
    page.wait_for_selector("#pp-how-fly.is-open")
    _press(page, "[data-testid=pp-tab-practice]", "keys")
    page.wait_for_selector(".pp-notes", state="detached")
    _poll(page, lambda: page.evaluate("document.activeElement.dataset.testid") == "pp-tab-practice")
    page.wait_for_timeout(1000)
    assert page.evaluate("document.activeElement.dataset.testid") == "pp-tab-practice"


@pytest.fixture
def calibrate_live(launch, monkeypatch):  # noqa: F811
    with _live(calibrate, launch, monkeypatch) as live:
        yield live


def test_calibrate_keys_still_rate_after_its_details_went_with_the_card(calibrate_live):
    base, browser = calibrate_live
    page = _new(browser, f"{base}/calibrate?tab=detailed", '[data-testid="cal-card"] .cal-q')
    card = '[data-testid^="calitem-"]'
    gone = "a => document.querySelector('[data-testid^=\"calitem-\"]').dataset.testid !== a"
    first = page.get_attribute(card, "data-testid")
    _press(page, "[data-testid=cal-more]", "keys")
    page.wait_for_selector("#cal-post-fly.is-open")
    page.wait_for_timeout(400)
    page.keyboard.press("s")
    page.wait_for_function(gone, arg=first)
    page.wait_for_timeout(1000)
    second = page.get_attribute(card, "data-testid")
    page.keyboard.press("4")
    page.wait_for_selector('[data-testid="cal-reveal"]')
    page.wait_for_timeout(300)
    page.keyboard.press("Enter")
    _poll(page, lambda: page.locator("#cal-post-fly.is-open").count() == 0
          and page.get_attribute(card, "data-testid") != second)
    page.wait_for_timeout(1500)
    assert page.locator("#cal-post-fly.is-open").count() == 0
    assert page.get_attribute(card, "data-testid") != second


def test_a_dialog_nobody_pressed_for_sends_focus_to_no_old_button(pressing):
    page, _sent = pressing('<button id="old">Old</button><p id="p">Invented</p><div class="k-modal"'
                           ' id="inv" role="dialog" aria-hidden="true"><button>One</button></div>')
    page.locator("#old").click()
    page.locator("#p").click()
    page.evaluate("KUI.openModal('#inv')")
    page.wait_for_timeout(500)
    page.keyboard.press("Escape")
    page.wait_for_timeout(600)
    assert page.evaluate("document.activeElement.id") != "old"
