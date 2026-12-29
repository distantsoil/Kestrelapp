"""The Run now dialog never clips or sticks when showModal is missing or throws (hotfix, 0.7.7
report): it shows fixed inside the viewport with its heading, options and buttons, Cancel works,
Escape and a scrim click close and remove it, and opening twice never stacks two.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest

from tests.browser import _wrap_browser, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = [
    pytest.mark.usefixtures("example_operator_profile"),
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
]

DLG = "[data-testid=run-now-dialog]"
STUBS = {
    "missing": "delete HTMLDialogElement.prototype.showModal;",
    "throws": ("HTMLDialogElement.prototype.showModal = function () {"
               " throw new DOMException('no', 'InvalidStateError'); };"),
}


def _migrate() -> None:
    import asyncio

    from kestrel.db import migrate
    from kestrel.db.engine import reset_engine

    async def go():
        await reset_engine()
        migrate.run_migrations()
        await reset_engine()

    asyncio.run(go())


@pytest.fixture
def live():
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    _migrate()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser
        browser.close()


@pytest.fixture
def live_webkit():
    """The desktop app on macOS is WKWebView; WebKit is the closest engine to it here."""
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server

    _migrate()
    with running_server(worker=False) as base, sync_playwright() as p:
        try:
            browser = _wrap_browser(p.webkit.launch())
        except Error as exc:  # not installed: say so, never pass silently
            pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")
        yield base, browser
        browser.close()


def _tall_enough(live_pair, height=900):
    base, browser = live_pair
    ctx = browser.new_context(viewport={"width": 1440, "height": height})
    try:
        page = ctx.new_page()
        page.goto(f"{base}/")
        page.wait_for_selector("[data-testid=scan-now]")
        _open(page)
        m = page.evaluate("""() => {
          const d = document.querySelector('[data-testid=run-now-dialog]');
          const body = d.querySelector('.sf-body');
          return {dlg: d.getBoundingClientRect().height, scroll: d.scrollHeight,
                  body: body.getBoundingClientRect().height, bodyScroll: body.scrollHeight,
                  foot: d.querySelector('.sf-foot').getBoundingClientRect().bottom,
                  top: d.getBoundingClientRect().top, vh: innerHeight}; }""")
        # Every option and the buttons show: the body is not scrolling at a tall window, and
        # the footer sits inside the viewport.
        # (the body may scroll only when the dialog fills the window: a genuinely short window)
        assert m["body"] >= m["bodyScroll"] - 1 or m["dlg"] >= m["vh"] - 40, m
        assert m["dlg"] > 200 and m["foot"] <= m["vh"], m
        return True
    finally:
        ctx.close()


def test_dialog_is_tall_enough_for_its_content_chromium(live):
    assert _tall_enough(live)


def test_dialog_is_tall_enough_for_its_content_webkit(live_webkit):
    assert _tall_enough(live_webkit)


def _open(page):
    page.get_by_test_id("scan-now").click()
    page.wait_for_selector(DLG)
    wait_for_layout(page)


def _inside(page):
    r = page.evaluate("""() => {
      const r = document.querySelector('[data-testid=run-now-dialog]').getBoundingClientRect();
      return [r.top, r.left, r.bottom, r.right, innerHeight, innerWidth]; }""")
    top, left, bottom, right, vh, vw = r
    assert top >= 0 and left >= 0 and bottom <= vh and right <= vw and right - left > 200, r
    return True


@pytest.mark.parametrize("mode", ["missing", "throws"])
@pytest.mark.parametrize("size", [(1280, 900), (420, 800)])
def test_fallback_dialog_is_whole_in_the_viewport_and_dismisses(live, mode, size):
    assert _fallback_whole(live, mode, size)


@pytest.mark.parametrize("mode", ["missing", "throws"])
def test_fallback_dialog_is_whole_in_the_viewport_and_dismisses_webkit(live_webkit, mode):
    """The user's report: WKWebView showed the dialog as a one-row pill inside the Today strip."""
    assert _fallback_whole(live_webkit, mode, (1440, 900))


