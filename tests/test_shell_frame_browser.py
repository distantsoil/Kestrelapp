"""The shell in a real browser (D-UI-88, D-UI-91, the locked mockups): the window controls appear
only with the desktop window's JS API and call it; the top row scrolls with the page; the
search shortcut follows the OS; reduced motion stops all motion; the launch entrance runs once.
The window's native drag, resize and traffic lights need real hardware (see the report).

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests import today_seed
from tests.browser import default_timeout_ms, launch_sync
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

# The desktop window's channel, faked at the page's fetch (kestrel-ui.js calls
# /api/window/call/<name> and long-polls /api/window/events; D-SEC-61). window.pywebview is the
# marker pywebview puts on the desktop window's pages; only its presence is read.
FAKE_API = """
window.__calls = [];
window.pywebview = window.pywebview || {};
window.__labels = {window_info: 'info', window_minimize: 'min', window_toggle_maximize: 'max',
  window_close_intent: 'intent', window_close: 'close', window_start_drag: 'drag',
  window_start_resize: 'resize', window_set_frame_color: 'strip', bridge_check: 'bridge',
  window_set_theme: 'theme'};
window.__answers = {window_info: () => ({os: window.__os || 'win', maximized: false}),
  window_toggle_maximize: () => true, window_close_intent: () => 'tray', bridge_check: () => true};
(function () {
  const realFetch = window.fetch.bind(window);
  window.fetch = function (url, opts) {
    const u = String(url);
    const m = u.match(/\\/api\\/window\\/call\\/([a-z_]+)/);
    if (m) {
      const args = (JSON.parse((opts && opts.body) || '{}').args) || [];
      window.__calls.push([window.__labels[m[1]] || m[1], ...args]);
      const ans = window.__answers[m[1]];
      const value = ans ? ans() : null;
      return Promise.resolve(new Response(JSON.stringify({value: value}),
        {status: 200, headers: {'Content-Type': 'application/json'}}));
    }
    if (u.indexOf('/api/window/events') >= 0) return new Promise(() => {});
    return realFetch(url, opts);
  };
})();
"""


@pytest.fixture
def live(monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.web import desktop_bridge
    from kestrel.web.serve import running_server

    today_seed.pin_today(monkeypatch)  # the seed's day stays today (D-TEST-880)
    asyncio.run(today_seed.seed())
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser, desktop_bridge
        browser.close()


def _until(page, done):
    """Wait for something the page's requests change in this process (no page predicate sees it)."""
    deadline = time.monotonic() + default_timeout_ms() / 1000
    while not done() and time.monotonic() < deadline:
        page.wait_for_timeout(50)


def _called(page, calls, name):
    """Wait for the click's POST to reach the stand-in, then stay quiet so a second would show."""
    _until(page, lambda: name in calls)
    page.wait_for_timeout(300)


def _page(browser, base, path="/help", init="", **ctx_kw):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, **ctx_kw)
    page = ctx.new_page()
    if init:
        page.add_init_script(init)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + path)
    page.wait_for_load_state("networkidle")
    return ctx, page, errors


def test_controls_stay_hidden_in_a_plain_browser_even_from_the_desktop_server(live):
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    ctx, page, errors = _page(browser, base)
    try:
        assert page.locator("#k-wctl").count() == 1 and page.locator("#k-wctl").is_hidden()
        assert all(h.is_hidden() for h in page.locator("[data-k-rsz]").all())
        assert not errors, errors
    finally:
        ctx.close()


def test_controls_call_the_window_api_and_close_asks_first(live):
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    ctx, page, errors = _page(browser, base, init=FAKE_API)
    try:
        page.wait_for_selector("#k-wctl:not([hidden])")
        wctl = page.locator("#k-wctl").bounding_box()
        brand = page.locator(".k-brand").bounding_box()
        assert wctl and brand and wctl["y"] < brand["y"]  # above the mark, top of the sidebar
        # Windows order: minimize, maximize, close.
        xs = [page.locator(f'[data-wc="{w}"]').bounding_box()["x"] for w in ("min", "max", "close")]
        assert xs == sorted(xs)
        # Windows resizes from the window's own border strip (frame.py), never from the page.
        assert all(h.is_hidden() for h in page.locator("[data-k-rsz]").all())
        page.click('[data-wc="min"]')
        page.click('[data-wc="max"]')
        page.wait_for_function("document.getElementById('k-wctl').classList.contains('is-max')")
        page.click('[data-wc="close"]')
        page.wait_for_function("window.__calls.some(c => c[0] === 'close')")
        # The empty top row drags and a double click toggles maximize; the search does not.
        gap = page.locator(".k-tools .k-tools__gap").first.bounding_box()
        page.mouse.move(gap["x"] + 5, gap["y"] + 5)
        page.mouse.down()
        page.mouse.move(gap["x"] + 40, gap["y"] + 5)
        page.mouse.up()
        page.locator(".k-search").click()
        page.keyboard.press("Escape")
        calls = [c[0] for c in page.evaluate("window.__calls")]
        assert calls[:1] == ["info"] and "min" in calls and "max" in calls
        # The page reports that it reached the API (D-SEC-61, kestrel/desktop/bridge_check.py).
        assert calls.count("bridge") == 1
        assert calls.index("intent") < calls.index("close")  # close asks where it goes first
        assert calls.count("drag") == 1 and "resize" not in calls
        assert not errors, errors
    finally:
        ctx.close()


def test_mac_shows_no_drawn_buttons_and_the_shortcut_reads_cmd(live):
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    init = ("Object.defineProperty(navigator, 'platform', {get: () => 'MacIntel'});"
            "window.__os = 'mac';" + FAKE_API)
    ctx, page, errors = _page(browser, base, init=init)
    try:
        page.wait_for_selector("#k-wctl.is-mac")
        assert all(b.is_hidden() for b in page.locator("#k-wctl button").all())
        assert all(h.is_hidden() for h in page.locator("[data-k-rsz]").all())  # native resize
        assert page.locator("[data-k-kbd]").inner_text() == "⌘K"
    finally:
        ctx.close()


def test_windows_shortcut_label_and_a_top_row_that_scrolls_away(live):
    base, browser, _ = live
    init = "Object.defineProperty(navigator, 'platform', {get: () => 'Win32'});"
    ctx, page, errors = _page(browser, base, path="/settings", init=init)
    try:
        assert page.locator("[data-k-kbd]").inner_text() == "Ctrl K"
        assert page.evaluate("getComputedStyle(document.querySelector('.k-tools')).position") \
            == "relative"
        before = page.locator(".k-tools").bounding_box()["y"]
        page.evaluate("window.scrollTo(0, 300)")
        page.wait_for_timeout(100)
        after = page.locator(".k-tools").bounding_box()["y"]
        assert after < before - 250  # it scrolled with the page: no fixed band
        bg = page.evaluate("getComputedStyle(document.querySelector('.k-main')).backgroundImage")
        assert "linear-gradient" in bg  # the sky gradient behind the page
        assert not errors, errors
    finally:
        ctx.close()


def test_launch_entrance_runs_once_and_reduced_motion_stops_everything(live):
    base, browser, _ = live
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    # Recorded in the page at DOMContentLoaded, not read back after goto returns: on a loaded
    # machine the entrance can finish (and its class come off) before a round trip from the
    # test reaches the page, which failed the owner's Windows base on 6a76875e.
    page.add_init_script("""document.addEventListener('DOMContentLoaded', () => {
      const a = document.querySelector('.side .mainnav > a');
      window.__kIntro = {cls: document.documentElement.classList.contains('k-intro'),
                         anim: a ? getComputedStyle(a).animationName : null}; });""")
    try:
        # At first paint the entrance is on: the class and the nav's entrance animation.
        page.goto(base + "/", wait_until="domcontentloaded")
        first = page.evaluate("window.__kIntro")
        assert first == {"cls": True, "anim": "k-inL"}, first
        page.wait_for_load_state("networkidle")
        page.goto(base + "/help")
        assert not page.evaluate("document.documentElement.classList.contains('k-intro')")
    finally:
        ctx.close()
    ctx, page, errors = _page(browser, base, path="/", reduced_motion="reduce")
    try:
        page.wait_for_timeout(300)
        running = page.evaluate(
            "document.getAnimations().filter(a => a.playState === 'running').length")
        assert running == 0
        dur = page.locator(".side .mainnav > a").first.evaluate(
            "el => getComputedStyle(el).transitionDuration")
        assert dur in ("0s", "0s, 0s")
    finally:
        ctx.close()


def test_a_double_click_on_the_drag_region_maximizes_and_a_move_drags_on_windows(live):
    """Hardware check, round 6: a move started on the press swallowed the mouse-up, so no double
    click ever reached the page. The move now starts only after the pointer moves, so two
    clicks in place are the browser's own double click."""
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    ctx, page, errors = _page(browser, base, init=FAKE_API)
    try:
        page.wait_for_selector("#k-wctl:not([hidden])")
        gap = page.locator(".k-tools .k-tools__gap").first.bounding_box()
        x, y = gap["x"] + 5, gap["y"] + 5
        page.mouse.dblclick(x, y)
        names = [c[0] for c in page.evaluate("window.__calls")]
        assert names.count("drag") == 0 and names.count("max") == 1
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 2, y)  # a tremor is still a click
        assert [c[0] for c in page.evaluate("window.__calls")].count("drag") == 0
        page.mouse.move(x + 20, y + 4)
        page.mouse.up()
        assert [c[0] for c in page.evaluate("window.__calls")].count("drag") == 1
        assert not errors, errors
    finally:
        ctx.close()


