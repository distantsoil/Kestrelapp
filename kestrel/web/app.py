"""The FastAPI application (SPEC-INTERFACES 1.1, 2, 3). build_app() mounts the vendored static
assets, the page routes, and the /api routes, and — unless disabled — starts the pipeline worker
from the lifespan so it lives on uvicorn's single event loop (a second loop gives cross-loop
aiosqlite errors that look like corruption). The worker is optional so tests can drive the UI
without a live model."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import re
import sys
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware

from kestrel import paths
from kestrel.services import app_activity, maintenance
from kestrel.web.auth import (
    OwnAddresses,
    auth_response,
    current_key,
    host_name,
    install_lan_auth,
    key_is_valid,
)
from kestrel.web.errors import DB_BUSY_MESSAGE, code_headers, json_error, route_of
from kestrel.web.routes_api import router as api_router
from kestrel.web.routes_learning import router as learning_router
from kestrel.web.routes_pages import router as pages_router
from kestrel.web.routes_quick import router as quick_router

if TYPE_CHECKING:
    from kestrel.pipeline import runlog

log = structlog.get_logger()

# Per-page routers (SPEC-INTERFACES 2.1). Each page owns one module so the Phase 13 fan-out builds
# them independently; they are all included here.
_PAGE_MODULES = (
    # "setup" is first: it serves GET / ahead of the dashboard so a fresh install (no completed
    # onboarding, no profile.yml, no stored llm.mode) is sent to /onboarding and an unfinished
    # one gets the dashboard plus a "Finish setup" banner (D-UI-30).
    "setup", "onboarding",
    "dashboard", "chrome", "documents", "profile", "pursuits", "renders", "orgs", "stories",
    "prep", "mock", "offers", "sources_ui", "sources", "settings", "analytics", "bench", "about",
    "escalate", "runs_page", "runs_detail", "needs_try", "models",
    "backup", "applied", "rescore", "updates", "announcements", "pipeline", "role",
    "role_corrections", "settings_prefs", "settings_roles", "settings_learn", "settings_data",
    "settings_computer", "settings_privacy", "settings_extension", "work_search_log",
    "extension_api", "ollama_env", "phone", "proof_points", "tailored_resume",
)

# Worker pause is a process-wide flag the tray toggles via /api/worker/pause|resume. A paused
# worker idles instead of draining, so a long run can be halted without killing the app.
_paused = asyncio.Event()


# Set while no worker cycle is running. reset_in_app pauses the worker, then waits on this so
# no cycle is writing while the tables are emptied (review finding 7). #163 A3: the cycle's span
# runs to its housekeeping, so it covers everything the loop writes before it parks.
_cycle_idle = asyncio.Event()
_cycle_idle.set()
# #163 A3: the same for the online lane, set while no lane pass is running.
_lane_idle = asyncio.Event()
_lane_idle.set()


# The run the worker loop holds right now (an open cycle, or one a pause cut it short on).
# Resume reads it to put a stopped run back to running (D-UI-234); the loop alone writes it.
_held_cycle: dict[str, runlog.CycleRun | None] = {"cycle": None}


# D-QUEUE-22: the cycle that may have a Run row open and not finished yet (set when the cycle is
# made, before its row is written; unlike _held_cycle, cleared only once the row's own close has
# returned), and the rows of cycles a cancel cut off, as (run id or None, start time). The start
# time is known before the row is written, so a cancel that lands after the row's INSERT commits
# but before its id comes back still finds it. The loop's exit only moves one to the other, with
# no database work; the stop's bounded release step closes them.
_open_cycle: dict[str, runlog.CycleRun | None] = {"cycle": None}
_cut_off_runs: list[tuple[int | None, str]] = []


def _note_cut_off_cycle() -> None:
    """The worker loop has ended: remember the row of the cycle it was in, if any. Synchronous,
    no database work (the session close would wait behind SQLite's busy timeout, past the stop's
    cancel wait, and a restore would be refused after the loops stopped: D-QUEUE-20)."""
    cycle, _open_cycle["cycle"] = _open_cycle["cycle"], None
    if cycle is not None:
        _cut_off_runs.append((cycle.run_id, cycle.started_at))


async def _close_cut_off_runs(sm: Any) -> int:
    """Close every row a cut-off cycle left running (D-QUEUE-22); a row that fails stays for the
    next start's sweep. Returns how many were closed."""
    from kestrel.pipeline import runlog

    closed = 0
    while _cut_off_runs:
        run_id, started_at = _cut_off_runs.pop(0)
        try:
            closed += await runlog.close_cut_off_run(sm, run_id, started_at)
        except Exception as exc:  # noqa: BLE001 - the next start's sweep closes it instead
            log.warning("cut_off_run_close_failed", run=run_id, error_type=type(exc).__name__)
    return closed


def held_run_id() -> int | None:
    cycle = _held_cycle["cycle"]
    return cycle.run_id if cycle is not None else None


async def wait_for_idle_cycle(timeout: float) -> bool:
    """True once the worker loop and the online lane are both parked between units (no cycle and
    no lane pass running), False if either is still running after `timeout`, or once the app's
    quit has begun (#163 A3, design 3 step 3). Under a hold neither starts again, so once both
    are idle they stay idle. A quit ends the wait at once (#163 A4, design 3a)."""
    waits = {asyncio.ensure_future(e.wait()) for e in (_cycle_idle, _lane_idle) if not e.is_set()}
    try:
        pending = await _wait_unless_quit(waits, timeout)
    finally:
        for w in waits:
            w.cancel()  # our own waiters on the two events, nothing else
    return not pending and _cycle_idle.is_set() and _lane_idle.is_set() and not app_stopping()


