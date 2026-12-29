"""The pipeline worker (SPEC.md 6.6). It drains one tier fully before starting the next, because
Tier 1 and Tier 2 use different models and 16GB of VRAM cannot hold both without thrash (unload +
reload on every task). Within a tier it runs settings.concurrency.{tier1,tier2} leases in parallel.

Every unit of work is a leased Task row, so a kill mid-run resumes cleanly: reclaim_expired returns
crashed leases, handlers are idempotent on stage, and enqueue is idempotent per opportunity, so
restart neither loses nor duplicates work. A graceful stop lets in-flight tasks finish and leaves
the rest pending. Progress reports per-tier throughput and an ETA from the trailing 20 completions.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, cast

import structlog
from sqlalchemy import and_, case, func, not_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kestrel import netloc
from kestrel.config import HostedMode, Settings
from kestrel.db.base import utcnow_iso
from kestrel.db.models import Opportunity, ScrapeRun, Source, Task
from kestrel.errors import failure_record
from kestrel.llm import credit
from kestrel.llm.client import LLMClient, tier_credit_hold
from kestrel.llm.consent import ModelOverrideError, settings_with_override
from kestrel.llm.engine_cycle import engine_unreachable
from kestrel.pipeline import lane, prescore, recheck, runlog
from kestrel.pipeline._shared import HandlerOutcome, client_for
from kestrel.pipeline.embed import enqueue_stale_embeddings, handle_embed
from kestrel.pipeline.profile import load_profile
from kestrel.pipeline.tier0 import run_tier0_batch
from kestrel.pipeline.tier1 import handle_t1
from kestrel.pipeline.tier2 import handle_t2
from kestrel.queue.queue import (
    REASON_APPROVAL,
    REASON_CORRECTIONS,
    REASON_CREDIT,
    REASON_LOCAL_ONLY,
    REASON_SERVICE,
    TaskQueue,
    claimable,
    in_lane,
)
from kestrel.services.run_model import (
    SWITCHED_TO_COMPUTER_NOTE,
    SWITCHED_TO_ONLINE_NOTE,
    T2_ONLY_KEY,
    fell_back_note,
)

log = structlog.get_logger()

# A scoring task can outlive its lease. Tier 2's per-request timeout is 600s and `run_guarded`
# may issue an attempt, then a repair, then a reasoning-off re-ask, so one task can run far longer
# than any single request. Without a heartbeat the lease expires mid-call, `claimable()` reports
# the row as available, and the next `Worker.run()` reclaims and re-leases it while the first
# handler is still scoring: two handlers write duplicate Evaluations and race on `opp.stage`, so a
# role one handler wrote as `t1_reject` can lose to a `t1_pass` (hard rule 4: a wrongly rejected
# opportunity is invisible and unrecoverable), and the tokens are spent twice.
#
# Two defences, because they fail independently: the lease is longer than one request, and a
# heartbeat renews it every _RENEW_S for as long as the handler runs. Mirrors
# kestrel/interview/story_task.py, which already does this for the story build.
_TASK_LEASE_S = 900
_RENEW_S = 120
# After "database is locked" a renewal is retried this soon, doubling back up to _RENEW_S.
_RENEW_LOCK_BACKOFF_S = 5.0
# How soon a drain with only one side at work (online models, or the rest) sees the other's tasks.
_SIDE_POLL_S = 2.0
# Where a drained task type's counts live on RunStats, so a crashed worker is recorded where the
# run summary and the live run panel actually read it.
_STATS_FIELD = {"t1": "tier1", "t2": "tier2", "embed": "embed"}


async def _renew_lease(queue: Any, task_id: int, worker_id: str) -> None:
    """Keep one task's lease alive while its handler runs (hard rule 5, resumability).

    Renewal is best effort and never aborts the scoring: SQLite answering "database is locked"
    backs off and tries again shortly, any other error waits for the next beat, and a lease
    actually lost (heartbeat False: reclaimed, or another worker took it) stops renewing. Cancelled
    by the worker when the handler returns."""
    from sqlalchemy.exc import OperationalError

    from kestrel.queue.queue import _is_lock_error

    delay = _RENEW_S
    backoff = _RENEW_LOCK_BACKOFF_S
    while True:
        await asyncio.sleep(delay)
        try:
            alive = await queue.heartbeat(
                task_id, worker_id, lease_seconds=_TASK_LEASE_S
            )
        except OperationalError as exc:
            if not _is_lock_error(exc):
                log.warning("pipeline_renew_error", task=task_id, error=str(exc))
                delay = _RENEW_S
                continue
            log.info("pipeline_renew_locked", task=task_id, retry_in_s=backoff)
            delay = backoff
            backoff = min(backoff * 2, _RENEW_S)
            continue
        except Exception as exc:  # noqa: BLE001 - a missed renewal must not kill the scoring
            log.warning("pipeline_renew_error", task=task_id, error=str(exc))
            delay = _RENEW_S
            continue
        if not alive:
            log.warning("pipeline_lease_lost", task=task_id, worker=worker_id)
            return
        delay, backoff = _RENEW_S, _RENEW_LOCK_BACKOFF_S

ProgressCb = Callable[[str], None]

# The tier whose model a task's `model_override` replaces, per task type. On a t1 task only a
# Score again (`rescore`) override applies to Tier 1 (D-UI-50); a run's one-run model rides on a
# t1 task as T2_ONLY_KEY instead and reaches Tier 2 alone (D-UI-72).
_OVERRIDE_TIER = {"t1": "tier1", "t2": "tier2"}
# The task types the engine preflight judges, by tier (D-WORKER-6). The embed tier runs on
# Ollama unless it is the in-process model (SPEC.md 8.1.1); it takes no per-task model.
_ENGINE_TIER = {**_OVERRIDE_TIER, "embed": "embed"}
# Every tier a drain may send to Ollama (the scoring and embed tiers, and tier3 for letters,
# follow-ups and research): a cycle probes once when any of them is on Ollama.
_PROBED_TIERS = ("tier1", "tier2", "tier3", "embed")


# Payload keys that tie a task to a route of its own: an approval stamp or a confirmed model, a
# Score again model, a one-run model pick, or the local-only lane. Such a task is never switched
# to online models mid-run (#240, Codex round 1): it runs on the route it was queued for.
def _carries_its_own(payload: dict) -> bool:
    from kestrel.llm.consent import APPROVAL_KEY, CONSENT_KEY

    # A stamp counts when it is there at all: an EMPTY approval is what a Local run writes
    # ("approves no online destination"), so it ties the task to this computer; read by
    # truthiness it was switched online and then held forever (Codex round 2, owner item 82).
    if any(payload.get(k) is not None for k in (APPROVAL_KEY, CONSENT_KEY)):
        return True
    keys = ("model_override", T2_ONLY_KEY, lane.LOCAL_ONLY, "lane")
    return any(payload.get(k) for k in keys)


def _tier_external(settings: Settings, tier: str) -> bool:
    """Whether `tier` names an external backend (whatever Hosted mode says)."""
    tcfg = settings.llm.tiers.get(tier)
    backend = settings.llm.backends.get(tcfg.backend) if tcfg else None
    return bool(backend and backend.external)


def _tier_beside_local(settings: Settings, tier: str) -> bool:
    """Whether `tier` may run while a model on this computer does (D-LLM-39404). Not the same as
    external: a person's own service is external wherever it runs, on this computer too."""
    return _tier_external(settings, tier) and netloc.surely_online(
        settings.llm.backends[settings.llm.tiers[tier].backend].base_url)


# Why scoring waits on the local AI engine, per tier ("tier1", "tier2"), while a drain finds it
# not ready (D-WORKER-6): ENGINE_DOWN when nothing answers at Ollama's address, MODEL_MISSING when
# the tier's model is not among its installed models. Set and cleared by Worker.drain_tier at the
# start of each Tier 1 and Tier 2 drain; web.unscored reads it so a waiting role says why. One
# process holds the worker and the pages, so a module-level record is the shared state.
ENGINE_DOWN = "engine_down"
MODEL_MISSING = "model_missing"
_ENGINE_WAIT: dict[str, str] = {}


def engine_wait() -> dict[str, str]:
    """{tier: reason} for every tier whose scoring is waiting on the local engine now."""
    return dict(_ENGINE_WAIT)


def engine_waiting_types() -> tuple[str, ...]:
    """The scoring task types whose tier the preflight is waiting on, by the last record. The
    cycle's work check uses Worker.engine_skip_types, which probes again first."""
    waiting = set(_ENGINE_WAIT)
    return tuple(t for t, tier in _ENGINE_TIER.items() if tier in waiting)