def test_the_palette_opens_with_ctrl_k_in_any_case_finds_a_page_and_opens_it(live):
    base, browser, _ = live
    ctx, page, errors = _page(browser, base, path="/settings")
    try:
        page.evaluate("""document.dispatchEvent(new KeyboardEvent('keydown',
          {key: 'K', ctrlKey: true, shiftKey: true, bubbles: true}))""")
        page.wait_for_selector('[data-testid="palette"] input:focus')
        page.keyboard.type("about")
        option = page.locator('#palette-list [role="option"]', has_text="Open About")
        option.wait_for()
        assert page.locator(".k-pal__count").inner_text().endswith("result") or \
            page.locator(".k-pal__count").inner_text().endswith("results")
        option.hover()
        page.keyboard.press("Enter")
        page.wait_for_url("**/about")
        page.evaluate("""document.dispatchEvent(new KeyboardEvent('keydown',
          {key: 'k', metaKey: true, bubbles: true}))""")
        page.wait_for_selector('[data-testid="palette"] input:focus')
        page.keyboard.type("zzqqxx")
        # The search runs as you type; the empty state shows once its answer arrives.
        page.wait_for_selector('[data-testid="palette-empty"]', state="visible")
        page.keyboard.press("Escape")
        page.wait_for_selector('[data-testid="palette"]', state="hidden")
        assert not errors, errors
    finally:
        ctx.close()


class _ShellDouble:
    """Stands in for the shell's WindowApi behind the loading page's server: records each call."""

    def __init__(self, os_key: str = "win") -> None:
        self.calls: list[str] = []
        self.os_key = os_key

    def __getattr__(self, name):
        from kestrel.desktop.channel import SPLASH_CALLS

        if name not in SPLASH_CALLS:
            raise AttributeError(name)

        def record(*args):
            self.calls.append(name)
            return {"os": self.os_key, "maximized": False} if name == "window_info" else None

        return record


@pytest.fixture
def splash():
    """The real loading page from the shell's own server (splash_server.py), under the app's
    exact policy, with a recording stand-in for the shell."""
    from kestrel.desktop.splash_server import SplashServer

    servers = []

    def make(theme="auto", os_key="win"):
        double = _ShellDouble(os_key)
        srv = SplashServer(double, theme=theme).start()
        servers.append(srv)
        return srv, double

    yield make
    for srv in servers:
        srv.stop()


def _splash_page(browser, srv, **ctx_kw):
    ctx_kw.setdefault("viewport", {"width": 1200, "height": 760})
    ctx = browser.new_context(**ctx_kw)
    page = ctx.new_page()
    response = page.goto(srv.url)
    page.wait_for_function("() => !!window.KSplash")
    return ctx, page, response


def _post(page, srv, fn, *args):
    """Send the page an update the way the shell does, and wait until the page has applied it."""
    seq = srv.channel.post(fn, *args)
    page.wait_for_function(
        "n => Number(document.documentElement.getAttribute('data-splash-seq') || 0) >= n", arg=seq)


def test_loading_page_states_and_one_try_again_at_a_time(live, splash):
    _, browser, _ = live
    srv, shell = splash()
    ctx, page, _ = _splash_page(browser, srv)
    try:
        _post(page, srv, "say", "Updating your data to the new version", None, "Later", 0)
        page.wait_for_function("document.getElementById('status').textContent.startsWith('Updating')")
        assert page.locator("#bar").evaluate("b => b.classList.contains('is-indet')")
        page.wait_for_function("document.getElementById('note').textContent === 'Later'")
        _post(page, srv, "fail", "Something stopped it.", "Startup step: x")
        assert page.locator("#prob").is_visible() and page.locator("#sp").is_hidden()
        assert page.locator("#reason").inner_text() == "Something stopped it."
        assert page.evaluate("document.activeElement.id") == "retry"
        assert page.locator("#det").is_hidden()
        page.click("#detBtn")
        assert page.locator("#det").inner_text() == "Startup step: x"
        page.click("#retry")
        assert page.locator("#retry").is_disabled()
        page.locator("#retry").dispatch_event("click")  # a second click while it runs
        _called(page, shell.calls, "splash_retry")
        assert shell.calls.count("splash_retry") == 1
        _post(page, srv, "fail", "Again.", "")
        assert page.locator("#retry").is_enabled()
    finally:
        ctx.close()


def test_the_startup_card_under_the_production_policy_retries_and_quits(live, splash):
    """#212 round 4: the loading page is served with the app's exact policy and its failure card
    works through the shell's channel alone: the card shows, Try again and Quit reach the shell,
    and nothing breaks the policy (the shared watch fails the test on any violation)."""
    from kestrel.web.csp import POLICY

    _, browser, _ = live
    srv, shell = splash()
    ctx, page, response = _splash_page(browser, srv)
    try:
        assert response.headers["content-security-policy"] == POLICY
        _post(page, srv, "say", "Opening your data", 30)
        _post(page, srv, "fail", "Kestrel could not open your data.", "Startup step: migrate",
              "migrations_failed", "STA-004")
        assert page.locator("#prob").is_visible()
        assert page.locator("#ecode").inner_text() == "Code STA-004"
        page.click("#retry")
        _called(page, shell.calls, "splash_retry")
        assert shell.calls.count("splash_retry") == 1
        _post(page, srv, "fail", "Kestrel could not open your data.", "", "migrations_failed",
              "STA-004")
        page.click("#quit")
        _called(page, shell.calls, "splash_quit")
        assert shell.calls.count("splash_quit") == 1
        page.click("#logs")
        _called(page, shell.calls, "splash_open_logs")
        assert shell.calls.count("splash_open_logs") == 1
        # A page that reloads replays every update it missed and lands on the same card.
        page.reload()
        page.wait_for_function("() => document.getElementById('prob').classList.contains('is-on')")
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 480, 1440])
def test_the_startup_card_shows_its_code_under_the_reason_and_first_in_details(
    live, splash, theme, width
):
    _, browser, _ = live
    srv, _shell = splash(theme=theme)
    ctx, page, _ = _splash_page(browser, srv, viewport={"width": width, "height": 760},
                                color_scheme=theme)
    try:
        _post(page, srv, "fail",
              "Kestrel's local server did not answer in time. Trying again usually fixes it.",
              "Startup step: start the local server\nLog file: kestrel.log (in the logs folder)",
              "health_never_up", "STA-006")
        assert page.locator("#ecode").is_visible()
        assert page.locator("#ecode").inner_text() == "Code STA-006"
        page.click("#detBtn")
        assert page.locator("#det").inner_text().startswith("Code STA-006\nStartup step:")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        boxes = page.evaluate(
            "['reason','ecode','det'].map(i => { const r = document.getElementById(i)"
            ".getBoundingClientRect(); return [r.top, r.bottom, r.left, r.right]; })"
        )
        (_, reason_bottom, _, _), (ecode_top, ecode_bottom, _, _), (det_top, _, _, _) = boxes
        assert ecode_top >= reason_bottom - 8  # under the reason (its margin pulls it close)
        assert det_top >= ecode_bottom  # no overlap with the details block
    finally:
        ctx.close()


def test_a_card_without_a_code_shows_no_code_line(live, splash):
    _, browser, _ = live
    srv, _shell = splash()
    ctx, page, _ = _splash_page(browser, srv)
    try:
        _post(page, srv, "fail", "Something stopped it.", "Startup step: x", "x", "")
        assert page.locator("#ecode").is_hidden()
        page.click("#detBtn")
        assert page.locator("#det").inner_text() == "Startup step: x"
    finally:
        ctx.close()


def test_loading_page_offers_safe_mode_after_two_failed_starts(live, splash, monkeypatch):
    """#130: the real offer (two failed starts, then the third) on the real loading page: the
    button reads Start with optional features off, reaches the shell once, and a normal
    failure card does not show it."""
    import kestrel.desktop.shell as shell
    from kestrel import startup_health
    from kestrel.db import migrate

    monkeypatch.setattr(startup_health, "_offered", False)
    startup_health._write(2)
    monkeypatch.setattr(migrate, "run_migrations", lambda: None)
    with pytest.raises(shell.StartupError) as exc_info:
        shell._start_backend(shell._Splash())
    err = exc_info.value
    startup_health._write(0)
    _, browser, _ = live
    srv, double = splash()
    ctx, page, _ = _splash_page(browser, srv)
    try:
        _post(page, srv, "fail", err.reason, err.details, err.code)
        assert page.locator("#safe").is_visible()
        assert page.locator("#safe").inner_text() == "Start with optional features off"
        assert "last two times" in page.locator("#reason").inner_text()
        page.click("#safe")
        page.locator("#safe").dispatch_event("click")  # a second click while it runs
        _called(page, double.calls, "splash_safe_start")
        assert double.calls.count("splash_safe_start") == 1
        _post(page, srv, "fail", "Something stopped it.", "", "migrations_failed")
        assert page.locator("#safe").is_hidden()
    finally:
        ctx.close()


def test_loading_page_for_a_newer_database_offers_download_and_no_retry(live, splash):
    """#105: the real StartupError for a database a newer Kestrel saved, rendered on the real
    loading page: it names the release, offers Download latest, hides Try again, and the button
    reaches the shell."""
    import sqlite3

    import kestrel.desktop.shell as shell
    from kestrel import paths
    from kestrel.db import migrate

    migrate.run_migrations()
    conn = sqlite3.connect(paths.db_path())
    conn.execute("UPDATE alembic_version SET version_num = '9999'")
    conn.execute(
        "INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, '\"99.1.0\"', 'x')",
        (migrate.SAVED_BY_KEY,),
    )
    conn.commit()
    conn.close()
    with pytest.raises(shell.StartupError) as exc_info:
        shell._start_backend(shell._Splash())
    err = exc_info.value
    _, browser, _ = live
    srv, double = splash()
    ctx, page, _ = _splash_page(browser, srv)
    try:
        _post(page, srv, "fail", err.reason, err.details, err.code)
        assert page.locator("#prob").is_visible()
        assert "saved by a newer Kestrel (99.1.0)" in page.locator("#reason").inner_text()
        assert page.locator("#download").is_visible()
        assert page.locator("#download").inner_text().strip() == "Download latest"
        assert page.locator("#retry").is_hidden()
        assert page.evaluate("document.activeElement.id") == "download"
        page.click("#download")
        _called(page, double.calls, "splash_download")
        assert double.calls.count("splash_download") == 1
        _post(page, srv, "fail", "Something stopped it.", "", "migrations_failed")
        assert page.locator("#retry").is_visible() and page.locator("#download").is_hidden()
    finally:
        ctx.close()


