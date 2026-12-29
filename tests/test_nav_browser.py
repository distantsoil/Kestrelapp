"""In-place navigation in a real browser (D-UI-210, D-UI-220): a page change swaps the content
under the window, the sidebar and the scene art instead of loading a new document, so WebView2
never shows its bare background between two pages. The transaction, Back and Forward, a page's
own history entries, the leave guard, the art kept, and the classic fallbacks.
Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests import today_seed
from tests.browser import launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

# What a page change leaves behind: the same document (the marker), the page that is mounted,
# where the window says it is, and no navigation still on its way.
_HERE = """() => ({doc: window.__doc || null, page: window.KUI.page.current(),
  at: location.pathname + location.search,
  going: document.documentElement.classList.contains('k-going'),
  title: document.title,
  current: (document.querySelector('#sidebar .mainnav > a[aria-current]')
    || {getAttribute: () => null}).getAttribute('href'),
  sheets: Array.from(document.head.querySelectorAll('link[rel=stylesheet]'))
    .filter(l => !l.media || l.media === 'all').map(l => new URL(l.href).pathname),
  pending: document.querySelectorAll('link[data-k-pending]').length,
  stats: window.KUI.page._stats()})"""


# Live listeners on document and window, from any script (a page's raw addEventListener, an
# inline partial script run again), not only those a page holds through its ctx.
_SHELL_LISTENERS_JS = """(() => {
  const reg = [];
  const add = EventTarget.prototype.addEventListener;
  const rm = EventTarget.prototype.removeEventListener;
  const cap = o => (o && typeof o === 'object') ? !!o.capture : !!o;
  EventTarget.prototype.addEventListener = function (type, fn, opts) {
    if (this === window || this === document) {
      reg.push({ t: this, type, fn, cap: cap(opts),
                 signal: (opts && typeof opts === 'object') ? opts.signal : null, gone: false });
    }
    return add.call(this, type, fn, opts);
  };
  EventTarget.prototype.removeEventListener = function (type, fn, opts) {
    for (const r of reg) {
      if (r.t === this && r.type === type && r.fn === fn && r.cap === cap(opts)) r.gone = true;
    }
    return rm.call(this, type, fn, opts);
  };
  window.__shellListeners = () => reg.filter(r => !r.gone && !(r.signal && r.signal.aborted))
    .length;
})();"""


@pytest.fixture
def live(monkeypatch):
    from playwright.sync_api import sync_playwright

    from kestrel.web.serve import running_server

    today_seed.pin_today(monkeypatch)  # the seed's day stays today (D-TEST-880)
    asyncio.run(today_seed.seed())
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser
        browser.close()


def _open(live, path: str):
    base, browser = live
    ctx = browser.new_context(viewport={"width": 1400, "height": 950})
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{base}{path}")
    page.wait_for_function("() => window.KUI && window.KUI.page.current()")
    wait_for_layout(page)
    page.evaluate("window.__doc = 'first'")
    return ctx, page, errors


def _go(page, href: str, name: str) -> dict:
    page.click(f'#sidebar .mainnav > a[href="{href}"]')
    page.wait_for_function(
        "n => window.KUI.page.current() === n"
        " && !document.documentElement.classList.contains('k-going')", arg=name)
    wait_for_layout(page)
    return page.evaluate(_HERE)


def _fresh_sheets(live, path: str) -> list[str]:
    """The stylesheets a full load of the page applies, in order: the head's, then any the page's
    own content brings (the profile page's phone field), which an in-place change hoists into the
    head as a page load applies them at the same place (kestrel-ui.js navSheets, D-UI-811).

    Read from the page's own HTML, the same input the in-place change reads, never from the live
    document: a card the page fetches after it loads (Today's update disclosure, hx-trigger "load")
    brings its own stylesheet link into the content, and a live read counted it only when the card
    happened to land first (D-TEST-885). A sheet listed twice is applied once."""
    base, browser = live
    ctx = browser.new_context()
    try:
        html = ctx.request.get(f"{base}{path}", headers={"Accept": "text/html"}).text()
        return ctx.new_page().evaluate(
            """([html, base]) => {
              const d = new DOMParser().parseFromString(html, 'text/html');
              const out = [];
              d.querySelectorAll('head link[rel=stylesheet][href],'
                + ' #main main.container link[rel=stylesheet][href]').forEach(l => {
                const p = new URL(l.getAttribute('href'), base).pathname;
                if (!out.includes(p)) out.push(p);
              });
              return out;
            }""", [html, base])
    finally:
        ctx.close()


def test_a_sidebar_change_swaps_the_page_in_place_and_back_and_forward_follow(live):
    ctx, page, errors = _open(live, "/")
    try:
        first = None
        for href, name, title in [("/opportunities", "pipeline", "Pipeline"),
                                  ("/profile", "profile", "Profile"),
                                  ("/", "today", "Today"),
                                  ("/opportunities", "pipeline", "Pipeline")]:
            here = _go(page, href, name)
            assert here["doc"] == "first", f"{href} loaded a new document"
            assert here["at"] == href and here["current"] == href and title in here["title"]
            # The page's own stylesheets, in a fresh load's order, and nothing left pending.
            assert here["sheets"] == _fresh_sheets(live, href), href
            assert here["pending"] == 0
            if name == "pipeline":
                # Coming back mounts exactly one set of listeners and timers, not two.
                first = first or here["stats"]
                assert here["stats"] == first
        page.go_back()
        page.wait_for_function(
            "() => window.KUI.page.current() === 'today' && location.pathname === '/'")
        page.go_back()
        page.wait_for_function("() => window.KUI.page.current() === 'profile'")
        page.go_forward()
        page.wait_for_function("() => window.KUI.page.current() === 'today'")
        assert page.evaluate("() => window.__doc") == "first"
        assert not errors, errors
    finally:
        ctx.close()


def test_the_scene_art_stays_when_the_next_page_draws_the_same_scene(live):
    ctx, page, errors = _open(live, "/opportunities")
    try:
        page.evaluate("document.querySelector('.k-scene__art').__kept = 1")
        _go(page, "/profile", "profile")
        # The same drawing moved into the next band: not redrawn, its animation not restarted.
        assert page.evaluate("() => document.querySelector('.k-scene__art').__kept") == 1
        scenes = "() => document.querySelectorAll('.k-scene .k-scene__scene').length"
        assert page.evaluate(scenes) == 1
        assert not errors, errors
    finally:
        ctx.close()


def test_a_pages_own_history_entries_still_work_after_an_in_place_arrival(live):
    ctx, page, errors = _open(live, "/profile")
    try:
        _go(page, "/opportunities", "pipeline")
        page.wait_for_selector('[data-testid="pl-row"]')
        page.click('[data-testid="pl-row"] >> nth=0 >> .pl-title__t')
        page.wait_for_selector("#pl-panel.is-open")
        assert "open=" in page.url
        page.keyboard.press("Escape")
        page.wait_for_function("() => !document.querySelector('#pl-panel.is-open')")
        # Back is Pipeline's own: the panel opens again, the page is not fetched again.
        page.evaluate("document.querySelector('main.container').__same = 1")
        page.go_back()
        page.wait_for_selector("#pl-panel.is-open")
        assert page.evaluate("() => document.querySelector('main.container').__same") == 1
        page.go_back()
        page.wait_for_function("() => !document.querySelector('#pl-panel.is-open')")
        # One more is a page this window showed before: Profile, in place.
        page.go_back()
        page.wait_for_function("() => window.KUI.page.current() === 'profile'")
        assert page.evaluate("() => window.__doc") == "first"
        assert not errors, errors
    finally:
        ctx.close()


def test_unsaved_profile_changes_hold_a_sidebar_click_the_palette_and_back(live):
    ctx, page, errors = _open(live, "/")
    try:
        _go(page, "/profile", "profile")
        page.locator("[data-pf-form] input[type=text]").first.fill("Changed in a test")
        page.click('#sidebar .mainnav > a[href="/"]')
        page.wait_for_timeout(600)
        assert page.evaluate(_HERE)["page"] == "profile"
        assert page.locator("[data-pf-savebar]").is_visible()
        # Back is refused too: the entry is put back and the page stays as it is.
        page.evaluate("history.back()")
        page.wait_for_timeout(1000)
        here = page.evaluate(_HERE)
        assert here["page"] == "profile" and here["at"] == "/profile" and here["doc"] == "first"
        field = page.locator("[data-pf-form] input[type=text]").first
        assert field.input_value() == "Changed in a test"
        # The palette asks the same guard.
        page.evaluate("window.KUI.go('/opportunities')")
        page.wait_for_timeout(600)
        assert page.evaluate(_HERE)["page"] == "profile"
        assert not errors, errors
    finally:
        ctx.close()


def test_classic_page_loads_and_data_k_reload_load_a_new_document(live):
    ctx, page, errors = _open(live, "/")
    try:
        # A link marked data-k-reload is a full page load.
        page.evaluate("document.querySelector('#sidebar .mainnav > a[href=\"/profile\"]')"
                      ".setAttribute('data-k-reload', '')")
        page.click('#sidebar .mainnav > a[href="/profile"]')
        page.wait_for_function(
            "() => !window.__doc && window.KUI && window.KUI.page.current() === 'profile'")
        # Classic page loads (Settings > Preferences) turns the swap off altogether.
        page.evaluate("window.__doc = 'second';"
                      " document.documentElement.setAttribute('data-k-nav', '0')")
        page.click('#sidebar .mainnav > a[href="/"]')
        page.wait_for_function(
            "() => !window.__doc && window.KUI && window.KUI.page.current() === 'today'")
        assert not errors, errors
    finally:
        ctx.close()


def test_a_full_load_with_reduce_motion_on_leaves_no_rejection(live):
    """D-UI-948: with the app's Reduce motion switch on, the arriving page skips the browser's
    cross-fade (k-head.js pagereveal). A skipped transition rejects its promises in the new
    page, which must mark them handled as pageswap does (D-UI-872)."""
    from tests.test_install_id_browser import _seed_reduce_motion

    _seed_reduce_motion(True)
    try:
        ctx, page, errors = _open(live, "/")
        try:
            assert page.get_attribute("html", "data-reduce-motion") == "1"
            page.evaluate("document.querySelector('#sidebar .mainnav > a[href=\"/profile\"]')"
                          ".setAttribute('data-k-reload', '')")
            page.click('#sidebar .mainnav > a[href="/profile"]')
            page.wait_for_function(
                "() => !window.__doc && window.KUI && window.KUI.page.current() === 'profile'")
            page.wait_for_timeout(300)  # a rejection nobody caught is reported on the next turns
            assert not errors, errors
        finally:
            ctx.close()
    finally:
        _seed_reduce_motion(False)


def test_a_revealed_page_catches_its_transition_promises(live):
    """D-UI-948: the pagereveal side of D-UI-872. A pagereveal event carrying three rejecting
    promises: each counts the catch handlers attached to it, so the test shows that the listener
    ran and that nothing reached the page's error handler."""
    ctx, page, errors = _open(live, "/")
    try:
        page.evaluate(
            """() => {
              window.__caught = 0;
              const rejected = () => {
                const p = Promise.reject(new DOMException('Transition was skipped', 'AbortError'));
                const attach = p.catch.bind(p);
                p.catch = (handler) => { window.__caught += 1; return attach(handler); };
                return p;
              };
              const e = new Event('pagereveal');
              Object.defineProperty(e, 'viewTransition', { value: {
                ready: rejected(), finished: rejected(), updateCallbackDone: rejected(),
                skipTransition() {} } });
              window.dispatchEvent(e);
            }"""
        )
        assert page.evaluate("window.__caught") == 3, "the pagereveal listener did not catch all"
        page.wait_for_timeout(300)
        assert not errors, errors
    finally:
        ctx.close()


def test_a_reply_that_is_not_a_kestrel_page_is_loaded_the_classic_way(live):
    """A missing source drawer answers with a bare HTML 404, not a page of the app: the window
    loads it as a new document rather than swapping half a page in. (A missing role answers a
    page visit with a page of the app since D-ERR-17403, so it no longer serves this case.)"""
    ctx, page, errors = _open(live, "/")
    try:
        page.evaluate("window.KUI.go('/sources/987654321/drawer')")
        page.wait_for_url("**/sources/987654321/drawer")
        page.wait_for_load_state("load")
        assert page.evaluate("() => window.__doc || null") is None
        assert not errors, errors
    finally:
        ctx.close()


def test_a_reply_that_is_not_html_is_loaded_the_classic_way(live):
    """D-UI-947: a JSON answer is not a page either. It loads as a new document with no
    rejection left in it."""
    ctx, page, errors = _open(live, "/")
    try:
        page.evaluate("window.KUI.go('/api/status')")
        page.wait_for_url("**/api/status")
        page.wait_for_load_state("load")
        assert page.evaluate("() => window.__doc || null") is None
        assert not errors, errors
    finally:
        ctx.close()


def test_a_download_keeps_the_page_and_leaves_no_rejection(live):
    """D-UI-947: a file is a classic load that leaves this page where it is, with no rejection,
    and the next page change still happens in place."""
    base, browser = live
    ctx = browser.new_context(viewport={"width": 1400, "height": 950}, accept_downloads=True)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/analytics")
        page.wait_for_function("() => window.KUI && window.KUI.page.current()")
        wait_for_layout(page)
        page.evaluate("window.__doc = 'first'")
        with page.expect_download():
            page.evaluate("window.KUI.go('/analytics/export/numbers.csv')")
        page.wait_for_function("() => !document.documentElement.classList.contains('k-going')")
        assert page.evaluate("() => window.__doc") == "first"
        _go(page, "/opportunities", "pipeline")
        assert page.evaluate("() => window.__doc") == "first"
        assert not errors, errors
    finally:
        ctx.close()


# pagereveal fires in the arriving page's first rendering update, which can come long after the
# page's own script has mounted it (a loaded machine). __painted is set by the second animation
# frame after that update, which is after pagereveal by the HTML rendering order, so "painted
# and still unrevealed" means this browser did not reveal the page. __vtDone is the
# transition's own finished promise settling.
_REVEAL_JS = ("window.__vt = 'unrevealed'; window.__painted = false; window.__vtDone = false;"
              " window.__vtFade = null;"
              " addEventListener('pagereveal', e => { window.__vt = !!e.viewTransition;"
              " if (e.viewTransition) e.viewTransition.ready.then(() => {"
              " window.__vtFade = document.getAnimations().some(a =>"
              " a.effect.pseudoElement === '::view-transition-new(root)'"
              " && a.effect.getComputedTiming().duration > 0); },"
              " () => { window.__vtFade = false; });"
              " if (e.viewTransition) e.viewTransition.finished.then("
              "() => { window.__vtDone = true; }, () => { window.__vtDone = true; }); });"
              " requestAnimationFrame(() => requestAnimationFrame(() => {"
              " window.__painted = true; }));")
_WAIT_MS = 20000


def _full_load_to_profile(page):
    """A full load of a Kestrel page that does not go through KUI.go (a data-k-reload link, as
    the Consulting track switch is). Returns what happened, waiting on conditions only:
    {"vt": True for a cross-fade, False for a transition the browser skipped, 'unrevealed' when
    the page painted without a reveal; "how": 'revealed', 'painted' or 'timeout' (neither
    happened within the bound: the browser stalled, which is a failure of the wait, never
    evidence that transitions are unsupported); "finished": whether a cross-fade ran to its
    end, 'timeout' when it did not within the bound, None when there was none; "fade": True
    when the transition's ready settled with a running animation of nonzero duration on
    ::view-transition-new(root), False when it settled with none or was skipped, None when
    there was no transition or ready had not settled}."""
    # A DOM click, not page.click: in a browser that never reveals the page it leaves for, the
    # next page may never paint, and Playwright's click waits for a painted, stable target.
    page.evaluate("""() => { const a = document.querySelector(
      '#sidebar .mainnav > a[href="/profile"]');
      a.setAttribute('data-k-reload', ''); a.click(); }""")
    page.wait_for_function(
        "() => !window.__doc && window.KUI && window.KUI.page.current() === 'profile'",
        polling=100)
    rec = {"vt": "unrevealed", "how": "revealed", "finished": None}
    try:
        page.wait_for_function("() => window.__vt !== 'unrevealed' || window.__painted",
                               polling=50, timeout=_WAIT_MS)
    except PlaywrightTimeoutError:
        rec["how"] = "timeout"
    rec["vt"] = page.evaluate("() => window.__vt")
    if rec["how"] == "revealed" and rec["vt"] == "unrevealed":
        rec["how"] = "painted"
    if rec["vt"] is True:
        # A transition still running when the next navigation starts is aborted, and the page
        # reports that abort: let it finish first (its own promise, not a delay).
        rec["finished"] = True
        try:
            page.wait_for_function("() => window.__vtDone", polling=50, timeout=_WAIT_MS)
        except PlaywrightTimeoutError:
            rec["finished"] = "timeout"
    rec["fade"] = page.evaluate("() => window.__vtFade")
    return rec


def test_after_a_download_the_next_full_load_of_a_kestrel_page_still_fades(live):
    """D-UI-947 (review round 1): the cross-fade skipped for a file's load belongs to that one
    load. D-TEST-898: whether this browser runs a cross-document transition at all is measured
    in the same context first, by the same full load with no download before it (Edge and
    Chromium under Playwright's default flags, RenderDocument off, never reveal such a page).
    Where it does, the full load after the download must still fade. Everywhere, the page's own
    decision (KUI.skipsFade, the one the pageswap listener asks) must skip the file's address
    and nothing else."""
    base, browser = live
    ctx = browser.new_context(viewport={"width": 1400, "height": 950}, accept_downloads=True)
    ctx.add_init_script(_REVEAL_JS)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    def on_analytics():
        page.goto(f"{base}/analytics")
        page.wait_for_function("() => window.KUI && window.KUI.page.current()", polling=100)
        page.evaluate("window.__doc = 'first'")

    def measured(rec, what):
        # A stalled wait is a failure of the test, never "this browser has no transitions".
        assert rec["how"] != "timeout", f"{what}: nothing was revealed or painted in 20 s: {rec}"
        assert rec["finished"] != "timeout", f"{what}: the cross-fade never finished: {rec}"
        assert rec["fade"] is True or rec["vt"] is not True, (
            f"{what}: a transition with no running fade: {rec}")
        return rec["vt"]

    try:
        # The control is a capability probe: does this browser run a cross-document transition
        # for such a load? It may take a few tries (a loaded machine can make the browser skip
        # one), and the first True decides "yes". If none is True, every try must have read
        # 'unrevealed' (painted, no reveal): a False (a transition skipped on a page that
        # should fade) is an invalid control and fails, never replaced by a later pair.
        seen = []
        for _try in range(3):
            on_analytics()
            seen.append(measured(_full_load_to_profile(page), "the control load"))
            if seen[-1] is True:
                break
        control = seen[-1]
        assert control is True or all(v == "unrevealed" for v in seen), (
            f"the control full loads revealed {seen!r}: a skipped transition is not a control")
        fades = control is True

        # The load after a download is measured once, and must fade wherever the control did.
        on_analytics()
        with page.expect_download():
            page.evaluate("window.KUI.go('/analytics/export/numbers.csv')")
        page.wait_for_function("() => !document.documentElement.classList.contains('k-going')",
                               polling=100)
        assert page.evaluate("() => window.__doc") == "first"
        assert page.evaluate("() => KUI.skipsFade('/analytics/export/numbers.csv')") is True
        assert page.evaluate("() => KUI.skipsFade('/profile')") is False
        after = measured(_full_load_to_profile(page), "the load after the download")
        # Where transitions run, the full load keeps its cross-fade (True); where they do not,
        # it is as unrevealed as the control.
        want = True if fades else "unrevealed"
        assert after == want and type(after) is type(want), (
            f"the full load lost its cross-fade: revealed {after!r}, the control {seen!r}")
        assert not errors, errors
    finally:
        ctx.close()


def test_every_sidebar_page_changes_in_place_and_comes_back_with_one_set_of_listeners(live):
    """Phase 3 (D-UI-210 plan): every page the sidebar reaches, twice round. Each arrives in the
    same document, mounts its own page, and holds the same listeners, timers and observers the
    second time as the first."""
    base, browser = live
    ctx = browser.new_context(viewport={"width": 1400, "height": 950})
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(_SHELL_LISTENERS_JS)
    page.goto(f"{base}/")
    page.wait_for_function("() => window.KUI && window.KUI.page.current()")
    wait_for_layout(page)
    page.evaluate("window.__doc = 'first'")
    try:
        hrefs = page.evaluate("() => Array.from(document.querySelectorAll('#sidebar .mainnav > a'))"
                              ".map(a => a.getAttribute('href'))")
        assert len(hrefs) >= 10, hrefs
        seen: dict[str, dict] = {}
        # Round one loads each page's script once (a shared script adds its one listener then);
        # rounds two and three must match exactly, page by page.
        for rnd in range(3):
            for href in hrefs:
                page.click(f'#sidebar .mainnav > a[href="{href}"]')
                page.wait_for_function(
                    "h => location.pathname === h"
                    " && !document.documentElement.classList.contains('k-going')", arg=href)
                wait_for_layout(page)
                page.wait_for_timeout(250)
                here = page.evaluate(_HERE)
                assert here["doc"] == "first", f"{href} loaded a new document"
                assert here["current"] == href and here["pending"] == 0, (href, here)
                here["shell"] = page.evaluate("() => window.__shellListeners()")
                if rnd == 2:
                    assert here["stats"] == seen[href]["stats"], (href, seen[href], here)
                    assert here["shell"] == seen[href]["shell"], (href, seen[href], here)
                elif rnd == 1:
                    seen[href] = here
        assert not errors, errors
    finally:
        ctx.close()


def test_back_while_a_page_is_loading_wins_and_the_highlight_follows(live):
    """A Back pressed while a click's page is still on its way cancels that page: the address,
    the content and the sidebar all stay with the entry Back chose."""
    ctx, page, errors = _open(live, "/")
    held = []
    try:
        _go(page, "/profile", "profile")
        # Hold the next page, click it, and go Back before it arrives.
        page.route("**/runs", lambda route: held.append(route))
        with page.expect_request("**/runs"):
            page.click('#sidebar .mainnav > a[href="/runs"]')
        page.go_back()
        page.wait_for_function("() => window.KUI.page.current() === 'today'"
                               " && !document.documentElement.classList.contains('k-going')")
        assert len(held) == 1, "the next page was never asked for"
        held.pop().continue_()
        page.wait_for_timeout(2500)  # the held page would have landed by now
        here = page.evaluate(_HERE)
        assert here["page"] == "today" and here["at"] == "/" and here["current"] == "/", here
        assert here["doc"] == "first"
        assert not errors, errors
    finally:
        for route in held:
            route.continue_()
        ctx.close()


def test_the_new_pages_heading_has_the_focus_after_a_change(live):
    ctx, page, errors = _open(live, "/")
    try:
        _go(page, "/about", "about")
        focused = page.evaluate("() => document.activeElement && document.activeElement.tagName")
        assert focused == "H1"
        assert not errors, errors
    finally:
        ctx.close()


def test_a_jump_within_the_page_keeps_its_place_in_history(live):
    """A #section link pressed twice makes one stamped entry (not one with no state, which would
    throw off a later refused Back), and Back returns to where the reader was."""
    ctx, page, errors = _open(live, "/about")
    try:
        page.evaluate("""() => {
          const main = document.querySelector('main.container');
          const a = document.createElement('a');
          a.id = 'k-test-link'; a.href = '#k-test-sec'; a.textContent = 'jump';
          const sec = document.createElement('div');
          sec.id = 'k-test-sec'; sec.style.marginTop = '3000px'; sec.textContent = 'here';
          main.prepend(a); main.append(sec);
          window.scrollTo(0, 0);
        }""")
        page.click("#k-test-link")
        page.wait_for_function("() => location.hash === '#k-test-sec' && window.scrollY > 500")
        page.evaluate("window.scrollTo(0, 0)")
        page.click("#k-test-link")
        page.wait_for_function("() => window.scrollY > 500")
        assert page.evaluate("() => !!(history.state && history.state.kNav)")
        page.go_back()
        page.wait_for_function("() => location.hash === '' && window.scrollY < 50")
        assert page.evaluate("() => window.__doc") == "first"
        assert not errors, errors
    finally:
        ctx.close()


def test_an_aborted_page_transition_is_not_an_uncaught_rejection(live):
    """D-UI-872: a cross-document transition the browser aborts rejects its promises; the page
    catches them. A pageswap event carries three rejecting promises. Each promise counts the
    catch handlers attached to it, so the test shows that the listener ran (a quiet page alone
    could mean the report was late) and that nothing reached the page's error handler."""
    ctx, page, errors = _open(live, "/")
    try:
        page.evaluate(
            """() => {
              window.__caught = 0;
              const rejected = () => {
                const p = Promise.reject(new DOMException(
                  'Transition was aborted because of invalid state', 'InvalidStateError'));
                const attach = p.catch.bind(p);
                p.catch = (handler) => { window.__caught += 1; return attach(handler); };
                return p;
              };
              const e = new Event('pageswap');
              Object.defineProperty(e, 'viewTransition', { value: {
                ready: rejected(), finished: rejected(), updateCallbackDone: rejected() } });
              window.dispatchEvent(e);
            }"""
        )
        assert page.evaluate("window.__caught") == 3, "the pageswap listener did not catch all"
        page.wait_for_timeout(300)  # a rejection nobody caught is reported on the next turns
        assert not errors, errors
    finally:
        ctx.close()


def test_a_slow_full_load_whose_transition_times_out_leaves_no_rejection(live):
    """When an arriving page does not paint within Chromium's 4 s paint-holding timeout
    (kNewContentRenderingDelay), Chromium skips the incoming cross-document transition before
    pagereveal ("Page already revealed") and delivers pagereveal with viewTransition = null.
    k-head.js must catch document.activeViewTransition at parse time without dropping the normal
    cross-fade. Condition waits only."""
    base, browser = live

    # First verify a normal full load still runs the cross-fade (separate context so no sheet
    # cache is shared with the slow load below).
    ctx_ctrl = browser.new_context(viewport={"width": 1400, "height": 950})
    ctx_ctrl.add_init_script(_REVEAL_JS)
    ctrl_errors: list[str] = []
    try:
        ctrl_page = ctx_ctrl.new_page()
        ctrl_page.on("pageerror", lambda e: ctrl_errors.append(str(e)))
        seen = []
        for _try in range(3):
            ctrl_page.goto(f"{base}/analytics")
            ctrl_page.wait_for_function("() => window.KUI && window.KUI.page.current()",
                                        polling=100)
            ctrl_page.evaluate("window.__doc = 'first'")
            rec = _full_load_to_profile(ctrl_page)
            assert rec["how"] != "timeout", f"control load timed out: {rec}"
            assert rec["finished"] != "timeout", f"control cross-fade never finished: {rec}"
            seen.append(rec["vt"])
            if seen[-1] is True:
                break
        assert seen[-1] is True, f"control full load did not run a cross-fade: {seen!r}"
        assert not ctrl_errors, ctrl_errors
    finally:
        ctx_ctrl.close()

    # Now hold a render-blocking stylesheet unique to /profile until the incoming transition clears.
    ctx = browser.new_context(viewport={"width": 1400, "height": 950})
    ctx.add_init_script(_REVEAL_JS)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    held: list[Any] = []
    holding = [False]
    saw_held = [0]

    def hold_css(route: Any) -> None:
        if holding[0]:
            saw_held[0] += 1
            held.append(route)
        else:
            route.continue_()

    def release_css() -> None:
        holding[0] = False
        while held:
            route = held.pop()
            try:
                route.continue_()
            except PlaywrightError:
                if not page.is_closed():
                    raise

    try:
        page.goto(f"{base}/analytics")
        page.wait_for_function("() => window.KUI && window.KUI.page.current()", polling=100)
        page.evaluate("window.__doc = 'first'")
        holding[0] = True
        ctx.route("**/css/pages/profile.css*", hold_css)
        try:
            page.evaluate("""() => {
              const a = document.querySelector('#sidebar .mainnav > a[href="/profile"]');
              a.setAttribute('data-k-reload', '');
              a.click();
            }""")
            page.wait_for_url("**/profile", wait_until="commit", timeout=_WAIT_MS)
            page.wait_for_function(
                "() => !!document.activeViewTransition", polling=20, timeout=_WAIT_MS)
            page.wait_for_function(
                "() => document.activeViewTransition === null", polling=50, timeout=_WAIT_MS)
        finally:
            release_css()
        page.wait_for_function(
            "() => !window.__doc && window.KUI && window.KUI.page.current() === 'profile'"
            " && window.__vt !== 'unrevealed' && window.__painted",
            polling=50, timeout=_WAIT_MS)
        page.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        assert saw_held[0] >= 1, "the render-blocking stylesheet was not held"
        assert page.evaluate("() => window.__vt") is False, (
            "expected the incoming transition to be skipped before pagereveal")
        assert not errors, errors
    finally:
        release_css()
        ctx.close()


def test_head_script_catches_active_view_transition_promises_at_parse_time(live):
    """k-head.js attaches catch handlers to document.activeViewTransition's three promises while
    parsing <head>, before pagereveal runs, and stays quiet when the browser does not expose
    activeViewTransition (e.g. older WebKit)."""
    base, browser = live
    ctx = browser.new_context(viewport={"width": 1400, "height": 950})
    errors: list[str] = []
    try:
        ctx.add_init_script("""(() => {
          if (!location.protocol.startsWith('http')) return;
          window.__caught = 0;
          const rejecters = [];
          const pending = () => {
            const p = new Promise((_, rej) => { rejecters.push(rej); });
            const attach = p.catch.bind(p);
            p.catch = (handler) => { window.__caught += 1; return attach(handler); };
            return p;
          };
          const vt = {
            ready: pending(), finished: pending(), updateCallbackDone: pending(),
          };
          window.__rejectVt = () => {
            const err = new DOMException(
              'Transition was aborted because of invalid state. Page already revealed',
              'InvalidStateError');
            rejecters.splice(0).forEach((rej) => rej(err));
          };
          Object.defineProperty(document, 'activeViewTransition', {
            configurable: true, get: () => vt,
          });
        })();""")
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{base}/")
        page.wait_for_function("() => window.KUI && window.KUI.page.current()")
        page.evaluate("() => window.__rejectVt()")
        page.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        assert page.evaluate("() => window.__caught") == 3, (
            "k-head.js did not catch all three activeViewTransition promises at parse time")
        assert not errors, errors
    finally:
        ctx.close()

    ctx_no_vt = browser.new_context(viewport={"width": 1400, "height": 950})
    errors_no_vt: list[str] = []
    try:
        ctx_no_vt.add_init_script("""(() => {
          Object.defineProperty(document, 'activeViewTransition', {
            configurable: true, value: undefined,
          });
        })();""")
        page = ctx_no_vt.new_page()
        page.on("pageerror", lambda e: errors_no_vt.append(str(e)))
        page.goto(f"{base}/")
        page.wait_for_function("() => window.KUI && window.KUI.page.current()")
        page.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        assert page.evaluate("() => window.KUI.page.current()") == "today"
        assert not errors_no_vt, errors_no_vt
    finally:
        ctx_no_vt.close()
