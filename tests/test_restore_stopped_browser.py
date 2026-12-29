"""The sentence after a restore or a clear that was stopped (D-DATA-40111), in Chromium and WebKit:
Today shows it until it is closed, the setup shows it after a clear, and nothing overlaps or is cut
off in light, dark and narrow windows. Screenshots go to the run's shot folder.

Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest
from playwright.sync_api import expect

from tests import profile_seed
from tests.browser import _wrap_browser, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.shot_dir import save_shot
from tests.test_restore_reset_outcome_browser import _no_overlap_or_clip, _open
from tests.test_restore_stopped import SAID, _put

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

LOOKS = [("light", 1280), ("dark", 1280), ("light", 390)]


@pytest.fixture(params=["chromium", "webkit"])
def live(request):
    from playwright.sync_api import Error, sync_playwright

    from kestrel.web.serve import running_server

    profile_seed.seed()
    with running_server(worker=False) as base, sync_playwright() as p:
        if request.param == "chromium":
            browser = launch_sync(p)
        else:
            try:
                browser = _wrap_browser(p.webkit.launch())
            except Error as exc:  # not installed: say so, never pass silently
                pytest.skip(f"WebKit is not installed ({str(exc)[:60]})")
        yield base, browser, request.param
        browser.close()


@pytest.mark.parametrize("said", ["restored", "kept", "waiting", "partly"])
@pytest.mark.parametrize(("theme", "width"), LOOKS)
def test_today_shows_the_sentence_until_it_is_closed(live, theme, width, said):
    base, browser, engine = live
    _put("ui.stopped_notice", said)
    ctx, page, errors = _open(browser, theme, width)
    try:
        page.goto(f"{base}/")
        note = page.locator('[data-announcement-id="stopped-work"]')
        expect(note).to_be_visible()
        wait_for_layout(page)
        assert " ".join(note.locator(".sf-msg").inner_text().split()) == SAID[said]
        _no_overlap_or_clip(page, note)
        save_shot(page, f"stopped-{said}-{engine}-{theme}-{width}")
        note.get_by_role("button").click()
        note.wait_for(state="detached")
        page.reload()
        wait_for_layout(page)
        assert note.count() == 0
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize(("theme", "width"), LOOKS)
def test_the_setup_shows_the_sentence_after_a_clear(live, theme, width):
    base, browser, engine = live
    ctx, page, errors = _open(browser, theme, width)
    try:
        page.goto(f"{base}/onboarding?msg=reset_finished")
        note = page.locator('[data-testid="flash"]')
        expect(note).to_be_visible()
        wait_for_layout(page)
        assert " ".join(note.inner_text().split()) == SAID["reset_finished"]
        _no_overlap_or_clip(page, note)
        save_shot(page, f"stopped-clear-{engine}-{theme}-{width}")
        assert not errors, errors
    finally:
        ctx.close()