LATE_API = FAKE_API.replace("window.pywebview = window.pywebview || {};", "") + """
// pywebview puts its object on the page after it loads, then fires pywebviewready.
setTimeout(() => { window.pywebview = {};
  window.dispatchEvent(new Event('pywebviewready')); }, 700);
"""
EARLY_EVENT = FAKE_API + """
// pywebviewready fires before the page's own script has run (the Windows order).
window.dispatchEvent(new Event('pywebviewready'));
"""


@pytest.mark.parametrize("init", [LATE_API, EARLY_EVENT], ids=["api-late", "event-early"])
def test_controls_appear_whichever_comes_first_the_api_or_the_page(live, init):
    """Hardware check: on Windows pywebviewready fired before the page listened, so the controls
    stayed hidden. They must appear when the window's marker is already there, or arrives later."""
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    ctx, page, errors = _page(browser, base, init=init)
    try:
        page.wait_for_selector("#k-wctl:not([hidden])")
        names = [c[0] for c in page.evaluate("window.__calls")]
        assert names.count("info") == 1  # wired once, not once per path
        assert not errors, errors
    finally:
        ctx.close()


def test_top_row_tooltips_stay_inside_the_window(live):
    base, browser, _ = live
    ctx, page, errors = _page(browser, base, path="/help")
    try:
        for sel in ('[data-testid="theme-toggle"]', '#k-topavatar', '[data-testid="bell"]'):
            el = page.locator(sel)
            assert el.get_attribute("title") is None and el.get_attribute("data-k-tip")
            el.hover()
            page.wait_for_timeout(600)
            right = el.evaluate("""e => { const r = e.getBoundingClientRect();
              const w = parseFloat(getComputedStyle(e, '::after').width);
              return r.right - 0 >= w ? r.right : r.left + w; }""")
            assert right <= page.viewport_size["width"], (sel, right)
    finally:
        ctx.close()


def test_scroll_cue_and_an_edge_to_edge_scene_without_sideways_scroll(live):
    """The page column's scroll cue (pipeline mockup): an arrow while there is more below, gone
    at the end, the up arrow then. The scene art reaches the window edge and the page still
    has no sideways overflow (the art is laid out against the page column, not the page)."""
    base, browser, _ = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 700})
    page = ctx.new_page()
    try:
        page.goto(base + "/opportunities")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(2500)
        art = page.locator(".k-scene__art:not(.k-scene__touch)").bounding_box()
        assert art and abs(art["x"] + art["width"] - 1280) <= 1, art
        assert page.evaluate("""(() => { const m = document.querySelector('.pl-wrap');
          return m.scrollWidth <= m.clientWidth + 1; })()""")
        page.wait_for_selector(".k-cue--fixed.k-cue--down.is-show")
        assert page.locator(".k-cue--fixed.k-cue--up.is-show").count() == 0
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        page.wait_for_selector(".k-cue--fixed.k-cue--up.is-show")
        assert page.locator(".k-cue--fixed.k-cue--down.is-show").count() == 0
    finally:
        ctx.close()


def test_the_sidebar_cue_follows_the_menu_when_the_readout_below_it_grows(live):
    """Issue 300: the status readout loads after the cue is placed and takes room from the menu.
    The menu's own box shrinks, so the cue moves with its foot instead of staying on the
    readout's links."""
    base, browser, _ = live
    ctx = browser.new_context(viewport={"width": 1280, "height": 700})
    page = ctx.new_page()
    try:
        page.goto(base + "/opportunities")
        page.wait_for_load_state("networkidle")
        page.wait_for_selector(".side .k-cue--down.is-show")
        gap = """(() => { const n = document.querySelector('.side .mainnav');
          const c = n.parentElement.querySelector(':scope > .k-cue--down');
          return n.getBoundingClientRect().bottom - c.getBoundingClientRect().bottom; })()"""
        page.wait_for_function(f"Math.abs({gap} - 8) <= 1")
        before = page.evaluate("document.querySelector('.side .mainnav').clientHeight")
        page.evaluate("""(() => { const d = document.createElement('div');
          d.style.height = '60px'; d.style.flex = 'none';
          document.querySelector('#rail').appendChild(d); })()""")
        assert page.evaluate("document.querySelector('.side .mainnav').clientHeight") < before
        page.wait_for_function(f"Math.abs({gap} - 8) <= 1")
    finally:
        ctx.close()


def test_the_desktop_window_never_keeps_a_service_worker_and_links_navigate(live):
    """Windows hardware check, round 3: a service worker left in the window's profile controlled
    the page, which then had no WebView2 bridge (no controls) and links became downloads. In the
    desktop window the page removes any registration, reloads once uncontrolled, and never
    registers again. A plain browser tab keeps it."""
    base, browser, bridge = live
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    downloads: list = []
    page.on("download", lambda d: downloads.append(d))
    try:
        page.goto(base + "/help")  # a browser tab: the offline cache registers
        page.wait_for_function("navigator.serviceWorker.getRegistrations().then(r => r.length)"
                               " .then(n => n > 0)", timeout=10000)
        # Reload only once the worker is active: a reload while it is still installing is not
        # controlled, and the next wait then times out (failed intermittently on the base commit).
        page.evaluate("navigator.serviceWorker.ready.then(() => true)")
        page.reload()
        page.wait_for_function("!!navigator.serviceWorker.controller", timeout=10000)
        bridge.set_quit_handler(lambda: None)
        bridge.set_window_frame(True)  # now the same server serves the desktop window
        page.goto(base + "/help")
        # The page reloads itself once to shed the worker (base.html), so nothing is evaluated
        # until the uncontrolled document is up: the old document is still controlled, the
        # reloaded one is not.
        page.wait_for_function("!navigator.serviceWorker.controller", timeout=10000)
        page.wait_for_load_state("load")
        assert page.evaluate("document.documentElement.dataset.kDesktop") == "1"
        assert page.evaluate("navigator.serviceWorker.getRegistrations().then(r => r.length)") == 0
        page.click('nav.mainnav a[href="/opportunities"]')
        page.wait_for_url("**/opportunities")
        page.wait_for_load_state("networkidle")
        assert page.evaluate("navigator.serviceWorker.getRegistrations().then(r => r.length)") == 0
        assert downloads == []
    finally:
        ctx.close()


def test_the_page_never_shadows_the_webview2_bridge(live):
    """Hardware check, round 4: a global `function chrome()` replaced window.chrome in WebView2,
    so window.chrome.webview (pywebview's bridge) was gone and no window control worked."""
    base, browser, _ = live
    init = "window.chrome = Object.assign(window.chrome || {}, {webview: {postMessage() {}}});"
    ctx, page, errors = _page(browser, base, path="/settings", init=init)
    try:
        assert page.evaluate("typeof window.chrome") == "object"
        assert page.evaluate("!!(window.chrome && window.chrome.webview)")
        for name in ("external", "webkit", "pywebview", "open", "close", "print", "stop"):
            assert page.evaluate(f"typeof window.{name} !== 'function' || "
                                 f"String(window.{name}).includes('[native code]')"), name
        assert not errors, errors
    finally:
        ctx.close()


def test_linux_page_edges_reach_every_side_and_windows_has_none(live):
    """Linux resizes from the page's edge band (GTK begin_resize_drag); the handles are pinned
    to the window, not the page, and a press in the band resizes even over the scrollbar.
    Windows has no page handles at all: its window keeps a native border strip (round 6)."""
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    ctx, page, errors = _page(browser, base, init="window.__os = 'linux';" + FAKE_API)
    try:
        page.wait_for_selector("#k-wctl:not([hidden])")
        vw, vh = page.evaluate("[innerWidth, innerHeight]")
        page.evaluate("document.body.style.minHeight = '3000px'")  # a long page
        for edge in ("s", "se", "e"):
            box = page.locator(f'[data-k-rsz="{edge}"]').bounding_box()
            assert box["x"] + box["width"] <= vw and box["y"] + box["height"] <= vh, edge
        got = page.evaluate("""([w, h]) => [[w-1, h/2], [w/2, h-1], [w-1, h-1], [0, h/2],
            [w/2, 0], [0, 0], [w-1, 0], [0, h-1], [w/2, h/2]].map(p =>
            KUI.frame.edgeAt(p[0], p[1], w, h))""", [vw, vh])
        assert got == ["e", "s", "se", "w", "n", "nw", "ne", "sw", None]
        assert not errors, errors
    finally:
        ctx.close()
    ctx, page, errors = _page(browser, base, init=FAKE_API)
    try:
        page.wait_for_selector("#k-wctl:not([hidden])")
        assert all(h.is_hidden() for h in page.locator("[data-k-rsz]").all())
        assert page.evaluate("KUI.frame.edgeAt(0, 0, innerWidth, innerHeight)") is None
    finally:
        ctx.close()


def test_windows_strip_takes_the_sidebar_color_and_rounds_the_page_corners(live):
    """D-UI-196: the page sends --frame-strip on wiring and on a theme change; the inner corners
    are drawn in it while not maximized."""
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    ctx, page, errors = _page(browser, base, init=FAKE_API)
    try:
        page.wait_for_selector("#k-wctl:not([hidden])")
        page.wait_for_function("window.__calls.some(c => c[0] === 'strip')")
        first = [c for c in page.evaluate("window.__calls") if c[0] == "strip"][0][1]
        assert first.startswith("rgb")
        assert page.locator(".k-corners").is_visible()
        page.evaluate("document.documentElement.setAttribute('data-theme', 'dark')")
        page.wait_for_function("window.__calls.filter(c => c[0] === 'strip').length === 2")
        second = [c for c in page.evaluate("window.__calls") if c[0] == "strip"][1][1]
        assert second != first
        page.evaluate("KUI.frame.state(true)")
        assert page.locator(".k-corners").is_hidden()
        assert not errors, errors
    finally:
        ctx.close()