def _ollama_model(settings: Settings, tier: str) -> str | None:
    """The model `tier` would ask Ollama for, or None when the tier does not run on Ollama (an
    online backend, the in-process engine, or another local server at another address, which
    the Ollama probe cannot speak for)."""
    tcfg = settings.llm.tiers.get(tier)
    backend = settings.llm.backends.get(tcfg.backend) if tcfg else None
    if tcfg is None or backend is None or backend.engine != "http":
        return None
    from kestrel.llm.engine_cycle import same_engine

    if not same_engine(backend.base_url, settings.llm.ollama_native_url):
        return None  # localhost, 127.0.0.1 and ::1 are one host (round 6)
    return str(tcfg.model)


def _model_here(settings: Settings, tier: str) -> str | None:
    """The model `tier` runs on this computer under `settings`, or None when it runs on another
    computer or online. Give it a task's own settings (_task_settings) to follow its override."""
    from kestrel.llm.client import on_this_computer

    tcfg = settings.llm.tiers.get(tier)
    backend = settings.llm.backends.get(tcfg.backend) if tcfg else None
    if tcfg is None or backend is None or backend.external:
        return None
    return str(tcfg.model) if on_this_computer(backend.base_url or "") else None


def probe_engine(
    settings: Settings, *, fresh: bool = False
) -> tuple[str | None, list[str]] | None:
    """The Ollama probe the preflight judges by: setup_state.probe_ollama, the one Setup and
    Models use (short connect timeout; cached a few seconds unless `fresh`). Sync: called via
    to_thread. A module-level seam so the test suite, which has no Ollama, can stand it down."""
    from kestrel.services.setup_state import probe_ollama

    return probe_ollama(settings, fresh=fresh)


async def begin_engine_cycle(settings: Settings) -> None:
    """Take this cycle's one engine answer (llm.engine_cycle, D-WORKER-6 amended, rounds 4 and
    5): a fresh probe when any engine tier or drain tier runs on Ollama, none otherwise (an
    all-online setup never touches Ollama). The work check and every drain read it; a call that
    cannot connect turns it to "down" for the rest of the cycle."""
    from kestrel.llm import engine_cycle

    if not any(_ollama_model(settings, t) for t in _PROBED_TIERS):
        engine_cycle.start(None)
        return
    probe = await asyncio.to_thread(probe_engine, settings, fresh=True)
    engine_cycle.start(settings.llm.ollama_native_url, probe)


def end_engine_cycle() -> None:
    """Forget the cycle's answer and any loss, so nothing outside a cycle reads a stale one."""
    from kestrel.llm import engine_cycle

    engine_cycle.stop()


async def _engine_probe_for(settings: Settings) -> tuple[str | None, list[str]] | None:
    """The cycle's answer for this Ollama address when a cycle holds one, else a probe now."""
    from kestrel.llm import engine_cycle

    held, probe = engine_cycle.answer(settings.llm.ollama_native_url)
    if held:
        return probe
    return await asyncio.to_thread(probe_engine, settings)


def engine_problem(
    settings: Settings, tier: str, probe: tuple[str | None, list[str]] | None
) -> str | None:
    """Why `tier` cannot run on Ollama now, from a setup_state.probe_ollama result, or None
    (ready, not an Ollama tier, or not probed)."""
    model = _ollama_model(settings, tier)
    if model is None or probe is None:
        return None
    version, tags = probe
    if version is None:
        return ENGINE_DOWN
    from kestrel.setup import _tag_present

    return None if _tag_present(model, tags) else MODEL_MISSING


def _note_engine(tier: str, problem: str | None, model: str | None) -> None:
    """Record why `tier` waits on the local engine (or that it no longer does) and log a change
    once: the one place the record changes, for the scoring drains and every other drain."""
    before = _ENGINE_WAIT.get(tier)
    if problem is None:
        _ENGINE_WAIT.pop(tier, None)
        if before is not None:
            log.info("engine_ready", tier=tier)
        return
    _ENGINE_WAIT[tier] = problem
    if before != problem:
        log.warning("engine_wait", tier=tier, reason=problem, model=model)


async def local_engine_ready(settings: Settings, tier: str) -> bool:
    """The engine check every drain that sends to Ollama makes before its first lease
    (D-WORKER-6 amended, siblings): story builds, likely questions, title suggestions, company
    summaries, follow-up drafts and letter drafts. False while `tier` runs on Ollama and Ollama
    is not answering or lacks the tier's model: the drain leases nothing, so no task spends a
    try, and the next cycle asks again. True for a tier that does not run on Ollama (an online
    model, the in-process engine, another local server). Same probe and record as the scoring
    preflight."""
    model = _ollama_model(settings, tier)
    if model is None:
        _note_engine(tier, None, None)  # moved off Ollama: an old wait no longer applies
        return True
    probe = await _engine_probe_for(settings)
    problem = engine_problem(settings, tier, probe)
    _note_engine(tier, problem, model)
    return problem is None


def engine_lost_for(settings: Settings, tier: str) -> bool:
    """Checked before every lease by each drain on Ollama (round 6): once a call in this cycle
    could not reach Ollama, a drain whose tier runs on it leases nothing more this cycle. A tier
    that does not run on Ollama (the online lane) is never stopped by it."""
    from kestrel.llm import engine_cycle

    return engine_cycle.lost() and _ollama_model(settings, tier) is not None


async def ollama_answering(settings: Settings) -> bool:
    """Whether Ollama answers at all, by the cycle's one answer (or a probe now outside a cycle).
    For a drain whose model is chosen per task (the model check), where only "nothing answers"
    is certain before the task runs. True when the suite stood the probe down."""
    probe = await _engine_probe_for(settings)
    return probe is None or probe[0] is not None


def held_types(settings: Settings, types: tuple[str, ...] = ("t1", "t2")) -> tuple[str, ...]:
    """The task types among `types` whose tier routes to a backend on hold as out of credit."""
    return tuple(
        t for t in types if t in _OVERRIDE_TIER and tier_credit_hold(settings, _OVERRIDE_TIER[t])
    )


@dataclass
class TierStats:
    completed: int = 0
    errors: int = 0
    # Leased then deferred this drain (#154 measurement): a held task going back unstarted.
    # Zero is the healthy state after the queue-level hold fix; a steady non-zero count means
    # held tasks are still being leased.
    held: int = 0
    elapsed_s: float = 0.0
    # The roles this tier finished, so a run's "N roles rated" counts each role once even when
    # it went through both tiers (a role rated by t1 and t2 is one role, not two).
    roles: set[int] = field(default_factory=set)

    @property
    def per_minute(self) -> float:
        return (self.completed / self.elapsed_s * 60.0) if self.elapsed_s > 0 else 0.0


@dataclass
class RunStats:
    tier0: dict = field(default_factory=dict)
    embed: TierStats = field(default_factory=TierStats)
    tier1: TierStats = field(default_factory=TierStats)
    tier2: TierStats = field(default_factory=TierStats)


