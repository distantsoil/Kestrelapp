"""Whether the desktop shell holds a macOS activity that keeps Kestrel out of App Nap (#303), and
the Mac sleeps the stall monitor measured.

The shell records the nap state here, and the web layer's event_loop_stall line reads it. The
layer contract forbids web and desktop from importing each other, so this small service module is
the one place both sides can see. It holds a flag and a short list of (woke at, seconds asleep),
no decision and no person's data."""

from __future__ import annotations

from datetime import datetime

_held = False

# The sleeps the stall monitor measured, oldest first: (when the Mac woke, seconds asleep). Kept in
# memory only: Today's note is about this process's runs, and a restart starts a new run anyway.
_sleeps: list[tuple[datetime, float]] = []
_SLEEPS_KEPT = 50


def set_nap_held(value: bool) -> None:
    global _held
    _held = bool(value)


def nap_held() -> bool:
    return _held


def note_sleep(seconds: float, woke_at: datetime) -> None:
    """Record one measured sleep. woke_at is timezone-aware."""
    _sleeps.append((woke_at, float(seconds)))
    del _sleeps[:-_SLEEPS_KEPT]


def slept_between(start: datetime, end: datetime | None) -> float:
    """Seconds asleep over the sleeps that woke at or after `start` and, when `end` is given, at
    or before it."""
    return sum(s for woke, s in _sleeps if woke >= start and (end is None or woke <= end))


def clear_sleeps() -> None:
    _sleeps.clear()
