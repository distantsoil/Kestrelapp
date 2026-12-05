"""Requests in flight that the desktop shell keeps out of App Nap (issue #303).

A hold is counted only while its request runs and lapses after CAP_S, so a hung request never
pins the process awake for good."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator

CAP_S = 30 * 60
_holds: dict[int, float] = {}
_next = 0


def _now() -> float:
    return time.monotonic()


@contextlib.contextmanager
def hold() -> Iterator[None]:
    global _next
    _next += 1
    key = _next
    _holds[key] = _now()
    try:
        yield
    finally:
        _holds.pop(key, None)


def active() -> bool:
    now = _now()
    return any(now - started < CAP_S for started in _holds.values())
