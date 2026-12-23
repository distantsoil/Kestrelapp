"""#163 A5 (outcome half) in a real browser: a restore or reset that changed the data and then
failed a setup step says so in the approved words, with code DAT-011, where the person started it.

Restore, from Settings > Your data in this tab: the answer shows M6 and moves the tab to the new
draft epoch. Reset: Settings > System shows M7a under its sentence. The failing step is a shipped
sources seed made to raise; nothing leaves the machine. Screenshots (light, dark, narrow) go to the
run's shot folder (tests/shot_dir.py). Gated like the other live-browser tests:
KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os

import pytest

from tests import profile_seed
from tests.browser import default_timeout_ms, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401
from tests.shot_dir import shot_dir
from tests.test_applications_browser import _KIDS, _overlaps

pytestmark = pytest.mark.skipif(
    os.environ.get("KESTREL_LIVE_BROWSER") != "1",
    reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
)

LOOKS = [("light", 1280), ("dark", 1280), ("light", 480)]
M6 = ("Your data was restored, but Kestrel could not finish refreshing it. Restart Kestrel to "
      "try again.")
M7A = ("Your data was cleared, but Kestrel could not finish setting up again. Restart Kestrel. "
       "Your backup is in the Kestrel-backups folder beside your data folder.")


class _Invented(Exception):
    """A failure no real step raises."""


@pytest.fixture
def live(monkeypatch):
    """A server on the test's own data folder whose shipped sources seed fails after the change."""
    from playwright.sync_api import sync_playwright

    from kestrel.web import app as app_mod
    from kestrel.web.serve import running_server

    profile_seed.seed()
    with running_server(worker=False) as base, sync_playwright() as p:
        async def seed_fails():
            raise _Invented("invented seed failure")

        # Patched once the server has started, so only the put-back after the change fails.
        monkeypatch.setattr(app_mod, "_seed_shipped_sources", seed_fails)
        browser = launch_sync(p)
        yield base, browser
        browser.close()


def _open(browser, theme: str, width: int):
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    page = ctx.new_page()
    page.set_default_timeout(default_timeout_ms())
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    return ctx, page, errors


def _no_overlap_or_clip(page, scope) -> None:
    kids = scope.evaluate(_KIDS)
    for i, a in enumerate(kids):
        for b in kids[i + 1:]:
            assert not _overlaps(a, b), (a, b)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")


@pytest.mark.parametrize(("theme", "width"), LOOKS)
def test_a_restore_that_could_not_finish_says_m6_and_moves_this_tab(live, tmp_path, theme,
                                                                    width):
    from kestrel.services.backup import create_backup

    base, browser = live
    archive = create_backup(tmp_path)
    ctx, page, errors = _open(browser, theme, width)
    try:
        page.goto(f"{base}/settings#data")
        page.wait_for_selector('[data-testid="st-nav-data"]')
        wait_for_layout(page)
        before = page.get_attribute("html", "data-k-epoch")
        page.set_input_files("#st-restore-file", str(archive))
        page.wait_for_selector('#st-restore-dialog[aria-hidden="false"]')
        wait_for_layout(page)
        page.click('[data-testid="st-restore-go"]')
        note = page.locator('#st-restore-res [data-testid="st-restored"]')
        note.wait_for()
        said = " ".join(note.inner_text().split())
        assert said.startswith(M6), said
        assert "Restored from" not in said and said.endswith("Code DAT-011"), said
        assert "st-note--bad" in (note.get_attribute("class") or "")
        # The epoch moved, and the answer carried it to the tab that ran the restore.
        page.wait_for_function(
            f"() => document.documentElement.getAttribute('data-k-epoch') !== '{before}'")
        wait_for_layout(page)
        note.scroll_into_view_if_needed()
        page.screenshot(path=str(shot_dir() / f"a5-restore-unfinished-{theme}-{width}.png"))
        _no_overlap_or_clip(page, page.locator("#st-restore-res"))
        assert not errors, errors
    finally:
        ctx.close()


@pytest.mark.parametrize(("theme", "width"), LOOKS)
def test_a_reset_that_could_not_finish_says_m7a_on_settings_system(live, theme, width):
    base, browser = live
    ctx, page, errors = _open(browser, theme, width)
    try:
        r = page.request.post(f"{base}/onboarding/restart", max_redirects=0,
                              form={"choice": "clear", "confirm": "RESET", "keep_keys": "on"})
        assert r.status == 303, r.status
        where = r.headers["location"]
        assert where == "/settings?msg=reset_unfinished#system", where
        page.goto(f"{base}{where}")
        note = page.locator('[data-testid="flash"]').first
        note.wait_for()
        wait_for_layout(page)
        said = " ".join(note.inner_text().split())
        assert said == f"{M7A} Code DAT-011", said
        page.screenshot(path=str(shot_dir() / f"a5-reset-unfinished-{theme}-{width}.png"))
        # Settings shows the notice twice today (the page's banner and its own line); each one.
        flashes = page.locator('[data-testid="flash"]')
        for i in range(flashes.count()):
            assert " ".join(flashes.nth(i).inner_text().split()) == f"{M7A} Code DAT-011"
            # A coded failure is in the warning tone (owner, 2026-12-18), never the good one.
            assert "st-note--good" not in (flashes.nth(i).get_attribute("class") or "")
            _no_overlap_or_clip(page, flashes.nth(i))
        assert not errors, errors
    finally:
        ctx.close()