def _fallback_whole(live_pair, mode, size):
    base, browser = live_pair
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
    try:
        page = ctx.new_page()
        page.add_init_script(STUBS[mode])
        page.goto(f"{base}/")
        page.wait_for_selector("[data-testid=scan-now]")
        _open(page)
        assert _inside(page)
        assert page.locator(f"{DLG} h2").is_visible()
        assert page.locator(f"{DLG} input[name=model_choice]").first.is_visible()
        cancel = page.locator(f"{DLG} [data-score-again-cancel]").first
        assert cancel.is_visible()
        # Escape closes and removes it.
        page.keyboard.press("Escape")
        page.wait_for_function("!document.querySelector('[data-testid=run-now-dialog]')")
        # Opening twice never stacks two; a scrim click closes it.
        _open(page)
        # The second answer must be in before the close, or it opens a dialog after it.
        page.evaluate("""() => { window.__chosen = 0;
          document.addEventListener('htmx:afterSettle', e => {
            const path = e.detail.pathInfo && e.detail.pathInfo.requestPath;
            if (path && path.includes('/scan/choose')) window.__chosen++; }); }""")
        page.evaluate("document.querySelector('[data-testid=scan-now]').click()")
        page.wait_for_function("window.__chosen > 0")
        page.wait_for_timeout(300)  # and no second dialog follows
        assert page.locator(DLG).count() == 1
        page.mouse.click(2, 2)
        page.wait_for_function("!document.querySelector('[data-testid=run-now-dialog]')")
        assert page.locator(".k-dlg-scrim").count() == 0
        # Cancel is clickable.
        _open(page)
        page.locator(f"{DLG} [data-score-again-cancel]").first.click()
        page.wait_for_function("!document.querySelector('[data-testid=run-now-dialog]')")
        assert page.locator(".k-dlg-scrim").count() == 0
        return True
    finally:
        ctx.close()


def _flow(live_pair, keyboard):
    """The reported flow: Today's Run a scan opens the dialog; every option and both buttons are
    inside the viewport; Run sends /scan/start and the dialog is gone."""
    base, browser = live_pair
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    try:
        page = ctx.new_page()
        sent = []

        def stub(route):
            route.fulfill(status=200, content_type="text/html", body="<span id='scan-btn'></span>")

        # Counted from the page's own requests: Playwright's WebKit never hands the htmx POST to
        # page.route (seen 2026-12-04, WebKit 26.5), so a count kept in the stub stays empty there.
        page.on("request", lambda r: sent.append(r.url)
                if r.method == "POST" and r.url.endswith("/scan/start") else None)
        page.route("**/scan/start", stub)
        page.goto(f"{base}/")
        page.wait_for_selector("[data-testid=scan-now]")
        _open(page)
        box = page.evaluate("""() => { const d = document.querySelector(
          '[data-testid=run-now-dialog]');
          return [...d.querySelectorAll('input[type=radio], .sf-foot .k-btn')]
            .filter(e => e.getClientRects().length).map(e => {
              const r = e.getBoundingClientRect();
              return r.top >= 0 && r.bottom <= innerHeight && r.height > 0; }); }""")
        assert len(box) >= 3 and all(box), box
        assert page.locator(f"{DLG} [data-score-again-cancel]").last.is_visible()
        run = page.locator(f"{DLG} button[type=submit]").first
        assert run.is_visible()
        if keyboard:
            walk = _tab_walk(page, 12)
            assert all(w["inside"] for w in walk), walk
            assert any(w["submit"] for w in walk), walk
            for _ in range(12):
                if page.evaluate(FOCUS_JS)["submit"]:
                    break
                page.keyboard.press("Tab")
            page.keyboard.press("Enter")
        else:
            run.click()
        page.wait_for_function("!document.querySelector('[data-testid=run-now-dialog]')")
        assert len(sent) == 1, sent
        return True
    finally:
        ctx.close()


FOCUS_JS = """() => { const a = document.activeElement;
  const d = document.querySelector('[data-testid=run-now-dialog]');
  return {inside: !!d && d !== a && d.contains(a), submit: a && a.type === 'submit',
          close: !!a && a.hasAttribute('data-score-again-cancel') && a.classList.contains('sf-x'),
          id: a ? (a.getAttribute('data-testid') || a.tagName + ':' + (a.type || '')) : null}; }"""


