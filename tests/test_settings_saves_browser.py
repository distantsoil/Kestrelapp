"""The scene, touch and text size choices on the Settings page (issue 311, D-TEST-37907), in
Chromium and WebKit: once things settle, what the panel shows is what the server holds. No Undo,
reload, late answer or failed save loses a choice or puts one back, and the keyboard keeps its
place. Every wait is for an answer or for a state, never for time.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import os
import re
import threading

import pytest

from kestrel.web.pages import settings_prefs
from tests._dialog_cases import CASES, open_case
from tests.browser import wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_dialog_tab_browser import engine, opened  # noqa: F401

pytestmark = [
    pytest.mark.usefixtures("example_operator_profile"),
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
]
SCENES = pytest.mark.parametrize("name", ["scenes"])
BOTH = pytest.mark.parametrize("name", ["scenes", "seasonal-touches"])

# What the server holds, asked past the page's own script: a fresh render of the section.
_STORED = """async () => { const r = await fetch('/settings/section/preferences?stored');
  return JSON.parse(new DOMParser().parseFromString(await r.text(), 'text/html')
    .querySelector('#st-prefs-data').textContent); }"""
# The network, from inside the page: Playwright's own routing does not catch these in WebKit.
# With __down, a save never reaches the server. __hold() keeps the next answer for the section,
# already rendered, until __go(). The next request that starts with __hang is never answered
# (with __sent, the server still gets it; else __late() hands it over after all); with __noread, no
# read of the section comes back.
_NET = """() => {
  const ask = window.fetch, X = XMLHttpRequest.prototype, open = X.open, send = X.send;
  const ours = u => window.__wait && /section\\/preferences$/.test(u);
  window.__hold = () => { window.__wait = true; };
  const held = go => { window.__wait = false; window.__go = go; };
  window.fetch = async (u, o) => {
    if (window.__down && u === '/settings/ui') throw new TypeError('down');
    if (window.__noread && /section\\/preferences$/.test(u)) throw new TypeError('down');
    if (window.__hang && u.startsWith(window.__hang)) {
      window.__hang = null;
      if (window.__sent) await ask.call(window, u, o);
      window.__late = () => ask.call(window, u, { ...o, signal: undefined });
      window.__hung = true;
      return new Promise((_, no) => o.signal && o.signal.addEventListener('abort',
        () => no(new DOMException('no answer', 'AbortError'))));
    }
    const mine = ours(u), r = await ask.call(window, u, o);
    if (mine) await new Promise(held);
    return r;
  };
  X.open = function (m, u) { this.__u = u; return open.apply(this, arguments); };
  X.send = function () {
    const on = this.onload;
    if (ours(this.__u)) this.onload = e => held(() => on.call(this, e));
    return send.apply(this, arguments);
  };
}"""
# The tick boxes of the open manager that are off, by id.
_OFF = """sel => [...document.querySelectorAll(sel + '.is-open [data-mgcb]:not(:checked)')]
  .map(b => b.dataset.mgcb)"""


def start(opened, name):  # noqa: F811
    base, browser, ids, _sent = opened
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    return page, open_case(page, base, CASES[name], ids)


def boxes(page, sel):
    return page.locator(f"{sel}.is-open [data-mgcb]")


def names(page, sel):
    return boxes(page, sel).evaluate_all("bs => bs.map(b => b.dataset.mgcb)")


def off(name, stored, ids):
    """The ids the server has off, among those the manager lists."""
    if name == "scenes":
        return [i for i in ids if i not in stored["rotation"]]
    return [i for i in ids if i in stored["touchesOff"]]


def settled(page, name, sel, want):
    """The panel comes to show `want` off, and the server holds the same."""
    page.wait_for_function(f"([s, w]) => JSON.stringify(({_OFF})(s)) === JSON.stringify(w)",
                           arg=[sel, want])
    key = "rotation" if name == "scenes" else "touchesOff"
    ids = names(page, sel)
    keeps = [i for i in ids if (i in want) == (key == "touchesOff")]
    page.evaluate(f"""async ([k, w]) => {{
      const end = Date.now() + 30000;
      while (JSON.stringify((await ({_STORED})())[k].slice().sort()) !== JSON.stringify(w)
        && Date.now() < end) await new Promise(requestAnimationFrame); }}""", [key, sorted(keeps)])
    assert off(name, page.evaluate(_STORED), ids) == want
    assert page.evaluate(_OFF, sel) == want


def saved(page):
    return page.expect_response("**/settings/ui")


def section(page, pane):
    page.evaluate("p => { location.hash = p; }", pane)
    page.wait_for_selector(f"#st-sec-{pane}:not([hidden])")


def undo(page):
    with page.expect_response("**/settings/undo*") as got:
        page.locator(".k-toast__undo").last.click()
    assert got.value.json()["ok"]


@SCENES
def test_undo_from_another_section_puts_the_scene_back(opened, name):  # noqa: F811
    page, sel = start(opened, name)
    ids = names(page, sel)
    with saved(page):
        boxes(page, sel).nth(1).click()
    page.locator(".k-toast__undo").wait_for()
    page.keyboard.press("Escape")
    section(page, "data")
    undo(page)
    section(page, "preferences")
    page.locator('[data-testid="st-manage-scenes"]').click()
    settled(page, name, sel, [])
    assert boxes(page, sel).nth(1).is_checked()
    with saved(page):  # and the next change is built on what the Undo put back
        boxes(page, sel).nth(3).click()
    settled(page, name, sel, [ids[3]])


@pytest.mark.parametrize("name", ["seasonal-touches"])
def test_undo_from_another_section_turns_the_touches_back_on(opened, name):  # noqa: F811
    page, sel = start(opened, name)
    with saved(page):
        page.locator(f"{sel} [data-mgmaster]").click()
    page.locator(".k-toast__undo").wait_for()
    page.keyboard.press("Escape")
    section(page, "data")
    undo(page)
    section(page, "preferences")
    on = '[data-st-key="ui.touches_enabled"]'
    page.wait_for_function("s => document.querySelector(s).checked", arg=on)
    page.locator('[data-testid="st-manage-touches"]').click()
    page.wait_for_function("s => document.querySelector(s + ' [data-mgmaster]')?.checked", arg=sel)
    assert page.evaluate(_STORED)["touches"] is True


@SCENES
def test_undo_from_another_section_puts_the_text_size_back(opened, name):  # noqa: F811
    page, _sel = start(opened, name)
    page.keyboard.press("Escape")
    with saved(page):
        page.locator('[data-testid="st-size-large"]').click()
    page.locator(".k-toast__undo").wait_for()
    size = "v => document.documentElement.getAttribute('data-text-size') === v"
    page.wait_for_function(size, arg="large")
    section(page, "data")
    undo(page)
    page.wait_for_function(size, arg="default")
    section(page, "preferences")
    page.wait_for_function("""() => document.querySelector('[data-testid="st-size-default"]')
      .getAttribute('aria-pressed') === 'true'""")
    assert page.locator('[data-testid="st-size-large"]').get_attribute("aria-pressed") == "false"
    assert page.evaluate(_STORED)["textSize"] == "default"


@SCENES
def test_a_slow_undo_does_not_put_back_a_newer_choice(opened, name):  # noqa: F811
    """The section the Undo asks for is rendered, then held while another scene is unticked."""
    page, sel = start(opened, name)
    page.evaluate(_NET)
    ids = names(page, sel)
    with saved(page):
        boxes(page, sel).nth(1).click()
    page.locator(".k-toast__undo").wait_for()
    page.evaluate("() => __hold()")
    undo(page)
    page.wait_for_function("() => window.__go")  # rendered before the next choice
    inside = "s => document.querySelector(s).contains(document.activeElement)"
    assert page.evaluate(inside, sel)
    boxes(page, sel).nth(3).focus()  # by keyboard: a mouse click focuses nothing in WebKit
    page.keyboard.press("Space")
    assert not boxes(page, sel).nth(3).is_checked()
    page.evaluate("() => __go()")
    settled(page, name, sel, [ids[3]])
    assert page.evaluate(inside, sel)


@BOTH
def test_a_keyboard_tick_keeps_its_place(opened, name):  # noqa: F811
    page, sel = start(opened, name)
    ids = names(page, sel)
    boxes(page, sel).nth(2).focus()
    page.evaluate("() => { window.__at = document.activeElement; }")
    count = page.locator(f"{sel} .st-mgct > span").first
    before = count.inner_text()
    with saved(page):
        page.keyboard.press("Space")
    page.wait_for_function("([s, t]) => document.querySelector(s + ' .st-mgct > span')"
                           ".textContent !== t", arg=[sel, before])
    settled(page, name, sel, [ids[2]])
    assert page.evaluate("() => __at.isConnected && document.activeElement === __at")


@SCENES
def test_the_message_that_goes_away_leaves_the_keyboard_alone(opened, name):  # noqa: F811
    page, sel = start(opened, name)
    page.locator(f"{sel} [data-mgclr]").focus()
    page.evaluate("() => { window.__at = document.activeElement; }")
    with saved(page):
        page.keyboard.press("Enter")
    says = "s => /^Kept/.test(document.querySelector(s + ' .st-mgct > span').textContent)"
    page.wait_for_function(says, arg=sel)
    page.wait_for_function(f"s => !({says})(s)", arg=sel)
    assert page.evaluate("() => __at.isConnected && document.activeElement === __at")
    assert len(page.evaluate(_STORED)["rotation"]) == 1


@BOTH
def test_a_failed_save_is_shown_as_not_made_and_never_goes_out_later(opened, name):  # noqa: F811
    page, sel = start(opened, name)
    page.evaluate(_NET)
    page.evaluate("() => { window.__down = true; }")
    ids = names(page, sel)
    boxes(page, sel).nth(1).click()
    page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    settled(page, name, sel, [])
    assert boxes(page, sel).nth(1).is_checked()
    page.evaluate("() => { window.__down = false; }")
    with saved(page):
        boxes(page, sel).nth(3).click()
    settled(page, name, sel, [ids[3]])


@BOTH
def test_three_quick_ticks_are_all_kept_and_saved_in_order(opened, name):  # noqa: F811
    """No save starts before the one ahead of it is answered, so none can overtake another."""
    page, sel = start(opened, name)
    ids = names(page, sel)
    log = []
    page.on("request", lambda r: log.append("sent") if r.url.endswith("/settings/ui") else None)
    page.on("requestfinished",
            lambda r: log.append("done") if r.url.endswith("/settings/ui") else None)
    boxes(page, sel).evaluate_all("bs => [1, 2, 3].forEach(i => bs[i].click())")
    settled(page, name, sel, ids[1:4])
    assert log == ["sent", "done"] * 3


# The request that is never answered, whether the server got it, the scenes off at the end, and
# whether the person is told that a change was not saved.
@SCENES
@pytest.mark.parametrize("url, sent, off_after, told", [
    pytest.param("/settings/ui", False, [3], True, id="save"),
    pytest.param("/settings/ui", True, [1, 3], True, id="answer"),
    pytest.param("/settings/undo", False, [1, 3], True, id="undo"),
    pytest.param("/settings/section/preferences", False, [3], False, id="read"),
])
def test_a_request_never_answered_does_not_hold_up_the_next_choice(
        opened, name, url, sent, off_after, told):  # noqa: F811
    page, sel = start(opened, name)
    page.evaluate(_NET)
    page.clock.install()
    ids = names(page, sel)
    hang = "([u, s]) => { window.__hang = u; window.__sent = s; }"
    if url == "/settings/ui":
        page.evaluate(hang, [url, sent])
        boxes(page, sel).nth(1).click()
    else:
        with saved(page):
            boxes(page, sel).nth(1).click()
        page.locator(".k-toast__undo").wait_for()
        page.evaluate(hang, [url, sent])
        page.locator(".k-toast__undo").last.click()
    page.wait_for_function("() => window.__hung")
    boxes(page, sel).nth(3).click()
    page.clock.fast_forward(20_000)
    if told:
        page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    settled(page, name, sel, [ids[i] for i in off_after])
    assert [i for i, on in enumerate(boxes(page, sel).evaluate_all(
        "bs => bs.map(b => b.checked)")) if not on] == off_after


@SCENES
def test_an_undo_whose_read_fails_is_not_saved_over(opened, name):  # noqa: F811
    """The next change waits for a good read; without one it is not sent, and the page says so."""
    page, sel = start(opened, name)
    page.evaluate(_NET)
    ids = names(page, sel)
    with saved(page):
        boxes(page, sel).nth(1).click()
    page.locator(".k-toast__undo").wait_for()
    page.evaluate("() => { window.__noread = true; }")
    undo(page)
    boxes(page, sel).nth(3).click()
    page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    page.wait_for_function("([s, i]) => document.querySelector(s + ` [data-mgcb=${i}]`).checked",
                           arg=[sel, ids[3]])
    assert off(name, page.evaluate(_STORED), ids) == []  # the Undo stands, nothing was sent
    page.evaluate("() => { window.__noread = false; }")
    with saved(page):
        boxes(page, sel).nth(3).click()
    settled(page, name, sel, [ids[3]])


@SCENES
@pytest.mark.parametrize("control, url, sent", [
    pytest.param("#st-vol", "/settings/ui", False, id="volume"),
    pytest.param('[data-st-key="desktop"]', "/settings/prefs/notify", True, id="switch"),
])
def test_a_control_whose_save_is_never_answered_shows_what_the_server_has(
        opened, name, control, url, sent):  # noqa: F811
    page, _sel = start(opened, name)
    page.keyboard.press("Escape")
    page.evaluate(_NET)
    page.clock.install()
    look = "el => el.type === 'range' ? el.value : el.checked"
    before = page.locator(control).evaluate(look)
    page.evaluate("([u, s]) => { window.__hang = u; window.__sent = s; }", [url, sent])
    page.locator(control).evaluate("""el => { if (el.type !== 'range') { el.click(); return; }
      el.value = 15; el.dispatchEvent(new Event('change', { bubbles: true })); }""")
    page.wait_for_function("() => window.__hung")
    assert page.locator(control).evaluate(look) != before
    with page.expect_response("**/settings/section/preferences"):
        page.clock.fast_forward(20_000)
    page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    want = (not before) if sent else before  # the server got the switch, not the volume
    page.wait_for_function("([s, w]) => { const el = document.querySelector(s);"
                           " return (el.type === 'range' ? el.value : el.checked) === w; }",
                           arg=[control, want])
    held = page.evaluate("""async s => {
      const r = await fetch('/settings/section/preferences?stored');
      const el = new DOMParser().parseFromString(await r.text(), 'text/html').querySelector(s);
      return el.type === 'range' ? el.value : el.checked; }""", control)
    assert held == want


# ------------------------------------------------------------------ every control of the section
# What the section's controls show, by the name the snapshot gives each.
_SHOWN = """() => {
  const on = s => document.querySelector(s + '[aria-checked="true"]');
  const $ = s => document.querySelector(s);
  return { volume: +$('#st-vol').value / 100, scheme: on('[data-st-scheme]')?.dataset.stScheme,
    avatar: on('[data-st-avatar]')?.dataset.stAvatar, matches: $('[data-st-key="matches"]').checked,
    quiet: { enabled: $('[data-st-quiet-toggle]').checked, end: $('[data-st-quiet="end"]').value,
      start: $('[data-st-quiet="start"]').value },
    tracks: [...document.querySelectorAll('[data-st-track]')].filter(b => b.checked)
      .map(b => b.dataset.stTrack),
    textSize: $('[data-st-ui-seg="ui.text_size"] [aria-pressed="true"]')?.value }; }"""
QUIET_ON = {"enabled": True, "start": "21:00", "end": "07:00"}
QUIET = '[data-st-quiet-toggle] + .k-switch__track'


def until(page, check, arg=None):
    """Wait for `check`, a function that asks the server. Not wait_for_function: it takes the
    promise of an async function for a yes."""
    assert page.evaluate(f"""async a => {{
      const end = Date.now() + 30000;
      while (!await ({check})(a)) {{
        if (Date.now() > end) return false;
        await new Promise(requestAnimationFrame);
      }}
      return true; }}""", arg), arg


def shows(page, name, want):
    """The control comes to show `want`, the server holds it, and it still shows it. Returns what
    the server holds and what the page shows, read once more."""
    both = f"""async n => {{
      const flat = v => v && v.end ? {{ enabled: v.enabled, start: v.start, end: v.end }} : v;
      return [flat((await ({_STORED})())[n]), flat(({_SHOWN})()[n])]; }}"""
    until(page, f"""async ([n, w]) =>
      JSON.stringify(await ({both})(n)) === JSON.stringify([w, w])""", [name, want])
    return page.evaluate(both, name)


def turn(page, control, value=None):
    """Use one control as a person does: `value` for a list or the slider, else a press."""
    if value is None:
        page.locator(control).click()
    elif control == "#st-vol":
        page.fill(control, value)
    else:
        page.select_option(control, value)


def prefs(opened, name):  # noqa: F811
    """The section with no manager open, and the network in the test's hands."""
    page, _sel = start(opened, name)
    page.keyboard.press("Escape")
    page.evaluate(_NET)
    return page


