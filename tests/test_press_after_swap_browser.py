"""Issue 371: a press right after htmx redraws a region, on buttons that send a form they are not
inside (`form="..."`). One press sends exactly one request, through htmx; the page never leaves,
and what the person typed never reaches the address. Real pages, in Chromium and in WebKit (the
desktop app's engine on macOS); WebKit's fallback here is a skip that says so. The press runs
inside the swap itself, so nothing depends on timing.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from tests import test_cover_letter_browser as letters
from tests import test_onboarding_browser as onboarding
from tests import test_settings_browser as settings
from tests import test_sources_browser as sources
from tests.browser import SKIP_PREFIX, _wrap_browser, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)


@pytest.fixture(params=["chromium", "webkit"])
def launch(request):
    """Starts the engine under test, in place of each page module's own launch."""
    def start(p):
        if request.param == "chromium":
            return launch_sync(p)
        from playwright.sync_api import Error

        try:
            return _wrap_browser(p.webkit.launch())
        except Error as exc:  # not installed: say so, never pass silently
            pytest.skip(f"{SKIP_PREFIX}: webkit ({type(exc).__name__})")
    return start


@contextmanager
def _live(module, launch, monkeypatch, *args):
    """The page module's own server and seed, with the engine under test."""
    monkeypatch.setattr(module, "launch_sync", launch)
    yield from module.live.__wrapped__(*args)


# Presses `sel` once, as soon as a swap has drawn a new one that htmx has not bound yet.
_PRESS_AS_DRAWN = """sel => { window.__same = 1; window.__pressed = 0;
  document.addEventListener('htmx:afterSwap', function drawn() {
    const b = document.querySelector(sel);
    if (!b || !b.closest('.htmx-added')) return;
    document.removeEventListener('htmx:afterSwap', drawn);
    window.__pressed = 1;
    b.click();
  }); }"""


def _watch(page, path: str):
    """Every request to `path` (its method, and whether htmx sent it) and every address shown."""
    sent: list[tuple[str, bool]] = []
    addresses: list[str] = []
    page.on("request", lambda r: sent.append((r.method, r.headers.get("hx-request") == "true"))
            if r.url.split("?")[0].endswith(path) else None)
    page.on("framenavigated", lambda f: addresses.append(f.url) if f == page.main_frame else None)
    return sent, addresses


def _stayed(page, addresses: list[str], typed: str) -> None:
    assert page.evaluate("[window.__same, window.__pressed]") == [1, 1]
    assert typed not in "".join([page.url, *addresses]).replace("+", " ").replace("%20", " ")


def test_the_cover_letter_saved_again_as_it_redraws(launch, monkeypatch):
    with _live(letters, launch, monkeypatch, monkeypatch) as (base, browser, ids, _sent):
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        try:
            page.goto(f"{base}/opportunities/{ids['strong']}/documents")
            page.locator('[data-testid="new-cover-letter"]').click()
            page.locator("[data-cl-ack]").check()
            page.locator('[data-testid="rl-send"]').click()
            page.wait_for_selector('[data-testid="cover-letter-draft"]')
            wait_for_layout(page)
            page.locator('[data-testid="cover-letter-edit"]').click()
            typed = "My private letter text"
            page.locator("[data-cl-text]").fill(f"Dear Team,\n\n{typed}.")
            sent, addresses = _watch(page, "/save")
            page.evaluate(_PRESS_AS_DRAWN, '[data-testid="cover-letter-save"]')
            answers: list[int] = []
            page.on("response", lambda r: answers.append(r.status)
                    if r.url.endswith("/save") else None)
            page.locator('[data-testid="cover-letter-save"]').click()
            page.wait_for_function("window.__pressed === 1")
            page.wait_for_load_state("networkidle")
            wait_for_layout(page)
            assert sent == [("POST", True), ("POST", True)]
            assert answers == [200, 200]
            _stayed(page, addresses, typed)
            assert page.locator("#rl-letter.is-open").count() == 1
            assert typed in page.locator("[data-cl-text]").input_value()
            with page.expect_response("**/save"):  # settled: bound once, not twice
                page.locator('[data-testid="cover-letter-save"]').click()
            wait_for_layout(page)
            assert sent == [("POST", True)] * 3
        finally:
            ctx.close()