def _tab_walk(page, n, key="Tab"):
    """Press Tab n times; where focus is after each press."""
    out = []
    for _ in range(n):
        page.keyboard.press(key)
        out.append(page.evaluate(FOCUS_JS))
    return out


def _keyboard_stays_inside(live_pair, mode):
    """Issue #306: Tab reaches every control, the primary button included, and never leaves the
    dialog; Shift+Tab from the first control wraps to the last. Layout and focus only."""
    base, browser = live_pair
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    try:
        page = ctx.new_page()
        if mode:
            page.add_init_script(STUBS[mode])
        page.goto(f"{base}/")
        page.wait_for_selector("[data-testid=scan-now]")
        _open(page)
        start = page.evaluate(FOCUS_JS)
        assert start["inside"], start  # focus opens on a control, never the dialog itself
        walk = _tab_walk(page, 12)
        assert all(w["inside"] for w in walk), walk
        assert any(w["submit"] for w in walk), walk
        assert any(w["close"] for w in walk), walk  # wrapped past the last control
        back = _tab_walk(page, 12, "Shift+Tab")
        assert all(w["inside"] for w in back), back
        assert any(w["submit"] for w in back) and any(w["close"] for w in back), back
        return True
    finally:
        ctx.close()


@pytest.mark.parametrize("mode", [None, "missing"])
def test_keyboard_stays_inside_the_dialog_chromium(live, mode):
    assert _keyboard_stays_inside(live, mode)


@pytest.mark.parametrize("mode", [None, "missing"])
def test_keyboard_stays_inside_the_dialog_webkit(live_webkit, mode):
    assert _keyboard_stays_inside(live_webkit, mode)


@pytest.mark.parametrize("keyboard", [False, True])
def test_run_flow_chromium(live, keyboard):
    assert _flow(live, keyboard)


@pytest.mark.parametrize("keyboard", [False, True])
def test_run_flow_webkit(live_webkit, keyboard):
    assert _flow(live_webkit, keyboard)


SCROLL_JS = """() => { const m = document.querySelector('.k-win > .k-main');
  return [Math.round(window.scrollY), m ? Math.round(m.scrollTop) : 0]; }"""


def _wheel_moves_the_page(page, before) -> bool:
    """The page scrolls again once a dialog's hold lifts. Chromium can drop the first wheel that
    lands in the frames right after the hold lifts (seen 2026-12-04: 120 stayed 120, the next wheel
    went to 360), so wheel until it moves, at most ten wheels a layout apart; never moving fails."""
    for _ in range(10):
        page.mouse.wheel(0, 120)
        wait_for_layout(page)
        if page.evaluate(SCROLL_JS) != before:
            return True
    raise AssertionError(f"the page never scrolled: {before} -> {page.evaluate(SCROLL_JS)}")


def _today(live_pair, mode, size=(1024, 600)):
    base, browser = live_pair
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
    page = ctx.new_page()
    if mode:
        page.add_init_script(STUBS[mode])
    page.goto(f"{base}/")
    page.wait_for_selector("[data-testid=scan-now]")
    return ctx, page


def _page_behind_holds_still(live_pair, mode):
    """Review of 0e531dee: a wheel over the backdrop scrolled Today behind the open dialog. The page
    behind holds still while the dialog is open (modal or fallback) and keeps its place after."""
    ctx, page = _today(live_pair, mode)
    try:
        page.mouse.wheel(0, 120)  # a page that is already scrolled a little
        wait_for_layout(page)
        before = page.evaluate(SCROLL_JS)
        assert before != [0, 0], before  # the window is short enough for Today to scroll
        _open(page)
        page.mouse.move(8, 300)
        page.mouse.wheel(0, 600)
        wait_for_layout(page)
        assert page.evaluate(SCROLL_JS) == before
        page.keyboard.press("Escape")
        page.wait_for_function("!document.querySelector('[data-testid=run-now-dialog]')")
        wait_for_layout(page)
        assert page.evaluate(SCROLL_JS) == before
        page.mouse.move(700, 500)  # over the page, not the side bar, which never scrolls it
        assert _wheel_moves_the_page(page, before)  # and it scrolls again once the dialog is gone
        return True
    finally:
        ctx.close()