@SCENES
def test_quiet_hours_turn_on_and_keep_their_times(opened, name):  # noqa: F811
    page = prefs(opened, name)
    turn(page, QUIET)
    page.locator(".k-toast", has_text="Quiet hours are on.").wait_for()
    shows(page, "quiet", QUIET_ON)
    turn(page, '[data-testid="st-quiet-start"]', "22:00")
    shows(page, "quiet", {**QUIET_ON, "start": "22:00"})
    page.locator(".k-toast__undo").last.click()
    shows(page, "quiet", QUIET_ON)
    turn(page, QUIET)
    shows(page, "quiet", {**QUIET_ON, "enabled": False})
    assert page.locator('[data-testid="st-quiet-start"]').is_disabled()


@SCENES
def test_quiet_hours_waiting_for_a_slow_undo_are_not_put_back(opened, name):  # noqa: F811
    page = prefs(opened, name)
    with saved(page):
        turn(page, '[data-testid="st-av-star"]')
    page.locator(".k-toast__undo").wait_for()
    page.evaluate("() => __hold()")
    undo(page)
    page.wait_for_function("() => window.__go")
    turn(page, QUIET)
    turn(page, '[data-testid="st-quiet-end"]', "08:00")
    page.evaluate("() => __go()")
    want = {**QUIET_ON, "end": "08:00"}
    assert shows(page, "quiet", want) == [want, want]


