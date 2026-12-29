"""The capture notice in a real browser (issue #267): Kestrel is open on a page, the extension
captures a role (the same keyed request it sends), and the open page shows "Role received and
being scored" as a toast within one status poll, linking to that role. Light and dark, 1280 and
420 wide. Gated like the other live-browser tests: set KESTREL_LIVE_BROWSER=1."""

from __future__ import annotations

import os
import pathlib
import tempfile

import pytest

from tests.browser import default_timeout_ms, launch_sync, wait_for_layout
from tests.browser_plugin import browser_artifacts  # noqa: F401

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("KESTREL_LIVE_BROWSER") != "1",
        reason="launches a real browser; set KESTREL_LIVE_BROWSER=1",
    ),
    pytest.mark.usefixtures("_isolate_data_home"),
]

_SHOTS = pathlib.Path(os.environ.get("KESTREL_SHOTS_DIR") or tempfile.mkdtemp())
KEY = "test-capture-notice-key-0123456789"
NOTICE = "Role received and being scored: Depot Scheduler"
TEXT = "Depot Scheduler\n" + " ".join(
    ["Plan the weekly depot schedule and keep the drivers informed."] * 14)


@pytest.fixture
def live():
    from playwright.sync_api import sync_playwright

    from kestrel import paths
    from kestrel.db import migrate
    from kestrel.web.serve import running_server

    paths.ensure_dirs()
    (paths.config_dir() / "settings.yml").write_text(
        (paths.packaged_config() / "settings.yml").read_text(encoding="utf-8"), encoding="utf-8")
    migrate.run_migrations()
    with running_server(worker=False) as base, sync_playwright() as p:
        browser = launch_sync(p)
        yield base, browser
        browser.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 420])
def test_a_capture_shows_a_toast_that_opens_the_role(live, theme, width):
    base, browser = live
    ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=theme)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        page.goto(f"{base}/about")
        page.wait_for_selector("h1")
        wait_for_layout(page)
        # The extension's key, made the way Settings > Browser extension makes it.
        key = page.request.post(f"{base}/settings/extension/key").json()["key"]
        url = f"https://jobs.example.test/depot-{theme}-{width}"
        r = page.request.post(f"{base}/api/opportunities/ingest",
                              headers={"X-Kestrel-Key": key},
                              data={"url": url, "text": TEXT, "title": "Depot Scheduler",
                                    "score_now": True})
        assert r.ok, r.status
        opp_id = r.json()["id"]
        link = page.locator(".k-toast a", has_text=NOTICE)
        link.wait_for()  # the next status poll (every 10 s) carries it
        assert link.get_attribute("href") == f"/opportunities/{opp_id}"
        box, view = link.bounding_box(), page.viewport_size
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= view["width"]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(_SHOTS / f"capture-notice-{theme}-{width}.png"))
        link.click()
        page.wait_for_url(f"{base}/opportunities/{opp_id}*")
        assert not errors, errors
    finally:
        ctx.close()


def _rail_poll_s() -> float:
    """The status rail's poll interval, from the template that sets it (base.html #rail)."""
    import re

    html = pathlib.Path("kestrel/web/templates/base.html").read_text(encoding="utf-8")
    m = re.search(r'hx-get="/status/rail" hx-trigger="load, every (\d+)s"', html)
    assert m, "base.html no longer polls the rail the way this test reads it"
    return float(m.group(1))


class _Api:
    """The WindowApi calls a page in the desktop window makes as it starts (D-SEC-61)."""

    def window_info(self):
        return {"os": "win", "maximized": False}

    def bridge_check(self):
        return True

    def window_set_frame_color(self, color=None):
        return None

    def window_set_theme(self, *a):
        return None


def test_in_the_app_window_a_capture_shows_its_toast_within_a_few_seconds(live):
    """Closure check on #267 (D-EXT-997): in the desktop window the capture's toast appears
    at once (the window's event channel), not at the next rail poll (every 10 s). The window
    is the real page with a registered app channel, reached through the real /api/window
    routes."""
    import time

    from kestrel.desktop.channel import APP_EVENTS, Channel
    from kestrel.web import desktop_bridge

    base, browser = live
    channel = Channel(APP_EVENTS)
    desktop_bridge.set_quit_handler(lambda: None)
    desktop_bridge.set_window_frame(True)
    desktop_bridge.set_window_api(_Api(), channel)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    page = ctx.new_page()
    page.add_init_script("window.pywebview = {};")  # pywebview's marker on its own pages
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    held = []
    try:
        page.goto(f"{base}/about")
        page.wait_for_selector("h1")
        # The page's long poll of the window channel is open before the capture.
        deadline = time.monotonic() + 15
        while channel.last_fetch is None and time.monotonic() < deadline:
            page.wait_for_timeout(50)
        assert channel.last_fetch is not None, "the page never opened the window channel"
        page.wait_for_timeout(300)  # the first rail poll (at load) has answered: nothing waits
        # The rail's own 10 s refresh must not land inside the measurement: hold the next one.
        # htmx sends no other while it is out, so the rail cannot carry the capture either.
        page.route("**/status/rail*", lambda route: held.append(route))
        deadline = time.monotonic() + default_timeout_ms() / 1000
        while not held and time.monotonic() < deadline:
            page.wait_for_timeout(50)
        assert held, "the rail never refreshed"
        key = page.request.post(f"{base}/settings/extension/key").json()["key"]
        seen: list[str] = []
        page.on("request", lambda q: seen.append(q.url.split(base, 1)[-1]))
        started = time.monotonic()
        r = page.request.post(f"{base}/api/opportunities/ingest",
                              headers={"X-Kestrel-Key": key},
                              data={"url": "https://jobs.example.test/depot-window",
                                    "text": TEXT, "title": "Depot Scheduler",
                                    "score_now": True})
        assert r.ok, r.status
        link = page.locator(".k-toast a", has_text=NOTICE)
        link.wait_for(timeout=15_000)  # long enough to measure a miss, not to pass one
        took = time.monotonic() - started
        print(f"capture toast in the app window after {took:.2f} s")
        # The window's event, not the rail: the claim went out before any rail poll did.
        claims = [i for i, u in enumerate(seen) if u.startswith("/notifications/captured/claim")]
        rails = [i for i, u in enumerate(seen) if u.startswith("/status/rail")]
        assert claims, seen
        assert not rails or claims[0] < rails[0], ("the rail poll carried it", seen)
        # And well inside one rail interval (bounded by the code's own setting, D-PROC-22).
        assert took < _rail_poll_s() / 2, f"the toast took {took:.2f} s"
        assert link.get_attribute("href") == f"/opportunities/{r.json()['id']}"
        page.screenshot(path=str(_SHOTS / "capture-notice-window.png"))
        assert not errors, errors
    finally:
        for route in held:
            route.continue_()
        desktop_bridge.set_window_api(None, None)
        desktop_bridge.set_window_frame(False)
        desktop_bridge.set_quit_handler(None)
        ctx.close()