def test_add_source_pressed_again_as_a_refusal_redraws_the_sheet(launch, monkeypatch, request):
    fixture_request = SimpleNamespace(node=request.node)
    with _live(sources, launch, monkeypatch, monkeypatch, fixture_request) as live:
        ctx, page, errors = sources._page(live, "light", 1440)
        try:
            page.evaluate("htmx.ajax('GET', '/sources/add/boards', '#src-sheet-slot')")
            page.wait_for_selector("#src-add-form")
            wait_for_layout(page)
            typed = "Quiet job title"
            page.locator("#sh-title").fill(typed)
            # No board: the server refuses it and draws the sheet again.
            page.eval_on_selector_all("#src-add-form input[name^=board_]",
                                      "boxes => boxes.forEach(b => { b.checked = false; })")
            sent, addresses = _watch(page, "/sources/add/boards")
            page.evaluate(_PRESS_AS_DRAWN, "#src-add-go")
            page.locator("#src-add-go").click()
            page.wait_for_function("window.__pressed === 1")
            page.wait_for_load_state("networkidle")
            wait_for_layout(page)
            assert sent == [("POST", True), ("POST", True)]
            _stayed(page, addresses, typed)
            assert page.locator('[data-testid="add-error"]').count() == 1
            assert page.locator("#sh-title").input_value() == typed
            assert not errors, errors
        finally:
            ctx.close()


@pytest.mark.parametrize(("start", "step"), [("resume", "about"), ("searches", "wants")])
def test_a_setup_step_saved_as_it_arrives(launch, monkeypatch, start, step):
    """Back, then the arriving step's own Save and continue: sent by htmx, not as a page load."""
    with _live(onboarding, launch, monkeypatch, monkeypatch) as live:
        ctx, page, errors = onboarding._open(live, "light", 1400, start)
        try:
            sent, addresses = _watch(page, f"/onboarding/save/{step}")
            page.evaluate(_PRESS_AS_DRAWN, f'#ob-step[data-step="{step}"] [data-testid="ob-next"]')
            page.locator('[data-testid="ob-back"]').click()
            page.wait_for_function("window.__pressed === 1")
            page.wait_for_load_state("networkidle")
            wait_for_layout(page)
            assert sent == [("POST", True)]
            _stayed(page, addresses, "first_name=")
            assert not errors, errors
        finally:
            ctx.close()


def test_a_choice_changed_again_as_its_card_redraws_is_saved(launch, monkeypatch):
    """The arrow keys change a list without a click: Settings, Which kind of computer is this."""
    with _live(settings, launch, monkeypatch) as live:
        ctx, page, errors = settings._page(live, "light", 1280)
        try:
            page.wait_for_selector("#st-profile-sel")
            wait_for_layout(page)
            sent, addresses = _watch(page, "/settings/computer/profile")
            page.evaluate("""() => { window.__same = 1; window.__pressed = 0;
              document.addEventListener('htmx:afterSwap', function drawn() {
                const s = document.querySelector('#st-profile-sel');
                if (!s || !s.closest('.htmx-added')) return;
                document.removeEventListener('htmx:afterSwap', drawn);
                window.__pressed = 1;
                s.selectedIndex = 2;
                s.dispatchEvent(new Event('change', {bubbles: true}));
              }); }""")
            choices = page.eval_on_selector_all("#st-profile-sel option",
                                                "all => all.map(o => o.value)")
            now = page.locator("#st-profile-sel").input_value()
            page.locator("#st-profile-sel").select_option(
                next(c for c in choices if c not in (now, choices[2])))
            page.wait_for_function("window.__pressed === 1")
            page.wait_for_load_state("networkidle")
            wait_for_layout(page)
            assert sent == [("POST", True), ("POST", True)]
            _stayed(page, addresses, "profile=")
            page.reload()
            page.wait_for_selector("#st-profile-sel")
            assert page.locator("#st-profile-sel").input_value() == choices[2]
            assert not errors, errors
        finally:
            ctx.close()