@SCENES
@pytest.mark.parametrize("waits_for", ["undo", "timeout"])
def test_a_redraw_never_puts_back_the_volume_that_is_waiting(opened, name, waits_for):  # noqa: F811
    """The section is read again while the slider's change waits its turn."""
    page = prefs(opened, name)
    if waits_for == "undo":
        with saved(page):
            turn(page, '[data-testid="st-av-star"]')
        page.locator(".k-toast__undo").wait_for()
        page.evaluate("() => __hold()")
        undo(page)
        page.wait_for_function("() => window.__go")
        turn(page, "#st-vol", "15")
        page.evaluate("() => __go()")
    else:
        page.clock.install()
        page.evaluate("() => { window.__hang = '/settings/ui'; }")
        turn(page, '[data-testid="st-av-star"]')
        page.wait_for_function("() => window.__hung")
        turn(page, "#st-vol", "15")
        page.clock.fast_forward(20_000)
        page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    shows(page, "volume", 0.15)
    shows(page, "avatar", "initial")
    assert page.locator("#st-vol-t").inner_text() == "15%"


@SCENES
def test_a_switch_waiting_in_another_section_is_not_put_back(opened, name):  # noqa: F811
    page = prefs(opened, name)
    page.clock.install()
    section(page, "computer")
    page.clock.run_for(100)  # the entry motion's two frames: the switches show what is saved
    url, other = "/settings/computer/option", '[data-st-key="tray"]'
    before = page.locator(other).is_checked()
    page.evaluate("u => { window.__hang = u; }", url)
    page.locator('[data-st-key="updates"] + .k-switch__track').click()
    page.wait_for_function("() => window.__hung")
    page.locator(f"{other} + .k-switch__track").click()
    page.evaluate("u => { window.__hung = false; window.__hang = u; window.__sent = true;"
                  " window.__was = document.querySelector('[data-st-key=\"tray\"]'); }", url)
    # What the new switch shows once htmx has put it in, before anything later puts it right.
    page.evaluate("""() => document.addEventListener('htmx:afterSwap', () => queueMicrotask(() => {
      const el = document.querySelector('[data-st-key="tray"]');
      if (el !== window.__was && window.__first === undefined) window.__first = el.checked; }))""")
    page.clock.fast_forward(16_000)
    page.wait_for_function("() => window.__hung && window.__first !== undefined")
    assert page.evaluate("() => window.__first") is not before
    page.clock.run_for(100)
    assert page.locator(other).is_checked() is not before


