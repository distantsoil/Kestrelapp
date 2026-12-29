"""The search palette's Recent list, in a real browser (D-SEC-39637).

The browser keeps only where each pick leads (a role or a company by its id, or a page of
Kestrel's own), never a title or a name. The words come from the server each time the palette
opens. A list of another data epoch (a reset or a restore), and any older list that holds text,
is removed when a page loads, on every page.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest
from playwright.sync_api import expect

from tests import today_seed
from tests.browser import _wrap_browser, launch_sync
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.test_palette_recent import EMPLOYER, SHOWN, TITLE, mark_the_employer

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

KEY = "kestrel-palette-recent"
BOTH = pytest.mark.parametrize("live", ["chromium", "webkit"], indirect=True)
# What earlier builds stored: the first held the rows, the second the rows with an epoch.
OLD = [
    [{"g": "Roles", "t": "Invented Old Role", "s": "Invented Company", "ic": "role",
      "href": "/opportunities/1"}],
    {"e": "EPOCH", "c": False, "list": [{"t": "Invented Old Role", "s": "Invented Company"}]},
    {"e": "EPOCH", "refs": ["/opportunities/1"], "t": "Invented Old Role"},
    {"e": "EPOCH", "refs": ["Invented Old Role"]},
]


@pytest.fixture
def live(request, monkeypatch):
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server

    today_seed.pin_today(monkeypatch)
    asyncio.run(today_seed.seed())
    with running_server(worker=False) as base, sync_playwright() as p:
        if getattr(request, "param", "chromium") == "webkit":
            try:
                browser = _wrap_browser(p.webkit.launch())
            except Error as exc:  # not installed: say so, never pass silently
                pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")
        else:
            browser = launch_sync(p)
        yield base, browser
        browser.close()


def _page(browser, base, path="/help"):
    # The animated page change crashes the test WebKit on Windows (D-TEST-37102).
    still = sys.platform == "win32" and browser.browser_type.name == "webkit"
    ctx = browser.new_context(viewport={"width": 1280, "height": 900},
                              reduced_motion="reduce" if still else "no-preference")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + path)
    page.wait_for_load_state("networkidle")
    return ctx, page, errors


def _open(page) -> None:
    page.evaluate("""document.dispatchEvent(new KeyboardEvent('keydown',
      {key: 'k', ctrlKey: true, bubbles: true}))""")
    page.wait_for_selector('[data-testid="palette"] input:focus')


def _close(page) -> None:
    page.keyboard.press("Escape")
    page.wait_for_selector('[data-testid="palette"]', state="hidden")


def _open_the_role(page) -> None:
    """Find the seeded role in the palette and open it, which is what Recent remembers."""
    _open(page)
    page.keyboard.type("Business Analyst")
    option = page.locator('#palette-list [role="option"]', has_text=TITLE)
    option.wait_for()
    option.hover()
    page.keyboard.press("Enter")
    page.wait_for_url("**/opportunities/*")
    page.wait_for_load_state("networkidle")


def _listed(page) -> str:
    return page.locator("#palette-list").inner_text()


def _stored(page):
    return page.evaluate(f"localStorage.getItem('{KEY}')")


def _load(page, url: str) -> None:
    page.goto(url)
    page.wait_for_load_state("networkidle")


@BOTH
def test_recent_shows_the_role_just_opened_and_survives_a_new_page(live):
    """The case that must not change."""
    base, browser = live
    ctx, page, errors = _page(browser, base)
    try:
        _open_the_role(page)
        _load(page, base + "/help")
        _open(page)
        page.locator('#palette-list [role="option"]', has_text=TITLE).wait_for()
        assert "RECENT" in _listed(page).upper()
        assert not errors, errors
    finally:
        ctx.close()


@BOTH
def test_the_browser_keeps_where_a_pick_leads_and_none_of_its_words(live):
    base, browser = live
    ctx, page, errors = _page(browser, base)
    try:
        _open_the_role(page)
        stored = _stored(page)
        role = page.url.rsplit("/", 1)[1]
        kept = json.loads(stored)
        assert isinstance(kept, dict) and sorted(kept) == ["e", "refs"]
        assert kept["refs"] == [f"/opportunities/{role}"]
        for word in (TITLE, EMPLOYER, "Business", "Vantage"):
            assert word not in stored
        assert not errors, errors
    finally:
        ctx.close()


@BOTH
def test_recent_shows_an_employer_marked_since_as_confidential_mode_shows_it(live, monkeypatch):
    """The reported case: role opened, employer then marked, the mode on, no reload."""
    base, browser = live
    ctx, page, errors = _page(browser, base)
    try:
        _open_the_role(page)
        mark_the_employer(monkeypatch)
        _open(page)
        shown = page.locator('#palette-list [role="option"]', has_text=SHOWN)
        expect(shown).to_be_visible()
        assert "RECENT" in _listed(page).upper()
        assert EMPLOYER not in _listed(page)
        assert EMPLOYER not in _stored(page)
        assert not errors, errors
    finally:
        ctx.close()


@BOTH
def test_recent_shows_nothing_when_the_server_cannot_answer(live, monkeypatch):
    """The reported case: the second open in a tab showed the list it had before."""
    base, browser = live
    ctx, page, errors = _page(browser, base)
    try:
        _open_the_role(page)
        _open(page)
        page.locator('#palette-list [role="option"]', has_text=TITLE).wait_for()
        _close(page)
        def broken(_text):  # the server itself fails: no browser hook is involved
            raise RuntimeError("invented failure")

        # A build whose list never asks the server has no such function, and shows the old list.
        monkeypatch.setattr("kestrel.web.pages.chrome._recent_ids", broken, raising=False)
        for _again in range(2):
            answers: list[int] = []
            # The page's own refreshes answer 200 at any moment: only the list's answer counts.
            page.on("response", lambda r, got=answers: got.append(r.status)
                    if "/palette/search?roles=" in r.url else None)
            page.evaluate("() => fetch('/status/rail').then(r => r.text())")
            _open(page)
            for _ in range(400):
                if answers:
                    break
                page.wait_for_timeout(50)
            page.wait_for_timeout(300)  # time for a late answer to be painted, were there one
            assert TITLE not in _listed(page)
            assert "RECENT" not in _listed(page).upper()
            assert answers == [500]
            _close(page)
        assert not errors, errors
    finally:
        ctx.close()


@BOTH
def test_recent_is_asked_for_past_the_copy_a_browser_keeps(live):
    """WebKit once answered the second identical request from its own copy (D-SEC-39637)."""
    base, browser = live
    ctx, page, errors = _page(browser, base)
    try:
        _open_the_role(page)
        page.evaluate("""() => {
          const real = window.fetch; window.asked = [];
          window.fetch = (url, how) => {
            if (String(url).includes('/palette/search?roles=')) window.asked.push(how.cache);
            return real(url, how);
          };
        }""")
        for _again in range(2):
            _open(page)
            page.locator('#palette-list [role="option"]', has_text=TITLE).wait_for()
            _close(page)
        assert page.evaluate("window.asked") == ["no-store", "no-store"]
        assert not errors, errors
    finally:
        ctx.close()


@BOTH
def test_an_older_list_that_holds_text_is_removed_when_any_page_loads(live):
    """The reported case: the palette was never opened, and the text stayed in the browser."""
    base, browser = live
    ctx, page, errors = _page(browser, base)
    try:
        epoch = page.evaluate("document.documentElement.getAttribute('data-k-epoch')")
        assert epoch
        for path in ("/help", "/settings", "/pursuits"):
            for old in OLD:
                value = json.dumps(old).replace("EPOCH", epoch)
                page.evaluate("([k, v]) => localStorage.setItem(k, v)", [KEY, value])
                _load(page, base + path)
                assert _stored(page) is None, (path, old)
        _open(page)
        assert "Invented Old Role" not in _listed(page)
        assert not errors, errors
    finally:
        ctx.close()


@BOTH
def test_a_reset_or_a_restore_empties_recent_when_the_next_page_loads(live):
    from kestrel.services import import_draft

    base, browser = live
    ctx, page, errors = _page(browser, base)
    try:
        _open_the_role(page)
        assert _stored(page) is not None
        import_draft.new_epoch()  # what a reset and a restore both write
        _load(page, base + "/help")
        assert _stored(page) is None  # the palette was not opened
        _open(page)
        page.wait_for_timeout(300)
        assert TITLE not in _listed(page)
        assert "RECENT" not in _listed(page).upper()
        assert not errors, errors
    finally:
        ctx.close()