def test_power_button_opens_the_same_quit_dialog_as_the_palette(live):
    """D-UI-197: the top row's power button and the palette's Quit entry open one dialog; the
    tooltip stays inside the window."""
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    ctx, page, errors = _page(browser, base, init=FAKE_API)
    try:
        btn = page.locator('[data-testid="quit-app"]')
        assert btn.is_visible()
        box = btn.bounding_box()
        avatar = page.locator(".k-tools .k-avatar, .k-tools [data-testid='avatar']").first
        if avatar.count():
            assert box["x"] >= avatar.bounding_box()["x"]
        btn.hover()
        tip = page.evaluate(
            "(() => { const b = document.querySelector('[data-testid=quit-app]');"
            " const s = getComputedStyle(b, '::after'); return [s.content]; })()"
        )
        assert "Quit Kestrel" in tip[0]
        assert box["x"] + box["width"] <= page.evaluate("innerWidth")
        btn.click()
        assert page.locator("#quit-confirm").evaluate("d => d.open")
        page.keyboard.press("Escape")
        assert not page.locator("#quit-confirm").evaluate("d => d.open")
        page.keyboard.press("Control+k")
        page.keyboard.type("quit kestrel")
        page.keyboard.press("Enter")
        page.wait_for_function("document.getElementById('quit-confirm').open")
        assert not errors, errors
    finally:
        ctx.close()


def test_a_seasonal_touch_never_duplicates_a_transition_name(live):
    """A band with a seasonal touch draws two art SVGs. A shared view-transition-name is a
    duplicate, and Chromium then drops the page transition (a grey window on every page change
    while the touch is in season, 2026-10-29). Not tied to today's date: a touch is forced on."""
    base, browser, bridge = live
    ctx, page, errors = _page(browser, base, path="/")
    try:
        names = page.evaluate("""() => {
            const band = document.querySelector('.k-scene');
            const touch = window.KSceneBand.seasons()[0].id;
            band.setAttribute('data-touch', touch);
            band.removeAttribute('data-rendered');
            window.KSceneBand.render(band);
            return [...document.querySelectorAll('*')]
              .filter(n => n.getClientRects().length)
              .map(n => getComputedStyle(n).viewTransitionName)
              .filter(v => v && v !== 'none'); }""")
        assert "k-art" in names and "k-touch" in names, names
        assert len(names) == len(set(names)), names
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize("size", [(1280, 640), (1280, 700), (1440, 760)])
def test_a_short_window_never_puts_the_menu_under_the_status_readout(live, size):
    """Owner, 2026-10-29: at 1280x640 (the minimum height) Settings sat under the two-line status
    readout. The menu scrolls in its own space above the readout; its last item is reachable."""
    base, browser, bridge = live
    ctx, page, errors = _page(browser, base, path="/")
    try:
        page.set_viewport_size({"width": size[0], "height": size[1]})
        page.wait_for_timeout(400)
        out = page.evaluate("""() => {
            const stat = document.querySelector('.side .k-sstat').getBoundingClientRect();
            const nav = document.querySelector('.side .mainnav');
            const n = nav.getBoundingClientRect();
            const hits = [...nav.querySelectorAll('a')].filter(a => {
              const r = a.getBoundingClientRect();
              const shown = Math.min(r.bottom, n.bottom) - Math.max(r.top, n.top);
              return r.height && shown > 1 && Math.min(r.bottom, n.bottom) > stat.top + 1; })
              .map(a => a.textContent.trim().slice(0, 20));
            nav.scrollTop = nav.scrollHeight;
            const last = [...nav.querySelectorAll('a')].pop().getBoundingClientRect();
            return {hits, lastVisible: last.bottom <= n.bottom + 1 && last.bottom <= stat.top + 1,
                    statInView: stat.bottom <= innerHeight + 1}; }""")
        assert out["hits"] == [], out
        assert out["lastVisible"] and out["statInView"], out
        assert not errors, errors
    finally:
        ctx.close()


def test_text_renders_in_the_shipped_manrope(live):
    """D-UI-127: the interface face is Manrope from the app's own files, not a fallback."""
    base, browser, bridge = live
    ctx, page, errors = _page(browser, base, path="/")
    try:
        page.evaluate("document.fonts.ready")
        loaded = page.evaluate("""async () => { await document.fonts.ready;
            return [...document.fonts].filter(f => f.family.replace(/"/g, '') === 'Manrope'
                                                   && f.status === 'loaded').length; }""")
        assert loaded >= 1
        assert page.evaluate("document.fonts.check('16px Manrope')")
        assert not errors, errors
    finally:
        ctx.close()


def test_track_switch_pill_keeps_air_around_label_and_badge(live, monkeypatch):
    """D-UI-218: with two tracks on, the active pill's label does not touch the pill's left edge
    and the count badge sits clear of both the label and the right edge."""
    from kestrel.services import tracks

    # The server runs in this process and reads the cached choice (set at startup).
    monkeypatch.setitem(tracks._cache, "value", ("employment", "consulting"))
    base, browser, _bridge = live
    ctx, page, errors = _page(browser, base)
    try:
        page.wait_for_selector(".side .track-switch a.active")
        got = page.evaluate("""() => {
          const a = document.querySelector('.side .track-switch a.active');
          const n = a.querySelector('.n'); n.textContent = '12';
          const r = document.createRange(); r.selectNodeContents(a.firstChild);
          const t = r.getBoundingClientRect(), p = a.getBoundingClientRect(),
                b = n.getBoundingClientRect();
          return {left: t.left - p.left, gap: b.left - t.right, right: p.right - b.right,
                  fits: a.scrollWidth <= a.clientWidth + 1};
        }""")
        assert got["left"] >= 6 and got["gap"] >= 4 and got["right"] >= 6 and got["fits"], got
        assert not errors, errors
    finally:
        ctx.close()


# ---------------------------------------------------------------- the bell badge (#95, D-UI-236)
def _set_unread(n: int) -> None:
    from sqlalchemy import delete
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Notification

    async def go() -> None:
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with sm() as s:
            await s.execute(delete(Notification))
            s.add_all(Notification(kind="run_finished", severity="info", title=f"Run {i}")
                      for i in range(n))
            await s.commit()
        await engine.dispose()

    # Playwright's sync API keeps a loop running on this thread, so asyncio.run needs its own.
    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, go()).result()


_BADGE_JS = """() => {
  const q = s => document.querySelector(s);
  const b = q('#bellcount'), btn = q('[data-testid="bell"]');
  const br = b.getBoundingClientRect(), cr = btn.getBoundingClientRect();
  const cs = getComputedStyle(b);
  // Share of the badge's own area (a capsule) that lies inside the bell circle.
  const r = br.height / 2, cx = cr.left + cr.width / 2, cy = cr.top + cr.height / 2;
  let inBadge = 0, both = 0;
  for (let x = br.left; x < br.right; x += 0.5) for (let y = br.top; y < br.bottom; y += 0.5) {
    const nx = Math.min(Math.max(x, br.left + r), br.right - r);
    if (Math.hypot(x - nx, y - (br.top + r)) > r) continue;
    inBadge++;
    if (Math.hypot(x - cx, y - cy) <= cr.width / 2) both++;
  }
  const others = Array.from(document.querySelectorAll('.k-tools > *, .k-tools button, .k-avatar'))
    .filter(e => e !== btn && !btn.contains(e) && !e.contains(btn) && e.offsetParent !== null)
    .map(e => e.getBoundingClientRect()).filter(o => o.width > 0 && o.height > 0);
  const hit = (x, y) => {
    const e = document.elementFromPoint(x, y); return e === b || b.contains(e); };
  return {
    text: b.textContent, aria: btn.getAttribute('aria-label'),
    hidden: b.getAttribute('aria-hidden'),
    color: cs.color, bg: cs.backgroundColor, shadow: cs.boxShadow, fontSize: cs.fontSize,
    box: [br.left, br.top, br.right, br.bottom], w: br.width, h: br.height,
    overlap: both / inBadge, vw: innerWidth, vh: innerHeight,
    paper: getComputedStyle(btn).backgroundColor,
    clash: others.some(o => br.left < o.right && o.left < br.right
                          && br.top < o.bottom && o.top < br.bottom),
    visibleCorners: [hit(br.left + r, br.top + 3), hit(br.right - r, br.bottom - 3),
                     hit(br.left + 3, br.top + r), hit(br.right - 3, br.top + r)],
    textFits: b.scrollWidth <= b.clientWidth + 1,
    glyph: getComputedStyle(btn.querySelector('svg')).color,
  };
}"""


def _rgb(css: str) -> tuple[float, float, float]:
    import re

    nums = [float(x) for x in re.findall(r"[\d.]+", css)[:3]]
    return nums[0], nums[1], nums[2]