@SCENES
@pytest.mark.parametrize("how", ["late", "undo"])
def test_a_key_being_typed_is_never_cleared_by_another_switch(opened, name, how):  # noqa: F811
    """A name, an address and a key typed for Other service and not saved, then the answer to a
    switch in another card of the section: a save given up, or an Undo."""
    page = prefs(opened, name)
    section(page, "computer")
    page.locator('[data-testid="st-mode-online"]').click()
    page.wait_for_function("() => !document.querySelector('#st-online').inert")
    # The online part opens above the switch: WebKit can miss it while it moves (D-TEST-40273).
    wait_for_layout(page)
    page.locator("#st-online.is-on").wait_for()
    wait_for_layout(page)
    switch = page.locator('[data-st-key="tray"]')
    before = switch.is_checked()
    press = page.locator('[data-st-key="tray"] + .k-switch__track')
    said = page.locator(".k-toast", has_text=re.compile("the tray|the window"))
    if how == "undo":
        press.click()
        said.locator(".k-toast__undo").wait_for()
    page.locator('[data-st-svc="other"]').click()
    typed = {"#st-own-name": "Invented name", "#st-key": "typed-invented-key-123456",
             "#st-base-url": "https://typed-not-saved.example/v1"}
    for field, text in typed.items():
        page.locator(field).fill(text)
    page.evaluate("() => { window.__was = document.querySelector('[data-st-key=\"tray\"]'); }")
    if how == "undo":
        said.locator(".k-toast__undo").evaluate("b => b.click()")
        page.locator(".k-toast", has_text="Put back.").wait_for()
    else:
        page.clock.install()
        page.evaluate("() => { window.__hang = '/settings/computer/option'; }")
        press.evaluate("b => b.click()")
        page.wait_for_function("() => window.__hung")
        page.locator("#st-base-url").focus()
        page.clock.fast_forward(20_000)
        page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    page.wait_for_function("() => !window.__was.isConnected")  # the switch was drawn again
    page.wait_for_function("w => document.querySelector('[data-st-key=\"tray\"]').checked === w",
                           arg=before)
    assert {f: page.locator(f).input_value() for f in typed} == typed
    assert page.locator("#st-other-fields").is_visible()
    assert page.evaluate("() => document.activeElement.id") == "st-base-url"


