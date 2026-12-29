"""Tab and Shift+Tab in every modal dialog (issue 311, D-TEST-37903), in Chromium and WebKit: focus
never leaves the open dialog, every control is reached both ways, and nothing is sent by opening,
tabbing through or closing it. The dialogs are the cases in tests/_dialog_cases.py.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest

from kestrel.web import desktop_bridge
from tests._dialog_cases import CASES, OPEN_JS, open_case, prepare, settle
from tests.browser import _wrap_browser, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.shot_dir import save_shot
from tests.test_layout_crawl_browser import _CONTROLS_JS, _SEEN_JS, next_frame

pytestmark = [
    pytest.mark.usefixtures("example_operator_profile"),
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
]

_AT_JS = """sel => { const d = document.querySelector(sel), a = document.activeElement;
  return {inside: d.contains(a), at: a.getAttribute('data-crawl-i'),
          on: a.tagName.toLowerCase() + (a.id ? '#' + a.id : '')}; }"""


def tab_problems(page, sel: str) -> list[str]:
    """What is wrong with the keyboard in the open dialog, both ways round."""
    controls = page.evaluate(_CONTROLS_JS, sel)
    if not controls:
        return ["it has no control to reach"]
    out = []
    for key in ("Tab", "Shift+Tab"):
        reached = set()
        for _ in range(len(controls) + 2):
            page.keyboard.press(key)
            at = page.evaluate(_AT_JS, sel)
            if not at["inside"]:
                out.append(f"{key} left it for {at['on']}")
                break
            if at["at"] is not None:
                reached.add(int(at["at"]))
        groups = {c["group"] for c in controls if c["group"] and c["i"] in reached}
        out += [f"{key} never reached {c['name']}" for c in controls
                if c["i"] not in reached and c["group"] not in groups]
    return out


@pytest.fixture(params=["chromium", "webkit"])
def engine(request):
    return request.param


@pytest.fixture
def opened(request, monkeypatch, engine):
    """The case's data and its server first: Playwright then owns the thread's loop."""
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server

    case = CASES[request.node.callspec.params["name"]]
    ids, sent = prepare(case, monkeypatch)
    desktop_bridge.set_quit_handler(lambda: None)  # renders the Quit confirmation
    try:
        with running_server(worker=False) as base, sync_playwright() as p:
            if engine == "chromium":
                browser = launch_sync(p)
            else:
                try:
                    browser = _wrap_browser(p.webkit.launch())
                except Error as exc:  # not installed: say so, never pass silently
                    pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")
            yield base, browser, ids, sent
            browser.close()
    finally:
        desktop_bridge.set_quit_handler(None)


@pytest.mark.parametrize("name", list(CASES))
def test_tab_stays_in_the_dialog_reaches_every_control_and_sends_nothing(opened, name):
    case = CASES[name]
    base, browser, ids, sent = opened
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    sel = open_case(page, base, case, ids)
    save_shot(page, f"dialog-{name}", full_page=False)
    # /api/ui-event is the app's own diagnostics log, on this computer: which dialog opened.
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url.removeprefix(base))
            if not r.url.startswith(base) or (r.method not in ("GET", "HEAD")
                                              and not r.url.endswith("/api/ui-event")) else None)
    assert tab_problems(page, sel) == []
    if case.close:
        page.locator(case.close).click()
    else:
        page.keyboard.press("Escape")
    page.wait_for_function(f"sel => !({OPEN_JS})(sel)", arg=sel)
    settle(page)
    assert posts == list(case.tells)
    assert sent == []


# Where the dialog is scrolled to, and which controls are wholly inside its scrolling box.
_VIEW_JS = """sel => {
  const d = document.querySelector(sel);
  const boxes = [d, ...d.querySelectorAll('*')].filter(b => b.tagName !== 'TEXTAREA' &&
    ['auto', 'scroll'].includes(getComputedStyle(b).overflowY));
  const inside = c => boxes.filter(b => b.contains(c)).every(b => {
    const r = c.getBoundingClientRect(), o = b.getBoundingClientRect();
    return r.top >= o.top + 26 && r.bottom <= o.bottom - 26; });
  return {tops: boxes.map(b => b.scrollTop),
          whole: [...d.querySelectorAll('[data-crawl-i]')].filter(inside)
            .map(c => +c.dataset.crawlI)};
}"""


@pytest.mark.parametrize("name", ["offer", "story", "profile-story", "application-add"])
def test_tab_shows_the_whole_field_and_never_scrolls_for_one_in_view(opened, name):
    """D-TEST-37906: in a short window, the field Tab reaches is in sight, and the dialog stays
    where it is when the field already was."""
    base, browser, ids, sent = opened
    page = browser.new_page(viewport={"width": 512, "height": 384})
    sel = open_case(page, base, CASES[name], ids)
    controls = page.evaluate(_CONTROLS_JS, sel)
    out = []
    for key in ("Tab", "Shift+Tab"):
        for _ in controls:
            before = page.evaluate(_VIEW_JS, sel)
            page.keyboard.press(key)
            next_frame(page)
            i = int(page.evaluate(_AT_JS, sel)["at"])
            after = page.evaluate(_VIEW_JS, sel)
            if not page.evaluate(_SEEN_JS, [sel, i, False]):
                out.append(f"{key} left {controls[i]['name']} out of sight")
            if i in before["whole"] and after["tops"] != before["tops"]:
                out.append(f"{key} scrolled for {controls[i]['name']}, which was in view")
    assert out == []
    assert sent == []


@pytest.mark.parametrize("name", ["offer"])
def test_a_field_tab_scrolls_to_keeps_its_whole_focus_ring(opened, name):
    """The ring is 4 px wide with its gap, and the scrolling box would cut it off (D-TEST-37906)."""
    base, browser, ids, _sent = opened
    page = browser.new_page(viewport={"width": 512, "height": 384})
    open_case(page, base, CASES[name], ids)
    while page.evaluate("() => document.activeElement.name") != "base":
        page.keyboard.press("Tab")
    next_frame(page)
    assert page.evaluate("""() => { const f = document.activeElement;
      return f.closest('.k-modal__body').getBoundingClientRect().bottom
        - f.getBoundingClientRect().bottom; }""") >= 3.5


@pytest.mark.parametrize("name", ["story"])
def test_a_field_tab_scrolls_to_in_the_story_sheet_stops_clear_of_the_edge(opened, name):
    """The sheet's scroll-padding-block: 24 px above and below what Tab scrolls to, except where
    the sheet has no more to scroll."""
    base, browser, ids, _sent = opened
    page = browser.new_page(viewport={"width": 512, "height": 384})
    sel = open_case(page, base, CASES[name], ids)
    gaps = []
    for key in ("Tab", "Shift+Tab"):
        for _ in page.evaluate(_CONTROLS_JS, sel):
            top = page.evaluate("() => document.querySelector('.pp-sheet__body').scrollTop")
            page.keyboard.press(key)
            next_frame(page)
            at = page.evaluate("""top => {
              const b = document.querySelector('.pp-sheet__body'), f = document.activeElement;
              const o = b.getBoundingClientRect(), r = f.getBoundingClientRect();
              const end = b.scrollTop < 1 || b.scrollTop + b.clientHeight > b.scrollHeight - 1;
              return !b.contains(f) || b.scrollTop === top || end || r.height > o.height - 48
                ? null : Math.min(r.top - o.top, o.bottom - r.bottom); }""", top)
            gaps += [] if at is None else [at]
    assert gaps and min(gaps) >= 23.5


# One /status/rail answer lands and settles, as the poll's does, without waiting for its timer.
_RAIL_JS = """() => new Promise(done => {
  document.addEventListener('htmx:afterSettle', function on(e) {
    if (e.target.id !== 'rail') return;
    document.removeEventListener('htmx:afterSettle', on);
    setTimeout(done);
  });
  htmx.ajax('GET', '/status/rail', {source: '#rail', target: '#rail', swap: 'innerHTML'});
})"""


@pytest.mark.parametrize("name", ["scenes", "seasonal-touches"])
def test_a_rail_poll_leaves_an_open_manager_and_its_focus_alone(opened, name):
    """D-TEST-37907: the poll has nothing to do with the manager, so nothing in it is redrawn."""
    base, browser, ids, _sent = opened
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    sel = open_case(page, base, CASES[name], ids)
    page.locator(f"{sel} [data-mgrow]").nth(2).click()
    page.locator(f"{sel} [data-mgcb]").nth(3).focus()
    page.evaluate("() => { window.__at = document.activeElement; }")
    page.evaluate(_RAIL_JS)
    assert page.evaluate("() => __at.isConnected && document.activeElement === __at")


@pytest.mark.parametrize("name", ["scenes", "seasonal-touches"])
def test_a_choice_saved_before_a_rail_poll_is_not_lost_by_the_next_one(opened, name):
    """D-TEST-37907: a poll put back the choices the page had loaded with, so the next tick saved
    over the last one."""
    base, browser, ids, _sent = opened
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    sel = open_case(page, base, CASES[name], ids)
    boxes = page.locator(f"{sel} [data-mgcb]")
    for n in (1, 2):
        with page.expect_response("**/settings/ui"):
            boxes.nth(n).click()
        page.evaluate(_RAIL_JS)
    page.reload()
    wait_for_layout(page)
    open_case(page, base, CASES[name], ids)
    assert [boxes.nth(n).is_checked() for n in range(4)] == [True, False, False, True]


@pytest.mark.parametrize("name", ["scenes"])  # a seasonal touch is saved without an Undo
def test_undo_redraws_an_open_manager_with_what_was_put_back(opened, name):
    """The case the redraw was written for: Undo loads the section again."""
    base, browser, ids, _sent = opened
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    sel = open_case(page, base, CASES[name], ids)
    box = page.locator(f"{sel}.is-open [data-mgcb]").nth(1)
    box.click()
    undo = page.locator(".k-toast__undo")
    undo.wait_for()
    assert not box.is_checked()
    with page.expect_response("**/settings/section/preferences*"):
        undo.click()
    page.wait_for_function(
        "sel => document.querySelectorAll(sel + '.is-open [data-mgcb]')[1]?.checked", arg=sel)


_BROKEN = """html => {
  const d = document.createElement('div');
  d.id = 'broken';
  d.innerHTML = html;
  document.body.appendChild(d);
  d.querySelector('button').focus();
}"""


@pytest.mark.parametrize("name", ["quit"])
def test_a_dialog_that_lets_tab_out_or_skips_a_control_is_reported(opened, name):
    """The check can fail: a dialog no manager holds lets Tab out, and one that moves focus only
    between two of its three buttons is told which one it skips."""
    base, browser, _ids, _sent = opened
    page = browser.new_page()
    page.goto(f"{base}/help")
    wait_for_layout(page)
    page.evaluate(_BROKEN, "<button>One</button><button>Two</button>")
    assert any("left it for" in p for p in tab_problems(page, "#broken"))
    page.evaluate("() => document.getElementById('broken').remove()")
    page.evaluate(_BROKEN, "<button>One</button><button>Two</button><button>Three</button>")
    page.evaluate("""() => {
      const d = document.getElementById('broken'), b = d.querySelectorAll('button');
      d.addEventListener('keydown', e => { if (e.key !== 'Tab') return; e.preventDefault();
        (document.activeElement === b[0] ? b[1] : b[0]).focus(); });
    }""")
    assert tab_problems(page, "#broken") == [
        'Tab never reached button "Three"', 'Shift+Tab never reached button "Three"']