def _ratio(fg: str, bg: str) -> float:
    def lum(c: tuple[float, float, float]) -> float:
        lin = [(v / 255) / 12.92 if v / 255 <= 0.03928 else (((v / 255) + 0.055) / 1.055) ** 2.4
               for v in c]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    hi, lo = sorted((lum(_rgb(fg)), lum(_rgb(bg))), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize("theme,width", [("light", 1440), ("dark", 1440), ("light", 760),
                                         ("dark", 760)])
@pytest.mark.parametrize("unread,label", [(3, "3"), (12, "9+")])
def test_bell_badge_contrast_and_geometry(live, theme, width, unread, label):
    base, browser, _bridge = live
    _set_unread(unread)
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    page = ctx.new_page()
    try:
        page.goto(base + "/help")
        page.wait_for_function(
            "document.getElementById('bellcount').textContent.trim() !== ''")
        page.wait_for_function("document.getElementById('bellcount').getAnimations().length === 0")
        d = page.evaluate(_BADGE_JS)
        assert d["text"] == label and d["hidden"] == "true"
        assert d["aria"] == f"Notifications, {unread} unread"  # the true count, not "9+"
        assert _ratio(d["color"], d["bg"]) >= 4.5, d  # the number on the badge
        assert _ratio(d["bg"], d["paper"]) >= 3, d  # the badge against its ring and circle
        assert _ratio(d["glyph"], d["paper"]) >= 3, d  # the bell glyph on its circle
        assert d["paper"] in d["shadow"] and "2px" in d["shadow"], d  # the 2 px ring
        assert d["fontSize"] == "11px"
        assert d["w"] >= 18 and d["h"] >= 18 and abs(d["h"] - 18) < 0.5, d
        assert 0.30 <= d["overlap"] <= 0.50, d  # on the circle's edge, not floating off it
        left, top, right, bottom = d["box"]
        assert left >= 0 and top >= 0 and right <= d["vw"] and bottom <= d["vh"], d
        assert not d["clash"], d  # no neighbouring control under the badge or its ring
        assert all(d["visibleCorners"]) and d["textFits"], d  # not clipped by an ancestor
    finally:
        ctx.close()


_POLL = "htmx.ajax('GET', '/notifications/bell', {target: '#bellcount', swap: 'innerHTML'})"
_STYLE = "getComputedStyle(document.getElementById('bellcount')).{}"
# The badge's motion lasts .2 s or .3 s: a read after the poll can miss it, its start event cannot.
# A 0 s motion also starts, so the end counts too: one that played for at least .1 s.
_BADGE_STARTS = """() => { window.__badge = []; window.__ran = [];
  document.addEventListener('animationstart', e => {
    if (e.target.id === 'bellcount') window.__badge.push(e.animationName); });
  document.addEventListener('animationend', e => {
    if (e.target.id === 'bellcount' && e.elapsedTime >= 0.1) window.__ran.push(e.animationName);
  }); }"""
_NO_ANIM = """() => { const b = document.getElementById('bellcount');
  return !b.classList.contains('is-in') && !b.classList.contains('is-tick')
    && b.getAnimations().length === 0 }"""
_FRAMES = """
window.__frames = [];
document.addEventListener('DOMContentLoaded', () => {
  const sample = () => {
    const b = document.getElementById('bellcount');
    const btn = document.querySelector('[data-testid=bell]');
    const cs = getComputedStyle(b);
    window.__frames.push({text: b.textContent, display: cs.display, opacity: cs.opacity,
      anims: b.getAnimations().length, aria: btn.getAttribute('aria-label')});
    if (window.__frames.length < 40) requestAnimationFrame(sample);
  };
  requestAnimationFrame(sample);
});
"""


def test_bell_badge_is_hidden_at_zero_and_ticks_when_the_count_changes(live):
    base, browser, _bridge = live
    _set_unread(0)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    page = ctx.new_page()
    try:
        page.goto(base + "/help")
        page.wait_for_load_state("networkidle")
        assert page.evaluate(_STYLE.format("display")) == "none"
        assert page.get_attribute('[data-testid="bell"]', "aria-label") == "Notifications"
        page.evaluate(_BADGE_STARTS)
        # Hidden to shown replays the entry animation, not the tick.
        _set_unread(2)
        page.evaluate(_POLL)
        page.wait_for_function("window.__badge.length > 0")
        page.wait_for_function(
            "document.querySelector('[data-testid=\"bell\"]').getAttribute('aria-label')"
            " === 'Notifications, 2 unread'")
        # Both classes clear on animationend, so the next change is a real, observable tick.
        page.wait_for_function(_NO_ANIM)
        assert page.evaluate("window.__badge.splice(0)") == ["k-badge-in"]
        assert page.evaluate("window.__ran.splice(0)") == ["k-badge-in"]
        _set_unread(3)
        page.evaluate(_POLL)
        page.wait_for_function("window.__badge.length > 0")
        page.wait_for_function(_NO_ANIM)
        assert page.evaluate("window.__badge.splice(0)") == ["k-tick"]
        assert page.evaluate("window.__ran.splice(0)") == ["k-tick"]
        # Gone again at zero, and back with the entry animation.
        _set_unread(0)
        page.evaluate(_POLL)
        page.wait_for_function("document.getElementById('bellcount').textContent === ''")
        assert page.evaluate(_STYLE.format("display")) == "none"
        _set_unread(1)
        page.evaluate(_POLL)
        page.wait_for_function("window.__badge.length > 0")
        page.wait_for_function(_NO_ANIM)
        assert page.evaluate("window.__badge.splice(0)") == ["k-badge-in"]
        assert page.evaluate("window.__ran.splice(0)") == ["k-badge-in"]
    finally:
        ctx.close()


def test_bell_badge_is_final_in_the_first_painted_frame(live):
    base, browser, _bridge = live
    _set_unread(3)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    page = ctx.new_page()
    page.add_init_script(_FRAMES)
    try:
        page.goto(base + "/help")
        page.wait_for_function("(window.__frames || []).length >= 40")
        frames = page.evaluate("window.__frames")
        first = frames[0]
        assert first["text"] == "3" and first["display"] != "none", first
        assert first["opacity"] == "1", first
        assert first["aria"] == "Notifications, 3 unread", first
        # No frame shows an entry or tick animation: nothing changed after load.
        assert all(f["text"] == "3" and f["anims"] == 0 and f["opacity"] == "1" for f in frames), \
            frames
    finally:
        ctx.close()


def test_bell_badge_motion_is_off_under_reduced_motion(live):
    base, browser, _bridge = live
    _set_unread(3)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, reduced_motion="reduce")
    page = ctx.new_page()
    try:
        page.goto(base + "/help")
        page.wait_for_function("document.getElementById('bellcount').textContent === '3'")
        assert page.evaluate(_STYLE.format("animationName")) == "none"
    finally:
        ctx.close()


_SIDE_FRAMES = """() => new Promise(resolve => {
  const side = document.querySelector('#sidebar');
  const widths = [];
  const t0 = performance.now();
  document.querySelector('.k-side-toggle').click();
  // The running transition, read once right after the click: its duration does not depend on
  // how many frames a busy machine manages to paint.
  const glide = document.querySelector('#kwin').getAnimations()
    .filter(a => a.transitionProperty === 'grid-template-columns')
    .map(a => a.effect.getComputedTiming().duration);
  const tick = () => {
    widths.push(Math.round(side.getBoundingClientRect().width * 10) / 10);
    if (performance.now() - t0 < 900) requestAnimationFrame(tick); else resolve({widths, glide});
  };
  requestAnimationFrame(tick);
})"""


# The glide lasts .3 s, so a slow computer paints too few frames of it to count. The running
# transition is paused and stepped through instead (as _SLIDE in test_profile_browser.py), then
# played again from the start to its own end.
_SIDE_GLIDE = """async () => {
  const side = document.querySelector('#sidebar');
  const width = () => Math.round(side.getBoundingClientRect().width * 10) / 10;
  const widths = [width()];
  document.querySelector('.k-side-toggle').click();
  const anims = document.querySelector('#kwin').getAnimations()
    .filter(a => a.transitionProperty === 'grid-template-columns');
  const glide = anims.map(a => a.effect.getComputedTiming().duration);
  const total = anims.map(a => a.effect.getComputedTiming().endTime);
  anims.forEach(a => a.pause());
  for (const f of [0, 0.1, 0.2, 0.35, 0.5, 0.7, 0.9]) {
    anims.forEach(a => { a.currentTime = a.effect.getComputedTiming().duration * f; });
    widths.push(width());
  }
  anims.forEach(a => { a.currentTime = 0; a.play(); });
  const ended = await Promise.all(anims.map(a => a.finished)).then(() => true, () => false);
  widths.push(width());
  return {widths, glide, total, ended}; }"""


def test_the_sidebar_collapse_glides_keeps_names_and_survives_blocked_storage(live):
    """#142: the toggle works with localStorage blocked, the width moves over several frames
    (no jump), and a collapsed rail link still has its name."""
    base, browser, _bridge = live
    block = """
    Object.defineProperty(window, 'localStorage', {get() { throw new Error('blocked'); }});
    """
    ctx, page, errors = _page(browser, base, "/help", init=block)
    try:
        is_collapsed = "document.querySelector('#kwin').classList.contains('is-side-collapsed')"
        assert page.evaluate(is_collapsed) is False
        full = page.evaluate("document.querySelector('#sidebar').getBoundingClientRect().width")
        sampled = page.evaluate(_SIDE_GLIDE)
        widths, glide = sampled["widths"], sampled["glide"]
        assert page.evaluate(is_collapsed)
        end = widths[-1]
        assert end < full - 100, (full, end)
        # A glide, not a snap: a width transition of at least 0.25 s is running after the click,
        # and the width passes through in-between values along it.
        assert glide and min(glide) >= 250, glide
        # Its declared length, so an endless glide fails; and it played to its own end.
        assert max(sampled["total"]) <= 1000 and sampled["ended"], sampled
        between = [w for w in widths if end + 2 < w < full - 2]
        assert len(between) >= 2, widths
        assert all(a >= b - 0.5 for a, b in zip(widths, widths[1:], strict=False)), widths
        names = page.evaluate(
            "Array.from(document.querySelectorAll('.mainnav > a')).map("
            "a => [a.getAttribute('aria-label'), a.title])")
        assert names and all(n[0] and n[0] == n[1] for n in names), names
        assert page.get_attribute(".k-side-toggle", "aria-label") == "Expand sidebar"
        assert errors == []
    finally:
        ctx.close()