@SCENES
def test_a_save_that_arrives_after_it_was_given_up_replaces_nothing_newer(opened, name):  # noqa: F811
    page, sel = start(opened, name)
    page.evaluate(_NET)
    page.clock.install()
    ids = names(page, sel)
    page.evaluate("() => { window.__hang = '/settings/ui'; }")
    boxes(page, sel).nth(1).click()
    page.wait_for_function("() => window.__hung")
    page.clock.fast_forward(20_000)
    page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    with saved(page):
        boxes(page, sel).nth(3).click()
    settled(page, name, sel, [ids[3]])
    assert page.evaluate("async () => (await (await __late()).json()).ok") is False
    settled(page, name, sel, [ids[3]])


# What the first tab does, what the second then tries, and what both hold at the end.
@SCENES
@pytest.mark.parametrize("what, first, second, held, after", [
    pytest.param("textSize", ('[data-testid="st-size-large"]',), ('[data-testid="st-size-small"]',),
                 "large", "small", id="text-size"),
    pytest.param("scheme", ('[data-testid="st-scheme-teal"]',), ('[data-testid="st-scheme-plum"]',),
                 "teal", "plum", id="scheme"),
    pytest.param("avatar", ('[data-testid="st-av-star"]',), ('[data-testid="st-av-sun"]',),
                 "star", "sun", id="picture"),
    pytest.param("volume", ("#st-vol", "15"), ("#st-vol", "80"), 0.15, 0.8, id="volume"),
    pytest.param("quiet", (QUIET,), ('[data-testid="st-quiet-end"]', "08:00"), QUIET_ON,
                 {**QUIET_ON, "end": "08:00"}, id="quiet-hours"),
])
def test_a_second_open_tab_does_not_overwrite_the_first(
        opened, name, what, first, second, held, after):  # noqa: F811
    other = prefs(opened, name)
    page = prefs(opened, name)
    turn(other, *first)
    shows(other, what, held)
    if what == "quiet":  # the times can be chosen only while the switch is on
        page.locator(second[0]).evaluate("el => { el.disabled = false; }")
    turn(page, *second)
    page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    assert shows(page, what, held) == [held, held]
    turn(page, *second)
    assert shows(page, what, after) == [after, after]


