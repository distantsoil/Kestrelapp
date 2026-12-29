"""The app's own Reduce motion switch, and what a Copy button says (D-UI-40120, D-UI-40121).

INVARIANT: with Reduce motion on in Settings, no page script starts a movement of its own; and a
Copy button says it copied only when it did, else the person is told. Real pages in Chromium and
WebKit. Invented text only. Threat model: accidents by a future contributor.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import httpx
import pytest

from tests import test_company_browser as company
from tests import test_help_about_browser as about
from tests import test_pipeline_browser as pipeline
from tests import test_settings_browser as settings
from tests import test_surfaces_browser as surfaces
from tests import test_today_browser as today
from tests.browser import wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_help_about_browser import lasted, watch_lasts
from tests.test_press_after_swap_browser import _live, launch  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)


def _seeds(module, monkeypatch):
    """What that page module's own `live` fixture asks for."""
    return [monkeypatch] if module in (today, surfaces) else []


# Every movement a script starts itself;the style sheet's own rule does not reach these.
_MOVES = """() => { window.__moves = [];
  const animate = Element.prototype.animate;
  Element.prototype.animate = function () {
    window.__moves.push('animate'); return animate.apply(this, arguments); };
  for (const name of ['scrollIntoView', 'scrollBy', 'scrollTo']) {
    const scroll = Element.prototype[name];
    Element.prototype[name] = function (o) {
      if (o && o.behavior === 'smooth') window.__moves.push(name);
      return scroll.apply(this, arguments); }; } }"""


def _shortlist(page):
    page.locator(".td-card .td-sl").first.click()
    page.wait_for_function(
        "document.querySelector('#td-decisions').textContent.includes('Senior Operations Analyst')",
        timeout=today.SETTLE_MS)
    page.wait_for_timeout(300)


def _cue(page):
    page.locator('[data-testid="pl-row"]').first.click()
    page.wait_for_selector("#pl-panel .pl-cue--down", state="attached")
    page.evaluate("document.querySelector('#pl-panel .pl-cue--down').click()")


def _note(page):
    page.click('.co-sup[data-src="co-src-2"]')
    page.wait_for_selector("#co-src-2.is-flash")


def _find(page):
    # The glow lasts 1.9 s: watch for it from before the change that starts it.
    page.evaluate("""() => { window.__glowed = false;
      new MutationObserver(() => {
        const n = document.querySelector('#st-access.st-glow');
        if (n && n.getClientRects().length) window.__glowed = true;
      }).observe(document.body, {subtree: true, childList: true,
                                 attributes: true, attributeFilter: ['class']}); }""")
    watch_lasts(page, "document.querySelector('#st-access.st-glow')")
    page.evaluate("location.hash = '#privacy/st-access'")
    page.wait_for_function("window.__glowed")
    lasted(page)


MOVES = {
    "today": (today, "/", '[data-testid="td-card"]', _shortlist),
    "pipeline": (pipeline, "/opportunities", '[data-testid="pl-row"]', _cue),
    "company": (company, "/orgs/{}", '[data-testid="co-summary"]', _note),
    "settings": (settings, "/settings", '[data-testid="st-nav-computer"]', _find),
}


@pytest.mark.parametrize("switch", ["on", "off"])
@pytest.mark.parametrize("name", list(MOVES))
def test_the_apps_reduce_motion_switch_stops_what_a_script_moves(launch, monkeypatch, name, switch):  # noqa: F811
    module, path, wait, press = MOVES[name]
    with _live(module, launch, monkeypatch, *_seeds(module, monkeypatch)) as (base, browser, *ids):
        page = browser.new_context(viewport={"width": 1440, "height": 700},
                                   reduced_motion="no-preference").new_page()
        page.goto(base + path.format(*ids))
        page.wait_for_selector(wait)
        wait_for_layout(page)
        page.evaluate("v => document.documentElement.setAttribute('data-reduce-motion', v)",
                      "1" if switch == "on" else "0")
        page.evaluate(_MOVES)
        press(page)
        assert bool(page.evaluate("window.__moves")) is (switch == "off")


# ---------------------------------------------------------------------------------- Copy

# What this browser's clipboard does: takes the text, refuses it, or is not there at all (a page
# opened from another device over http has none).
_CLIPBOARD = {
    "works": "{ writeText: () => Promise.resolve() }",
    "refused": "{ writeText: () => Promise.reject(new Error('refused')) }",
    "missing": "undefined",
}
_TEXT = "Could not copy. Select the text and copy it yourself."


def _open_row(page):
    page.locator('[data-testid="pl-row"]').first.click()
    page.wait_for_selector("[data-pl-copy]")


def _versions(page):
    page.click("#ab-versions > summary")


def _details(page):
    page.get_by_test_id("error-details-toggle").click()


async def _boom(*_a, **_k):
    raise RuntimeError("an invented failure")


def _break_the_page(monkeypatch, _base):
    monkeypatch.setattr("kestrel.web.pages.chrome._panel_ctx", _boom)


def _let_others_in(monkeypatch, base):
    monkeypatch.setattr("kestrel.web.auth.lan_host_ip", lambda: "192.168.1.20")
    httpx.post(f"{base}/settings/privacy/access", data={"on": "1", "ack": "on"})


COPIES = {
    "a role in Pipeline": (pipeline, None, "/opportunities", '[data-testid="pl-row"]', _open_row,
                           "[data-pl-copy]", "Link copied", "Could not copy the link."),
    "an address in Settings": (
        settings, _let_others_in, "/settings#privacy", '[data-testid="copy-join-url"]', None,
        '[data-testid="copy-join-url"]', "Address copied.",
        "Could not copy. Select the address and copy it."),
    "the versions in About": (about, None, "/about", "h1", _versions,
                              '[data-testid="copy-versions"]',
                              "Copied. No personal data is included.", _TEXT),
    "a page that failed": (surfaces, _break_the_page, "/notifications/list",
                           '[data-testid="error-page"]', _details, '[data-testid="error-copy"]',
                           "Details copied.", _TEXT),
}


@pytest.mark.parametrize("clipboard", list(_CLIPBOARD))
@pytest.mark.parametrize("name", list(COPIES))
def test_copy_says_it_copied_only_when_it_did(launch, monkeypatch, name, clipboard):  # noqa: F811
    module, before, path, wait, ready, button, copied, refused = COPIES[name]
    with _live(module, launch, monkeypatch,
               *_seeds(module, monkeypatch)) as (base, browser, *_rest):
        if before:
            before(monkeypatch, base)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        page.add_init_script("Object.defineProperty(navigator, 'clipboard', { get: () => ("
                             + _CLIPBOARD[clipboard] + ") });")
        page.goto(base + path)
        page.wait_for_selector(wait)
        wait_for_layout(page)
        if ready:
            ready(page)
        page.click(button)
        page.wait_for_selector(".k-toast")
        page.wait_for_timeout(500)  # and nothing else is said
        said = "".join(page.locator(".k-toast").all_inner_texts())
        assert (copied in said) is (clipboard == "works"), said
        assert (refused in said) is (clipboard != "works"), said
