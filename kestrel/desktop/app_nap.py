"""Keep macOS from napping Kestrel while it has work in hand (issue #303).

App Nap throttles timers and I/O of a background app, and the worker, scheduler and UI share one
event loop, so a napped process looks like a frozen one: an event_loop_stall of minutes with no
blocked call behind it. While a run, scan, scoring or setup is active the shell holds an
NSProcessInfo activity that opts out of App Nap, and releases it when idle. Foundation comes from
pywebview's own cocoa import (no new dependency); off macOS every function here does nothing.

Verification: the NSProcessInfo call itself is INFERRED from Apple's documentation
(beginActivityWithOptions:reason:), not yet run on a Mac; the logs `app_nap_hold` and
`app_nap_release` show it on the next real run."""

from __future__ import annotations

import sys
from typing import Any

import structlog

from kestrel.services import app_activity

log = structlog.get_logger()

# NSActivityUserInitiatedAllowingIdleSystemSleep
# = NSActivityUserInitiated & ~NSActivityIdleSystemSleepDisabled
# = 0x00FFFFFF & ~(1 << 20) = 0x00EFFFFF. NSActivityUserInitiated itself (0x00FFFFFF) carries the
# idle-system-sleep-disabled bit and would keep the Mac awake and drain the battery; this variant
# prevents App Nap only (Apple, NSProcessInfo.ActivityOptions).
_ALLOW_SLEEP = 0x00EFFFFF
# The value keeps the sudden-termination and automatic-termination opt-outs (bits 14 and 15), so
# macOS does not kill Kestrel mid-task either. Apple, Power Efficiency Guidelines for macOS,
# "Prioritize Work at the App Level":
# developer.apple.com/library/archive/documentation/Performance/Conceptual/
# power_efficiency_guidelines_osx/PrioritizeWorkAtTheAppLevel.html
_REASON = "Kestrel is searching, scoring or setting up"

_token: Any = None
_failures = 0  # consecutive failed status reads (the shell gets {} when a read fails)
_warned = False
RELEASE_AFTER_FAILURES = 3


def _run_in_flight(latest: Any) -> bool:
    """/api/status carries the newest Run row as activity.latest_run (id, status, started_at,
    finished_at); a row still "running" with no finish time is a run in flight."""
    return (
        isinstance(latest, dict)
        and latest.get("status") == "running"
        and not latest.get("finished_at")
    )


def busy_from_status(status: dict[str, Any]) -> bool:
    """Whether /api/status shows work a nap would stall: queued or leased scrape, embed, quick
    screen or full review tasks, a run in flight, or setup work (a model pull or build, the
    Start searching or a resume import request)."""
    if status.get("setup_busy"):
        return True
    act = status.get("activity") or {}
    tasks = act.get("tasks") or {}
    for kind in ("scrape", "embed", "t1", "t2"):
        row = tasks.get(kind) or {}
        if int(row.get("pending", 0) or 0) + int(row.get("leased", 0) or 0) > 0:
            return True
    return _run_in_flight(act.get("latest_run"))


def _process_info(platform: str) -> Any:
    if platform != "darwin":
        return None
    global _warned
    foundation = sys.modules.get("Foundation")  # imported by pywebview's cocoa module
    if foundation is None:
        if not _warned:
            _warned = True
            log.warning("app_nap_unavailable", reason="Foundation is not loaded")
        return None
    return foundation.NSProcessInfo.processInfo()


def sync(busy: bool, *, platform: str | None = None, info: Any = None) -> bool:
    """Hold the activity while busy, release it when idle. Returns whether one is held."""
    global _token
    plat = platform if platform is not None else sys.platform
    if busy and _token is None:
        info = info if info is not None else _process_info(plat)
        if info is None:
            return False
        _token = info.beginActivityWithOptions_reason_(_ALLOW_SLEEP, _REASON)
        log.info("app_nap_hold")
    elif not busy and _token is not None:
        info = info if info is not None else _process_info(plat)
        if info is not None:
            info.endActivity_(_token)
        _token = None
        log.info("app_nap_release")
    # The web layer's event_loop_stall line reads this state; it cannot import this module.
    app_activity.set_nap_held(_token is not None)
    return _token is not None


def observe(status: dict[str, Any], *, platform: str | None = None, info: Any = None) -> bool:
    """Apply one /api/status read. A failed read reaches here as {} (a real payload is never
    empty), and keeps the last state until RELEASE_AFTER_FAILURES in a row; any real payload,
    idle included, decides at once."""
    global _failures
    if not status:
        _failures += 1
        if _failures < RELEASE_AFTER_FAILURES:
            return _token is not None
        return sync(False, platform=platform, info=info)
    _failures = 0
    return sync(busy_from_status(status), platform=platform, info=info)