async def _wait_unless_quit(
    aws: Iterable[asyncio.Future[Any]], limit_s: float
) -> set[asyncio.Future[Any]]:
    """Wait for every one of `aws` at most `limit_s`, ending at once when the quit begins.
    Returns those still pending. Never cancels them (asyncio.wait, not wait_for)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, limit_s)
    pending = set(aws)
    quit_begun = maintenance.quit_begun()
    try:
        while pending and not quit_begun.done():
            left = deadline - loop.time()
            if left <= 0:
                break
            done, _rest = await asyncio.wait(
                pending | {quit_begun}, timeout=left, return_when=asyncio.FIRST_COMPLETED
            )
            pending -= done
    finally:
        quit_begun.cancel()  # the coordinator's waiter made for this call only
    return pending


def is_paused() -> bool:
    """Paused by the operator (the tray) OR held by a maintenance operation (restore, reset)."""
    return _paused.is_set() or maintenance.closed()


def user_paused() -> bool:
    """Paused by the operator (the tray, or Stop on Runs), whatever any maintenance hold does."""
    return _paused.is_set()


def maintenance_held() -> bool:
    """Held by a maintenance operation (a restore or a reset), which ends on its own."""
    return maintenance.closed()


def set_paused(paused: bool) -> None:
    """The operator's pause switch. It cannot reopen a restore's or reset's hold: only
    `maintenance._run`'s `finally` does (#163 A1), so a tray Resume pressed in the middle of a
    restore cannot let the worker write into data being replaced."""
    _paused.set() if paused else _paused.clear()


def app_stopping() -> bool:
    """True once the app's quit has begun. A restore or reset is then refused at `begin`, and one
    already admitted stops before its first destructive step with nothing changed (#163 A1).
    The quit's first shutdown step (`maintenance.on_shutdown`, #163 A4) counts as begun."""
    stop = _work_loops["app_stop"]
    return (isinstance(stop, asyncio.Event) and stop.is_set()) or maintenance.shutting_down()


# How long a background loop waits before retrying its own SETUP after a failure. Module-level so a
# test can shorten it; the cycle-level idle waits below are separate and unchanged.
_SETUP_RETRY_SECONDS = 5.0


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    """Sleep until `stop` is set or `seconds` pass, whichever is first."""
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


# Reranker drift (SPEC-MODULES 5.4) is checked at most this often while no Tier 1 work ran.
_DRIFT_INTERVAL_S = 900.0
_drift_last: dict[str, float] = {"at": 0.0}


def _drift_due(now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    if now - _drift_last["at"] < _DRIFT_INTERVAL_S:
        return False
    _drift_last["at"] = now
    return True


# The UI, the worker, the scheduler and every DB session share uvicorn's one event loop, so any
# synchronous work on it is a frozen click. This monitor names the stall in the log (D-UI-10):
# a tick that lands later than its due time by more than the threshold is logged with the
# measured delay, so "the app froze for a moment" can be matched to what the worker was doing.
_STALL_TICK_S = 0.5
_STALL_LOG_THRESHOLD_S = 0.25
# A request slower than this is logged with its path (the middleware in build_app).
_SLOW_REQUEST_MS = 400
# Requests that are real setup work: the shell holds its App Nap activity while they run.
_SETUP_WORK_PATHS = frozenset({
    "/onboarding/searches/start", "/api/documents/import/read", "/api/documents/import",
})
# On macOS the loop clock (time.monotonic) is the uptime clock and stops while the computer
# sleeps, while CLOCK_MONOTONIC keeps counting (Darwin clock_gettime(2)). The gap between them
# over one tick is the time the computer spent asleep. Other platforms have no second clock to
# compare, so the field is left out there (item 125, issue #303).
# A shorter sleep is not worth a note on Today (#303).
_SLEEP_NOTE_MIN_S = 60.0
_SLEEP_CLOCK = getattr(time, "CLOCK_MONOTONIC", None) if sys.platform == "darwin" else None


def _sleep_total() -> float | None:
    """Seconds of the sleeping clock, or None where the platform has none."""
    if _SLEEP_CLOCK is None or sys.platform != "darwin":
        return None
    try:
        return time.clock_gettime(_SLEEP_CLOCK)
    except (OSError, ValueError):  # a platform without the clock: log without the field
        return None


async def _stall_monitor(stop: asyncio.Event, *, tick: float = _STALL_TICK_S) -> None:
    loop = asyncio.get_running_loop()
    prev_mono, prev_wall = loop.time(), time.time()
    prev_sleep = _sleep_total()
    while not stop.is_set():
        due = prev_mono + tick
        wall_due = prev_wall + tick
        await asyncio.sleep(tick)
        now_mono, now_wall = loop.time(), time.time()
        now_sleep = _sleep_total()
        late = now_mono - due
        wall_late = now_wall - wall_due
        if late > _STALL_LOG_THRESHOLD_S or wall_late > _STALL_LOG_THRESHOLD_S:
            # stalled_ms is the loop clock's delay and wall_ms the wall clock's: they agree for
            # a blocked call and differ for a slept computer. slept_ms names the sleep itself,
            # and nap_held says whether the shell already kept App Nap off (issue #303).
            fields: dict[str, object] = {
                "stalled_ms": max(0, int(late * 1000)),
                "wall_ms": max(0, int(wall_late * 1000)),
                "nap_held": app_activity.nap_held(),
            }
            if now_sleep is not None and prev_sleep is not None:
                slept = now_sleep - prev_sleep - (now_mono - prev_mono)
                fields["slept_ms"] = max(0, int(slept * 1000))
                if slept >= _SLEEP_NOTE_MIN_S:  # Today says the run paused while the Mac slept
                    app_activity.note_sleep(slept, datetime.fromtimestamp(now_wall, UTC))
            log.warning("event_loop_stall", **fields)
        prev_mono, prev_wall, prev_sleep = now_mono, now_wall, now_sleep


def _log_task_failure(task: asyncio.Task) -> None:
    """Done callback for the lifespan's background tasks. A task that dies with an exception is
    otherwise reported only as "Task exception was never retrieved" at garbage collection, long
    after the worker has silently stopped advancing the pipeline for the life of the process."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error(
            "background_task_died",
            task=task.get_name(),
            error=str(exc),
            kind=type(exc).__name__,
        )


# Liveness rechecks (SPEC-MODULES 5.6) run on a cadence of days per item; the serve loop only needs
# to ASK once an hour, and the query itself decides what is due. Module-level so a restart asks
# again promptly rather than waiting an hour.
_LIVENESS_EVERY_S = 3600.0
_liveness_state: dict[str, float | None] = {"last": None}  # None = never asked this process


async def _maybe_run_liveness(sm, settings, cycle) -> dict | None:
    """Run one liveness pass if an hour has gone by. Never raises: liveness is a nicety layered on
    the pipeline and a bad network must not stop scoring."""
    import time

    from kestrel.ingest.http import HttpClient

    now = time.monotonic()
    last = _liveness_state["last"]
    if last is not None and now - last < _LIVENESS_EVERY_S:
        return None
    _liveness_state["last"] = now
    ing = settings.ingest
    try:
        async with HttpClient(
            user_agent=ing.user_agent,
            default_rate_per_sec=ing.default_rate_per_sec,
            timeout=ing.request_timeout_s,
            respect_robots=ing.respect_robots,
        ) as http:
            counts = await cycle(sm, settings, http)
        if counts.get("due"):
            log.info("liveness_cycle", **counts)
        return counts
    except Exception as exc:  # never let liveness take the worker down
        log.warning("liveness_cycle_error", error=str(exc))
        return None


# The mode ("local" or "hosted") the serve loop resolved for its current or latest cycle, for the
# status strip and /api/status. None until the first cycle of this process.
_run_mode: dict[str, str | None] = {"mode": None}

# The settings the cycle in flight was confirmed on (#103), and the last change already announced
# for it. Empty between runs. A run keeps these until it ends; a change made meanwhile applies to
# the next run, and the rail and run card keep showing what this run is really using.
_run_confirmed: dict[str, Any] = {
    "settings": None, "announced": "", "online_approval": None,
    # Whether the run follows the stored choice, and the stored settings it switched to when
    # online models were turned on mid-run (#240, D-PRIV-942).
    "follows_stored": False, "switched": None,
}


def confirmed_run_settings() -> Any:
    """The Settings the run in flight started with, or None when no run is working."""
    return _run_confirmed["settings"]


def shown_run_settings() -> Any:
    """The Settings the run in flight is using now, for what the pages show: the stored ones it
    switched to when online was turned on mid-run (#240), else the ones it started with; None
    when no run is working. Decisions about holds keep reading confirmed_run_settings."""
    if _run_confirmed["settings"] is None:
        return None
    return _run_confirmed["switched"] or _run_confirmed["settings"]


def run_follows_stored() -> bool:
    """Whether the run in flight follows the stored choice (no one-run mode was asked for)."""
    return bool(_run_confirmed["settings"] is not None and _run_confirmed["follows_stored"])


def run_follows_stored_choice(request: Any) -> bool:
    """Whether the run a cycle takes up (`request`: take_run_request's answer) follows the stored
    choice, so online turned on mid-run reaches it at the next role (#240). Only when no mode was
    named: nothing queued (the scheduled run), or Run now on the stored choice (marked
    FOLLOWS_STORED_KEY). A named one-run mode, This run only: local included, never does, and
    neither does a queued row without the mark (Codex round 1)."""
    from kestrel.services.setting_overrides import FOLLOWS_STORED_KEY

    if not isinstance(request, dict) or not request.get("mode"):
        return True
    return request.get(FOLLOWS_STORED_KEY) is True


def _note_switch(settings: Any) -> None:
    """The worker's on_switch: the run switched to the stored online settings, or back (None)."""
    _run_confirmed["switched"] = settings
    _run_confirmed["announced"] = ""


def _hold_run(settings: Any, online_approval: Any = None, follows_stored: bool = False) -> None:
    _run_confirmed["settings"] = settings
    _run_confirmed["announced"] = ""
    _run_confirmed["online_approval"] = online_approval
    _run_confirmed["follows_stored"] = follows_stored
    _run_confirmed["switched"] = None


def _hold_if_free(settings: Any, online_approval: Any = None, follows_stored: bool = False) -> None:
    """Hold a run's settings unless a run already holds its own (a carried run keeps them)."""
    if _run_confirmed["settings"] is None:
        _hold_run(settings, online_approval, follows_stored)


def _release_run() -> None:
    _run_confirmed["settings"] = None
    _run_confirmed["announced"] = ""
    _run_confirmed["online_approval"] = None
    _run_confirmed["follows_stored"] = False
    _run_confirmed["switched"] = None


release_confirmed_run = _release_run  # the Stop button ends the run's hold on its settings


async def _rebuild_generated_sources() -> None:
    """Bring the profile-generated searches in line at every start (review finding 9): an install
    that predates a change to what is generated (D-SRC-6's neutral SEC watch) would otherwise
    keep the old row until the next profile save. Idempotent (no change, no write); each row
    keeps its own on or off. A failure is logged and never blocks startup."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.ingest.generated import rebuild_generated_sources
    from kestrel.services.profile_edit import profile_path

    try:
        if not profile_path().is_file():
            return  # no profile of the operator's yet: nothing generated to bring in line
        async with get_sessionmaker()() as s:
            result = await rebuild_generated_sources(s)
            await s.commit()
    except Exception as exc:  # an unreadable profile must not stop the app from starting
        log.warning("generated_sources_startup_rebuild_failed",
                    error=f"{type(exc).__name__}: {exc}")
        return
    if result.changed:
        log.info("generated_sources_startup_rebuild", created=len(result.created),
                 updated=len(result.updated), removed=len(result.removed))


async def _seed_shipped_sources() -> None:
    """Put the shipped sources.yml into the source table at every start (D-SRC-1). Matched by
    name and never overwriting a row, so the operator's edits survive; shipped sources are
    disabled, so nothing scrapes until the operator turns one on. Until 0.3.0 only the CLI did
    this, and a packaged install opened Sources to an empty table. First, the example sources
    retired in D-SRC-3 are deleted where the operator never enabled, edited or ran them."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.ingest.sources import (
        retire_example_sources,
        retire_linkedin_sources,
        sync_sources,
    )

    try:
        async with get_sessionmaker()() as s:
            retired = await retire_example_sources(s)
            unlinked = await retire_linkedin_sources(s)  # D-SRC-5
            await s.commit()
            created = await sync_sources(s)
    except Exception as exc:  # a bad sources.yml must not stop the app from starting
        log.warning("shipped_sources_seed_failed", error=f"{type(exc).__name__}: {exc}")
        return
    if retired:
        log.info("example_sources_retired", deleted=retired)
    if unlinked:
        log.info("linkedin_sources_retired", sources=unlinked)
    if created:
        log.info("shipped_sources_seeded", created=created)


async def _seed_shipped_layouts() -> None:
    """Put the eight shipped document layouts into the doc_layout table at every start
    (D-UI-22). Until 0.3.0 only `kestrel seed` did this, so a packaged install rendered with no
    layout at all and the review said "executive is not in the catalog"."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.docs.seed import _ensure_layouts

    try:
        async with get_sessionmaker()() as s:
            await _ensure_layouts(s)
            await s.commit()
    except Exception as exc:  # never a failed start
        log.warning("shipped_layouts_seed_failed", error=f"{type(exc).__name__}: {exc}")


async def _ensure_install_id() -> None:
    """Write the install ID when there is none (D-INST-1). A database that cannot answer yet
    leaves it to the first page that reads it; never a failed start."""
    import sqlite3

    from sqlalchemy.exc import SQLAlchemyError

    from kestrel.db.engine import get_sessionmaker
    from kestrel.services import install_id

    try:
        async with get_sessionmaker()() as s:
            await install_id.ensure(s)
            await s.commit()
    except (SQLAlchemyError, sqlite3.Error, OSError) as exc:
        log.warning("install_id_start_failed", error_type=type(exc).__name__)


async def _clear_left_pdfs() -> None:
    """Remove the PDFs that could not go when their document was saved or deleted (D-DOC-39788)."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.docs.stored_pdf import clear_at_start

    async with get_sessionmaker()() as s:
        await clear_at_start(s)


async def _load_enabled_tracks() -> None:
    """Warm the enabled-tracks cache the templates read (D-UI-26)."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services.tracks import keep_existing_choice, load_enabled

    try:
        async with get_sessionmaker()() as s:
            if await keep_existing_choice(s):
                await s.commit()
            await load_enabled(s)
    except Exception as exc:  # the default (employment only) stands
        log.warning("enabled_tracks_load_failed", error=f"{type(exc).__name__}: {exc}")


async def _apply_keep_awake() -> None:
    """Honor the stored keep-awake choice from the loop thread (D-RUNS-2), which is the thread
    that must hold the state. A failure is logged inside apply(); never a startup error."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services import keep_awake

    try:
        async with get_sessionmaker()() as s:
            await keep_awake.apply_stored(s)
    except Exception as exc:  # the setting table is not worth a failed start
        log.warning("keep_awake_startup_failed", error=f"{type(exc).__name__}: {exc}")


async def _setup_models_loop(stop: asyncio.Event) -> None:
    """Model downloads and builds the Setup buttons queue (release round R1): task rows run
    through Ollama's HTTP API on this loop, beside the pipeline worker so a long download never
    holds up scoring and a long scoring cycle never holds up a download."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services import model_tasks
    from kestrel.services.setting_overrides import load_settings_with_db

    sm = get_sessionmaker()

    async def native_url() -> str:
        async with sm() as s:
            return (await load_settings_with_db(s)).llm.ollama_native_url

    await model_tasks.run_loop(stop, sm, native_url)


def current_run_mode() -> str | None:
    return _run_mode["mode"]


# Retention (services/prune.py) is asked about at most this often; the pass itself runs at most
# once a day, by the stamp it keeps in the database.
_HOUSEKEEPING_ASK_S = 3600.0
_housekeeping_asked: dict[str, float] = {"at": float("-inf")}


async def _housekeeping(sm: Any, stop: asyncio.Event) -> None:
    """Prune old finished work when a day has passed (D-PERF-3). Off the hot path: only from an
    idle worker cycle with no run open, in short transactions that yield to the loop, and never
    able to stop the loop (the next idle cycle asks again after an hour)."""
    now = time.monotonic()
    if now - _housekeeping_asked["at"] < _HOUSEKEEPING_ASK_S:
        return
    _housekeeping_asked["at"] = now
    try:
        from kestrel.services.prune import prune_if_due

        await prune_if_due(sm, stop=stop, halted=is_paused)  # between batches (#163 A3b)
    except Exception as exc:  # noqa: BLE001 - retention is never worth a crashed loop
        log.warning("prune_error", error=str(exc))


async def _worker_task(stop: asyncio.Event) -> None:
    """The worker loop as the app runs it: `_worker_loop`, and the hold on a run's confirmed
    settings released however it ends (D-QUEUE-10). A restore, a reset or a quit cancels a cycle
    in the middle; the cycle's own release is then skipped, and the online lane's `release_holds`
    (which reads `confirmed_run_settings()`) used the dead run's settings until the next cycle."""
    try:
        await _worker_loop(stop)
    finally:
        _held_cycle["cycle"] = None
        _release_run()
        _note_cut_off_cycle()  # closed by the stop's release step, never awaited here


async def _worker_loop(stop: asyncio.Event) -> None:
    """Continuously advance the pipeline on uvicorn's loop: sweep new opportunities through Tier 0,
    then drain Tier 1 fully, then Tier 2 fully (never interleaving the two models), then idle until
    there is more to do. Every unit of work is a task row, so this is resumable across restarts.

    Each cycle resolves its settings fresh: the stored `llm.mode` decides the tier set, unless
    "Run now" queued a one-shot mode (setting_overrides.take_run_mode), which this cycle consumes
    and the next one does not see."""
    import httpx

    from kestrel.bench.check import drain_checks
    from kestrel.config import HostedModeError, get_settings
    from kestrel.db.engine import get_sessionmaker
    from kestrel.intelligence.liveness import run_liveness_cycle
    from kestrel.interview.question_task import drain_interview_questions
    from kestrel.interview.story_task import drain_story_builds
    from kestrel.learning.reranker import check_drift
    from kestrel.learning.training import run_cycle as train_sorting_models
    from kestrel.llm.client import LLMClient
    from kestrel.llm.consent import tier_goes_online
    from kestrel.pipeline import prescore, recheck, runlog
    from kestrel.pipeline.tier0 import run_tier0_batch
    from kestrel.pipeline.tier1 import handle_t1
    from kestrel.pipeline.tier2 import handle_t2
    from kestrel.pipeline.worker import (
        TierStats,
        Worker,
        begin_engine_cycle,
        end_engine_cycle,
        held_types,
    )
    from kestrel.queue.queue import deferred_count, release_holds
    from kestrel.research.jobs import drain as drain_research
    from kestrel.research.org_summary import drain_org_summaries, request_weekly
    from kestrel.services.setting_overrides import load_settings_with_db, take_run_request
    from kestrel.services.title_suggest import drain_title_suggestions, maybe_request

    sm = get_sessionmaker()

    def halted() -> bool:
        # The one check every drain makes before each claim (#163 A3b, design 5a): stop, the
        # tray's pause, or a restore's or reset's hold. The unit running when it turns true ends
        # in its normal way; only the next claim is skipped.
        return stop.is_set() or is_paused()

    async with httpx.AsyncClient() as http, httpx.AsyncClient(trust_env=False) as http_local:
        # Setup is retried, not done once. It reads settings and touches the database (reclaim),
        # and a locked file or a bad settings.yml at launch used to raise here, outside any
        # try, which killed the loop silently for the life of the process: the app looked up and
        # nothing was ever evaluated again until a restart.
        worker: Worker | None = None
        # A cycle a pause cut short keeps its Run row open through the pause and the next cycle
        # carries on in it (review finding 2), so the run's counts never drop on resume.
        carried: runlog.CycleRun | None = None
        prev_start = 0.0  # for the #154 cycle-interval measurement
        while not stop.is_set():
            if worker is None:
                try:
                    client = LLMClient(get_settings(), http=http, http_local=http_local)
                    candidate = Worker(sm, client, get_settings(), stop=stop, paused=is_paused)
                    candidate.on_switch = _note_switch
                    await candidate.reclaim()
                    # A run this app left open when it was killed is closed, not left "running"
                    # forever on Today and the Runs page (hard rule 5).
                    await runlog.close_orphaned_runs(sm)
                    worker = candidate
                except Exception as exc:  # retry until it comes up; never die at startup
                    log.warning("serve_worker_setup_error", error=str(exc))
                    await _wait(stop, _SETUP_RETRY_SECONDS)
                    continue
            cycle: runlog.CycleRun | None = None
            idle = False
            try:
                if is_paused():  # the tray paused the worker, or a restore/reset holds it
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=2.0)
                    continue
                _cycle_idle.clear()
                # Re-read settings each cycle from the setting-table layer so an accepted weight
                # calibration (or any UI setting change) takes effect with no restart. A queued
                # one-shot mode is consumed here, by exactly one cycle; one that can no longer
                # run (the acknowledgement or an assignment went away since it was queued) is
                # logged and the stored mode is used instead.
                # A run a pause carried over keeps the settings it was confirmed on until it
                # ends, as the change notice says (0.7.6 review): no settings are re-read and no
                # queued one-shot request is consumed for it (that request waits for the next
                # run).
                held = confirmed_run_settings() if carried is not None else None
                if held is not None:
                    settings, approval = held, _run_confirmed["online_approval"]
                    follows = bool(_run_confirmed["follows_stored"])
                else:
                    async with sm() as s:
                        request = await take_run_request(s)
                        requested = request.get("mode")
                        # Only a run on the stored choice picks up online turned on mid-run;
                        # a one-run mode the person named stays as asked (#240).
                        follows = run_follows_stored_choice(request)
                        try:
                            if follows and requested == "local":
                                # Keep the stored fallback reason for an implicit Local run.
                                settings = await load_settings_with_db(s)
                                if settings.llm.mode != "local":
                                    # Start on the queued mode even if stored approval returned.
                                    settings = await load_settings_with_db(s, mode="local")
                            else:
                                settings = await load_settings_with_db(s, mode=requested)
                        except HostedModeError as exc:
                            log.warning("run_mode_unavailable", requested=requested,
                                        reason=str(exc))
                            settings = await load_settings_with_db(s)
                    approval = request.get("online_approval")
                worker.apply_settings(settings, online_approval=approval, follows_stored=follows)
                _run_mode["mode"] = settings.llm.mode
                # The hold's owner runs once per cycle, before anything leases (D-QUEUE-3):
                # release the tasks whose hold ended, so a released task is claimed exactly
                # once. Still-held tasks keep their mark, and the queue no longer leases them
                # (#154), so they cost nothing for as long as the hold lasts.
                await release_holds(sm, settings)
                # Every cycle, not only at startup (D-WORKER-7): scoring leases a gone worker
                # left behind go back to the queue, dead scoring tasks go to Needs another try,
                # and orphans get their one re-queue, all before anything is leased.
                await worker.sweep()
                # One engine answer for the whole cycle (D-WORKER-6 amended, round 4): the work
                # check below and every drain read it, so they never disagree.
                await begin_engine_cycle(settings)
                # A Run row per cycle that has work (D-UI-34), so Today and Runs see what this
                # loop does; an idle cycle writes nothing.
                if carried is None:
                    worker.begin_run()  # a new run: no switch note carries over
                cycle, carried = carried or runlog.CycleRun(sm, mode=settings.llm.mode), None
                _held_cycle["cycle"] = cycle
                _open_cycle["cycle"] = cycle
                # The hold covers the whole cycle from its start: the settings are held the
                # moment its run opens, whether work was waiting at the start or only appears
                # once this cycle's own scrape ran (0.7.6 review). An idle cycle opens no run
                # and holds nothing, so no notice is shown when nothing is working.
                cycle.on_open = functools.partial(_hold_if_free, settings, approval, follows)
                if cycle.run_id is not None:
                    _hold_if_free(settings, approval, follows)
                # Tiers that cannot run now wait without opening a Run row each idle cycle: out
                # of credit (D-LLM-8) or waiting on the local engine, probed again here so the
                # cycle Ollama comes back in opens its Run before scoring (D-WORKER-6 amended).
                skip = tuple(dict.fromkeys(held_types(settings) + await worker.engine_skip_types()))
                if await runlog.has_pipeline_work(sm, skip_types=skip):
                    await cycle.ensure_open()
                # Scheduled scrapes first: the scheduler, tray and MCP only enqueue them, and
                # Tier 0 below is what turns their new postings into pipeline work.
                scr = await worker.drain_scrapes()
                await cycle.record_scrapes(scr)
                # Roles the rules set aside under an older profile get another look (rules
                # only); those that now pass are sent back through the sweep below.
                await recheck.drain(sm, settings=settings, stop=stop, halted=halted)
                await prescore.drain(sm, settings=settings, stop=stop, halted=halted)
                counts = await run_tier0_batch(sm, settings=settings, halted=halted)
                await cycle.record("tier0", counts, did_work=counts.get("seen", 0) > 0)
                emb, t1, t2 = TierStats(), TierStats(), TierStats()
                # Embed first: the Tier 1 reranker gate and Tier 2 few-shot both look up the
                # opportunity's vector and degrade silently without one.
                await worker.drain_embed(emb)
                await cycle.record("embed", runlog.tier_counts(emb), did_work=emb.completed > 0)
                await worker.drain_tier("t1", settings.concurrency.tier1, handle_t1, t1)
                await cycle.record("tier1", runlog.tier_counts(t1), did_work=t1.completed > 0,
                                   roles=t1.roles)
                await worker.drain_tier("t2", settings.concurrency.tier2, handle_t2, t2)
                await cycle.record("tier2", runlog.tier_counts(t2), did_work=t2.completed > 0,
                                   roles=t2.roles)
                # The first run's one automatic story build (D-STORY-700): asked for after the
                # scoring tiers have drained, so it queues behind them and runs in the story
                # drain below, one tier at a time. It never fails the cycle.
                if not is_paused() and not stop.is_set():
                    try:
                        from kestrel.interview.first_run import queue_first_run_stories

                        await queue_first_run_stories(sm, produced_tier2=t2.completed > 0)
                    except Exception as exc:  # noqa: BLE001 - the next cycle asks again
                        log.warning("first_run_stories_error", error_type=type(exc).__name__)
                # What the person asked for comes before background work (D-WORKER-1): stories
                # they asked to build, then the letters they asked to draft, ahead of the
                # background lane and the scheduled jobs. A story build runs in short passes
                # (D-STORY-2), so a long one never holds a search or a letter for more than a
                # pass. Queued, never run on the request thread.
                # A pause mid-cycle (finding 2): each drain above finished its leased task and
                # claimed no more; nothing further starts until the operator resumes.
                if not is_paused():
                    # Online tiers run on the online lane, not here (D-WORKER-2); a local tier
                    # stays in its usual place.
                    if not tier_goes_online(settings, "tier2"):
                        await drain_story_builds(sm, client, settings, stop=stop, halted=halted)
                    # Cover letter and outline drafts (D-UI-239): a draft cut short by a quit or
                    # a crash is leased again here after the restart. An online one whose
                    # confirmed model or destination changed is held, not sent. An online draft
                    # runs on the online lane (D-WORKER-2).
                    if not tier_goes_online(settings, "tier3"):
                        from kestrel.web.pages.role import run_letter_drafts

                        try:  # a letter pass must never take the tiers, training or checks with it
                            await run_letter_drafts(stop=stop, settings=settings)
                        except Exception as exc:  # noqa: BLE001 - isolated; the next cycle retries
                            log.warning("letter_drafts_pass_error", error_type=type(exc).__name__)
                    # Suggested tailored resumes (#242): queued by a Shortlist, held online until
                    # the person confirms. Both steps local: here; either online: the online lane.
                    if not any(tier_goes_online(settings, t) for t in ("docsel", "tier3")):
                        from kestrel.web.pages.tailored_resume import run_queued

                        try:  # isolated like the letters: never takes the cycle with it
                            await run_queued(stop=stop, settings=settings)
                        except Exception as exc:  # noqa: BLE001 - the next cycle retries
                            log.warning("resume_suggest_pass_error", error_type=type(exc).__name__)
                # Idle after every normal tier: free the day's share of roles waiting in the
                # background lane (found company boards); they then drain tier by tier.
                lane_n = await worker.release_lane()
                if lane_n:
                    await worker.drain_tier("t1", settings.concurrency.tier1, handle_t1, t1)
                    await worker.drain_tier("t2", settings.concurrency.tier2, handle_t2, t2)
                    # The lane's roles are this run's too (D-RUN-2): record the tiers again.
                    await cycle.record("tier1", runlog.tier_counts(t1),
                                       did_work=t1.completed > 0, roles=t1.roles)
                    await cycle.record("tier2", runlog.tier_counts(t2),
                                       did_work=t2.completed > 0, roles=t2.roles)
                # A pause mid-cycle (finding 2): each drain above finished its leased task and
                # claimed no more; nothing further starts until the operator resumes.
                if not is_paused():
                    # Likely questions for roles marked Applied (P14): the same Tier 2 model as
                    # the story build, so right after it keeps the tier drained (D-INTERVIEW-1).
                    await drain_interview_questions(sm, client, settings, stop=stop,
                                                    halted=halted)
                    # Suggested target titles (P15): queued after an import, weekly, or after 10
                    # newly applied roles; Tier 2 again, so it stays inside the same drain.
                    await maybe_request(sm)
                    await drain_title_suggestions(sm, client, settings, stop=stop, halted=halted)
                    # Company summaries (P16): Tier 2 again, queued on page open, follow, Refresh.
                    await request_weekly(sm)
                    await drain_org_summaries(sm, client, settings, stop=stop, halted=halted)
                    await drain_research(sm, stop=stop, settings=settings, halted=halted)
                    # Suggested companies on Sources (D-SRC-19): a few public board lookups, a
                    # small number of companies a pass, never beside a model tier. A failure of
                    # one company is recorded on its row and never stops the cycle.
                    from kestrel.services.source_suggestions import (
                        drain_checks as drain_suggestion_checks,
                    )

                    await drain_suggestion_checks(sm, stop=stop, halted=halted)
                    from kestrel.services.follow_up import drain as drain_follow_ups

                    await drain_follow_ups(
                        sm, lambda cfg: LLMClient(cfg, http=http, http_local=http_local),
                        stop=stop, settings=settings, halted=halted)
                    # Model check (D-DRIFT-11): its own drained step, after every tier has
                    # drained and never beside them, so it cannot swap models under the worker.
                    await drain_checks(sm, settings, make_client=lambda s: LLMClient(
                        s, http=http, http_local=http_local),
                                       stop=stop, halted=halted)
                # Drift is a rolling window over the last 50 labels; checking it every idle
                # cycle (5 s) loaded both reranker pickles and every Org and Source row on the
                # UI's event loop for nothing. Once per interval, or after any Tier 1 work.
                # Under a hold it waits like the drains (#163 A3b); is_paused comes first so a
                # held cycle does not use up the interval.
                if not is_paused() and (t1.completed or _drift_due()):
                    for track in ("employment", "consulting"):
                        async with sm() as s:
                            await check_drift(s, track, settings)
                if not is_paused():
                    await _maybe_run_liveness(
                        sm, settings, functools.partial(run_liveness_cycle, halted=halted))
                    await train_sorting_models(sm, stop=stop, halted=halted)
                if is_paused() and cycle.run_id is not None and not stop.is_set():
                    carried = cycle  # paused mid-run: the run stays open until resumed
                else:
                    _held_cycle["cycle"] = None
                    _release_run()
                    ran = cycle.run_id is not None
                    await cycle.finish("stopping" if stop.is_set() else "done",
                                       notes=worker.run_note)
                    _open_cycle["cycle"] = None
                    if ran and not stop.is_set():
                        # D-VRAM-3: a finished run frees the graphics memory its local models
                        # hold, instead of keeping them for OLLAMA_KEEP_ALIVE after the work is
                        # done. Bounded; never fails the cycle. A quit frees them on its own.
                        await _release_models_after_run(settings)
                # The #154 churn measurement, kept permanent: `held` is what the worker's own
                # drains (scrapes, Tier 1, Tier 2) leased and then deferred in this cycle (zero
                # is the healthy state now that held tasks are not leased); `deferred` is every
                # task still carrying its mark, all types (the other drains' holds show there,
                # not in `held`); plus how long the last cycle took.
                log.info(
                    "worker_cycle",
                    held=scr.held + t1.held + t2.held,
                    deferred=await deferred_count(sm),
                    interval_s=(
                        round(time.monotonic() - prev_start, 1) if prev_start else None
                    ),
                )
                prev_start = time.monotonic()
                idle = (
                    counts["pass"] == 0
                    and scr.completed == 0
                    and emb.completed == 0
                    and t1.completed == 0
                    and t2.completed == 0
                )
            except Exception as exc:  # a serve worker must never die on one bad cycle
                log.warning("serve_worker_cycle_error", error=str(exc))
                idle = True
                _held_cycle["cycle"] = None
                _release_run()
                if cycle is not None:
                    try:
                        from kestrel.errors import task_failure_text

                        await cycle.finish("failed", notes=task_failure_text(exc))
                    except Exception as close_exc:  # the restart sweep closes it instead
                        log.warning("cycle_run_close_failed", error=str(close_exc))
                _open_cycle["cycle"] = None
            finally:
                end_engine_cycle()
                # #163 A3: a cycle that goes on to housekeeping stays busy until that ends.
                if not (idle and carried is None):
                    _cycle_idle.set()
            if idle:
                if carried is None:  # no run is open: the one moment retention may work
                    try:
                        await _housekeeping(sm, stop)
                    finally:
                        _cycle_idle.set()
                await _wait(stop, 5.0)
        _held_cycle["cycle"] = None
        _release_run()
        if carried is not None:  # quit while paused: close the run this loop kept open
            try:
                await carried.finish("stopping")
            except Exception as close_exc:  # the restart sweep closes it instead
                log.warning("cycle_run_close_failed", error=str(close_exc))
        _open_cycle["cycle"] = None


async def _online_lane(stop: asyncio.Event) -> None:
    """The online lane (D-WORKER-2): story builds (Tier 2) and cover letter drafts (Tier 3) run
    here when their model is online, concurrently with the worker loop's board work, on the same
    loop (never a thread or a second event loop: cross-loop aiosqlite errors look like database
    corruption). With a local tier it drains nothing, and the worker loop keeps today's order.

    Each pass re-reads settings from the setting-table layer like the worker loop does. Setup
    (settings and client) is retried, not done once, like the worker loop's. A failure inside a
    drain is logged (the type, never the text) and the lane continues; the worker loop is never
    touched, so neither loop can stop the other. The lane honors the pause switch and the stop
    event the same way the worker loop does, and opens no Run rows."""
    import httpx

    from kestrel.db.engine import get_sessionmaker
    from kestrel.interview.story_task import drain_story_builds
    from kestrel.llm.client import LLMClient
    from kestrel.llm.consent import tier_goes_online
    from kestrel.queue.queue import release_holds
    from kestrel.services.setting_overrides import load_settings_with_db

    sm = get_sessionmaker()

    def halted() -> bool:  # the worker loop's per-claim check (#163 A3)
        return stop.is_set() or is_paused()

    async with httpx.AsyncClient() as http, httpx.AsyncClient(trust_env=False) as http_local:
        while not stop.is_set():
            if is_paused():  # the tray paused the app, or a restore/reset holds it
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=2.0)
                continue
            # #163 A3: a pass is busy from its settings read to its last drain; the hold's wait
            # sees the lane parked only between passes.
            _lane_idle.clear()
            try:
                try:
                    async with sm() as s:
                        settings = await load_settings_with_db(s)
                    client = LLMClient(settings, http=http, http_local=http_local)
                except Exception as exc:  # noqa: BLE001 - setup retry; never die at startup
                    log.warning("online_lane_setup_error", error_type=type(exc).__name__)
                    await _wait(stop, _SETUP_RETRY_SECONDS)
                    continue
                # The hold's owner, as in the worker loop (D-QUEUE-3): a hold that ended while the
                # lane idled is released here, so a released task is claimed exactly once. Letters
                # keep their own drain's release; this covers the story tasks.
                try:  # a failed release must never take the lane down; the next pass retries
                    # The settings the worker defers under (D-QUEUE-6): a run in flight holds the
                    # settings it was confirmed on (a carried run, a one-shot run mode), so the lane
                    # releases by the same ones; the stored settings would release what the worker
                    # then defers again, every pass, for the life of the run.
                    await release_holds(sm, confirmed_run_settings() or settings)
                except Exception as exc:  # noqa: BLE001 - the worker's own cycle is guarded the same way
                    log.warning("online_lane_release_error", error_type=type(exc).__name__)
                active = False  # online back-off (D-WORKER-3): 2 s while a tier needs it, 15 s idle
                try:  # isolated: a failure here never takes the letters, or the worker, with it
                    if tier_goes_online(settings, "tier2"):
                        active = True
                        await drain_story_builds(sm, client, settings, stop=stop,
                                                 halted=halted)
                except Exception as exc:  # noqa: BLE001 - the next pass retries
                    log.warning("online_lane_stories_error", error_type=type(exc).__name__)
                try:
                    if tier_goes_online(settings, "tier3"):
                        from kestrel.web.pages.role import run_letter_drafts

                        active = True
                        await run_letter_drafts(stop=stop, settings=settings)
                except Exception as exc:  # noqa: BLE001 - the next pass retries
                    log.warning("online_lane_letters_error", error_type=type(exc).__name__)
                try:  # a suggested tailored resume with an online step (#242); held until confirmed
                    if any(tier_goes_online(settings, t) for t in ("docsel", "tier3")):
                        from kestrel.web.pages.tailored_resume import run_queued

                        active = True
                        await run_queued(stop=stop, settings=settings)
                except Exception as exc:  # noqa: BLE001 - the next pass retries
                    log.warning("online_lane_resume_error", error_type=type(exc).__name__)
            finally:
                _lane_idle.set()
            # With no online tier the lane drains nothing, so it waits ~15 s between settings
            # reads; the moment either tier is online it returns to 2 s so a queued draft is
            # picked up quickly.
            await _wait(stop, 2.0 if active else 15.0)

# D-UI-90, D-QUEUE-5: Quit exits promptly. Idle work stops at once; a model call already running
# gets server.quit_grace_s (default 5 s) to finish, then is cancelled. A cut-off task keeps its
# row and its lease is released below with the attempt refunded, so it resumes at the next launch
# (hard rule 5). Quit never waits longer than the grace plus these two small bounds, whatever the
# model call does (even one that ignores its cancel).
# D-QUEUE-39605: a Windows sign-out, restart or shutdown leaves a few seconds, not the grace.
# Running work is cancelled at once and the leases are handed back within these two bounds,
# which with serve.GRACEFUL_REQUEST_S fit inside shell.SESSION_END_WAIT_S. The cut-off task keeps
# its row and its attempt, as after any quit. A normal quit keeps its own times.
SESSION_END_CANCEL_WAIT_S = 1.0
SESSION_END_RELEASE_WAIT_S = 1.5
_session_ending = False


def end_session_soon() -> None:
    """The desktop shell, before it stops the server because the Windows session is ending."""
    global _session_ending
    _session_ending = True


WORKER_STOP_S = 5.0  # fallback when settings cannot be read
CANCEL_WAIT_S = 2.0  # after the cancel, how long a call that ignores it is waited for
RELEASE_WAIT_S = 3.0  # the lease release write
# D-VRAM-3: after the leases, Quit asks Ollama to unload Kestrel's own models for at most this long
# (shell.QUIT_JOIN_S leaves room for it; tests/test_vram_safe.py checks the sum).
UNLOAD_WAIT_S = 2.0
# #148 acceptance 5: the server answers before resumed work starts, so the window opens first
# and the loops that touch the database never sit between the first request and the health
# answer. Set to 0 in tests that want the loops immediately.
WORKER_DELAY_S = 3.0


async def _release_models_after_run(settings: Any) -> None:
    """Unload Kestrel's local models once a run has finished (D-VRAM-3). Never raises."""
    from kestrel.llm import profiles

    try:
        await profiles.release_local_models(settings, profiles.RELEASE_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - freeing memory must never fail a finished run
        log.warning("release_models_after_run_failed", error_type=type(exc).__name__)


async def _release_models_on_quit() -> None:
    """Unload Kestrel's local models as the app quits, within UNLOAD_WAIT_S whatever Ollama does
    (D-VRAM-3). Never raises: settings that cannot be read only skip it."""
    from kestrel.llm import profiles

    try:
        from kestrel.config import get_settings

        settings = get_settings()
        await asyncio.wait_for(profiles.release_local_models(settings, UNLOAD_WAIT_S),
                               timeout=UNLOAD_WAIT_S)
    except Exception as exc:  # noqa: BLE001 - logged with context; Quit must finish
        log.warning("release_models_on_quit_failed", error_type=type(exc).__name__)


def _quit_grace_s() -> float:
    """The configured quit grace, or WORKER_STOP_S when it cannot be read. It never raises: a
    broken settings.yml raises yaml's own error and a bad value pydantic's, and either one here
    used to skip the worker's cancel and the lease release (D-QUEUE-6)."""
    try:
        from kestrel.config import get_settings

        return float(get_settings().server.quit_grace_s)
    except Exception as exc:  # noqa: BLE001 - an unreadable file must not slow or break Quit
        log.warning("quit_grace_unreadable", error_type=type(exc).__name__)
        return WORKER_STOP_S


async def _graceful_worker_shutdown(
    task: asyncio.Task | None, stop: asyncio.Event, grace_s: float | None = None,
    *, also: tuple[asyncio.Task | None, ...] = (), keep_leases: tuple[str, ...] = (),
    hand_back: bool = True,
) -> None:
    """Stop the worker (and `also`, the online lane) and RELEASE THEIR LEASES (SPEC.md 1.3,
    FINDINGS F8, D-QUEUE-5, D-QUEUE-6). Signal the stop event, give every loop the same quit grace
    to exit on its own, cancel what is still running, then release any still-leased task back to
    pending (attempt refunded) so a restart resumes it immediately. Total time is bounded by
    grace + CANCEL_WAIT_S + RELEASE_WAIT_S whatever the work does, and the release runs even when
    an earlier step raised. Runs on uvicorn's loop (where the DB sessions live).

    `keep_leases` (D-QUEUE-10): worker ids of loops this call does NOT stop, whose leases are
    left alone. A quit passes nothing; a restore or a reset keeps the setup loop's.

    `hand_back=False` (#163 A4, design 3a overrun): a restore or reset unit was still running at
    the quit's bound, so the hand-back and the cut-off run close, which write into the database
    that unit is replacing, are skipped; the next launch reclaims any lease left."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.queue.queue import TaskQueue

    try:
        stop.set()
        cancel_wait = SESSION_END_CANCEL_WAIT_S if _session_ending else CANCEL_WAIT_S
        if _session_ending:
            grace = 0.0
        else:
            grace = _quit_grace_s() if grace_s is None else grace_s
        loops = [t for t in (task, *also) if t is not None]
        running = {t for t in loops if not t.done()}
        if running:
            _done, running = await asyncio.wait(running, timeout=grace)
        if running:
            for t in running:
                t.cancel()
            _done, running = await asyncio.wait(running, timeout=cancel_wait)
            for t in running:
                log.warning("worker_ignored_cancel_on_quit", loop=t.get_name(),
                            waited_s=cancel_wait)
        for t in loops:  # a loop's own error is logged, never raised into Quit
            if t.done() and not t.cancelled() and t.exception() is not None:
                exc = t.exception()
                log.warning("worker_stop_error", loop=t.get_name(),
                            error=f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001 - whatever failed, the leases are still handed back
        log.warning("worker_stop_error", error=f"{type(exc).__name__}: {exc}")
    finally:
        async def _release_and_close() -> int:
            from kestrel.services import model_tasks

            if not hand_back:
                log.warning("maintenance_hand_back_skipped")
                return 0

            sm = get_sessionmaker()
            # The hand-back can reach the setup loop's rows (a quit keeps none), so it takes the
            # setup task gate: a restore holding it would otherwise put a handed-back row back
            # to leased (D-QUEUE-21, round 2 review). The wait counts inside RELEASE_WAIT_S.
            async with model_tasks.writes_held():
                n = await TaskQueue(sm).release_all_leased(keep_worker_ids=keep_leases)
            # D-QUEUE-22: a cycle the cancel cut off closes its Run row here, inside the same
            # bound, in the database the stop belongs to (before a restore writes the new one).
            await _close_cut_off_runs(sm)
            return n

        try:
            released = await asyncio.wait_for(
                asyncio.shield(_release_and_close()),
                timeout=SESSION_END_RELEASE_WAIT_S if _session_ending else RELEASE_WAIT_S,
            )
            if released:
                log.info("released_leases_on_shutdown", count=released)
        # Shutdown must never raise; a stuck lease self-heals via reclaim.
        except Exception as exc:  # noqa: BLE001 - logged with context; Quit must finish
            log.warning("lease_release_failed", error=f"{type(exc).__name__}: {exc}")


# D-SEC-20: the worker and the online lane, as last started, so a restore or a reset can STOP them
# (not just pause them) and start them again afterwards. A pause is checked only between passes,
# so a story build or a cover letter already running in the online lane used to finish after the
# swap and write results made from the old data into the restored (or emptied) database. Each
# start gets its own stop event; the app's own shutdown sets it too.
_work_loops: dict[str, object] = {"stop": None, "worker": None, "lane": None, "app_stop": None}


def _spawn_work_loops(app_stop: asyncio.Event) -> tuple[asyncio.Task, asyncio.Task]:
    """Start the worker loop and the online lane on the running loop, and record them."""
    own_stop = asyncio.Event()
    worker = asyncio.create_task(_worker_task(own_stop), name="worker")
    # The online lane runs beside the worker (D-WORKER-2): online story builds and letter drafts
    # go there; local work never does.
    lane = asyncio.create_task(_online_lane(own_stop), name="online-lane")
    for created in (worker, lane):
        created.add_done_callback(_log_task_failure)
    _work_loops.update(stop=own_stop, worker=worker, lane=lane, app_stop=app_stop)
    return worker, lane


def _current_work_loops() -> tuple[asyncio.Event | None, asyncio.Task | None, asyncio.Task | None]:
    return (_work_loops["stop"], _work_loops["worker"], _work_loops["lane"])  # type: ignore[return-value]


# #163 A3: a respawn is owed once a maintenance operation has told the loops to stop. Only
# `_respawn_when_free` spawns for maintenance, and never while a loop of the stopped generation is
# alive (design 3 step 6a, review 3 B1).
_respawn: dict[str, bool] = {"owed": False}


def _respawn_when_free() -> None:
    """Spawn the worker and the lane once, if a maintenance stop owes it: now when every loop of
    the stopped generation has returned, otherwise from a done callback when the last one does.
    Never after the app's quit began. A loop that ends while another operation owns maintenance
    spawns nothing; that operation's own exit calls this again. Synchronous: no await anywhere."""
    from kestrel.services import maintenance

    app_stop = _work_loops["app_stop"]
    if not _respawn["owed"]:
        return
    if not isinstance(app_stop, asyncio.Event) or app_stopping():
        _respawn["owed"] = False  # a quit, or no app to run loops in: nothing to start again
        return
    _own, worker, lane = _current_work_loops()
    still = [t for t in (worker, lane) if t is not None and not t.done()]
    if still:
        def last_one_ended(_task: asyncio.Task) -> None:
            if all(t.done() for t in still) and not maintenance.closed():
                _respawn_when_free()

        for t in still:
            t.add_done_callback(last_one_ended)
        return
    _respawn["owed"] = False
    _spawn_work_loops(app_stop)
    log.info("work_loops_restarted")


async def stop_parked_loops(limit_s: float) -> bool:
    """Design 3 step 5: set the parked loops' stop and await both, at most `limit_s`. Never a
    cancel and never a lease hand-back: a parked loop holds no lease, and an exiting loop still
    writes into the old data (the carried run's close). True when both have returned; False leaves
    them registered in `_work_loops`, still running, and the respawn waits for them."""
    own_stop, worker, lane = _current_work_loops()
    running = {t for t in (worker, lane) if t is not None and not t.done()}
    if own_stop is None or not running:
        return True
    _respawn["owed"] = True
    own_stop.set()
    # Never cancels what it waits for; a quit ends the wait at once (#163 A4).
    pending = await _wait_unless_quit(running, limit_s)
    return not pending and not app_stopping()


@contextlib.asynccontextmanager
async def work_loops_stopped(limit_s: float):
    """The loops' part of a restore or a reset, for the body `maintenance._run` runs (never a
    request): #163 A3, design 3 steps 3, 5 and 6a. Park, never cancel.

    INVARIANT: nothing is cancelled and no lease is handed back; the work running when the hold
    closed finishes in the old data. Waits for the worker and the lane to park between units, then
    sets their stop and awaits them, all within one `limit_s` (MAINTENANCE_WAIT_S). Yields True
    once both have returned (the caller may change the data), False to refuse (the caller changes
    nothing). On exit the loops are spawned again once, never while one of the stopped generation
    is alive, never after the quit began, and never while `_run` is unwinding a cancel (process
    teardown)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit_s
    ok = False
    if await wait_for_idle_cycle(limit_s):
        ok = await stop_parked_loops(deadline - loop.time())
    if ok:
        maintenance.enter_unit()
    try:
        yield ok
    except asyncio.CancelledError:
        raise  # teardown: spawn nothing
    except BaseException:
        _respawn_when_free()
        raise
    _respawn_when_free()


_delivery_fallback_logged = False


async def _delivery_settings(s):
    """The settings one delivery cycle uses: the file plus the rows the Settings page saved. One
    bad row (a hand-edited value that no longer validates) must not stop every alert for good, so
    when the rows cannot be applied the cycle uses the settings file alone, the same as before
    those rows existed, and says so once (not every minute) until the rows read again."""
    global _delivery_fallback_logged
    from kestrel.config import get_settings
    from kestrel.services.setting_overrides import load_settings_with_db

    try:
        settings = await load_settings_with_db(s)
    except (ValueError, TypeError) as exc:  # pydantic's ValidationError is a ValueError
        if not _delivery_fallback_logged:
            _delivery_fallback_logged = True
            log.warning("delivery_settings_rows_unusable", error_type=type(exc).__name__,
                        error=str(exc))
        return get_settings()
    _delivery_fallback_logged = False
    return settings


async def _delivery_loop(stop: asyncio.Event) -> None:
    """Push undelivered notifications on a cadence, batching to at most one per window (SPEC 6)."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services.delivery import deliver_pending

    sm = get_sessionmaker()
    while not stop.is_set():
        # Settings are read INSIDE the try: a bad settings.yml used to raise here, outside it, and
        # end the loop for the life of the process with nothing logged. They are read WITH the
        # rows the Settings page saves (Computer notifications, the kinds, Quiet hours), which
        # `get_settings()` alone never saw.
        wait_seconds = 60.0
        if is_paused():  # a restore or reset is replacing the rows this would mark delivered
            await _wait(stop, 5.0)
            continue
        try:
            async with sm() as s:
                settings = await _delivery_settings(s)
                wait_seconds = float(max(5, settings.notify.batch_seconds))
                await deliver_pending(s, settings)
        except Exception as exc:  # a delivery tick must never take down the app
            log.warning("delivery_tick_error", error=str(exc))
        await _wait(stop, wait_seconds)


async def _scheduler_loop(stop: asyncio.Event) -> None:
    """Enqueue due source scrapes on a cadence (SPEC.md 5.3). Sources default disabled, so a fresh
    install never scrapes unattended. Runs on uvicorn's loop like the worker."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.ingest.scheduler import enqueue_due_scrapes
    from kestrel.queue.queue import TaskQueue
    from kestrel.services.pursuit_undo import expire
    from kestrel.services.run_schedule import fire_if_due

    sm = get_sessionmaker()
    queue = TaskQueue(sm)
    while not stop.is_set():
        if is_paused():  # paused (the tray), or held by a restore or reset: enqueue nothing
            await _wait(stop, 5.0)
            continue
        try:
            async with sm() as s:
                await expire(s)
                await s.commit()
                await enqueue_due_scrapes(s, queue)
        except Exception as exc:  # a scheduler tick must never take down the app
            log.warning("scheduler_tick_error", error=str(exc))
        try:
            # The operator's daily or weekly run (SPEC.md 6.5): every enabled source, once per
            # local day or week, whatever its cadence says. Its own try: a failing cadence
            # pass (one bad source row) must not block the schedule.
            async with sm() as s:
                fired = await fire_if_due(s, queue)
            if fired is not None:
                log.info("scheduled_run_fired", enqueued=fired)
        except Exception as exc:
            log.warning("run_schedule_tick_error", error=str(exc))
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=60.0)


async def _update_loop(stop: asyncio.Event) -> None:
    """Ask the static feed whether a newer Kestrel exists (SPEC-INTERFACES 1.5). Never downloads.
    Settings are re-read every pass so the Settings toggle applies without a restart."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services import updater
    from kestrel.services.setting_overrides import load_settings_with_db

    sm = get_sessionmaker()
    first_wait = float(updater.FIRST_CHECK_DELAY_SECONDS)
    try:
        async with sm() as s:
            hours = (await load_settings_with_db(s)).updates.check_hours
            first_wait = updater.seconds_until_next_check(
                await updater.load_state(s), hours, datetime.now(UTC)
            )
    except Exception as exc:  # fall back to the plain startup delay
        log.warning("update_wait_error", error_type=type(exc).__name__, error=str(exc))
    await _wait(stop, first_wait)
    while not stop.is_set():
        wait_seconds = 24 * 3600.0
        try:
            async with sm() as s:
                # The toggle lives in the setting table, which get_settings() does not read.
                cfg = (await load_settings_with_db(s)).updates
                wait_seconds = float(max(1, cfg.check_hours)) * 3600.0
                if cfg.enabled:
                    await updater.check_now(s, feed_url=cfg.feed_url)
        except Exception as exc:  # an update check must never take down the app
            log.warning("update_check_error", error_type=type(exc).__name__, error=str(exc))
        await _wait(stop, wait_seconds)


async def _mark_update_seen() -> None:
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services import updater

    try:
        async with get_sessionmaker()() as s:
            previous = await updater.mark_seen(s)
            if previous:  # a real upgrade: drives the one-time "Here's what changed" card
                state = await updater.load_state(s)
                state.upgraded_from = previous
                await updater.save_state(s, state)
    except Exception as exc:  # recording the running version is a convenience only
        log.warning("update_mark_seen_failed", error_type=type(exc).__name__, error=str(exc))


# Loopback hostnames the UI can legitimately be served from. No port is listed here because the
# app moves along the 8765 ladder; the port is held to the request's own by _names_this_server.
# urlsplit().hostname strips brackets, so an IPv6 literal arrives as "::1", never "[::1]".
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Browser-extension origins, allowlisted by name. An earlier cut trusted ANY non-http(s) scheme,
# which silently extended trust to data:, blob:, file: and about:. Browsers serialize those as
# "null" today, so it was not exploitable, but it depended on an unstated browser invariant. Naming
# the three extension schemes says what was actually meant.
_EXTENSION_SCHEMES = frozenset({"chrome-extension", "moz-extension", "safari-web-extension"})

# The only GETs a page that is not Kestrel's own may make (D-SEC-39636): /health tells nothing
# of the person's (the extension finds Kestrel by it before it has a key), and the extension's
# routes check its key themselves (D-EXT-741). Every other GET is refused for another site's
# page whatever it does, so a new route that makes a PDF, writes or hands out a file is guarded
# without anyone listing it. tests/test_origin_port.py walks the route table to hold this.
_OPEN_GET = re.compile(r"/health|/api/extension/.*")


class _VersionedStatic(StaticFiles):
    """Static files. A request carrying ?v= (deps.static_url's build fingerprint) is cached for
    good: its URL changes whenever the file does. Others, an older build's version among them,
    keep Starlette's revalidation."""

    async def get_response(self, path: str, scope) -> Response:  # noqa: ANN001 - ASGI scope
        response = await super().get_response(path, scope)
        from urllib.parse import parse_qs

        from kestrel.web.deps import static_token

        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        if query.get("v") == [static_token()] and response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def _is_extension_origin(origin: str) -> bool:
    try:
        return urlsplit(origin).scheme in _EXTENSION_SCHEMES
    except ValueError:
        return False


class _OwnHostMiddleware(TrustedHostMiddleware):
    """The Host check under bind_all: the fixed names, or an address this computer has now."""

    def __init__(self, app, *, own_addresses: OwnAddresses, **kwargs) -> None:  # noqa: ANN001,ANN003
        super().__init__(app, **kwargs)
        self.own_addresses = own_addresses

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001 - ASGI
        if scope["type"] in ("http", "websocket"):
            host = Headers(scope=scope).get("host", "").split(":")[0]  # as the parent reads it
            if host not in self.allowed_hosts and host in await self.own_addresses.for_request(
                host
            ):
                await self.app(scope, receive, send)
                return
        await super().__call__(scope, receive, send)


def _is_own_origin(
    origin: str, *, own_hosts: frozenset[str] = _LOOPBACK_HOSTS,
    public_hostnames: tuple[str, ...] = (),
) -> bool:
    """True if this Origin is Kestrel's own UI rather than a third-party page.

    An http(s) origin must be on a loopback host, unless the operator has turned on bind_all, in
    which case the UI is legitimately reached over the LAN, its Origin carries the LAN address,
    and `own_hosts` is what this computer answers to now (OwnAddresses). Deliberately NOT "any
    hostname": that would count an attacker's own origin as ours exactly when the app is most
    exposed.
    A malformed or "null" Origin is refused rather than guessed at. Extension origins are NOT own
    origins: they are handled separately by _extension_refusal, because the scheme alone names a
    whole class of software, not the one extension the operator installed.
    """
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if parts.scheme == "https" and parts.hostname in public_hostnames:
        # Published through a tunnel (docs/WEBAPP.md): the browser's Origin is the public
        # hostname the operator listed. An exact, operator-declared name, https only, so a
        # DNS-rebound attacker's hostname is still refused.
        return True
    return parts.hostname in own_hosts


def _names_this_server(
    origin: str, request: Request, public_hostnames: tuple[str, ...] = ()
) -> bool:
    """True if the Origin's scheme, host and port are the request's own (D-SEC-39631).

    A host name alone let a page served by any other program on this computer pass, since it
    is on localhost too, only on another port. Kestrel's own page and the request it sends
    always share all three, on any rung of the port ladder and on a LAN address. A declared
    tunnel name is the exception: its request reaches the app as plain http, so it is held to
    the exact https name in _is_own_origin instead.
    """
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme == "https" and parts.hostname in public_hostnames:
        return True
    own = f"{request.url.scheme}://{request.headers.get('host', '')}"
    return origin.lower() == own.lower()


# Sec-Fetch-Site values that mean "another site initiated this". `same-origin` is our own UI's
# links, `none` is a typed URL or bookmark, and both are the operator acting deliberately.
_FOREIGN_FETCH_SITES = frozenset({"cross-site", "same-site"})


async def _extension_refusal(request: Request) -> Response | None:
    """The response that refuses an extension-origin state change, or None to let it through.

    A chrome-extension:// Origin used to be trusted by scheme, which trusted EVERY installed
    extension with a localhost host permission, not the one the operator installed on purpose. The
    Kestrel extension identifies itself with the LAN shared key in X-Kestrel-Key, so that key is
    required here even on loopback, where the LAN middleware is (correctly) exempt. Header only: a
    cookie is exactly the ambient credential a hostile extension could ride on.
    """
    expected = await current_key()
    if not expected:
        return json_error(
            "extension request refused: Kestrel has no shared secret yet. Generate one "
            "under Settings > LAN, then paste it into the Kestrel Capture extension's "
            "options page.",
            "NET-002", 403, route="extension check", key="detail",
        )
    if not key_is_valid(request.headers.get("X-Kestrel-Key"), expected):
        return json_error(
            "extension request refused: the X-Kestrel-Key header is missing or wrong. "
            "Paste the shared secret from Settings > LAN into the Kestrel Capture "
            "extension's options page.",
            "NET-003", 403, route="extension check", key="detail",
        )
    return None


async def _start_mcp_if_enabled() -> None:
    """Start the MCP server when `mcp.enabled` is on (the Settings switch row wins over YAML).
    A failure to read the settings or bind the port is logged; it never stops the app."""
    from kestrel.config import get_settings
    from kestrel.mcp import runtime as mcp_runtime

    try:
        from kestrel.db.engine import get_sessionmaker
        from kestrel.services.setting_overrides import load_settings_with_db

        async with get_sessionmaker()() as s:
            settings = await load_settings_with_db(s)
    except Exception as exc:  # the DB can be mid-migration on a first start: fall back to YAML
        log.warning("mcp_settings_read_failed", error=f"{type(exc).__name__}: {exc}")
        settings = get_settings()
    if not settings.mcp.enabled:
        return
    # bind_all is read exactly as the web app's own guard reads it (get_settings at build), so
    # the MCP port is never more exposed than the web port.
    bind_all = get_settings().server.bind_all
    try:
        problem = await mcp_runtime.start(settings.mcp.port, bind_all=bind_all)
    except Exception as exc:  # noqa: BLE001 - MCP is optional: Kestrel starts whatever happens
        problem = mcp_runtime.note_start_failure(exc, port=settings.mcp.port, bind_all=bind_all)
    if problem:
        log.warning("mcp_not_started", reason=problem)
        await _turn_mcp_off_after_failed_start(problem)


def mcp_turned_off_sentence(problem: str) -> str:
    return (f"MCP was turned off because it could not start: {problem.rstrip('. ')}. "
            "Turn it on again to retry.")


async def _turn_mcp_off_after_failed_start(problem: str) -> None:
    """Self-heal (#130, D-MCP-4): a saved switch plus a server that cannot start must not repeat
    on every launch. Turn the switch off and keep the reason for the Settings card. Never raises."""
    from kestrel.db.base import utcnow_iso
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import Setting
    from kestrel.services.setting_overrides import MCP_TURNED_OFF_KEY

    try:
        async with get_sessionmaker()() as s:
            for key, value in (("mcp.enabled", False),
                               (MCP_TURNED_OFF_KEY, mcp_turned_off_sentence(problem))):
                row = await s.get(Setting, key)
                if row is None:
                    s.add(Setting(key=key, value=value))
                else:
                    row.value = value
                    row.updated_at = utcnow_iso()
            await s.commit()
    except Exception as exc:  # noqa: BLE001 - the app starts either way; the log keeps the cause
        log.warning("mcp_turn_off_failed", error=f"{type(exc).__name__}: {exc}")


def build_app(*, worker: bool = True, scheduler: bool = False) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = asyncio.Event()
        worker_task: asyncio.Task | None = None
        lane_task: asyncio.Task | None = None
        spawned: list[asyncio.Task] = []
        # Every startup, worker or not (finding 7): a CLI or UI-only start must not drop the
        # consulting track an existing install uses.
        step_start = time.monotonic()
        await _load_enabled_tracks()
        # A published tunnel never runs without a key (#151, D-SEC-15): make it now so the
        # operator finds it under Settings > LAN, not only after a first remote request.
        from kestrel.web.auth import ensure_tunnel_key

        await ensure_tunnel_key()
        # The install ID (D-INST-1): an existing install gets one on its first start after the
        # upgrade, a new one on its first start. Never sent anywhere (D-INST-2).
        await _ensure_install_id()
        await _clear_left_pdfs()
        # Safe mode (#130, D-UI-252): the person chose "Start with optional features off" on the
        # loading window. The database, the web app and the pipeline worker stay; every optional
        # start below is skipped for this run.
        from kestrel import startup_health

        safe = startup_health.safe_mode()
        if safe:
            log.warning("safe_mode_optional_features_skipped")
        if worker:
            await _seed_shipped_sources()
            await _rebuild_generated_sources()
            await _seed_shipped_layouts()
            if not safe:
                await _apply_keep_awake()
            await _mark_update_seen()
        log.info("startup_step", step="data_ready",
                 elapsed_ms=round((time.monotonic() - step_start) * 1000))

        async def start_background_loops() -> None:
            """The long-running loops, a beat after the server answers (#148, acceptance 5):
            the window opens first, and work that touches the database never sits between the
            first request and the health answer. A shutdown inside the delay cancels the spawn
            (nothing was made, so nothing is lost); a shutdown after it cancels the loops in
            `spawned`."""
            nonlocal worker_task, lane_task
            await asyncio.sleep(WORKER_DELAY_S)
            # D-QUEUE-16304: the worker's setup writes to the database, so nothing is started
            # under a restore's or reset's hold (wait for it, never cancel it), nor once the
            # quit began (its first step may still be waiting for that operation).
            while (op := maintenance.owner()) is not None and not maintenance.shutting_down():
                await _wait_unless_quit({op.finished}, maintenance.MAINTENANCE_QUIT_WAIT_S)
            if stop.is_set() or maintenance.shutting_down():
                return
            if worker:
                worker_task, lane_task = _spawn_work_loops(stop)
                spawned.append(asyncio.create_task(_stall_monitor(stop), name="stall-monitor"))
                if not safe:
                    spawned.append(asyncio.create_task(_delivery_loop(stop), name="delivery"))
                    spawned.append(asyncio.create_task(
                        _setup_models_loop(stop), name="setup-models"))
                    # Gated on `worker` like the delivery loop: tests build the app with
                    # worker=False, so the update check (a network request) never runs there.
                    spawned.append(asyncio.create_task(_update_loop(stop), name="update-check"))
            if scheduler and not safe:
                spawned.append(asyncio.create_task(_scheduler_loop(stop), name="scheduler"))
            for created in spawned:
                created.add_done_callback(_log_task_failure)
            log.info("startup_step", step="background_loops",
                     elapsed_ms=round((time.monotonic() - step_start) * 1000))

        spawner: asyncio.Task | None = None
        if worker or (scheduler and not safe):
            spawner = asyncio.create_task(start_background_loops(), name="background-loops")
            spawner.add_done_callback(_log_task_failure)
        # The MCP server is a separate SSE port, started only when enabled (default off). Guard on
        # `worker` so the UI/test app (worker=False) never opens the MCP port.
        # The switch is the setting-table layer over YAML (Settings > LAN, D-MCP-1), and
        # kestrel.mcp.runtime owns the task so the switch can start and stop it live.
        if worker and not safe:
            try:
                from kestrel.mcp import runtime as mcp_runtime

                mcp_runtime.set_live(True)
                await _start_mcp_if_enabled()
            except Exception as exc:  # noqa: BLE001 - MCP is optional: Kestrel starts whatever happens
                log.error("mcp_startup_step_failed", error=f"{type(exc).__name__}: {exc}")
        log.info("startup_step", step="ready",
                 elapsed_ms=round((time.monotonic() - step_start) * 1000))
        try:
            yield
        finally:
            # Each shutdown step is guarded on its own (review finding 4): a failure in one is
            # logged and never skips the next, above all the worker's graceful stop, which
            # releases its leases.
            # Step 0 (#163 A4, design 3a): a restore or reset in its unit finishes first, at most
            # MAINTENANCE_QUIT_WAIT_S; one still waiting for the loops refuses at once.
            maintenance_done = True
            try:
                from kestrel.services import claude_login

                claude_login.session.reset()
            except Exception as exc:  # noqa: BLE001 - never skip worker shutdown
                log.warning("shutdown_step_failed", step="claude-login", error=type(exc).__name__)
            try:
                maintenance_done = await maintenance.on_shutdown()
            except Exception as exc:  # noqa: BLE001 - one failed step must not stop the rest of the shutdown
                log.warning("shutdown_step_failed", step="maintenance",
                            error=f"{type(exc).__name__}: {exc}")
            stop.set()
            own_stop, current_worker, current_lane = _current_work_loops()
            if own_stop is not None:
                own_stop.set()  # the worker and the lane as last (re)started (D-SEC-20)
            # The spawner is either still sleeping (cancel it: nothing was spawned, so no task
            # is in flight and no lease exists) or has finished (its loops are in `spawned`).
            if spawner is not None:
                spawner.cancel()
                try:
                    await spawner
                except asyncio.CancelledError:
                    pass
                except Exception as exc:  # noqa: BLE001 - one failed step must not stop the rest of the shutdown
                    log.warning("shutdown_step_failed", step="background-loops",
                                error=f"{type(exc).__name__}: {exc}")
            if worker:
                try:
                    from kestrel.mcp import runtime as mcp_runtime

                    try:
                        await mcp_runtime.stop()
                    finally:
                        mcp_runtime.set_live(False)
                except Exception as exc:
                    log.warning("shutdown_step_failed", step="mcp",
                                error=f"{type(exc).__name__}: {exc}")
            for extra in spawned:
                extra.cancel()
                try:
                    await extra
                except asyncio.CancelledError:
                    pass
                except Exception as exc:  # noqa: BLE001 - one failed loop must not stop the graceful worker stop
                    log.warning("shutdown_step_failed", step=extra.get_name(),
                                error=f"{type(exc).__name__}: {exc}")
            if current_worker is not None or current_lane is not None:
                # The online lane gets the same grace as the worker (D-QUEUE-6): a paid online
                # call already running is given the chance to finish instead of being thrown away.
                await _graceful_worker_shutdown(
                    current_worker, own_stop or stop, also=(current_lane,),
                    hand_back=maintenance_done,
                )
                await _release_models_on_quit()
            _work_loops.update(stop=None, worker=None, lane=None, app_stop=None)

    @contextlib.asynccontextmanager
    async def lifespan_then_end_quit(app: FastAPI):
        """The lifespan, with the quit state ended in a `finally` (D-QUEUE-16304): a shutdown
        step that raises or is cancelled must not leave every later restore or reset refused."""
        try:
            async with lifespan(app):
                yield
        finally:
            maintenance.end_shutdown()

    # No generated API pages (/docs, /redoc, /openapi.json): nothing in Kestrel reads them, and the
    # full route list is not for a key holder to browse (D-SEC-10).
    # KestrelFastAPI puts the Content-Security-Policy outside the whole stack (kestrel/web/csp.py).
    from kestrel.web.csp import KestrelFastAPI

    app = KestrelFastAPI(
        title="Kestrel", lifespan=lifespan_then_end_quit, docs_url=None, redoc_url=None,
        openapi_url=None,
    )

    @app.middleware("http")
    async def _region_display(request: Request, call_next: Callable) -> Response:
        from kestrel.date_display import current_region, read_region

        token = current_region.set(await asyncio.to_thread(read_region))
        try:
            return await call_next(request)
        finally:
            current_region.reset(token)

    from kestrel.config import get_settings

    bind_all = get_settings().server.bind_all
    app.state.bind_all = bind_all  # what this process runs with (Settings > LAN compares it)
    # The key guard's tunnel carve-out (issue #151): a request whose Host is one of these names
    # comes from the internet even though the tunnel itself connects from loopback. The guard
    # itself reads kestrel.web.auth.public_hostnames() on every request, as the MCP server does.
    from kestrel.web.auth import public_hostnames as _public_hostnames

    public_hostnames = _public_hostnames()
    own_addresses = OwnAddresses() if bind_all else None

    def _note_import_refusal(request: Request, reason: str, status: int = 403) -> None:
        """A document-import request the origin checks turned away is still a line in the log
        (#102): the page showed nothing and the log showed nothing. Path stage and a code only."""
        path = request.url.path
        if path.startswith("/api/documents/import"):
            log.warning("import_refused", stage="read" if path.endswith("/read") else "propose",
                        outcome="refused", reason=reason, status=status)

    @app.middleware("http")
    async def _run_change_notice(request: Request, call_next: Callable) -> Response:
        """A setting saved while a run is working carries a notice back (#103): the run keeps what
        it was confirmed on, the change applies to the next run, and Stop is one press away. Only
        a changing request from the page (htmx) that succeeded, only while a run is in flight,
        and once per distinct change.

        A save that turns online models on while a run on the stored choice is working says the
        run uses them from the next role (run_notice.TO_ONLINE_MESSAGE, #240). That is decided
        from the stored choice before and after THIS request, never from what the run card shows
        when the response is built: the worker may already have switched by then (Codex round 1).
        """
        from kestrel.db.engine import get_sessionmaker
        from kestrel.services import run_notice
        from kestrel.services.setting_overrides import load_settings_with_db

        changing = (request.method not in ("GET", "HEAD", "OPTIONS")
                    and request.headers.get("HX-Request") == "true"
                    and not request.url.path.startswith("/runs/"))
        before = None
        if changing and confirmed_run_settings() is not None and run_follows_stored():
            try:
                async with get_sessionmaker()() as s:
                    before = await load_settings_with_db(s)
            except (SQLAlchemyError, OSError, ValueError) as exc:  # a notice never fails a save
                log.warning("run_change_notice_failed", error_type=type(exc).__name__)
        response = await call_next(request)
        run = shown_run_settings()
        if run is None or not changing or response.status_code >= 400:
            return response
        try:
            async with get_sessionmaker()() as s:
                stored = await load_settings_with_db(s)
            diff = run_notice.changed(run, stored)
            to_online = before is not None and run_notice.picks_up_online(before, stored, True)
            # Turned on by an earlier save and not picked up yet: still not "the next run".
            pending = run_notice.picks_up_online(run, stored, run_follows_stored())
        except (SQLAlchemyError, OSError, ValueError) as exc:  # a notice never fails a save
            log.warning("run_change_notice_failed", error_type=type(exc).__name__)
            return response
        if to_online:  # this save turned online on: said in its own response, whatever the worker
            _run_confirmed["announced"] = "|".join(["online", *diff])
            response.headers["HX-Trigger"] = run_notice.merge_trigger(
                response.headers.get("HX-Trigger"), run_notice.toast_detail(run, to_online=True)
            )
            return response
        key = "|".join(diff)
        if key != _run_confirmed["announced"]:
            _run_confirmed["announced"] = key
            if diff:
                response.headers["HX-Trigger"] = run_notice.merge_trigger(
                    response.headers.get("HX-Trigger"),
                    run_notice.toast_detail(run, to_online=pending),
                )
        return response

    @app.middleware("http")
    async def _time_requests(request: Request, call_next: Callable) -> Response:
        """Name a slow answer in the log (D-UI-10). A click that waits about a second is either
        the server (this line shows it, with the route pattern) or the window and its proxy settings
        (this line is absent); the event_loop_stall line beside it says whether the loop was
        blocked meanwhile. The route pattern only, never the path itself (a path can carry a
        token or whatever was typed into the address bar), a query string or a body: an unknown
        path is logged as "unmatched" (D-DIAG-705)."""
        started = time.monotonic()
        if request.method == "POST" and request.url.path in _SETUP_WORK_PATHS:
            from kestrel.services import busy_work

            with busy_work.hold():  # keeps the shell out of App Nap while it runs (#303)
                response = await call_next(request)
        else:
            response = await call_next(request)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if (
            elapsed_ms >= _SLOW_REQUEST_MS
            and not request.url.path.startswith("/static/")
            and request.url.path != "/api/window/events"  # a 20 s long poll by design
        ):
            log.warning(
                "slow_request",
                path=route_of(request) or "unmatched",
                method=request.method,
                ms=elapsed_ms,
            )
        # Every page and partial reflects files and rows that change between two visits (a
        # saved profile, a finished import). Without this, WebView2 served a tab visited
        # before a save from its cache, with the old warning on it (D-UI-24). Static assets
        # keep their own caching.
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.middleware("http")
    async def _reject_cross_origin(request: Request, call_next: Callable) -> Response:
        """Refuse state-changing requests initiated by a third-party web page.

        The app listens on loopback with no authentication, and since AFTERACTION 3.9 it binds a
        DETERMINISTIC port (the 8765 ladder) so the browser extension can find it. That
        predictability is also what makes a drive-by request practical: any page the operator has
        open could otherwise POST to /api/scan/now or /sources/{id}/run-now and drive real outbound
        scrapes against job boards and SEC EDGAR from the operator's IP, which is hard rule 7.

        Keyed on Origin for unsafe METHODS because browsers send Origin on every cross-origin
        unsafe request, including form posts and no-cors sends. Every GET but those in
        _OPEN_GET (D-SEC-39636) also consults Sec-Fetch-Site: browsers OMIT Origin on a no-cors GET
        (<img src>, <link>, a navigation) and that is exactly how a hostile page would drive
        /renders/new. An extension origin must carry the shared key (see _extension_refusal). A
        request with neither Origin nor Sec-Fetch-Site (curl, the MCP server, tests) is not
        browser-driven and is left alone. The LAN shared-key middleware is a different control:
        it exempts loopback, so it does not cover this.
        """
        unsafe_get = (request.method in ("GET", "HEAD")
                      and _OPEN_GET.fullmatch(request.url.path) is None)
        if request.method not in ("GET", "HEAD", "OPTIONS") or unsafe_get:
            origin = request.headers.get("origin")
            if origin:
                if _is_extension_origin(origin):
                    refusal = await _extension_refusal(request)
                    if refusal is not None:
                        _note_import_refusal(request, "extension_refused",
                                             status=getattr(refusal, "status_code", 403))
                        return refusal
                else:
                    own_hosts = _LOOPBACK_HOSTS
                    if own_addresses is not None:  # the Origin must name the request's own Host
                        own_hosts = await own_addresses.for_request(
                            host_name(request.headers.get("host", "")))
                    if not (
                        _is_own_origin(origin, own_hosts=own_hosts,
                                       public_hostnames=public_hostnames)
                        and _names_this_server(origin, request, public_hostnames)
                    ):
                        _note_import_refusal(request, "cross_origin")
                        return json_error(
                            "cross-origin request refused", "NET-004", 403,
                            route="origin check", key="detail",
                        )
            elif unsafe_get:
                # No Origin, so this is either a no-cors browser GET or a non-browser client.
                # Every browser that omits Origin here still sends Sec-Fetch-Site, so the
                # values that name another site are refused. `same-origin` (our own links),
                # `none` (typed URL, bookmark) and absent (no browser at all) are the operator.
                # `same-site` is refused too: on loopback it means another local server's page,
                # which is not ours.
                # The extension's own fetch of a download carries its key; what a browser
                # calls that request here was not verified, so the key decides (D-SEC-39635).
                site = request.headers.get("sec-fetch-site", "").strip().lower()
                if site in _FOREIGN_FETCH_SITES and (
                    not request.headers.get("X-Kestrel-Key")
                    or await _extension_refusal(request) is not None
                ):
                    _note_import_refusal(request, "cross_site")
                    if (request.headers.get("sec-fetch-mode"), request.headers.get(
                            "sec-fetch-dest")) == ("navigate", "document"):
                        # A link on another site: the page it names is not run. The browser
                        # is sent to Kestrel's own start page, which it then asks for itself.
                        return HTMLResponse(
                            '<!doctype html><meta http-equiv="refresh" content="0;url=/">'
                            "<title>Kestrel</title>", status_code=403,
                            headers=code_headers("NET-004"))
                    return json_error(
                        "cross-site request refused", "NET-004", 403,
                        route="origin check", key="detail",
                    )
        return await call_next(request)

    from kestrel.web import error_page

    # A page that fails gets a calm page with the plain details (D-UI-152); anything that is not
    # a page navigation keeps Starlette's own answer.
    app.add_exception_handler(Exception, error_page.handle)
    from kestrel.web.pages.extension_api import Refused, refused_response

    # The extension's routes refuse a missing or wrong key with their own JSON (D-EXT-741).
    app.add_exception_handler(Refused, refused_response)

    # A database another process or request is still writing (after busy_timeout) is a moment's
    # wait, never a server error: say so plainly, as a toast for an htmx request (hardware check,
    # 2026-10-26: POST /settings/desktop answered 500 while a closing copy held the file).
    import sqlite3

    from sqlalchemy.exc import OperationalError as SAOperationalError

    async def _db_busy(request: Request, exc: Exception) -> Response:
        if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
            return await error_page.handle(request, exc)
        log.warning("database_busy", path=route_of(request) or "unmatched",
                    error_type=type(exc).__name__)
        message = DB_BUSY_MESSAGE
        headers = {"Retry-After": "2"}
        if request.headers.get("HX-Request"):
            import json as _json

            headers["HX-Trigger"] = _json.dumps({"k-toast": {"message": message, "tone": "warn"}})
        return PlainTextResponse(message, status_code=503, headers=headers)

    app.add_exception_handler(SAOperationalError, _db_busy)
    app.add_exception_handler(sqlite3.OperationalError, _db_busy)

    # LAN shared key: the third control, and the only one that stops an unauthenticated DEVICE.
    # Installed unconditionally, not just when bind_all is set, so that flipping bind_all can never
    # expose an unprotected app: the middleware exempts loopback anyway, so it is inert on a
    # loopback-only install. Reads the key per request so Settings can rotate it with no restart.
    @app.exception_handler(OverflowError)
    async def _id_out_of_range(request: Request, exc: OverflowError) -> Response:
        """An id larger than SQLite can store is a 404, not a server error.

        FastAPI parses `{id}` as a Python int, which is unbounded, while SQLite INTEGER is 64-bit,
        so `session.get(Model, 10**20)` raises OverflowError deep in the driver. That reached the
        operator as a 500 on 37 route/id combinations, and the per-route "never 500" handlers could
        not help: their error path re-renders the page, which re-runs the same failing lookup
        outside the guard. Handled once here, where it covers every route including the paginator's
        OFFSET. Such a row cannot exist, so "not found" is the honest answer.
        """
        log.info("id_out_of_range", path=route_of(request) or "unmatched")
        return json_error("not found", "NET-008", 404, route=route_of(request), key="detail")

    install_lan_auth(app)

    @app.get("/auth")
    async def auth(request: Request, key: str = "", next: str = "/"):
        """One-scan join for a phone: validates the key, sets the cookie, and redirects, so the key
        never lingers in the address bar of every later page."""
        return auth_response(key, await current_key(), next)

    # Host validation, the other half of the same problem. The origin guard above stops a hostile
    # page WRITING; it cannot stop it READING, because DNS rebinding makes the attacker's own
    # document same-origin and the responses then become readable. That matters here: /settings
    # renders the LAN shared secret in cleartext, and the download routes return the operator's
    # resume and prep-pack PDFs. Pinning Host is what breaks rebinding, since the attacker cannot
    # forge it. Same control the MCP server already applies (kestrel/mcp/server.py sse_app), widened
    # the same way when the operator opts into serving beyond loopback.
    # NOT ["*"] under bind_all: that would re-open DNS rebinding at exactly the moment the app is
    # most exposed, and since a rebound request arrives on loopback the shared key does not backstop
    # it. Pinned to the addresses this machine answers on now (_OwnHostMiddleware, D-SEC-39991).
    fixed_hosts = [
        "127.0.0.1", "localhost", "[::1]",
        *public_hostnames,  # the tunnel forwards the public Host header (docs/WEBAPP.md)
    ]
    if own_addresses is not None:
        app.add_middleware(
            _OwnHostMiddleware, own_addresses=own_addresses, allowed_hosts=fixed_hosts)
    else:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=fixed_hosts)

    app.mount("/static", _VersionedStatic(directory=paths.web_static_dir()), name="static")
    from kestrel.web.csp import router as frame_css_router

    app.include_router(frame_css_router)
    from kestrel.web.routes_window import router as window_router

    app.include_router(window_router)
    app.include_router(api_router)
    app.include_router(learning_router)
    app.include_router(quick_router)
    app.include_router(pages_router)
    from kestrel.web.routes_control import router as control_router

    app.include_router(control_router)
    import importlib

    for name in _PAGE_MODULES:
        module = importlib.import_module(f"kestrel.web.pages.{name}")
        app.include_router(module.router)
    return app