class Worker:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        client: LLMClient,
        settings: Settings,
        *,
        stop: asyncio.Event | None = None,
        progress: ProgressCb | None = None,
        paused: Callable[[], bool] | None = None,
    ) -> None:
        self._sm = sessionmaker
        # The app's pause flag (review finding 2): every drain checks it between tasks, so a
        # pause finishes the leased task, releases nothing mid-task and claims no more.
        self._paused = paused or (lambda: False)
        self._client = client
        self._settings = settings
        self._online_approval: dict | None = None
        self._mid_run_switch_note: str | None = None
        # Whether this run follows the stored choice (no one-run mode was asked for): only then
        # does online turned on mid-run reach it, at the next role (#240, D-PRIV-942). A run the
        # person asked to be local stays local.
        self._follows_stored = False
        # The stored settings a local run switched to when online was turned on mid-run, or None.
        self._switched: Settings | None = None
        self._fell_back_note: str | None = None
        # Told when the run switches to online models or back (the app's run card, #240).
        self.on_switch: Callable[[Settings | None], None] | None = None
        self._queue = TaskQueue(sessionmaker)
        self._stop = stop or asyncio.Event()
        self._progress = progress or (lambda _m: None)
        self._profiles = {t: load_profile(t) for t in ("employment", "consulting")}
        # The Ollama probe this drain judges against (engine_problem); None: not probed.
        self._engine_probe: tuple[str | None, list[str]] | None = None
        # The models tasks ran on this computer, each with the task type it last ran for.
        self._local_models: dict[str, str] = {}

    def request_stop(self) -> None:
        self._stop.set()

    def _halted(self) -> bool:
        """Stop requested or worker paused: claim nothing more (finding 2)."""
        return self._stop.is_set() or self._paused()

    def apply_settings(
        self, settings: Settings, *, online_approval: dict | None = None,
        follows_stored: bool = False,
    ) -> None:
        """Swap in freshly resolved settings for the worker AND its client. The client resolves
        each tier's backend and model from its own `settings`, so updating only the worker's copy
        (what the serve loop used to do) left the client on the settings it was built with and
        a Settings-page change to a tier never reached the model call.

        `follows_stored`: these are the stored choice's settings (no one-run mode was asked
        for), so online turned on mid-run is picked up at the next role (#240)."""
        self._settings = settings
        self._online_approval = online_approval
        self._follows_stored = follows_stored
        self._set_switched(None)
        self._fell_back_note = fell_back_note(settings)
        if hasattr(self._client, "settings"):
            self._client.settings = settings
        self.refresh_profiles()

    def begin_run(self) -> None:
        """A new run starts: no switch note carries over from the last one."""
        self._mid_run_switch_note = None

    @property
    def run_note(self) -> str | None:
        """The note for this run's row: a mid-run switch (to online or back to this computer),
        else why a stored online choice fell back to local at the start (#240, D-PRIV-942)."""
        return self._mid_run_switch_note or self._fell_back_note

    def _set_switched(self, settings: Settings | None) -> None:
        changed = settings is not self._switched
        self._switched = settings
        if changed and self.on_switch is not None:
            self.on_switch(settings)

    def refresh_profiles(self) -> None:
        """Re-read profile.yml when it has changed on disk (the Profile page writes it, D-UI-21),
        so a saved threshold reaches the next cycle without a restart. Called from
        apply_settings, once per cycle: a drain already running finishes on the old profile."""
        from kestrel.services.profile_edit import profile_path

        try:
            stamp = profile_path().stat().st_mtime_ns
        except OSError:
            stamp = 0
        if stamp != getattr(self, "_profile_stamp", None):
            self._profile_stamp = stamp
            self._profiles = {t: load_profile(t) for t in ("employment", "consulting")}

    async def resolve_settings(self, mode: str | None) -> Settings:
        """Settings for one run: the setting-table layer plus the requested mode ("local" or
        "hosted"), resolved once so the whole run scores on one tier set. None keeps the settings
        the worker already holds, whose own `llm.mode` is then what the run records."""
        if mode is None:
            return self._settings
        from kestrel.services.setting_overrides import load_settings_with_db

        async with self._sm() as s:
            return await load_settings_with_db(s, mode=mode)

    async def reclaim(self) -> int:
        """Return any crashed (expired) leases to the queue before draining, quarantine the dead
        scoring tasks (pipeline.deadletter), then re-enqueue orphans once (requeue_orphans).
        Called once per worker startup; `sweep` repeats the scoring part every cycle."""
        n = await self._queue.reclaim_expired()
        await self.quarantine_dead()
        await self.requeue_orphans()
        return n

    async def sweep(self) -> int:
        """Each cycle, before anything is leased (D-WORKER-7): a Tier 1 or Tier 2 task whose
        lease expired was claimed by a worker that is gone (a killed process, a crashed drain),
        so it goes back to the queue, or to dead-letter when out of tries; dead scoring tasks are
        quarantined; orphans get their one re-queue. Only expired leases are touched: a live
        drain renews its lease (_renew_lease), so nothing running is taken from under it, and
        every step is idempotent. Never fatal to the cycle."""
        from kestrel.pipeline.deadletter import SCORING_TYPES

        try:
            n = await self._queue.reclaim_expired(types=SCORING_TYPES)
        except SQLAlchemyError as exc:
            log.warning("cycle_reclaim_failed", error=str(exc))
            n = 0
        if n:
            log.info("cycle_reclaimed", count=n)
        await self.quarantine_dead()
        await self.requeue_orphans()
        return n

    async def quarantine_dead(self, task_ids: list[int] | None = None) -> list[int]:
        """A dead scoring task puts its role in Needs another try (pipeline.deadletter,
        D-WORKER-5). Never fatal: a failure is logged and the next cycle's sweep retries it."""
        from kestrel.pipeline.deadletter import quarantine_dead, tier_model_for

        try:
            return await quarantine_dead(
                self._sm, task_ids=task_ids, model_for=tier_model_for(self._settings)
            )
        except SQLAlchemyError as exc:
            log.warning("dead_scoring_quarantine_failed", error=str(exc))
            return []

    async def requeue_orphans(self) -> dict[str, int]:
        """A role waiting on a scoring step with nothing queued gets its task back, once
        (pipeline.orphans, D-UI-56). Never fatal to startup: a failure is logged and the role
        keeps reading "waiting" until the next start."""
        from kestrel.pipeline.orphans import requeue_orphans

        try:
            return await requeue_orphans(self._sm)
        except SQLAlchemyError as exc:
            log.warning("orphan_requeue_failed", error=str(exc))
            return {"requeued": 0, "stuck": 0}

    async def _has_claimable(self, task_type: str) -> bool:
        """Whether lease() could return anything for the type (queue.claimable)."""
        async with self._sm() as s:
            n = (
                await s.execute(
                    select(func.count())
                    .select_from(Task)
                    .where(Task.type == task_type, claimable(utcnow_iso()))
                )
            ).scalar_one()
        return n > 0

    async def _pending_count(self, task_type: str) -> int:
        async with self._sm() as s:
            return (
                await s.execute(
                    select(func.count())
                    .select_from(Task)
                    .where(Task.type == task_type, Task.status == "pending", ~in_lane())
                )
            ).scalar_one()

    async def release_lane(self) -> int:
        """At the end of a cycle, once every normal tier has drained: free the day's share of
        the background lane (pipeline.lane). Never starts a model; the freed tasks then go
        through the usual tier-by-tier drain."""
        if self._halted():
            return 0
        try:
            return await lane.release_due(
                self._sm, cap=self._settings.pipeline.lane_daily_cap,
                hosted=lane.scores_on_hosted(self._settings),
            )
        except SQLAlchemyError as exc:
            log.warning("lane_release_failed", error=str(exc))
            return 0

    async def drain_embed(self, stats: TierStats) -> None:
        """The embed tier: first enqueue every opportunity whose vector is missing or came from
        another model (once per embed model, D-EMBED-4), then drain. A failed sweep is logged and
        the drain still runs; new postings were enqueued at ingestion regardless."""
        try:
            await enqueue_stale_embeddings(self._sm, self._settings)
        except SQLAlchemyError as exc:
            log.warning("embed_sweep_failed", error=str(exc))
        await self.drain_tier("embed", self._settings.concurrency.embed, handle_embed, stats)

    async def _release_models(self) -> None:
        """D-VRAM-3: a finished run frees the graphics memory Kestrel's local models hold (the
        serve loop does the same after each run). Bounded; never fails the run."""
        from kestrel.llm import profiles

        try:
            await profiles.release_local_models(self._settings, profiles.RELEASE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - freeing memory must never fail a finished run
            log.warning("release_models_after_run_failed", error_type=type(exc).__name__)

    async def _unload_previous_tier(self, task_type: str, settings: Settings) -> None:
        """Before a task whose model runs on this computer, unload the models another tier's
        tasks ran here (#112). Ollama can crash loading a second model while the first is
        resident; the drain rule (never alternate tiers) makes this safe: nothing is about to use
        the old one. Memory only, nothing is deleted.

        `settings` are the ones this task runs on (_task_settings: a one-run pick or a Score
        again model included), so what is unloaded and what is remembered follow the task, not
        the configured tier. A task that runs on another computer or online unloads nothing and
        is not remembered; only a model this process sent to this computer's Ollama is ever
        unloaded (client.used_models), and never the one this task uses (D-VRAM-11)."""
        tier = _OVERRIDE_TIER.get(task_type)
        model = _model_here(settings, tier) if tier is not None else None
        if model is None:
            return
        from kestrel.llm.client import same_model, unload_model, used_models

        native = settings.llm.ollama_native_url
        ran_here = used_models(native)
        previous = [m for m, ran_for in self._local_models.items()
                    if ran_for != task_type and not same_model(m, model)]
        for name in previous:
            del self._local_models[name]
        self._local_models[model] = task_type
        previous = [m for m in previous if any(same_model(m, used) for used in ran_here)]
        if not previous:
            return
        import httpx

        async with httpx.AsyncClient(trust_env=False) as http:
            # Together, so a slow Ollama costs one wait and not one for each (D-LLM-39405).
            taken = await asyncio.gather(*(unload_model(http, native, n) for n in previous))
        for name, ok in zip(previous, taken, strict=True):
            if ok:
                log.info("worker_tier_switch_unload", previous=name, next=model)

    async def drain_tier(
        self,
        task_type: str,
        concurrency: int,
        handler: Callable[..., Awaitable[HandlerOutcome]],
        stats: TierStats,
    ) -> None:
        """Run up to `concurrency` leases in parallel until the tier's queue is empty or a stop is
        requested. Completions feed a trailing-window ETA.

        Tier 1 and Tier 2 drain one model at a time (CLAUDE.md: model swap thrash): claimable
        tasks are grouped by the model they will run on (the configured one, or a task's
        `model_override`), the configured model's group first, then the largest, and each group
        is drained to empty before the next starts. A mixed queue never alternates models. Models at
        an internet address use no memory here, so their groups drain beside the others
        (D-LLM-39404)."""
        # Preflight (D-WORKER-6): with the engine down or the model missing, the lease filter
        # below leaves out every task that would reach it, so none spends a try.
        await self._engine_wait(task_type)
        if task_type == "embed" and "embed" in _ENGINE_WAIT:
            return  # every embed task would reach the missing engine: none spends a try
        total_at_start = await self._pending_count(task_type)
        started = time.perf_counter()
        window: deque[float] = deque(maxlen=20)
        worker_id = f"pipeline-{task_type}"
        done_lock = asyncio.Lock()
        room_lock = asyncio.Lock()  # no local task starts while the unload before it is under way
        here = asyncio.Lock()  # one model group at a time off the online side (_drain_groups)
        # Tasks held this drain for an unapproved destination go back to pending; excluding them
        # keeps the drain from leasing the same held task again in a loop.
        held_ids: set[int] = set()

        async def one_worker(
            idx: int, group: Any = None, leased: list[int] | None = None, online: bool = False
        ) -> None:
            """Lease and run until nothing matches `group`, the lease filter of one model group."""
            wid = f"{worker_id}-online-{idx}" if online else f"{worker_id}-{idx}"
            while not self._halted():
                # Work that would run on a backend held as out of credit is not leased at all
                # (D-LLM-8 amended): the hold is judged per task from the model it will resolve
                # to, so a held override cannot loop lease/defer and a held configured backend
                # cannot starve an override that resolves to a local model.
                from kestrel.llm import engine_cycle

                if engine_cycle.lost():
                    # A call this cycle could not reach Ollama (round 7): from now on the lease
                    # filter judges each task by the model it will run on, its Score again
                    # model included, so nothing more reaches Ollama and an online one still runs.
                    if task_type not in _OVERRIDE_TIER:
                        if engine_lost_for(self._settings, _ENGINE_TIER.get(task_type, "")):
                            return  # embed on Ollama takes no per-task model: no more
                    else:
                        self._engine_probe = (None, [])
                excl = await self._hold_exclusion(task_type)
                where = group if excl is None else (
                    excl if group is None else and_(group, excl)
                )
                if held_ids:
                    skip = Task.id.not_in(held_ids)
                    where = skip if where is None else and_(where, skip)
                task = await self._queue.lease(
                    wid, types=[task_type], lease_seconds=_TASK_LEASE_S, where=where
                )
                if task is None:
                    return
                if leased is not None:
                    leased.append(task.id)
                # Held for the life of the handler, so a Tier 2 call that outlives the lease is
                # renewed rather than reclaimed underneath itself (see _TASK_LEASE_S).
                beat = asyncio.create_task(_renew_lease(self._queue, task.id, wid))
                try:
                    await _score_one(task, wid, task_type, task.payload or {}, online)
                finally:
                    beat.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await beat

        async def _score_one(
            task: Any, wid: str, task_type: str, payload: dict, online: bool
        ) -> None:
            """Run one leased task to a terminal queue state. Never raises: a handler crash and a
            failed send both go back to the queue (the page shows the reason and Try again) and the
            worker keeps draining."""
            opp_id = payload.get("opportunity_id")
            local_only = bool(payload.get(lane.LOCAL_ONLY) or "lane" in payload)
            if task_type in ("t1", "t2"):
                async with self._sm() as session:
                    opp = await session.get(Opportunity, opp_id) if opp_id else None
                    local_only = local_only or bool(
                        opp and lane.LANE_REASON in (opp.stage_reason or "")
                    )
                    if opp_id:
                        local_only = local_only or await lane.prior_lane(session, opp_id)
                    if local_only and opp:
                        # Decided from the task row as it is now, not as it was leased: a
                        # Score again or Try again may have stamped it since (lane.settle_recheck).
                        outcome, _ = await lane.settle_recheck(session, task.id, worker_id=wid)
                        await session.commit()
                        if outcome == lane.REJECTED:
                            return
                    if local_only:
                        # Stamped in place: the payload read at lease time is never written back,
                        # and the handler runs on the payload as stored now, so a request that
                        # landed after the lease reaches it.
                        fresh = await lane.stamp_leased(
                            session, task.id, wid, lane.LOCAL_ONLY, True)
                        await session.commit()
                        payload = fresh if fresh is not None else {
                            **payload, lane.LOCAL_ONLY: True}
                if local_only:
                    if lane.scores_on_hosted(self._settings):
                        held_ids.add(task.id)
                        await self._queue.defer(
                            task.id,
                            "held: background roles use local models only",
                            worker_id=wid,
                            reason=REASON_LOCAL_ONLY,
                        )
                        stats.held += 1
                        return
            if self._online_approval is not None and "online_approval" not in payload:
                async with self._sm() as session:
                    fresh = await lane.stamp_leased(
                        session, task.id, wid, "online_approval", self._online_approval)
                    await session.commit()
                payload = fresh if fresh is not None else {
                    **payload, "online_approval": self._online_approval}
            # A local-only role carries lane.LOCAL_ONLY on its payload by now (stamped above), so
            # _carries_its_own keeps it off the mid-run switch to online models (#240).
            settings, client = await self._task_settings(task_type, payload)
            from kestrel.llm.consent import held_for_approval, step_held

            tier = "tier1" if task_type == "t1" else "tier2"
            client_settings = getattr(client, "settings", settings)

            async def waits_for_service() -> bool:
                """Hold the task, its try kept, when its step names a service of the person's
                own that is held now (removed, moved or not accepted), before the task runs."""
                why = step_held(settings, (tier,)) or step_held(client_settings, (tier,))
                if why is None:
                    return False
                held_ids.add(task.id)
                await self._queue.defer(
                    task.id, f"held: {why}", worker_id=wid, reason=REASON_SERVICE)
                stats.held += 1
                return True

            async def stopped_meanwhile() -> bool:
                """The same for a task that failed: also held when online models went off while
                it ran, which spends no try either."""
                for used in (settings, client_settings):
                    if await self._queue.hold_if_stopped(task.id, used, tier, worker_id=wid):
                        held_ids.add(task.id)
                        stats.held += 1
                        return True
                return False

            if local_only and (
                lane.scores_on_hosted(settings) or lane.scores_on_hosted(client_settings)
            ):
                held_ids.add(task.id)
                await self._queue.defer(
                    task.id,
                    "held: background roles use local models only",
                    worker_id=wid,
                    reason=REASON_LOCAL_ONLY,
                )
                stats.held += 1
                return
            if await waits_for_service():
                return
            if held_for_approval(settings, (tier,), payload) or held_for_approval(
                client_settings, (tier,), payload
            ):
                held_ids.add(task.id)
                await self._queue.defer(
                    task.id,
                    "held: online destination changed or was not confirmed",
                    worker_id=wid,
                    reason=REASON_APPROVAL,
                )
                stats.held += 1
                return
            kwargs: dict = {}
            from kestrel.services.online_consent import CORRECTIONS_KEY

            if CORRECTIONS_KEY in payload:
                # The correction lines the operator confirmed (D-SCORE-3): Tier 2 holds the task
                # when the lines it would send now differ; Tier 1 hands them on unread.
                bound = str(payload[CORRECTIONS_KEY] or "")
                if task_type == "t2":
                    kwargs["corrections_digest"] = bound
                else:
                    kwargs["t2_carry"] = {CORRECTIONS_KEY: bound}
            if task_type == "t2":
                kwargs["changed"] = bool(payload.get("changed"))
                if payload.get("requested") or payload.get("rescore"):
                    kwargs["requested"] = True  # the operator asked: an empty end is reported
                if payload.get("rescore"):
                    kwargs["rescore"] = True
                    kwargs["requested_at"] = payload.get("requested_at")
                    kwargs["task_id"] = task.id
                    if payload.get("score_stub"):
                        kwargs["score_stub"] = True  # the operator's explicit Score again
            if task_type == "t1":
                if local_only:
                    kwargs["lane_local_only"] = True
                if "online_approval" in payload:
                    kwargs["online_approval"] = payload["online_approval"]
                if payload.get("rescore"):
                    # A score-again of a role Tier 1 set aside: the stage stays as it was
                    # until this task runs (queue.rescore), so the handler is told.
                    kwargs["rescore"] = True
                    kwargs["requested_at"] = payload.get("requested_at")
                    if payload.get("tier0_override"):
                        # Score this role anyway (D-UI-74): runs from t0_reject.
                        kwargs["tier0_override"] = True
                    if payload.get("model_override"):
                        # Score again on another model (D-UI-50): Tier 1 ran on it (or fell back,
                        # logged), and the Tier 2 task carries it on; that task's own settings
                        # re-check it when it runs, so a pick that can no longer run falls back
                        # there too (hard rule 4).
                        kwargs["model_override"] = payload.get("model_override")
                    if payload.get("score_stub"):
                        # Score again on a stub: Tier 1 passes the flag to Tier 2 (#128).
                        kwargs["score_stub"] = True
                if payload.get(T2_ONLY_KEY):
                    # A run's one-run model (D-UI-72): Tier 1 stays on the configured model;
                    # only the Tier 2 task Tier 1 enqueues carries the pick.
                    kwargs["t2_model_override"] = payload.get(T2_ONLY_KEY)
            # An online pick that was switched off since the drain began runs on the configured
            # model. It waits its turn there, beside no other local model (D-LLM-39404).
            fell_back = online and not _tier_beside_local(client_settings, tier)
            async with here if fell_back else contextlib.nullcontext():
                if fell_back and self._halted():  # stopped while it waited: not started, no try
                    await self._queue.give_back(task.id, {}, worker_id=wid)
                    return
                async with room_lock:
                    await self._unload_previous_tier(task_type, client_settings)
                try:
                    outcome = await handler(
                        self._sm,
                        client,
                        settings,
                        opportunity_id=opp_id,
                        profiles=self._profiles,
                        **kwargs,
                    )
                except Exception as exc:  # noqa: BLE001 - a handler crash retries the task
                    if await stopped_meanwhile():
                        return
                    log.error("handler_crash", task=task.id, type=task_type, error=str(exc))
                    status = await self._queue.fail(
                        task.id, failure_record(exc), worker_id=wid, retry=True,
                        engine_wait=engine_unreachable(exc),
                    )
                    if status == "dead":  # out of tries: Needs another try, never dropped
                        await self.quarantine_dead([task.id])
                    async with done_lock:
                        stats.errors += 1
                    return

            if outcome.action == "held":
                # Something the operator confirmed changed before the send (D-SCORE-3): nothing
                # was sent, and the task waits for a new confirmation like any approval hold.
                held_ids.add(task.id)
                await self._queue.defer(
                    task.id, outcome.error or "", worker_id=wid, reason=REASON_CORRECTIONS
                )
                stats.held += 1
                return

            if outcome.action == "error" and outcome.out_of_credit:
                # Not a failure of the role: the key has no credit. The task goes back unstarted
                # (resumable, hard rule 5); the hold keeps every other send from this backend.
                await self._queue.defer(
                    task.id, outcome.error or "", worker_id=wid, reason=REASON_CREDIT
                )
                stats.held += 1
                return

            if outcome.action == "error" and await stopped_meanwhile():
                return
            if outcome.action == "error":
                status = await self._queue.fail(
                    task.id, outcome.error or "", worker_id=wid, retry=True,
                    engine_wait=outcome.engine_unreachable,
                )
                if status == "dead":  # out of tries: Needs another try, never dropped
                    await self.quarantine_dead([task.id])
                async with done_lock:
                    stats.errors += 1
                return

            # `complete()` is False when this worker no longer owns the task: its lease was
            # reclaimed and someone else took it. The work itself is done and the row is already
            # terminal by that worker's hand, so this is not an error -- but counting it here
            # would report one task as completed twice on the same Run row and skew the progress
            # figures the live run panel polls.
            if not await self._queue.complete(task.id, worker_id=wid):
                log.warning("pipeline_complete_not_owned", task=task.id, worker=wid)
                return
            async with done_lock:
                stats.completed += 1
                if opp_id is not None:
                    stats.roles.add(int(opp_id))
                window.append(time.perf_counter())
                self._emit_progress(task_type, stats.completed, total_at_start, window)

        if task_type not in _OVERRIDE_TIER:
            await self._gather_workers(one_worker, concurrency, task_type, stats)
        else:  # each model drains at its own count (D-LLM-38207)
            await self._drain_groups(one_worker, here, concurrency, task_type, stats, held_ids)
        stats.elapsed_s = time.perf_counter() - started

    async def _drain_groups(
        self, one_worker: Any, here: asyncio.Lock, concurrency: int, task_type: str, stats: Any,
        held_ids: set[int],
    ) -> None:
        """Drain the tier's model groups in order, one at a time on each side: the models at an
        internet address, and the rest. While one side works, the other looks for new tasks every
        _SIDE_POLL_S, so a Score again pressed during a run waits only for its own side. `here` is
        held while a group of the rest runs, for an online pick that has to fall back to this
        computer."""
        async def side(where: Any, at_once: int, online: bool, leased: list[int]) -> None:
            async with contextlib.nullcontext() if online else here:
                await self._gather_workers(
                    functools.partial(one_worker, group=where, leased=leased, online=online),
                    min(concurrency, at_once), task_type, stats)

        running: dict[bool, tuple[asyncio.Task, list[int]]] = {}  # by side: online or not
        spent: set[bool] = set()
        try:
            while True:
                if not self._halted():
                    try:
                        groups = await self._model_groups(task_type, exclude_ids=held_ids)
                    except SQLAlchemyError as exc:  # a look that failed never cuts off work
                        if not running:
                            raise
                        log.warning("drain_groups_unread", type=task_type, error=str(exc))
                        groups = []
                    for where, at_once, online in groups:
                        if online in running or online in spent:
                            continue
                        leased: list[int] = []
                        running[online] = (
                            asyncio.create_task(side(where, at_once, online, leased)), leased)
                if not running:
                    return
                done, _ = await asyncio.wait(
                    [t for t, _ in running.values()], return_when=asyncio.FIRST_COMPLETED,
                    timeout=None if len(running) == 2 or self._halted() else _SIDE_POLL_S)
                for online, (work, leased) in list(running.items()):
                    if work not in done:
                        continue
                    del running[online]
                    work.result()
                    if not leased:  # counted but not claimable after all (a lost race): next cycle
                        spent.add(online)
        finally:  # only a cancelled or failed drain still has any
            for work, _ in running.values():
                work.cancel()
            await asyncio.gather(*(t for t, _ in running.values()), return_exceptions=True)

    async def _gather_workers(
        self, one_worker: Any, concurrency: int, task_type: str, stats: Any
    ) -> int:
        """Run the sibling workers to completion, whatever one of them does.

        Plain `asyncio.gather` re-raises the first exception immediately but does NOT cancel the
        others, so one worker failing on `lease()`, `complete()` or an unretried OperationalError
        unwound `drain_tier` with three coroutines still running unsupervised: still leasing and
        scoring, mutating the `stats` and `window` already written to the closed Run row, with
        their own exceptions then swallowed as "Task exception was never retrieved". Every
        sibling is awaited here.

        A crashed worker is COUNTED and then re-raised (review). Collecting the exceptions
        without surfacing them was its own defect: `drain_tier` returned normally, the outer
        `except` that writes a `failed` Run row was never reached, and the run was recorded as
        `done` for a drain that silently lost a worker. Cancellation is not a crash here: the outer
        drain owns shutdown, so it is counted and re-raised the same way (the caller's `except`
        treats CancelledError as cancellation, not failure).
        """
        results = await asyncio.gather(
            *(one_worker(i) for i in range(max(1, concurrency))), return_exceptions=True
        )
        crashed: list[BaseException] = []
        for i, r in enumerate(results):
            if isinstance(r, BaseException):
                log.error(
                    "pipeline_worker_crashed",
                    type=task_type,
                    worker=i,
                    error=f"{type(r).__name__}: {r}",
                )
                crashed.append(r)
        if crashed:
            # Counted on the drained tier's own stats, where the run summary and the live run panel
            # read them. No `await` between the read and the write, so this is safe on the single
            # loop the worker and every DB session share.
            #
            # The crash is NOT re-raised (review): re-raising skipped Tier 2 and embed
            # entirely, so one worker dying mid-drain turned a partial run into no run at all. A
            # degraded tier is already a normal outcome -- a 429 from a job board produces `partial`
            # and the next tier still runs -- and this now behaves the same way. The count on
            # `stats.errors` is what keeps the run from being reported as a clean `done`.
            tier_stats = getattr(stats, _STATS_FIELD.get(task_type, ""), None)
            if tier_stats is not None:
                tier_stats.errors += len(crashed)
        return len(crashed)

    async def _engine_wait(self, task_type: str) -> None:
        """Preflight before a Tier 1 or Tier 2 drain (D-WORKER-6). When the tier runs on Ollama,
        probe it (probe_engine: the probe Setup and Models use, cached a few seconds). Engine
        down or the tier's model missing: record why (engine_wait, read by the Pipeline and the
        role page), log it once, and keep the probe so the lease filter (_group_held,
        _hold_exclusion) leaves out every task that would reach the engine: nothing is leased
        and no try is spent. A Score again on a model that runs elsewhere still drains. The
        embed tier is judged the same way when it runs on Ollama; it has no per-task model, so
        while it waits its drain leases nothing (drain_tier)."""
        tier = _ENGINE_TIER.get(task_type)
        if tier is None:
            return
        self._engine_probe = None
        problem = None
        if _ollama_model(self._settings, tier) is not None:
            probe = await _engine_probe_for(self._settings)
            problem = engine_problem(self._settings, tier, probe)
            # Kept only while something is wrong, so a healthy drain's lease filter stays the
            # plain one (no extra query per lease).
            self._engine_probe = probe if problem is not None else None
        _note_engine(tier, problem, _ollama_model(self._settings, tier))

    async def engine_skip_types(self) -> tuple[str, ...]:
        """The scoring task types a cycle must not open a Run row for (D-WORKER-6 amended twice),
        decided fresh before the cycle's work check: each tier the last drain left waiting is
        probed again (the probe is cached a few seconds), so the cycle in which Ollama comes back,
        or a pulled model is chosen, opens its Run and holds its settings before anything is
        leased. A type still waiting is skipped only when the lease filter would let none of its
        claimable tasks through, so a Score again on a model that runs elsewhere opens the Run
        too. Leaves no probe behind: the drain probes for itself."""
        skip: list[str] = []
        for task_type in engine_waiting_types():
            # Probe again; once the engine is back the lease filter is the plain one, so any
            # claimable task means the cycle has work for this type.
            await self._engine_wait(task_type)
            if task_type == "embed":
                if "embed" in _ENGINE_WAIT:  # no per-task model: nothing can run elsewhere
                    skip.append(task_type)
            elif not await self._claimable_where(
                task_type, await self._hold_exclusion(task_type)
            ):
                skip.append(task_type)
        self._engine_probe = None
        return tuple(skip)

    async def _claimable_where(self, task_type: str, where: Any) -> bool:
        async with self._sm() as s:
            stmt = select(Task.id).where(Task.type == task_type, claimable(utcnow_iso()))
            if where is not None:
                stmt = stmt.where(where)
            return (await s.execute(stmt.limit(1))).first() is not None

    def _resolved_blocked(self, resolved: Settings, tier: str) -> bool:
        """Whether `resolved` sends `tier` to a backend that cannot take it now: held as out of
        credit, or the local engine down or missing the model (D-WORKER-6)."""
        if credit.any_held() and tier_credit_hold(resolved, tier) is not None:
            return True
        return engine_problem(resolved, tier, self._engine_probe) is not None

    async def _model_groups(
        self, task_type: str, *, exclude_ids: set[int] | None = None
    ) -> list[tuple[Any, int, bool]]:
        """(lease filter, most at once, online) for the tier's claimable tasks, one per model they
        will run on, in drain order: the configured model first, then by task count (largest first),
        then by name, so the order is stable. An override naming the configured model joins its
        group."""
        tier = _OVERRIDE_TIER[task_type]
        tcfg = self._settings.llm.tiers.get(tier)
        cfg = (str(tcfg.backend), str(tcfg.model)) if tcfg is not None else ("", "")
        backend = func.coalesce(func.json_extract(Task.payload, "$.model_override.backend"), "")
        model = func.json_extract(Task.payload, "$.model_override.model")
        if task_type == "t1":  # Tier 1 honors an override only on a Score again
            again = func.coalesce(func.json_extract(Task.payload, "$.rescore"), 0) == 1
            backend, model = case((again, backend), else_=""), case((again, model))
        async with self._sm() as s:
            rows = (
                await s.execute(
                    select(backend, model, func.count())
                    .where(
                        Task.type == task_type, claimable(utcnow_iso()),
                        Task.id.not_in(exclude_ids or ()),
                    )
                    .group_by(backend, model)
                )
            ).all()
        counts: dict[tuple[str, str] | None, int] = {}
        for b, m, n in rows:
            key = None if (not m or (str(b), str(m)) == cfg) else (str(b), str(m))
            counts[key] = counts.get(key, 0) + int(n)
        order = sorted(counts, key=lambda k: (k is not None, -counts[k], k or ("", "")))
        # A group whose model resolves to a backend held as out of credit is not drained: nothing
        # of it is leased until the hold clears (D-LLM-8 amended).
        order = [k for k in order if not self._group_held(tier, k)]
        out: list[tuple[Any, int, bool]] = []
        for key in order:
            if key is None:
                where = or_(model.is_(None), model == "",
                            and_(backend == cfg[0], model == cfg[1]))
            else:
                where = and_(backend == key[0], model == key[1])
            run = self._group_settings(tier, key)
            out.append((where, int(getattr(run.concurrency, tier)), _tier_beside_local(run, tier)))
        return out

    def _group_settings(self, tier: str, key: tuple[str, str] | None) -> Settings:
        """The settings the model group `key` (None: the configured model) runs on. An override
        that cannot run falls back to the configured model, exactly as `_task_settings`
        resolves it."""
        if key is None:
            return self._settings
        try:
            return settings_with_override(
                self._settings, tier, {"backend": key[0], "model": key[1]}
            )
        except ModelOverrideError:
            return self._settings

    def _group_held(self, tier: str, key: tuple[str, str] | None) -> bool:
        """Whether the model group `key` (None: the configured model) would be sent to a backend
        on hold as out of credit."""
        if not credit.any_held() and self._engine_probe is None:
            return False
        return self._resolved_blocked(self._group_settings(tier, key), tier)

    async def _hold_exclusion(self, task_type: str) -> Any:
        """A lease filter that leaves out the tasks which would run on a held backend, or None
        when no backend is held (the common case: no query is made)."""
        tier = _OVERRIDE_TIER.get(task_type)
        if tier is None or not (credit.any_held() or self._engine_probe is not None):
            return None
        tcfg = self._settings.llm.tiers.get(tier)
        cfg = (str(tcfg.backend), str(tcfg.model)) if tcfg is not None else ("", "")
        backend = func.coalesce(func.json_extract(Task.payload, "$.model_override.backend"), "")
        model = func.coalesce(func.json_extract(Task.payload, "$.model_override.model"), "")
        # Tier 1 honors an override only on a Score again (see _task_settings).
        applies = model != ""
        if task_type == "t1":
            applies = and_(applies, func.coalesce(
                func.json_extract(Task.payload, "$.rescore"), 0) == 1)
        async with self._sm() as s:
            rows = (
                await s.execute(
                    select(backend, model)
                    .where(Task.type == task_type, claimable(utcnow_iso()), applies)
                    .distinct()
                )
            ).all()
        cfg_held = self._group_held(tier, None)
        clauses: list[Any] = []
        on_cfg: list[Any] = [not_(applies), and_(backend == cfg[0], model == cfg[1])]
        for b, m in rows:
            key = (str(b), str(m))
            if key == cfg:
                continue
            try:
                settings_with_override(self._settings, tier, {"backend": key[0], "model": key[1]})
            except ModelOverrideError:
                on_cfg.append(and_(backend == key[0], model == key[1]))  # falls back to configured
                continue
            if self._group_held(tier, key):
                clauses.append(and_(applies, backend == key[0], model == key[1]))
        if cfg_held:
            clauses.append(or_(*on_cfg))
        return not_(or_(*clauses)) if clauses else None

    async def _task_settings(self, task_type: str, payload: dict) -> tuple[Settings, LLMClient]:
        """The settings and client for one task: the worker's own, or, for a score-again task
        that names another model (`model_override`, D-UI-50), a deep copy with that tier's model
        replaced for this task only. An override that can no longer run is logged and the task
        runs on the configured model instead: the role still gets scored (hard rule 4).

        `self._settings` is refreshed only between cycles, so a task that would reach an external
        backend first re-reads Hosted mode and the run card from the setting rows (_hosted_now,
        one small read) and asks the one gate for online sends (consent.online_send_held,
        D-PRIV-798). Turned off, its disclosure no longer acknowledged, or On this computer
        chosen since the cycle began: an override
        falls back to the configured model, and a configured hosted tier gets the live Hosted
        mode so the client refuses the send exactly as when it is off (Privacy: nothing leaves
        the machine after the operator turned that off). Local tasks pay no extra read."""
        override = payload.get("model_override")
        tier = _OVERRIDE_TIER.get(task_type)
        if tier is None:
            return self._settings, self._client
        if task_type == "t1" and not payload.get("rescore"):
            override = None  # Tier 1 runs a one-off model only for Score again (D-UI-72 amended)
        settings = self._settings
        if override:
            try:
                settings = settings_with_override(self._settings, tier, override)
            except ModelOverrideError as exc:
                log.warning("model_override_unavailable", type=task_type, reason=str(exc))
        elif (self._follows_stored and not _carries_its_own(payload)
              and not _tier_external(settings, tier)):
            settings = await self._online_now(tier) or settings
        if _tier_external(settings, tier):
            from kestrel.llm.consent import online_send_held, switched_on, tick_current

            now = await self._settings_now(settings)
            live = now.llm.hosted_mode
            if online_send_held(now) is not None:
                if settings is self._switched:
                    # Online was turned on mid-run and is off again: back to the run's own
                    # local settings, never a refused send (#240).
                    log.warning("hosted_mode_off_mid_run", type=task_type, tier=tier)
                    self._set_switched(None)
                    self._mid_run_switch_note = SWITCHED_TO_COMPUTER_NOTE
                    return self._settings, self._client
                if settings is not self._settings:
                    log.warning(
                        "model_override_unavailable", type=task_type,
                        reason=(
                            "Hosted mode was turned off since this run began"
                            if not (switched_on(now) and tick_current(now))
                            else "On this computer was chosen since this run began"
                        ),
                    )
                    settings = self._settings
                if _tier_external(settings, tier):
                    log.warning("hosted_mode_off_mid_run", type=task_type, tier=tier)
                    if self._mid_run_switch_note is None:
                        self._mid_run_switch_note = SWITCHED_TO_COMPUTER_NOTE
                    settings = settings.model_copy(deep=True)
                    settings.llm.hosted_mode = live
        if settings is self._settings:
            return self._settings, self._client
        return settings, client_for(self._client, settings)

    async def _online_now(self, tier: str) -> Settings | None:
        """The stored settings, when online models were turned on since this run began and `tier`
        now runs online under them; None otherwise (#240, owner item 42: picked up at the next
        role). One small read of the hosted rows per local task; the full stored settings are
        loaded only when online is in use now. The caller still asks the one gate for online
        sends (online_send_held) on the rows as they are at that moment, and the client asks
        again before every request, so this never decides a send by itself."""
        if self._switched is not None:
            return self._switched if _tier_external(self._switched, tier) else None
        if not (await self._hosted_now()).active:
            return None
        from kestrel.llm.consent import online_send_held
        from kestrel.services.setting_overrides import load_settings_with_db

        try:
            async with self._sm() as s:
                stored = await load_settings_with_db(s)
        except (SQLAlchemyError, ValueError) as exc:  # unsure: stay on this computer
            log.warning("online_switch_read_failed", error=type(exc).__name__)
            return None
        if (stored.llm.mode not in ("hosted", "both") or not _tier_external(stored, tier)
                or online_send_held(stored) is not None):
            return None
        if credit.any_held() and tier_credit_hold(stored, tier) is not None:
            return None  # out of credit online (D-LLM-8): the role keeps scoring here
        log.info("hosted_mode_on_mid_run", tier=tier)
        self._set_switched(stored)
        self._mid_run_switch_note = SWITCHED_TO_ONLINE_NOTE
        return stored

    async def _settings_now(self, settings: Settings) -> Settings:
        """`settings` as a shallow copy whose Hosted mode and run card are what the setting rows
        hold NOW (_hosted_now), for asking the one gate for online sends mid-cycle."""
        live = await self._hosted_now()
        return settings.model_copy(
            update={"llm": settings.llm.model_copy(update={"hosted_mode": live})}
        )

    async def _hosted_now(self) -> HostedMode:
        """Hosted mode as the setting rows say it is NOW: the cycle's copy with every
        `llm.hosted_mode.<field>` row laid over it (the Settings > Hosted switch and the
        disclosure acknowledgement are written there), carrying the run card's rows as they are
        now (D-PRIV-798: On this computer chosen mid-cycle holds the send like the switch does).
        A row that no longer validates reads as
        off: when unsure, nothing is sent. Limitation: a row DELETED mid-cycle keeps the cycle's
        value until the next cycle (the switch writes False, it does not delete)."""
        from kestrel.llm.consent import hosted_mode_from_rows, state_now

        try:
            async with self._sm() as s:
                rows = await s.run_sync(state_now)
        except SQLAlchemyError as exc:
            log.warning("hosted_mode_read_failed", error=str(exc))
            return HostedMode(enabled=False)
        return hosted_mode_from_rows(self._settings.llm.hosted_mode, rows)

    def _emit_progress(self, task_type: str, done: int, total: int, window: deque[float]) -> None:
        eta = ""
        if len(window) >= 2:
            per_item = (window[-1] - window[0]) / (len(window) - 1)
            remaining = max(0, total - done)
            eta = f", eta ~{int(per_item * remaining)}s" if remaining else ""
        rpm = ""
        if len(window) >= 2:
            per_item = (window[-1] - window[0]) / (len(window) - 1)
            if per_item > 0:
                rpm = f", {60.0 / per_item:.1f}/min"
        self._progress(f"[{task_type}] {done}/{total}{rpm}{eta}")

    async def drain_scrapes(self, stats: TierStats | None = None) -> TierStats:
        """Execute every pending `scrape` task, one source at a time (each source rate-limits its
        own host; parallel sources would only multiply that). The scheduler, the tray's "scan
        now", and MCP `trigger_scan` all ENQUEUE these; this is their only consumer. A source
        that fails records its own scrape_run and the task completes: retrying a scrape through
        the queue would re-hit a public site that already answered with an error."""
        from kestrel.ingest.http import HttpClient
        from kestrel.ingest.runner import run_source
        from kestrel.ingest.signal_runner import run_signal_source
        from kestrel.ingest.signal_sources import SIGNAL_SOURCE_KINDS

        stats = stats or TierStats()
        started = time.perf_counter()
        wid = "pipeline-scrape"
        if self._halted() or not await self._has_claimable("scrape"):
            # Nothing queued: skip building the HTTP client. Its TLS context (the CA bundle
            # parse) is synchronous work on the shared event loop, and this runs every 5 s.
            stats.elapsed_s = time.perf_counter() - started
            return stats
        ing = self._settings.ingest
        async with HttpClient(
            user_agent=ing.user_agent,
            default_rate_per_sec=ing.default_rate_per_sec,
            timeout=ing.request_timeout_s,
            respect_robots=ing.respect_robots,
        ) as http:
            held_scrapes: set[int] = set()  # held this cycle; never leased again in a loop
            while not self._halted():
                task = await self._queue.lease(
                    wid, types=["scrape"], lease_seconds=1800,
                    where=Task.id.not_in(held_scrapes) if held_scrapes else None,
                )
                if task is None:
                    break
                source_id = (task.payload or {}).get("source_id")
                attempt_started = utcnow_iso()
                previous_run_id = 0
                try:
                    payload = task.payload or {}
                    if self._online_approval is not None and "online_approval" not in payload:
                        async with self._sm() as session:
                            fresh = await lane.stamp_leased(
                                session, task.id, wid, "online_approval", self._online_approval)
                            await session.commit()
                        payload = fresh if fresh is not None else {
                            **payload, "online_approval": self._online_approval}
                    async with self._sm() as s:
                        src = await s.get(Source, source_id) if source_id is not None else None
                        kind = src.kind if src else None
                        previous_run_id = await s.scalar(
                            select(func.max(ScrapeRun.id)).where(ScrapeRun.source_id == source_id)
                        ) or 0
                    if kind is None:
                        raise ValueError(f"source {source_id!r} not found")
                    if kind in SIGNAL_SOURCE_KINDS:
                        from kestrel.llm.consent import held_for_approval, step_held

                        # The cycle's settings are from its start: a classifier on an online
                        # model is judged, and run, with Hosted mode and the run card as they
                        # are now (D-PRIV-798), like a Tier 1 or Tier 2 task.
                        run_settings, run_client = self._settings, self._client
                        client_settings = getattr(self._client, "settings", self._settings)
                        if _tier_external(self._settings, "trigger") or _tier_external(
                            client_settings, "trigger"
                        ):
                            run_settings = await self._settings_now(self._settings)
                            client_settings = await self._settings_now(client_settings)
                            run_client = client_for(self._client, client_settings)
                        why = step_held(run_settings, ("trigger",)) or step_held(
                            client_settings, ("trigger",))
                        if (
                            why is not None
                            or held_for_approval(run_settings, ("trigger",), payload)
                            or held_for_approval(client_settings, ("trigger",), payload)
                        ):
                            held_scrapes.add(task.id)
                            await self._queue.defer(
                                task.id,
                                f"held: {why}" if why is not None else
                                "held: online destination changed or was not confirmed",
                                worker_id=wid,
                                reason=REASON_SERVICE if why is not None else REASON_APPROVAL,
                            )
                            stats.held += 1
                            continue
                        outcome = await run_signal_source(
                            self._sm, cast(int, source_id), http=http, client=run_client,
                            settings=run_settings,
                        )
                    else:
                        outcome = await run_source(
                            self._sm, source_id, http=http,
                            model_override=payload.get("model_override"),
                            model_label=payload.get("model_label"),
                            online_approval=payload.get("online_approval"),
                        )
                except Exception as exc:  # the source's own run recorded what it could
                    log.error("scrape_task_crash", task=task.id, source=source_id, error=str(exc))
                    await self._queue.fail(task.id, failure_record(exc), worker_id=wid, retry=False)
                    stats.errors += 1
                    try:
                        async with self._sm() as s:
                            src = await s.get(Source, source_id) if source_id is not None else None
                            if src is not None:
                                finished = utcnow_iso()
                                run = await s.scalar(
                                    select(ScrapeRun).where(
                                        ScrapeRun.source_id == source_id,
                                        ScrapeRun.id > previous_run_id,
                                        ScrapeRun.started_at >= attempt_started,
                                    ).order_by(ScrapeRun.id.desc()).limit(1)
                                )
                                if run is None:
                                    run = ScrapeRun(
                                        source_id=source_id, started_at=attempt_started,
                                        status="running", counts={},
                                    )
                                    s.add(run)
                                if run.status == "running":
                                    run.status = "failed"
                                    run.finished_at = finished
                                    run.error = f"{type(exc).__name__}: {exc}"
                                    run.counts = {**(run.counts or {}), "errors": 1}
                                src.last_run_at = finished
                                await s.commit()
                    except SQLAlchemyError as history_error:
                        log.error("scrape_crash_history_failed", task=task.id,
                                  source=source_id, error=str(history_error))
                    continue
                await self._queue.complete(task.id, worker_id=wid)
                stats.completed += 1
                if outcome.status != "ok":
                    stats.errors += 1
                self._progress(f"[scrape] source {source_id}: {outcome.status} {outcome.counts}")
        stats.elapsed_s = time.perf_counter() - started
        return stats

    async def run(
        self, *, track: str | None = None, limit: int | None = None, mode: str | None = None
    ) -> RunStats:
        """Full pass: reclaim crashed leases, Tier 0 sweep, then drain Tier 1, then Tier 2. A crash
        anywhere marks the run row `failed` with the error and re-raises; a run is never left
        `running` after the process that owned it has moved on. `mode` ("local" or "hosted")
        resolves the tier set for this whole run and is recorded on the Run row; an explicit
        "hosted" that cannot run raises config.HostedModeError before any row is written."""
        self.apply_settings(await self.resolve_settings(mode), follows_stored=mode is None)
        self.begin_run()
        stats = RunStats()
        run_id = await runlog.open_run(
            self._sm, name="pipeline", track=track, mode=self._settings.llm.mode
        )
        await begin_engine_cycle(self._settings)  # one engine answer for this run (round 4)
        try:
            return await self._run_tiers(stats, run_id, track=track, limit=limit)
        except Exception as exc:
            await runlog.finish_run(
                self._sm, run_id, status="failed",
                counts={"error": f"{type(exc).__name__}: {exc}"[:500]},
                notes=self.run_note,
            )
            raise
        finally:
            end_engine_cycle()

    async def _notify_run_finished(self, stats: RunStats, run_id: int | None = None) -> None:
        """Raise the run's notifications (kestrel.services.run_notify): ONE outcome (the "Run
        finished" summary, or a warning under Something needs attention when roles need another
        try) and, when the run found new roles worth a look, ONE consolidated alert. Never one
        per role. A failure here is logged with context and swallowed: the run is done."""
        from kestrel.services.run_notify import notify_run_finished

        try:
            await notify_run_finished(
                self._sm, run_id=run_id, rated=len(stats.tier1.roles | stats.tier2.roles)
            )
        except Exception as exc:  # noqa: BLE001
            # The one sanctioned broad catch: the run is already marked finished, and a notifier,
            # a toast backend or a summary query failing for ANY reason must not turn that into a
            # failed run. It is logged with context, never silently dropped.
            log.warning("run_finished_notification_failed", run_id=run_id,
                        error=type(exc).__name__, detail=str(exc)[:200], exc_info=True)

    async def _run_tiers(
        self, stats: RunStats, run_id: int, *, track: str | None, limit: int | None
    ) -> RunStats:
        await self.reclaim()

        # Roles the rules set aside under an older profile get another look first (rules only);
        # those that now pass go back to `new` and the sweep below carries them on.
        await recheck.drain(self._sm, settings=self._settings, stop=self._stop)
        await prescore.drain(self._sm, settings=self._settings, stop=self._stop)
        stats.tier0 = await run_tier0_batch(
            self._sm, settings=self._settings, track=track, limit=limit
        )
        self._progress(f"[t0] {stats.tier0}")

        # Embed FIRST. Tier 1's reranker gate and Tier 2's few-shot selection both look up the
        # opportunity's vector and silently degrade without one, so draining embed after them would
        # leave the first pass through every batch running blind.
        if not self._stop.is_set():
            await self.drain_embed(stats.embed)
        if not self._stop.is_set():
            await self.drain_tier("t1", self._settings.concurrency.tier1, handle_t1, stats.tier1)
        if not self._stop.is_set():
            await self.drain_tier("t2", self._settings.concurrency.tier2, handle_t2, stats.tier2)
        # Idle: the day's share of roles from found company boards (the background lane), which
        # then drain tier by tier like anything else.
        if not self._stop.is_set() and await self.release_lane():
            if not self._stop.is_set():
                await self.drain_tier(
                    "t1", self._settings.concurrency.tier1, handle_t1, stats.tier1
                )
            if not self._stop.is_set():
                await self.drain_tier(
                    "t2", self._settings.concurrency.tier2, handle_t2, stats.tier2
                )

        await runlog.finish_run(
            self._sm, run_id,
            status="stopping" if self._stop.is_set() else "done",
            counts=runlog.stats_counts(stats),
            notes=self.run_note,
        )
        if not self._stop.is_set():
            await self._release_models()
        # Notify the operator that the run is done (#109, #110, #111, #125 to #127). A stopped
        # run says nothing. Building the notice never fails a finished run.
        if not self._stop.is_set():
            await self._notify_run_finished(stats, run_id)
            # The first run's one automatic story build (D-STORY-700), the CLI path of the same
            # rule the serve loop applies after its tiers. Never fails a finished run.
            try:
                from kestrel.interview.first_run import queue_first_run_stories

                await queue_first_run_stories(self._sm, produced_tier2=stats.tier2.completed > 0)
            except Exception as exc:  # noqa: BLE001 - the next run asks again
                log.warning("first_run_stories_error", error_type=type(exc).__name__)
        return stats