def test_the_sidebar_collapse_snaps_under_reduced_motion(live):
    base, browser, _bridge = live
    ctx, page, errors = _page(browser, base, "/help", reduced_motion="reduce")
    try:
        sampled = page.evaluate(_SIDE_FRAMES)
        widths = sampled["widths"]
        end = widths[-1]
        assert len([w for w in widths if end + 2 < w < widths[0] - 2]) == 0, widths
        assert all(d == 0 for d in sampled["glide"]), sampled["glide"]  # no transition runs
        assert errors == []
    finally:
        ctx.close()


# ------------------------------------------- the sidebar rail, first paint and shortcut (#126)
_SIDE_IS_COLLAPSED = "document.querySelector('#kwin').classList.contains('is-side-collapsed')"
_SIDE_IS_OPEN = "document.querySelector('#kwin').classList.contains('is-side-open')"
_SIDE_IS_RAIL = "document.querySelector('#kwin').classList.contains('is-rail')"
_BLOCK_STORAGE = "Object.defineProperty(window, 'localStorage', {get() { throw new Error('x'); }});"
_RAIL_W = 68
_FULL_W = 232
_MAIN_BOX = ("() => { const r = document.querySelector('#main').getBoundingClientRect();"
             " return [Math.round(r.left), Math.round(r.width)]; }")


def _rail_page(browser, base, path="/help", collapsed=True, pinned=None, init="", width=1440,
               **ctx_kw):
    """A page opened the way a returning visitor sees it: the kestrel-side cookies already set."""
    ctx = browser.new_context(viewport={"width": width, "height": 900}, **ctx_kw)
    jar = []
    if collapsed is not None:
        jar.append({"name": "kestrel-side", "value": "1" if collapsed else "0", "url": base})
    if pinned is not None:
        jar.append({"name": "kestrel-side-pin", "value": "1" if pinned else "0", "url": base})
    if jar:
        ctx.add_cookies(jar)
    page = ctx.new_page()
    if init:
        page.add_init_script(init)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + path)
    page.wait_for_load_state("networkidle")
    return ctx, page, errors


def _cookies(ctx):
    return {c["name"]: c["value"] for c in ctx.cookies()}


def _side_w(page):
    return round(page.evaluate("document.querySelector('#sidebar').getBoundingClientRect().width"))


def _tip(page):
    """The toggle's state as a person would read it."""
    return page.evaluate("""() => { const b = document.querySelector('.k-side-toggle');
      return [b.getAttribute('aria-expanded'), b.getAttribute('aria-label')]; }""")


def test_the_server_renders_the_collapsed_rail_on_first_paint(live):
    """#126: with the cookie set the initial HTML already carries the collapsed classes, a page
    with scripts off is already 68 px wide, and no frame of a scripted load shows the full width,
    even with localStorage blocked."""
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=True, init=_BLOCK_STORAGE + """
    window.__w = [];
    (function tick() {
      const s = document.querySelector('#sidebar');
      if (s) window.__w.push(Math.round(s.getBoundingClientRect().width));
      if (window.__w.length < 60) requestAnimationFrame(tick);
    })();
    """)
    try:
        html = ctx.request.get(base + "/help").text()
        assert '<html lang="en" class="k-side-collapsed"' in html
        assert 'class="k-win is-side-collapsed is-rail"' in html
        toggle_tag = html.split('class="k-side-toggle"')[1].split(">")[0]
        assert 'aria-expanded="false"' in toggle_tag and "Expand sidebar" in toggle_tag
        seen = page.evaluate("window.__w")
        assert seen and set(seen) == {_RAIL_W}, seen
        assert page.evaluate(_SIDE_IS_COLLAPSED)
        assert _tip(page) == ["false", "Expand sidebar"]
        assert errors == []
        bare = browser.new_context(
            viewport={"width": 1440, "height": 900}, java_script_enabled=False)
        bare.add_cookies([{"name": "kestrel-side", "value": "1", "url": base}])
        p2 = bare.new_page()
        p2.goto(base + "/help")
        assert p2.locator("#sidebar").bounding_box()["width"] == _RAIL_W
        bare.close()
        plain = browser.new_context(viewport={"width": 1440, "height": 900})
        assert 'class="k-win" id="kwin"' in plain.request.get(base + "/help").text()
        plain.close()
    finally:
        ctx.close()


def test_the_pinned_choice_is_server_rendered_and_holds_the_page_wide_at_1000(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=False, pinned=True, width=1000)
    try:
        assert '<html lang="en" class="k-side-pinned"' in ctx.request.get(base + "/help").text()
        assert _side_w(page) == _FULL_W
        assert page.evaluate(_SIDE_IS_RAIL) is False
        assert _tip(page) == ["true", "Collapse sidebar"]
        assert page.get_attribute(".k-side-pin", "aria-pressed") == "true"
        assert errors == []
    finally:
        ctx.close()
    # Unpinned at 1000 px is the rail, and the toggle says so from the first click.
    ctx, page, errors = _rail_page(browser, base, collapsed=False, pinned=False, width=1000)
    try:
        assert _side_w(page) == _RAIL_W and page.evaluate(_SIDE_IS_RAIL)
    finally:
        ctx.close()


def test_a_narrow_window_paints_the_rail_form_from_the_first_frame(live):
    """The width-driven rail (no cookie at all): no frame shows the brand word or nav labels."""
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=None, width=1000, init="""
    window.__d = [];
    (function tick() {
      const w = document.querySelector('.k-brand__word');
      if (w) window.__d.push(getComputedStyle(w).display);
      if (window.__d.length < 40) requestAnimationFrame(tick);
    })();
    """)
    try:
        # Network idle says nothing about frames: under load the first animation frame can come
        # after it, and an early read saw no sample at all. Wait for the 40 frames it samples.
        page.wait_for_function("window.__d.length >= 40")
        seen = page.evaluate("window.__d")
        assert seen and set(seen) == {"none"}, seen
        assert _tip(page) == ["false", "Expand sidebar"]
        assert errors == []
    finally:
        ctx.close()


def test_the_choice_survives_a_reload_with_storage_blocked(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=None, init=_BLOCK_STORAGE)
    try:
        assert page.evaluate(_SIDE_IS_COLLAPSED) is False
        page.click(".k-side-toggle")
        page.wait_for_function(_SIDE_IS_COLLAPSED)
        assert _cookies(ctx).get("kestrel-side") == "1", _cookies(ctx)
        page.reload()
        page.wait_for_load_state("networkidle")
        assert page.evaluate(_SIDE_IS_COLLAPSED)
        assert 'class="k-win is-side-collapsed is-rail"' in ctx.request.get(base + "/help").text()
        # Open it over the page and pin it: the pin is remembered in a cookie of its own.
        page.click(".k-side-toggle")
        page.wait_for_function(_SIDE_IS_OPEN)
        page.click(".k-side-pin")
        page.wait_for_function(f"!({_SIDE_IS_COLLAPSED}) && !({_SIDE_IS_OPEN})")
        assert _cookies(ctx)["kestrel-side"] == "0" and _cookies(ctx)["kestrel-side-pin"] == "1"
        page.reload()
        page.wait_for_load_state("networkidle")
        assert _side_w(page) == _FULL_W
        assert errors == []
    finally:
        ctx.close()


def test_the_track_switch_stays_reachable_in_the_collapsed_rail(live, monkeypatch):
    """#126: the rail used to hide the track switch, the only way to change tracks."""
    from kestrel.services import tracks

    monkeypatch.setitem(tracks._cache, "value", ("employment", "consulting"))
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=True)
    try:
        tabs = page.locator(".side .track-switch a")
        assert tabs.count() == 2
        names = [t.get_attribute("aria-label") for t in tabs.all()]
        assert all(names) and names[0] != names[1], names
        assert all(t.get_attribute("title") == n for t, n in zip(tabs.all(), names, strict=True))
        side = page.locator("#sidebar").bounding_box()
        for t in tabs.all():
            assert t.is_visible()
            box = t.bounding_box()
            assert box["width"] > 12 and box["height"] > 12, box
            assert side["x"] <= box["x"] and box["x"] + box["width"] <= side["x"] + side["width"]
            assert page.evaluate(
                "el => getComputedStyle(el, '::before').content", t.element_handle()) != "none"
        page.focus(".k-side-toggle")
        reached = False
        for _ in range(4):
            page.keyboard.press("Tab")
            if page.evaluate("document.activeElement.closest('.track-switch') !== null"):
                reached = True
                break
        assert reached
        other = page.locator(".side .track-switch a:not(.active)").first
        want = other.get_attribute("data-tab-track")
        other.click()
        page.wait_for_function(
            "w => { const a = document.querySelector('.side .track-switch a.active');"
            " return !!a && a.dataset.tabTrack === w; }",
            arg=want)
        assert _cookies(ctx).get("kestrel-track") == want
        assert page.evaluate(_SIDE_IS_COLLAPSED)
        assert errors == []
    finally:
        ctx.close()


def test_ctrl_b_collapses_then_opens_the_rail_over_the_page(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=None)
    # D-TEST-897: the hint and the key are the platform's own. A Mac shows and takes Command B;
    # every other system shows and takes Ctrl B. The browser runs on this machine, so the test's
    # own platform decides, never the page's detection of it.
    mac = sys.platform == "darwin"
    hint, other, key = (" (⌘B)", "Ctrl B", "Meta+b") if mac else (" (Ctrl B)", "⌘B", "Control+b")
    try:
        title = page.get_attribute(".k-side-toggle", "title")
        assert title == "Collapse sidebar" + hint and other not in title
        page.keyboard.press(key)
        page.wait_for_function(_SIDE_IS_COLLAPSED)
        assert _tip(page) == ["false", "Expand sidebar"]
        assert page.get_attribute(".k-side-toggle", "title") == "Expand sidebar" + hint
        assert _cookies(ctx)["kestrel-side"] == "1"
        page.keyboard.press(key)
        page.wait_for_function(_SIDE_IS_OPEN)
        assert _tip(page) == ["true", "Collapse sidebar"]
        page.keyboard.press(key)
        page.wait_for_function(f"!({_SIDE_IS_OPEN})")
        # In an editable region B belongs to the text.
        page.evaluate("""() => { const d = document.createElement('div');
          d.contentEditable = 'true'; d.textContent = 'x'; document.body.append(d); d.focus(); }""")
        page.keyboard.press(key)
        assert page.evaluate(_SIDE_IS_OPEN) is False
        assert errors == []
    finally:
        ctx.close()