@pytest.mark.parametrize("mode", [None, "missing"])
def test_page_behind_holds_still_chromium(live, mode):
    assert _page_behind_holds_still(live, mode)


@pytest.mark.parametrize("mode", [None, "missing"])
def test_page_behind_holds_still_webkit(live_webkit, mode):
    assert _page_behind_holds_still(live_webkit, mode)


OPENER_JS = """() => { const a = document.activeElement;
  return a ? (a.getAttribute('data-testid') || a.tagName) : null; }"""


def _focus_returns(live_pair, mode, path):
    """Review of 0e531dee: focus fell to BODY. Every way out puts focus back on Run now (or, after
    a send, on the control that replaced it)."""
    ctx, page = _today(live_pair, mode, size=(1440, 900))
    try:
        page.route("**/scan/start", lambda r: r.fulfill(
            status=200, content_type="text/html",
            body="<span id='scan-btn'><button type='button' data-testid='scan-cancel'>"
                 "Stop</button></span>"))
        _open(page)
        if path == "escape":
            page.keyboard.press("Escape")
        elif path == "cancel":
            page.locator(f"{DLG} .sf-foot [data-score-again-cancel]").first.click()
        elif path == "scrim":
            page.mouse.click(4, 450)
        elif path == "double":
            page.evaluate("document.querySelector('[data-testid=scan-now]').click()")
            page.wait_for_function(
                "document.querySelectorAll('[data-testid=run-now-dialog]').length === 1")
            wait_for_layout(page)
            page.locator(f"{DLG} .sf-foot [data-score-again-cancel]").first.click()
        elif path == "submit":
            page.locator(f"{DLG} button[type=submit]").first.click()
        page.wait_for_function("!document.querySelector('[data-testid=run-now-dialog]')")
        wait_for_layout(page)
        want = ("scan-now", "scan-cancel") if path == "submit" else ("scan-now",)
        got = page.evaluate(OPENER_JS)
        assert got in want, got
        return True
    finally:
        ctx.close()


PATHS = ["escape", "cancel", "scrim", "double", "submit"]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("mode", [None, "missing"])
def test_focus_returns_to_the_opener_chromium(live, mode, path):
    assert _focus_returns(live, mode, path)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("mode", [None, "missing"])
def test_focus_returns_to_the_opener_webkit(live_webkit, mode, path):
    assert _focus_returns(live_webkit, mode, path)


# The product's refresh, made exactly as toast.js makes it (the call is pinned to toast.js by
# tests/test_dialog_refresh_call.py): driving it through #scan-signal raced the status rail's own
# swap in WebKit. The outcome is recorded once htmx decides about THIS request: "prevented" (not
# sent) or "answered" (sent, and its response handled).
REFRESH_CALL = ("htmx.ajax('GET', '/scan/button', {source: '#scan-btn', target: '#scan-btn',"
                " swap: 'outerHTML', headers: {'X-Kestrel-Background': '1'}})")
REFRESH_JS = """() => { window.__refresh = null;
  window.addEventListener('htmx:confirm', (e) => {
    const d = e.detail || {};
    if (d.path === '/scan/button' && e.defaultPrevented) window.__refresh = 'prevented';
  });
  document.addEventListener('htmx:afterRequest', (e) => {
    const p = (e.detail && e.detail.pathInfo && e.detail.pathInfo.requestPath) || '';
    if (p.indexOf('/scan/button') === 0) setTimeout(() => { window.__refresh = 'answered'; }, 0);
  });
  """ + REFRESH_CALL + """; }"""


def _refresh_spares_the_dialog(live_pair, mode):
    """Review of 4b3094f7: the /scan/button refresh replaced #scan-btn, and the open dialog with it.
    An open dialog survives that refresh: the same node, still open, focus still inside."""
    ctx, page = _today(live_pair, mode, size=(1440, 900))
    try:
        _open(page)
        page.evaluate("window.__dlg = document.querySelector('[data-testid=run-now-dialog]')")
        page.evaluate(REFRESH_JS)
        page.wait_for_function("window.__refresh !== null")
        wait_for_layout(page)
        state = page.evaluate("""() => { const d = window.__dlg;
          return {same: d === document.querySelector('[data-testid=run-now-dialog]'),
                  connected: d.isConnected, open: d.open,
                  focus: d.contains(document.activeElement)};
        }""")
        assert state == {"same": True, "connected": True, "open": True, "focus": True}, state
        return True
    finally:
        ctx.close()


