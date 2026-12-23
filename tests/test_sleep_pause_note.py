"""Issue #303: a run that paused because the Mac slept says so on Today.

INVARIANT: the note appears only for a sleep the monitor measured from the Mac's own second
clock (never a guess from a stall alone), only for the run whose time span holds the wake, and
it says nothing but how long the run paused.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest
import structlog
from fastapi.testclient import TestClient
from sqlalchemy import select

from kestrel.services import app_activity
from tests import today_seed

# The stress plugin rebinds the name `time` in test modules too; keep the real one.
_REAL_TIME = time

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

T0 = datetime(2026, 3, 9, 14, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_sleeps_and_real_monitor_clock(monkeypatch):
    """Each test starts with no sleep on record, and the monitor reads real time (KF-001)."""
    from kestrel.web import app as app_mod

    monkeypatch.setattr(app_mod, "time", _REAL_TIME)
    app_activity.clear_sleeps()
    yield
    app_activity.clear_sleeps()


def _monitor_through(jump_s: float) -> list[dict]:
    """Run the real stall monitor through one blocking call while the Mac's sleeping clock
    jumps `jump_s` seconds, and return its stall lines."""
    from kestrel.web import app as app_mod

    asleep = {"on": False}

    def sleep_total() -> float:
        return 1_000.0 + (jump_s if asleep["on"] else 0.0)

    async def go() -> list[dict]:
        stop = asyncio.Event()
        with structlog.testing.capture_logs() as logs:
            monitor = asyncio.create_task(app_mod._stall_monitor(stop, tick=0.05))
            await asyncio.sleep(0.1)
            asleep["on"] = True
            _REAL_TIME.sleep(0.4)  # noqa: ASYNC251 - the pause the monitor must measure
            await asyncio.sleep(0.15)
            stop.set()
            await monitor
        return [e for e in logs if e.get("event") == "event_loop_stall"]

    orig = app_mod._sleep_total
    app_mod._sleep_total = sleep_total
    try:
        return asyncio.run(go())
    finally:
        app_mod._sleep_total = orig


def test_a_measured_sleep_is_recorded_for_the_note():
    stalls = _monitor_through(600.0)
    assert stalls and stalls[0]["slept_ms"] >= 590_000
    got = app_activity.slept_between(datetime(2000, 1, 1, tzinfo=UTC), None)
    assert 590 <= got <= 600


def test_a_short_sleep_or_a_blocked_loop_records_nothing():
    """Under a minute is not worth a note, and a stall with no sleep is never called one."""
    _monitor_through(20.0)
    _monitor_through(0.0)
    assert app_activity.slept_between(datetime(2000, 1, 1, tzinfo=UTC), None) == 0


def _panel(start: datetime, end: datetime | None) -> dict:
    return {
        "run": {
            "has_run": True,
            "started_at": start.isoformat(),
            "ended_at": end.isoformat() if end else None,
        }
    }


def test_the_note_counts_only_sleeps_inside_the_run():
    from kestrel.web.pages.today import sleep_note

    app_activity.note_sleep(9 * 60, T0 - timedelta(minutes=5))  # before the run started
    app_activity.note_sleep(11 * 60, T0 + timedelta(minutes=20))
    app_activity.note_sleep(6 * 60, T0 + timedelta(minutes=50))
    app_activity.note_sleep(30 * 60, T0 + timedelta(hours=3))  # after it ended
    done = _panel(T0, T0 + timedelta(hours=1))
    assert sleep_note(done, first_run=False) == (
        "This run paused for 17 minutes while this Mac was asleep."
    )
    # A run still working counts every wake since it started.
    assert sleep_note(_panel(T0, None), first_run=False) == (
        "This run paused for 47 minutes while this Mac was asleep."
    )
    # The first-run Today shows no past run's notes.
    assert sleep_note(done, first_run=True) is None
    # A run with no sleep in it has no note.
    assert sleep_note(_panel(T0 + timedelta(hours=4), None), first_run=False) is None


def test_the_note_says_one_minute_and_hours_plainly():
    from kestrel.web.pages.today import sleep_note

    app_activity.note_sleep(65, T0 + timedelta(minutes=1))
    assert sleep_note(_panel(T0, T0 + timedelta(minutes=2)), first_run=False) == (
        "This run paused for 1 minute while this Mac was asleep."
    )
    app_activity.clear_sleeps()
    app_activity.note_sleep(7 * 3600 + 50 * 60, T0 + timedelta(hours=8))
    assert sleep_note(_panel(T0, None), first_run=False) == (
        "This run paused for about 8 hours while this Mac was asleep."
    )


def test_today_and_its_strip_show_the_note_for_the_run_that_slept():
    from kestrel import paths
    from kestrel.db.engine import forget_engine, make_async_engine
    from kestrel.db.models import Run
    from kestrel.web.app import build_app

    asyncio.run(today_seed.seed())

    async def started() -> datetime:
        engine = make_async_engine(paths.db_path())
        try:
            async with engine.connect() as conn:
                value = (await conn.execute(select(Run.started_at))).scalar_one()
        finally:
            await engine.dispose()
            forget_engine()
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)

    start = asyncio.run(started())
    want = "This run paused for 17 minutes while this Mac was asleep."
    with TestClient(build_app(worker=False)) as c:
        for url in ("/", "/today/strip"):
            assert 'data-testid="td-slept"' not in c.get(url).text, url
        app_activity.note_sleep(17 * 60, start + timedelta(minutes=30))
        for url in ("/", "/today/strip"):
            body = c.get(url).text
            assert 'data-testid="td-slept"' in body and want in body, url