def leave(page, how, opened):  # noqa: F811
    """Reload, or close the window and open Settings in a new one once the changes landed."""
    if how == "reload":
        page.reload()
    else:
        page.close()
        page = opened[1].new_page(viewport={"width": 1280, "height": 900})
        page.goto(f"{opened[0]}/settings#preferences")
        until(page, f"""async () => {{ const s = await ({_STORED})();
          return s.scheme === 'teal' && s.volume === 0.15 && s.quiet.enabled && !s.matches
            && s.rotation.length === s.order.length - 2; }}""")
        page.reload()
    page.wait_for_selector("#st-sec-preferences:not([hidden])")
    return page


@SCENES
@pytest.mark.parametrize("how", ["reload", "close"])
@pytest.mark.parametrize("sent", [True, False], ids=["answer", "save"])
def test_changes_still_waiting_when_the_window_goes_are_kept(opened, name, how, sent):  # noqa: F811
    """The first save is never answered (or never arrives); the other changes wait behind it."""
    page, sel = start(opened, name)
    page.evaluate(_NET)
    ids = names(page, sel)
    page.evaluate("s => { window.__hang = '/settings/ui'; window.__sent = s; }", sent)
    boxes(page, sel).nth(1).click()
    page.wait_for_function("() => window.__hung")
    boxes(page, sel).nth(3).click()
    page.keyboard.press("Escape")
    turn(page, "#st-vol", "30")
    turn(page, "#st-vol", "15")
    turn(page, QUIET)
    page.locator('[data-st-key="matches"]').click()
    turn(page, '[data-testid="st-scheme-teal"]')
    page = leave(page, how, opened)
    assert shows(page, "volume", 0.15) == [0.15, 0.15]
    assert shows(page, "quiet", QUIET_ON) == [QUIET_ON, QUIET_ON]
    assert shows(page, "matches", False) == [False, False]
    assert shows(page, "scheme", "teal") == ["teal", "teal"]
    page.locator('[data-testid="st-manage-scenes"]').click()
    settled(page, name, sel, [ids[1], ids[3]])