@pytest.mark.parametrize("mode", [None, "missing"])
def test_refresh_spares_an_open_dialog_chromium(live, mode):
    assert _refresh_spares_the_dialog(live, mode)


@pytest.mark.parametrize("mode", [None, "missing"])
def test_refresh_spares_an_open_dialog_webkit(live_webkit, mode):
    assert _refresh_spares_the_dialog(live_webkit, mode)


REMOVE_JS = {
    "self": "document.querySelector('[data-testid=run-now-dialog]').remove()",
    "parent": "document.querySelector('#td-top').remove()",
}


def _removed_dialog_lets_go(live_pair, mode, route):
    """Review of 4b3094f7: a dialog taken out of the page by anything but its own close left the
    page scroll-held with no dialog. Leaving the page by any route lets go of everything."""
    ctx, page = _today(live_pair, mode)
    try:
        page.mouse.move(700, 500)
        page.mouse.wheel(0, 120)
        wait_for_layout(page)
        _open(page)
        page.evaluate(REMOVE_JS[route])
        wait_for_layout(page)
        state = page.evaluate("""() => ({
          dialogs: document.querySelectorAll('dialog.sf-dialog').length,
          held: document.documentElement.classList.contains('k-dlg-held'),
          overflow: getComputedStyle(document.documentElement).overflow,
          scrims: document.querySelectorAll('.k-dlg-scrim').length})""")
        assert state == {"dialogs": 0, "held": False, "overflow": "visible", "scrims": 0}, state
        before = page.evaluate(SCROLL_JS)
        page.mouse.move(700, 300)
        assert _wheel_moves_the_page(page, before)  # the page scrolls again
        return True
    finally:
        ctx.close()


@pytest.mark.parametrize(("mode", "route"), [(None, "self"), (None, "parent"), ("missing", "self")])
def test_a_removed_dialog_lets_go_of_the_page_chromium(live, mode, route):
    assert _removed_dialog_lets_go(live, mode, route)


@pytest.mark.parametrize(("mode", "route"), [(None, "self"), (None, "parent"), ("missing", "self")])
def test_a_removed_dialog_lets_go_of_the_page_webkit(live_webkit, mode, route):
    assert _removed_dialog_lets_go(live_webkit, mode, route)


# Holds the next request to `path` at the moment htmx sends it (past every guard, so in flight for
# htmx), until window.__release() sends it. In the page, so it works the same in both engines
# (Playwright's WebKit does not hand htmx requests to page.route).
HOLD_JS = """(path) => { window.__release = null; window.__answered = false;
  const open = XMLHttpRequest.prototype.open, send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u, ...rest) { this.__u = String(u);
    return open.call(this, m, u, ...rest); };
  XMLHttpRequest.prototype.send = function (body) {
    if (this.__u.indexOf(path) >= 0 && !window.__release) {
      this.addEventListener('loadend', () => {
        setTimeout(() => { window.__answered = true; }, 0); });
      window.__release = () => send.call(this, body);
      return undefined;
    }
    return send.call(this, body);
  }; }"""


# What sends each held refresh: toast.js's button refresh, and the strip's own refresh event.
IN_FLIGHT = {
    "button": ("/scan/button", REFRESH_JS),
    "strip": ("/today/strip", "() => document.body.dispatchEvent(new Event('td-refresh'))"),
}