def test_the_help_page_lists_the_sidebar_shortcut(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, path="/help", collapsed=None)
    # D-TEST-897: the key named is this machine's own, as on the sidebar toggle.
    key, other = ("⌘B", "Ctrl B") if sys.platform == "darwin" else ("Ctrl B", "⌘B")
    try:
        row = page.locator(".hp-sc", has_text="Collapse or expand the sidebar")
        assert row.count() == 1 and key in row.inner_text() and other not in row.inner_text()
        assert errors == []
    finally:
        ctx.close()


_AS_PLATFORM = ("Object.defineProperty(Navigator.prototype, 'platform',"
                " {{ get: () => '{}', configurable: true }});")


@pytest.mark.parametrize(("platform", "key", "other"),
                         [("MacIntel", "⌘B", "Ctrl B"), ("Win32", "Ctrl B", "⌘B")])
def test_help_names_the_sidebar_key_the_sidebar_toggle_names(live, platform, key, other):
    """D-TEST-900 (owner, 2026-11-30): Help names the sidebar key the way the toggle's own hint
    does, from the same platform rule: Command B on a Mac, Ctrl B everywhere else. Both the
    shortcut row and the Shortcuts panel."""
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, path="/help", collapsed=None,
                                   init=_AS_PLATFORM.format(platform))
    try:
        assert page.get_attribute(".k-side-toggle", "title") == f"Collapse sidebar ({key})"
        row = page.locator(".hp-sc", has_text="Collapse or expand the sidebar").inner_text()
        assert key in row and other not in row
        page.click('[data-k-flyout="#hp-fly-keys"]')
        page.wait_for_selector("#hp-fly-keys p", state="visible")
        para = page.locator("#hp-fly-keys p", has_text="shrinks the sidebar").inner_text()
        assert para.startswith(key + " shrinks the sidebar") and other not in para
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize(("platform", "key", "other"),
                         [("MacIntel", "⌘K", "Ctrl K"), ("Win32", "Ctrl K", "⌘K")])
def test_help_names_the_search_key_the_search_box_names(live, platform, key, other):
    """D-TEST-899 (owner, 2026-11-30): Help's search row names the key the search box shows,
    from the one platform rule (k-mac, D-UI-949): Command K on a Mac, Ctrl K elsewhere."""
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, path="/help", collapsed=None,
                                   init=_AS_PLATFORM.format(platform))
    try:
        assert page.locator("[data-k-kbd]").inner_text() == key
        row = page.locator(".hp-sc", has_text="Search or jump anywhere").inner_text()
        assert key in row and other not in row
        assert errors == []
    finally:
        ctx.close()


def _center(page, selector):
    return page.evaluate(
        "s => { const r = document.querySelector(s).getBoundingClientRect();"
        " return r.left + r.width / 2; }", selector)


def test_fixed_elements_follow_the_one_sidebar_width_variable(live):
    """#126: the toast stack and the Profile save bar are centered on the page column; collapsing
    moves them with the sidebar because they read the same width variable."""
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, path="/profile", collapsed=False)
    try:
        vw = page.evaluate("document.documentElement.clientWidth")
        var = "getComputedStyle(document.documentElement).getPropertyValue('--side-w-now').trim()"
        full = float(page.evaluate(var)[:-2])
        assert full > 200
        page.evaluate("KUI.toast('Placed.', {timeout: 60000})")
        page.wait_for_selector("#k-toasts .k-toast")
        for sel in ("#k-toasts", ".pf-savebar"):
            # The hidden save bar reaches its place up to about 1.5s after load (failed every time
            # on Windows when read at once); wait for the end state, as the collapse step does.
            page.wait_for_function(
                "([s, w, vw]) => { const r = document.querySelector(s).getBoundingClientRect();"
                " return Math.abs(r.left + r.width / 2 - (w + (vw - w) / 2)) <= 1.5; }",
                arg=[sel, full, vw], timeout=10000)
        page.click(".k-side-toggle")
        page.wait_for_function(
            "() => getComputedStyle(document.documentElement).getPropertyValue('--side-w-now')"
            ".trim() === '68px'")
        for sel in ("#k-toasts", ".pf-savebar"):
            page.wait_for_function(
                "([s, w, vw]) => { const r = document.querySelector(s).getBoundingClientRect();"
                " return Math.abs(r.left + r.width / 2 - (w + (vw - w) / 2)) <= 1.5; }",
                arg=[sel, _RAIL_W, vw])
        # Poll for the exact end state: the sidebar and its neighbours have no running
        # transition left, so its box is final before the width is read (INSTRUCTIONS 5.10).
        page.wait_for_function(
            "() => ['#sidebar', '#kwin', '#k-toasts', '.pf-savebar'].every(s => {"
            " const e = document.querySelector(s); return !e || e.getAnimations()"
            ".every(a => a.playState === 'finished' || a.playState === 'idle'); })")
        page.wait_for_function(
            f"{_RAIL_W} === Math.round("
            "document.querySelector('#sidebar').getBoundingClientRect().width)")
        assert _side_w(page) == _RAIL_W
        for sel in ("#k-toasts", ".pf-savebar"):
            assert abs(_center(page, sel) - (_RAIL_W + (vw - _RAIL_W) / 2)) <= 1.5, sel
        assert errors == []
    finally:
        ctx.close()


def test_the_toast_stack_glides_with_the_sidebar(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, path="/help", collapsed=False)
    try:
        got = page.evaluate("""() => {
          document.querySelector('.k-side-toggle').click();
          return document.getAnimations()
            .filter(a => a.transitionProperty === 'left' &&
                         a.effect.target.id === 'k-toasts')
            .map(a => a.effect.getComputedTiming().duration);
        }""")
        assert got and min(got) >= 250, got
        assert errors == []
    finally:
        ctx.close()


# ------------------------------------- opened over the page, the pushpin, idle close (D-UI-249)
@pytest.mark.parametrize("width", [1440, 1000, 960])
def test_opening_the_rail_overlays_the_page_and_does_not_move_it(live, width):
    """The owner's design: expanding a collapsed sidebar draws it OVER the page; the page's own
    box does not change. Auto-collapsed by width (the toggle must act on the FIRST click and
    point the right way) and collapsed by choice behave the same."""
    base, browser, _bridge = live
    chosen = width == 1440
    ctx, page, errors = _rail_page(browser, base, collapsed=True if chosen else None, width=width)
    try:
        assert page.evaluate(_SIDE_IS_RAIL) and _side_w(page) == _RAIL_W
        assert _tip(page) == ["false", "Expand sidebar"]
        arrow_closed = page.evaluate(
            "getComputedStyle(document.querySelector('.k-side-toggle')).transform")
        before = page.evaluate(_MAIN_BOX)
        page.click(".k-side-toggle")  # ONE click
        page.wait_for_function(_SIDE_IS_OPEN)
        page.wait_for_function(f"{_FULL_W} === Math.round("
                               "document.querySelector('#sidebar').getBoundingClientRect().width)")
        assert page.evaluate(_MAIN_BOX) == before
        assert _tip(page) == ["true", "Collapse sidebar"]
        # The arrow turns over .3s (components.css .k-side-toggle transition), and the first
        # animated frame still reads the closed value; wait for it to turn rather than reading once.
        page.wait_for_function(
            "getComputedStyle(document.querySelector('.k-side-toggle')).transform !== "
            + json.dumps(arrow_closed))
        # Above the page, not beside it: the sidebar's box covers the page's left edge.
        top = page.evaluate("""() => { const r = document.querySelector('#sidebar')
          .getBoundingClientRect(); const e = document.elementFromPoint(r.right - 6, 300);
          return !!e.closest('#sidebar'); }""")
        assert top
        assert page.get_attribute(".k-side-pin", "aria-pressed") == "false"
        page.click(".k-side-toggle")
        page.wait_for_function(f"!({_SIDE_IS_OPEN})")
        assert _side_w(page) == _RAIL_W and page.evaluate(_MAIN_BOX) == before
        assert errors == []
    finally:
        ctx.close()


def test_the_rail_opens_at_the_minimum_width(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=None, width=720)
    try:
        before = page.evaluate(_MAIN_BOX)
        page.click(".k-side-toggle")
        page.wait_for_function(_SIDE_IS_OPEN)
        assert page.evaluate(_MAIN_BOX) == before
        # The pin is off at this width, and says why.
        assert page.get_attribute(".k-side-pin", "aria-disabled") == "true"
        assert "too narrow" in page.get_attribute(".k-side-pin", "title")
        page.click(".k-side-pin", force=True)
        assert page.evaluate(_MAIN_BOX) == before and _cookies(ctx).get("kestrel-side-pin") != "1"
        assert page.evaluate(_SIDE_IS_RAIL)
        assert errors == []
    finally:
        ctx.close()


def test_pinning_the_open_sidebar_pushes_the_page_and_is_remembered(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=None, width=1000)
    try:
        before = page.evaluate(_MAIN_BOX)
        page.click(".k-side-toggle")
        page.wait_for_function(_SIDE_IS_OPEN)
        page.click(".k-side-pin")
        page.wait_for_function(f"!({_SIDE_IS_OPEN}) && !({_SIDE_IS_RAIL})")
        after = page.evaluate(_MAIN_BOX)
        assert after[0] == before[0] + (_FULL_W - _RAIL_W)
        assert after[1] == before[1] - (_FULL_W - _RAIL_W)
        assert page.get_attribute(".k-side-pin", "aria-pressed") == "true"
        assert _cookies(ctx)["kestrel-side-pin"] == "1"
        # The next page opens pinned, and no idle timer closes a pinned sidebar.
        page.goto(base + "/about")
        page.wait_for_load_state("networkidle")
        assert _side_w(page) == _FULL_W
        # Unpinning returns it to the rail.
        page.click(".k-side-pin")
        page.wait_for_function(_SIDE_IS_RAIL)
        assert _cookies(ctx)["kestrel-side-pin"] == "0"
        assert errors == []
    finally:
        ctx.close()


