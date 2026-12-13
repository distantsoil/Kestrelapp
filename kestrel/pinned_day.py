"""The one reading of today a caller pins for the duration of a block (issue #299).

Inside `pinned_today(on)`, code that asks `pinned_day()` gets `on` instead of reading the clock,
so one ranking or one action does not mix two days across midnight. Unset, `pinned_day()` is None
and every reader falls back to its own reading of today. It sits among the util modules so the
date formatter (util) and the rules and services above it can all read it; kestrel.rules.helpers
re-exports these names."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date

_PINNED_TODAY: ContextVar[date | None] = ContextVar("rules_pinned_today", default=None)


@contextmanager
def pinned_today(on: date) -> Iterator[None]:
    """Inside the block, age_days counts from `on` (this task and what it awaits only)."""
    token = _PINNED_TODAY.set(on)
    try:
        yield
    finally:
        _PINNED_TODAY.reset(token)


def pinned_day() -> date | None:
    """The day a caller pinned with pinned_today, or None when none is pinned."""
    return _PINNED_TODAY.get()