def _in_flight_refresh_spares_the_dialog(live_pair, mode, kind):
    """Review of 14eb4299: a /scan/button response already in flight when the dialog opened
    replaced #scan-btn, and the open dialog with it; Today's strip (#td-top, which holds the
    dialog's slot) refreshes the same way. The same dialog stays open and focused."""
    ctx, page = _today(live_pair, mode, size=(1440, 900))
    try:
        path, send = IN_FLIGHT[kind]
        page.evaluate(HOLD_JS, path)
        page.evaluate(send)  # sent while no dialog is open, so no guard stops it
        page.wait_for_function("typeof window.__release === 'function'")
        # Not _open: its wait_for_layout waits out every htmx request, the held one included.
        page.get_by_test_id("scan-now").click()
        page.wait_for_function(
            "document.querySelector('[data-testid=run-now-dialog]')?.open === true")
        page.evaluate("window.__dlg = document.querySelector('[data-testid=run-now-dialog]')")
        page.evaluate("window.__release()")
        page.wait_for_function("window.__answered === true")
        wait_for_layout(page)
        state = page.evaluate("""() => { const d = window.__dlg;
          return {same: d === document.querySelector('[data-testid=run-now-dialog]'),
                  connected: d.isConnected, open: d.open,
                  focus: d.contains(document.activeElement),
                  held: document.documentElement.classList.contains('k-dlg-held')}; }""")
        assert state == {"same": True, "connected": True, "open": True, "focus": True,
                         "held": True}, state
        return True
    finally:
        ctx.close()


@pytest.mark.parametrize("kind", ["button", "strip"])
@pytest.mark.parametrize("mode", [None, "missing"])
def test_an_in_flight_refresh_spares_an_open_dialog_chromium(live, mode, kind):
    assert _in_flight_refresh_spares_the_dialog(live, mode, kind)


@pytest.mark.parametrize("kind", ["button", "strip"])
@pytest.mark.parametrize("mode", [None, "missing"])
def test_an_in_flight_refresh_spares_an_open_dialog_webkit(live_webkit, mode, kind):
    assert _in_flight_refresh_spares_the_dialog(live_webkit, mode, kind)


# Issue #306, the short-window half: the 960x640 minimum window (kestrel/desktop/shell.py MIN_SIZE)
# at 200% zoom is 480x320 CSS px. On 400cd260 the fixed head, sub and foot left the body a 43 px
# scroll box there. The readable region must be at least this tall (D-UI-3306).
READABLE_MIN = 160
SHORT_JS = """() => {
  const d = document.querySelector('[data-testid=run-now-dialog]');
  const body = d.querySelector('.sf-body'), foot = d.querySelector('.sf-foot');
  const r = d.getBoundingClientRect(), f = foot.getBoundingClientRect();
  // Only a real scroll container counts: overflow hidden clips, it does not scroll.
  const scrolls = ['auto', 'scroll'].includes(getComputedStyle(d).overflowY)
    && d.scrollHeight > d.clientHeight + 1;
  const btn = (sel) => { const e = foot.querySelector(sel), b = e.getBoundingClientRect();
    const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
    return {top: b.top, bottom: b.bottom, left: b.left, right: b.right,
            hit: !!hit && (hit === e || e.contains(hit))}; };
  return {top: r.top, left: r.left, bottom: r.bottom, right: r.right, vh: innerHeight,
          vw: innerWidth, scrolls, clipped: !scrolls && d.scrollHeight > d.clientHeight + 1,
          dlgTop: d.scrollTop, dlgMax: d.scrollHeight - d.clientHeight,
          readable: scrolls ? d.clientHeight - f.height : body.clientHeight,
          footTop: f.top, last: body.lastElementChild.getBoundingClientRect().bottom,
          start: btn('button[type=submit]:not([hidden])'),
          cancel: btn('[data-score-again-cancel]')}; }"""
DLG_TOP_JS = "document.querySelector('[data-testid=run-now-dialog]').scrollTop"
# A wheel scroll animates in Chromium, so it can still be moving after the wheel call returns.
# Settled: the dialog's scrollTop held still for five frames in a row.
SETTLED_JS = """() => { const t = document.querySelector('[data-testid=run-now-dialog]').scrollTop;
  const w = window.__kSettle || (window.__kSettle = {t: NaN, n: 0});
  if (t === w.t) { w.n += 1; } else { w.t = t; w.n = 0; }
  return w.n >= 5; }"""


def _scroll_settled(page) -> None:
    page.evaluate("window.__kSettle = null")
    page.wait_for_function(SETTLED_JS, polling="raf")
    wait_for_layout(page)
