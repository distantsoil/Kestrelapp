"""One owner for a restore or a reset (#163 A1, D-QUEUE-15402).

Only `maintenance.begin` closes the hold and only `_run`'s `finally` reopens it. The request owns
nothing after `begin`. Nothing in Kestrel cancels `_run`. The one exception to the reopen: a `_run`
cancelled before its first step (the loop closing) never reaches its `finally`, so its task's done
callback `_reopen_if_never_ran` reopens the hold instead (#163 A4, review note on A1).

A quit (#163 A4, design 3a): the lifespan's first shutdown step awaits `on_shutdown()`. It refuses
every later `begin`, wakes an operation still waiting for the loops (which then refuses with
nothing changed), and waits for one in its unit at most MAINTENANCE_QUIT_WAIT_S.

"The hold closed" means `closed()` is True: `kestrel.web.app.is_paused()` and
`maintenance_held()` read it, so the worker, the lane and the scheduler stay idle while an
operation owns maintenance, whatever the tray's Resume does meanwhile. This module sits below the
web layer and imports nothing from it."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import structlog

log = structlog.get_logger(__name__)

# Design 3a, the quit ceiling: 45 (QUIT_JOIN_S) - 0.1 - 1 (GRACEFUL_REQUEST_S) - 3 (RELEASE_WAIT_S)
# - 2 (UNLOAD_WAIT_S) - 5 (room) = 33.9, held by tests/test_maintenance_quit.py.
MAINTENANCE_QUIT_WAIT_S = 33.0


class Busy(Exception):
    """Another restore or reset owns maintenance; `begin` changed nothing."""


class Op:
    """One admitted restore or reset. `finished` resolves in `_run`'s `finally`, after the reopen;
    `scratch` is a folder the operation owns and `_run` removes after the reopen."""

    def __init__(self, kind: str, scratch: Path | None) -> None:
        self.kind = kind
        self.scratch = scratch
        self.in_unit = False  # True once the loops are stopped: the data may be changing
        self.finished: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.task: asyncio.Task[Any]  # set by `begin`, in the same step that admits the op


_owner: Op | None = None
# Strong references to the running `_run` tasks: the event loop keeps only weak ones.
_running: set[asyncio.Task[Any]] = set()
# True from the quit's first shutdown step to the lifespan's end (`end_shutdown`).
_shutting_down = False
# Futures resolved when the quit begins: how a wait for the loops learns of it at once.
_quit_waiters: set[asyncio.Future[None]] = set()


def owner() -> Op | None:
    return _owner


def closed() -> bool:
    """True exactly while an operation owns maintenance."""
    return _owner is not None


def shutting_down() -> bool:
    """True once the app's quit reached its first shutdown step (`on_shutdown`)."""
    return _shutting_down


def quit_begun() -> asyncio.Future[None]:
    """A future that resolves when the quit begins (at once if it has). The caller cancels it
    when done; it is the caller's own, so the cancel touches nothing else."""
    fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    if _shutting_down:
        fut.set_result(None)
    else:
        _quit_waiters.add(fut)
        fut.add_done_callback(_quit_waiters.discard)
    return fut


async def on_shutdown(limit_s: float = MAINTENANCE_QUIT_WAIT_S) -> bool:
    """The quit's first shutdown step (design 3a). Refuses every later `begin`, wakes an
    operation still waiting for the loops, and waits for the owner's outcome at most `limit_s`
    with `asyncio.wait`, which never cancels it. True when no operation is left running (none
    was, or it finished); False when its unit was still running at the bound. No database,
    config or network read."""
    global _shutting_down
    _shutting_down = True
    for fut in list(_quit_waiters):
        if not fut.done():
            fut.set_result(None)
    op = _owner
    if op is None:
        return True
    done, _pending = await asyncio.wait({op.finished}, timeout=max(0.0, limit_s))
    if not done:
        log.warning("maintenance_unit_unfinished_at_quit", kind=op.kind, waited_s=limit_s)
        return False
    return True


def enter_unit() -> None:
    """The owner's loops are stopped and awaited: from here its unit may change the data."""
    if _owner is not None:
        _owner.in_unit = True


def end_shutdown() -> None:
    """The lifespan's last step: the next app started in this process admits again."""
    global _shutting_down
    _shutting_down = False


def begin(kind: str, body: Callable[[], Awaitable[Any]], *, scratch: Path | None = None) -> Op:
    """Admit one operation, in one synchronous step: refuse with `Busy` (changing nothing) when
    another owns maintenance or the quit has begun; otherwise become the owner (the hold closes)
    and start `_run`."""
    global _owner
    if _owner is not None or _shutting_down:
        raise Busy(kind)
    op = Op(kind, scratch)  # needs the running loop, so it fails before anything is recorded
    _owner = op
    op.task = asyncio.get_running_loop().create_task(_run(op, body), name=f"maintenance-{kind}")
    _running.add(op.task)
    op.task.add_done_callback(_seen)
    op.task.add_done_callback(lambda task: _reopen_if_never_ran(op, task))
    op.finished.add_done_callback(_seen)
    return op


async def _run(op: Op, body: Callable[[], Awaitable[Any]]) -> Any:
    global _owner
    result: Any = None
    error: BaseException | None = None
    try:
        result = await body()
        return result
    except BaseException as exc:  # recorded for `finished`, then raised as it was
        error = exc
        if not isinstance(exc, asyncio.CancelledError):
            log.info("maintenance_op_raised", kind=op.kind, error_type=type(exc).__name__)
        elif op.in_unit:
            # Nothing in Kestrel cancels `_run`, so this is process teardown: a forced second
            # Ctrl+C (design 3a SD3b) or the end of asyncio.run. The copy made before the restore
            # and the reset's backup are the recovery (design 6 F16).
            log.warning("maintenance_unit_unfinished_at_quit", kind=op.kind, forced=True)
        raise
    finally:
        # No await before these: the hold reopens and `finished` resolves in the same step.
        _owner = None
        if not op.finished.done():
            if error is None:
                op.finished.set_result(result)
            elif isinstance(error, asyncio.CancelledError):
                op.finished.cancel()
            else:
                op.finished.set_exception(error)
        try:
            if op.scratch is not None:
                # One call, never retried, so the quit budget can count it (A4).
                try:
                    await asyncio.to_thread(shutil.rmtree, op.scratch, ignore_errors=True)
                except Exception:  # noqa: BLE001 - a scratch folder left behind is only logged
                    log.warning("maintenance_scratch_left", kind=op.kind)
        finally:
            _running.discard(op.task)


def _reopen_if_never_ran(op: Op, task: asyncio.Task[Any]) -> None:
    """A `_run` cancelled before its first step never ran its `finally`: reopen the hold and
    resolve `finished` here (review note on A1). Synchronous, so nothing lands in between; a
    `_run` that did run has already cleared the owner, and then this changes nothing."""
    global _owner
    if _owner is op:
        _owner = None
        if not op.finished.done():
            op.finished.cancel()
        _running.discard(task)


def _seen(fut: asyncio.Future[Any]) -> None:
    """Mark an outcome as retrieved, so a request that went away (or a `finished` nobody awaits
    yet) leaves no "exception was never retrieved" warning; `_run` logged it already."""
    if not fut.cancelled():
        fut.exception()
