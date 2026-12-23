"""App Nap hold (issue #303): held while work is queued, released when idle, inert off macOS."""

from __future__ import annotations

import sys

from kestrel.desktop import app_nap


class FakeInfo:
    def __init__(self) -> None:
        self.began: list[tuple[int, str]] = []
        self.ended: list[object] = []

    def beginActivityWithOptions_reason_(self, options, reason):  # noqa: N802
        self.began.append((options, reason))
        return object()

    def endActivity_(self, token):  # noqa: N802
        self.ended.append(token)


def setup_function(_fn) -> None:
    from kestrel.services import app_activity

    app_nap._token = None
    app_nap._failures = 0
    app_activity.set_nap_held(False)


teardown_function = setup_function  # the flag is process-wide: a hold left on reaches later tests


def test_the_hold_is_visible_to_the_web_layer():
    """The event_loop_stall line is written by the web layer, which may not import the desktop
    layer; the state crosses through one service module (item 125)."""
    from kestrel.services import app_activity

    info = FakeInfo()
    app_nap.sync(True, platform="darwin", info=info)
    assert app_activity.nap_held() is True
    app_nap.sync(False, platform="darwin", info=info)
    assert app_activity.nap_held() is False


def test_busy_status_holds_once_and_idle_releases():
    info = FakeInfo()
    assert app_nap.sync(True, platform="darwin", info=info) is True
    assert app_nap.sync(True, platform="darwin", info=info) is True
    assert len(info.began) == 1
    assert app_nap.sync(False, platform="darwin", info=info) is False
    assert len(info.ended) == 1


def test_the_hold_does_not_stop_idle_system_sleep():
    """Only App Nap is wanted off. NSActivityUserInitiated (0x00FFFFFF) includes
    NSActivityIdleSystemSleepDisabled (1 << 20), which keeps the Mac awake; the option used is
    NSActivityUserInitiatedAllowingIdleSystemSleep, that value without the bit (0x00EFFFFF)."""
    info = FakeInfo()
    app_nap.sync(True, platform="darwin", info=info)
    options = info.began[0][0]
    assert options == 0x00EFFFFF
    assert options & (1 << 20) == 0  # idle system sleep is not disabled
    assert options == 0x00FFFFFF & ~(1 << 20)  # every other user-initiated bit stays


def test_setup_busy_alone_holds_the_activity():
    assert app_nap.busy_from_status({"setup_busy": True}) is True
    assert app_nap.busy_from_status({"setup_busy": False}) is False


async def test_setup_busy_is_real_work_only_and_an_idle_wizard_never_holds(sm):
    from datetime import timedelta

    from sqlalchemy import update

    from kestrel.db.models import Task
    from kestrel.services import model_tasks as mt
    from kestrel.services import onboarding as ob
    from kestrel.web.routes_control import setup_busy
    from tests import clock_seed

    async with sm() as s:
        await ob.save(s, ob.OnboardingState())  # a wizard begun and left open
        await s.commit()
    async with sm() as s:
        assert await setup_busy(s) is False
        await mt.queue_pulls(s, ["qwen3:14b"])
        await s.commit()
    async with sm() as s:
        assert await setup_busy(s) is True
        stale = clock_seed.ago(minutes=31, horizon=timedelta(minutes=30)).isoformat()
        await s.execute(update(Task).values(updated_at=stale))
        await s.commit()
    async with sm() as s:
        assert await setup_busy(s) is False  # no progress for 30 minutes: released


async def test_a_request_in_flight_holds_until_done_or_the_cap(sm, monkeypatch):
    from kestrel.services import busy_work
    from kestrel.web.routes_control import setup_busy

    now = [1000.0]
    monkeypatch.setattr(busy_work, "_now", lambda: now[0])
    async with sm() as s:
        assert await setup_busy(s) is False
        with busy_work.hold():
            assert await setup_busy(s) is True
            now[0] += busy_work.CAP_S + 1
            assert await setup_busy(s) is False  # a hung request never pins forever
        assert await setup_busy(s) is False


def test_a_failed_status_read_keeps_the_hold_until_three_in_a_row():
    info = FakeInfo()
    busy = {"setup_busy": True}
    assert app_nap.observe(busy, platform="darwin", info=info) is True
    assert app_nap.observe({}, platform="darwin", info=info) is True  # a failed read is {}
    assert app_nap.observe({}, platform="darwin", info=info) is True
    assert app_nap.observe(busy, platform="darwin", info=info) is True  # the count resets
    for _ in range(2):
        assert app_nap.observe({}, platform="darwin", info=info) is True
    assert app_nap.observe({}, platform="darwin", info=info) is False
    assert len(info.began) == 1 and len(info.ended) == 1


def test_an_explicit_idle_status_releases_at_once():
    info = FakeInfo()
    app_nap.observe({"setup_busy": True}, platform="darwin", info=info)
    idle = {"activity": {"tasks": {}}, "setup_busy": False}
    assert app_nap.observe(idle, platform="darwin", info=info) is False


def test_a_running_latest_run_counts_and_a_finished_one_does_not():
    run = {"id": 3, "status": "running", "finished_at": None}
    assert app_nap.busy_from_status({"activity": {"latest_run": run}}) is True
    done = {"id": 3, "status": "done", "finished_at": "2026-12-04T10:00:00+00:00"}
    assert app_nap.busy_from_status({"activity": {"latest_run": done}}) is False


def test_missing_foundation_is_logged_once(monkeypatch):
    import structlog

    monkeypatch.delitem(sys.modules, "Foundation", raising=False)
    app_nap._warned = False
    with structlog.testing.capture_logs() as logs:
        assert app_nap.sync(True, platform="darwin") is False
        assert app_nap.sync(True, platform="darwin") is False
    events = [e for e in logs if e.get("event") == "app_nap_unavailable"]
    assert len(events) == 1 and events[0]["reason"]


def test_status_api_carries_the_setup_busy_key(monkeypatch):
    from tests.test_initial_testing_fixes import _fresh_app

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    body = _fresh_app().get("/api/status").json()
    assert body["setup_busy"] in (True, False)


def test_off_macos_nothing_is_called():
    assert app_nap.sync(True, platform="win32") is False
    assert app_nap.sync(True, platform="linux") is False
    assert app_nap._token is None


def test_busy_from_status_reads_queued_work_and_runs():
    assert app_nap.busy_from_status({}) is False
    assert app_nap.busy_from_status({"activity": {"tasks": {"t1": {"done": 9}}}}) is False
    assert app_nap.busy_from_status({"activity": {"tasks": {"scrape": {"leased": 1}}}}) is True
    assert app_nap.busy_from_status({"activity": {"tasks": {"t2": {"pending": 3}}}}) is True
    running = {"status": "running", "finished_at": None}
    assert app_nap.busy_from_status({"activity": {"latest_run": running}}) is True
