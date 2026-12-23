"""Item 125: an event_loop_stall names a slept computer and the App Nap hold (issue #303).

INVARIANT: the line holds numbers and one flag only: no posting, resume, name or key can reach
it. A slept Mac is recognized from its own second clock, not from a guess; the App Nap flag is
the state the shell records, read through one service module because the web layer may not
import the desktop layer.
"""

from __future__ import annotations

import asyncio
import time

import pytest
import structlog

from kestrel.services import app_activity

# The stress plugin rebinds the name `time` in test modules too; keep the real one.
_REAL_TIME = time


@pytest.fixture(autouse=True)
def _real_monitor_clock(monkeypatch) -> None:
    """The monitor compares time.time() with the loop clock, so the stress run's fast wall clock
    (tests/boundary_clock.py, KF-001) would make every tick late. Pin the module to real time."""
    from kestrel.web import app as app_mod

    monkeypatch.setattr(app_mod, "time", _REAL_TIME)


async def _stalls(block_s: float = 0.4, before_block=None) -> list[dict]:
    """Run the real monitor through one blocking call and return its stall lines.
    before_block runs just before the blocking call, inside the same event loop step, so no
    monitor sample can fall between it and the block."""
    from kestrel.web.app import _stall_monitor

    stop = asyncio.Event()
    with structlog.testing.capture_logs() as logs:
        monitor = asyncio.create_task(_stall_monitor(stop, tick=0.05))
        await asyncio.sleep(0.1)
        if before_block is not None:
            before_block()
        time.sleep(block_s)  # noqa: ASYNC251 - the blocking call the monitor exists to expose
        await asyncio.sleep(0.15)
        stop.set()
        await monitor
    return [e for e in logs if e.get("event") == "event_loop_stall"]


def test_the_stall_line_says_whether_app_nap_was_held() -> None:
    app_activity.set_nap_held(True)
    try:
        held = asyncio.run(_stalls())
    finally:
        app_activity.set_nap_held(False)
    idle = asyncio.run(_stalls())
    assert held and held[0]["nap_held"] is True
    assert idle and idle[0]["nap_held"] is False


def test_the_stall_line_names_the_time_the_computer_slept(monkeypatch) -> None:
    """time.monotonic() is the uptime clock on macOS and stops while the Mac sleeps;
    CLOCK_MONOTONIC keeps counting. The gap between them over one tick is the sleep."""
    from kestrel.web import app as app_mod

    # The sleeping clock jumps 60 s at the blocking call itself: every sample the monitor takes
    # before the block reads 1000, every sample after it 1060, whenever the ticks happen to land.
    slept = {"asleep": False}

    def sleep_total() -> float:
        return 1_000.0 + (60.0 if slept["asleep"] else 0.0)

    def fall_asleep() -> None:
        slept["asleep"] = True

    monkeypatch.setattr(app_mod, "_sleep_total", sleep_total)
    stalls = asyncio.run(_stalls(before_block=fall_asleep))
    assert stalls and stalls[0]["slept_ms"] >= 50_000
    assert stalls[0]["wall_ms"] >= 250  # the wall clock saw the same gap


def test_a_platform_without_the_sleeping_clock_logs_no_sleep_field(monkeypatch) -> None:
    from kestrel.web import app as app_mod

    monkeypatch.setattr(app_mod, "_sleep_total", lambda: None)
    stalls = asyncio.run(_stalls())
    assert stalls and stalls[0]["nap_held"] is False
    assert "slept_ms" not in stalls[0]