@SCENES
def test_only_what_is_sent_as_the_window_goes_is_kept_alive_past_it(opened, name):  # noqa: F811
    """A browser allows few such requests at once, so an ordinary save is not one. The save in
    flight can be cut off with the window, so it is sent again as one (D-UI-39623)."""
    page = prefs(opened, name)
    page.evaluate("""() => { const ask = window.fetch; window.__posts = [];
      window.fetch = (u, o) => {
        if (u === '/settings/ui') window.__posts.push([JSON.parse(o.body).value, o.keepalive]);
        return ask(u, o); };
      window.__hang = '/settings/ui'; }""")
    turn(page, "#st-vol", "15")
    page.wait_for_function("() => window.__hung")
    assert page.evaluate("() => window.__posts") == [[0.15, False]]
    page.evaluate("() => { window.dispatchEvent(new Event('pagehide')); }")
    assert page.evaluate("() => window.__posts") == [[0.15, False], [0.15, True]]


@SCENES
def test_an_undo_still_waiting_when_the_window_goes_is_made(opened, name):  # noqa: F811
    page = prefs(opened, name)
    with saved(page):
        turn(page, '[data-testid="st-size-large"]')
    page.locator(".k-toast__undo").wait_for()
    page.evaluate("() => { window.__hang = '/settings/ui'; }")
    turn(page, "#st-vol", "15")
    page.wait_for_function("() => window.__hung")
    page.locator(".k-toast__undo").last.click()
    page = leave(page, "reload", opened)
    assert shows(page, "textSize", "default") == ["default", "default"]


@SCENES
@pytest.mark.parametrize("what, control, url", [
    pytest.param("scheme", '[data-testid="st-scheme-teal"]', "/settings/prefs/scheme", id="scheme"),
    pytest.param("avatar", '[data-testid="st-av-star"]', "/settings/ui", id="picture"),
    pytest.param("tracks", '[data-st-track="consulting"] + .k-switch__track',
                 "/settings/prefs/tracks", id="track"),
])
def test_a_choice_never_answered_is_given_up_and_the_next_one_is_saved(
        opened, name, what, control, url):  # noqa: F811
    page = prefs(opened, name)
    page.clock.install()
    before = page.evaluate(_STORED)[what]
    page.evaluate("u => { window.__hang = u; }", url)
    turn(page, control)
    page.wait_for_function("() => window.__hung")
    turn(page, '[data-testid="st-size-large"]')
    page.clock.fast_forward(20_000)
    page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    assert shows(page, "textSize", "large") == ["large", "large"]
    assert shows(page, what, before) == [before, before]


MOTION = '[data-st-key="ui.reduce_motion"] + .k-switch__track'
_RESET = """async () => { for (const [key, value] of [['notify.sound_volume', 0.6],
    ['ui.reduce_motion', false], ['ui.classic_nav', true]])
  await fetch('/settings/ui', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ key, value }) }); }"""