# Where the focused control sits against the button row: a control in the body is never hidden
# under the pinned row.
FOCUS_BOX_JS = """() => { const a = document.activeElement;
  const d = document.querySelector('[data-testid=run-now-dialog]');
  const foot = d.querySelector('.sf-foot'), r = a.getBoundingClientRect();
  return {inFoot: foot.contains(a), top: r.top, bottom: r.bottom,
          footTop: foot.getBoundingClientRect().top, dlgTop: d.getBoundingClientRect().top}; }"""


def _short_window(live_pair, mode):
    """At 480x320 with device_scale_factor 2: the whole dialog is in the viewport, Start and Cancel
    are inside it, visible and on top at every scroll position, the readable region is at least
    READABLE_MIN px, the last option scrolls clear of the button row, Tab reaches Start without
    hiding a control under the row, Escape closes and focus returns to scan-now."""
    base, browser = live_pair
    ctx = browser.new_context(viewport={"width": 480, "height": 320}, device_scale_factor=2)
    try:
        page = ctx.new_page()
        if mode:
            page.add_init_script(STUBS[mode])
        page.goto(f"{base}/")
        page.wait_for_selector("[data-testid=scan-now]")
        _open(page)
        # Scrolled the way a person scrolls (the wheel over the dialog), never by setting
        # scrollTop: a box with overflow hidden takes a scripted scroll but not a wheel.
        page.mouse.move(240, 120)
        for at in ("top", "wheel", "end"):
            if at == "wheel":
                page.mouse.wheel(0, 120)
            elif at == "end":
                for _ in range(15):
                    page.mouse.wheel(0, 400)
            _scroll_settled(page)
            m = page.evaluate(SHORT_JS)
            assert not m["clipped"], (at, m)  # nothing is cut off without a way to scroll to it
            if at == "wheel":
                assert m["dlgTop"] > 0, m  # the wheel scrolls the dialog itself
            assert m["top"] >= 0 and m["left"] >= 0, (at, m)
            assert m["bottom"] <= m["vh"] and m["right"] <= m["vw"], (at, m)
            for name in ("start", "cancel"):
                b = m[name]
                assert b["top"] >= m["top"] and b["bottom"] <= m["bottom"], (at, name, m)
                assert b["left"] >= m["left"] and b["right"] <= m["right"], (at, name, m)
                assert b["hit"], (at, name, m)
            assert m["readable"] >= READABLE_MIN, (at, m)
        assert m["dlgTop"] >= m["dlgMax"] - 1, m  # scrolled to the end
        assert m["last"] <= m["footTop"] + 1, m  # the last option is not under the button row
        assert page.locator(f"{DLG} button[type=submit]").first.is_visible()
        assert page.locator(f"{DLG} .sf-foot [data-score-again-cancel]").first.is_visible()
        page.evaluate(f"{DLG_TOP_JS} = 0")
        _scroll_settled(page)
        page.evaluate("document.querySelector('[data-testid=run-now-dialog] .sf-x').focus()")
        reached = False
        for _ in range(12):
            page.keyboard.press("Tab")
            _scroll_settled(page)
            here = page.evaluate(FOCUS_JS)
            assert here["inside"], here
            box = page.evaluate(FOCUS_BOX_JS)
            if not box["inFoot"]:
                assert box["bottom"] <= box["footTop"] + 1, (here, box)
                assert box["top"] >= box["dlgTop"] - 1, (here, box)
            if here["submit"]:
                reached = True
                break
        assert reached
        page.keyboard.press("Escape")
        page.wait_for_function("!document.querySelector('[data-testid=run-now-dialog]')")
        wait_for_layout(page)
        assert page.evaluate(OPENER_JS) == "scan-now"
        return True
    finally:
        ctx.close()


@pytest.mark.parametrize("mode", [None, "missing"])
def test_short_window_at_200_percent_keeps_the_dialog_readable_chromium(live, mode):
    assert _short_window(live, mode)


@pytest.mark.parametrize("mode", [None, "missing"])
def test_short_window_at_200_percent_keeps_the_dialog_readable_webkit(live_webkit, mode):
    assert _short_window(live_webkit, mode)