def _open_with_idle(page, ms="150"):
    page.evaluate(f"document.querySelector('#sidebar').dataset.idleMs = '{ms}'")
    page.click(".k-side-toggle")
    page.wait_for_function(_SIDE_IS_OPEN)


def test_the_open_sidebar_closes_after_the_pointer_leaves_and_not_before(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=None, width=1000)
    try:
        _open_with_idle(page)
        # The pointer is on the toggle, inside the sidebar: the timer is not running.
        page.mouse.move(60, 400)
        page.wait_for_timeout(500)
        assert page.evaluate(_SIDE_IS_OPEN)
        page.mouse.move(700, 400)  # out
        page.wait_for_function(f"!({_SIDE_IS_OPEN})")
        assert _side_w(page) == _RAIL_W
        # Focus inside keeps it open even with the pointer outside.
        _open_with_idle(page)
        page.keyboard.press("Tab")
        page.keyboard.press("Shift+Tab")
        assert page.evaluate("document.activeElement.closest('#sidebar') !== null")
        page.mouse.move(700, 400)
        page.wait_for_timeout(500)
        assert page.evaluate(_SIDE_IS_OPEN)
        assert errors == []
    finally:
        ctx.close()


def test_escape_an_outside_press_and_choosing_a_page_close_it_at_once(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=None, width=1000)
    try:
        page.click(".k-side-toggle")
        page.wait_for_function(_SIDE_IS_OPEN)
        page.evaluate("document.querySelector('#sidebar').dataset.idleMs = '600000'")
        page.keyboard.press("Escape")
        page.wait_for_function(f"!({_SIDE_IS_OPEN})", timeout=8000)
        assert page.evaluate("document.activeElement.className").find("k-side-toggle") >= 0
        # The idle close is far off, so only the press itself can close it (and a page choice).
        page.evaluate("document.querySelector('#sidebar').dataset.idleMs = '600000'")
        page.click(".k-side-toggle")
        page.wait_for_function(_SIDE_IS_OPEN)
        page.mouse.click(800, 500)
        page.wait_for_function(f"!({_SIDE_IS_OPEN})", timeout=8000)
        page.click(".k-side-toggle")
        page.wait_for_function(_SIDE_IS_OPEN)
        page.click('.side .mainnav a[href="/about"]')
        page.wait_for_function(f"!({_SIDE_IS_OPEN})")
        assert errors == []
    finally:
        ctx.close()


def test_opening_and_closing_snap_under_reduced_motion(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=None, width=1000,
                                   reduced_motion="reduce")
    try:
        got = page.evaluate("""() => {
          const k = document.querySelector('#kwin');
          document.querySelector('.k-side-toggle').click();
          const open = k.classList.contains('is-side-open');
          const anims = document.getAnimations().filter(a => a.effect.target &&
            a.effect.target.closest && a.effect.target.closest('#sidebar')).length;
          document.querySelector('.k-side-toggle').click();
          return [open, anims, k.classList.contains('is-side-open')];
        }""")
        assert got == [True, 0, False], got
        assert errors == []
    finally:
        ctx.close()


def test_the_open_sidebar_fades_in_without_a_jump(live):
    base, browser, _bridge = live
    ctx, page, errors = _rail_page(browser, base, collapsed=None, width=1000)
    try:
        got = page.evaluate("""() => {
          document.querySelector('.k-side-toggle').click();
          return document.getAnimations()
            .filter(a => a.animationName === 'k-side-in')
            .map(a => a.effect.getComputedTiming().duration);
        }""")
        assert got and min(got) >= 250, got
        assert errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_window_controls_are_whole_in_the_rail_at_every_width(live, theme):
    """Owner bug 1: collapsed, the window controls were cut off by the frame edge at some widths."""
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    ctx, page, errors = _rail_page(browser, base, collapsed=True, init=FAKE_API,
                                   color_scheme=theme, width=1400)
    try:
        page.wait_for_selector("#k-wctl:not([hidden])")
        for width in range(720, 1401, 80):
            page.set_viewport_size({"width": width, "height": 900})
            for state in ("rail", "open"):
                if state == "open":
                    page.click(".k-side-toggle")
                    page.wait_for_function(_SIDE_IS_OPEN)
                boxes = page.evaluate("""() => {
                  const side = document.querySelector('#sidebar').getBoundingClientRect();
                  return ['min', 'max', 'close'].map(w => {
                    const r = document.querySelector('[data-wc="' + w + '"]')
                      .getBoundingClientRect();
                    return [w, r.left, r.top, r.right, r.bottom, side.left, side.right,
                            innerWidth, innerHeight];
                  });
                }""")
                for w, left, top, right, bottom, sl, sr, vw, vh in boxes:
                    where = (width, state, w, left, right)
                    assert left >= sl - 0.5 and right <= sr + 0.5, where
                    assert left >= 0 and top >= 0 and right <= vw and bottom <= vh, where
                if state == "open":
                    page.keyboard.press("Escape")
                    page.wait_for_function(f"!({_SIDE_IS_OPEN})")
        assert errors == []
    finally:
        ctx.close()


def test_track_switch_and_window_controls_work_in_the_open_sidebar(live, monkeypatch):
    from kestrel.services import tracks

    monkeypatch.setitem(tracks._cache, "value", ("employment", "consulting"))
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    ctx, page, errors = _rail_page(browser, base, collapsed=None, init=FAKE_API, width=1000)
    try:
        page.wait_for_selector("#k-wctl:not([hidden])")
        page.click(".k-side-toggle")
        page.wait_for_function(_SIDE_IS_OPEN)
        assert page.locator(".side .track-switch a").first.is_visible()
        for w in ("min", "max", "close"):
            assert page.locator(f'[data-wc="{w}"]').is_visible()
        assert errors == []
    finally:
        ctx.close()


def test_window_events_reach_the_page_through_the_real_routes(live):
    """D-SEC-61 (round 4): no fake at the page. The page reaches a stand-in WindowApi through
    POST /api/window/call, and the shell's events (maximized, the closing screen) reach the page
    through its long poll of /api/window/events, under the app's policy."""
    from kestrel.desktop.channel import APP_EVENTS, Channel

    base, browser, bridge = live

    class _Api:
        def __init__(self):
            self.calls = []

        def window_info(self):
            self.calls.append("window_info")
            return {"os": "win", "maximized": False}

        def bridge_check(self):
            self.calls.append("bridge_check")
            return True

        def window_set_frame_color(self, color=None):
            self.calls.append("window_set_frame_color")

        def window_minimize(self):
            self.calls.append("window_minimize")

    api, channel = _Api(), Channel(APP_EVENTS)
    bridge.set_quit_handler(lambda: None)
    bridge.set_window_frame(True)
    bridge.set_window_api(api, channel)
    # Not _page: its wait for an idle network never comes while the page's long poll is open.
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    page.add_init_script("window.pywebview = {};")
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    # The long poll is open once the page asks "after" the number its first answer gave; an
    # event posted before that first answer is one the page never gets.
    with page.expect_request(lambda r: "/api/window/events?after=" in r.url
                             and not r.url.endswith("after=-1")):
        page.goto(base + "/help")
    try:
        page.wait_for_selector("#k-wctl:not([hidden])")
        page.click('[data-wc="min"]')
        _until(page, lambda: "window_minimize" in api.calls)
        # window_info answers first; the calls after it are concurrent requests in any order.
        assert api.calls[0] == "window_info"
        assert {"bridge_check", "window_minimize"} <= set(api.calls)
        channel.post("state", True)
        page.wait_for_function("document.getElementById('k-wctl').classList.contains('is-max')")
        channel.post("closing")
        page.wait_for_selector("#k-closing")
        assert not errors, errors
    finally:
        bridge.set_window_api(None, None)
        ctx.close()


def test_the_page_stops_polling_when_the_answer_says_shutdown(live):
    """r5: after end_waits the events answer returns at once, so the answer must tell the
    page to stop asking -- without it the page re-polls in a tight loop for the whole
    closing screen. The closing screen itself still shows."""
    base, browser, bridge = live
    bridge.set_quit_handler(lambda: None)  # k_desktop: the controls (and the poll) exist
    bridge.set_window_frame(True)
    init = """
    window.__polls = 0;
    window.pywebview = window.pywebview || {};
    (function () {
      const realFetch = window.fetch.bind(window);
      window.fetch = function (url, opts) {
        const u = String(url);
        const m = u.match(/\\/api\\/window\\/call\\/([a-z_]+)/);
        if (m) {
          const answers = {window_info: () => ({os: 'win', maximized: false}),
            bridge_check: () => true};
          const ans = answers[m[1]];
          return Promise.resolve(new Response(JSON.stringify({value: ans ? ans() : null}),
            {status: 200, headers: {'Content-Type': 'application/json'}}));
        }
        if (u.indexOf('/api/window/events') >= 0) {
          window.__polls += 1;
          return Promise.resolve(new Response(JSON.stringify(
            {seq: 1, events: [['closing', []]], ending: true}),
            {status: 200, headers: {'Content-Type': 'application/json'}}));
        }
        return realFetch(url, opts);
      };
    })();
    """
    # Not _page: its idle-network wait never comes while the page re-polls.
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    page.add_init_script(init)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(base + "/help")
        page.wait_for_function("window.__polls >= 1")
        assert page.locator("#k-closing").count() == 1  # the closing screen still shows
        page.wait_for_timeout(600)
        assert page.evaluate("window.__polls") == 1  # the page stopped asking
        assert not errors, errors
    finally:
        ctx.close()