@SCENES
@pytest.mark.parametrize("worker", ["allow", "block"])
@pytest.mark.parametrize("how", ["reload", "script", "link", "back", "close"])
@pytest.mark.parametrize("first", ["unsent", "unanswered"])
def test_what_waits_as_the_page_goes_reaches_the_server_once(
        opened, name, worker, how, first, monkeypatch):  # noqa: F811
    """Several pages in one browser, with Kestrel's own service worker and without. The first save
    never leaves the page, or the server has it and is slow to answer; the volume waits behind."""
    base, browser, _ids, _sent = opened
    came, tasks, left, real = [], [], threading.Event(), settings_prefs._json
    left.set()

    async def listed(request):
        body = await real(request)
        came.append((body.get("key"), body.get("value")))
        tasks.append(asyncio.current_task())
        if body.get("key") == "ui.reduce_motion":  # until the page has left
            await asyncio.to_thread(left.wait, 30)
        return body

    monkeypatch.setattr(settings_prefs, "_json", listed)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, service_workers=worker)
    watch = ctx.new_page()
    watch.goto(f"{base}/help")
    for _ in range(4):
        watch.evaluate(_RESET)
        page = ctx.new_page()
        page.goto(f"{base}/help")
        page.goto(f"{base}/settings#preferences")
        page.wait_for_selector(MOTION)
        page.wait_for_function("w => !w || navigator.serviceWorker.controller",
                               arg=worker == "allow")
        page.wait_for_load_state("networkidle")
        came.clear()
        if first == "unsent":
            page.evaluate(_NET)
            page.evaluate("() => { window.__hang = '/settings/ui'; }")
            turn(page, MOTION)
            page.wait_for_function("() => window.__hung")
        else:
            left.clear()
            with page.expect_request("**/settings/ui"):
                turn(page, MOTION)
        turn(page, "#st-vol", "30")
        turn(page, "#st-vol", "15")
        if how == "reload":
            page.reload()
        elif how == "script":
            with page.expect_navigation():
                page.evaluate("() => { setTimeout(() => location.reload()); }")
        elif how == "link":
            with page.expect_navigation():
                page.locator('a[href="/profile"]').first.click()
        elif how == "back":
            page.go_back()
        else:
            page.close()
        left.set()
        until(watch, f"""async () => {{ const s = await ({_STORED})();
          return s.volume === 0.15 && s.reduceMotion; }}""")
        watch.wait_for_timeout(300)  # a late copy would be here by now
        for _wait in range(1000):  # and has been dealt with: the next round starts clean
            if all(t.done() for t in tasks):
                break
            watch.wait_for_timeout(20)
        assert all(t.done() for t in tasks)
        stored = watch.evaluate(_STORED)
        assert (stored["volume"], stored["reduceMotion"]) == (0.15, True)
        assert [v for k, v in came if k == "notify.sound_volume"] == [0.15]
        page.close()
    ctx.close()


@SCENES
def test_a_save_that_fails_when_the_page_stays_after_all_is_told(opened, name):  # noqa: F811
    """A download, say: the page was told it may go, and did not."""
    page = prefs(opened, name)
    page.clock.install()
    page.evaluate("() => { window.__down = true; dispatchEvent(new Event('beforeunload')); }")
    turn(page, MOTION)
    page.clock.fast_forward(16_000)
    page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    page.wait_for_function(
        "() => !document.querySelector('[data-st-key=\"ui.reduce_motion\"]').checked")
    assert page.evaluate(_STORED)["reduceMotion"] is False


_COLORS = """() => [localStorage.getItem('kestrel-scheme'),
  document.documentElement.getAttribute('data-scheme')]"""


@SCENES
def test_another_tabs_color_scheme_is_not_put_back(opened, name):  # noqa: F811
    base, browser, _ids, _sent = opened
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    a, b = ctx.new_page(), ctx.new_page()
    for tab, scheme in ((a, "teal"), (b, "plum")):
        tab.goto(f"{base}/settings#preferences")
        turn(tab, f'[data-testid="st-scheme-{scheme}"]')
        tab.locator(".k-toast", has_text="selected.").wait_for()
    turn(a, MOTION)  # an unrelated switch in the first tab
    until(a, f"async () => (await ({_STORED})()).reduceMotion")
    a.locator(".k-toast").nth(1).wait_for()
    b.reload()
    assert b.evaluate(_COLORS) == ["plum", "plum"]
    assert b.evaluate(_STORED)["scheme"] == "plum"
    ctx.close()


@SCENES
def test_the_colors_follow_the_saved_scheme_after_an_undo_or_a_failed_save(
        opened, name):  # noqa: F811
    page = prefs(opened, name)
    before = page.evaluate(_STORED)["scheme"]
    turn(page, '[data-testid="st-scheme-teal"]')
    assert page.evaluate(_COLORS) == ["teal", "teal"]  # at once
    page.locator(".k-toast__undo").click()
    page.wait_for_function(f"w => ({_COLORS})()[1] === w", arg=before)
    page.clock.install()
    page.evaluate("() => { window.__hang = '/settings/prefs/scheme'; }")
    turn(page, '[data-testid="st-scheme-plum"]')
    page.wait_for_function("() => window.__hung")
    page.clock.fast_forward(20_000)
    page.locator(".k-toast", has_text="Could not save that. Try again.").wait_for()
    page.wait_for_function(f"w => ({_COLORS})()[1] === w", arg=before)
    assert page.evaluate(_COLORS) == [before, before]
