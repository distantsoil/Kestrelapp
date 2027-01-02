"""Start over from nothing (D-UI-27).

Two callers: the onboarding restart's "clear everything" choice, and `kestrel-cli reset` for
the operator validating a build from a truly fresh state. Both must leave the machine looking
like a first install, and both take a backup zip first so a reset is never the last word.

What goes: the database (opportunities, pursuits, documents, sources, settings rows), the
operator's config (profile.yml and the seeded YAML), logs, renders and every other file under
the data home. What can stay: `.env`, which holds API keys; `keep_keys=True` keeps it, because
re-entering a key is the one step a returning user should not have to repeat. The backup itself
is written OUTSIDE the data home, so the reset cannot delete it.

`reset_everything` is the CLI's file-level reset: the app must not be running (the database
file is open), and the CLI checks the instance lock. `reset_in_app` is the onboarding restart's
"clear everything" (D-UI-31): the app IS running, so instead of deleting the database file it
pauses the worker, empties every table in one transaction, clears the operator's files and the
in-process caches, re-seeds the shipped config, sources and layouts, and resumes the worker.

What `reset_in_app` keeps, on purpose: the machine's model setup (hardware_profile.json, the
rendered Modelfiles and the last doctor report), because the models are still in Ollama and
rebuilding them would cost the operator a long download for nothing; and the logs. The run mode
and hosted assignments are setting rows, so they go, and the onboarding asks again."""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import structlog
from sqlalchemy.exc import SQLAlchemyError

from kestrel import paths
from kestrel.errors import UserFacingError

log = structlog.get_logger()


@dataclass
class ResetResult:
    backup: Path | None
    removed: list[str]
    kept: list[str]
    failed: list[str] = field(default_factory=list)  # files that could not be removed


class ResetBusy(UserFacingError, RuntimeError):
    """A worker cycle is still running; nothing was deleted."""

    code = "DAT-003"


class ResetBackupFailed(UserFacingError, RuntimeError):
    """The backup that must precede a reset could not be made, so nothing was deleted. The
    underlying error (it can name a path) is logged, never carried in the message."""

    code = "DAT-004"

    def __init__(self) -> None:
        super().__init__("The backup before the reset failed, so nothing was deleted.")


class SetupUnfinished(UserFacingError, RuntimeError):
    """A restore or reset changed the data, then a put-back step failed (#163 A5, design F9).
    The step's own failure is the cause; it is logged by step name and type only, never shown.
    `files_failed` is set by the reset when files also stayed (design F12, text M7b)."""

    code = "DAT-011"
    files_failed = False

    def __init__(self) -> None:
        super().__init__(
            "The database change finished. Some files or setup steps could not be finished.")


def backup_dir() -> Path:
    """Next to the data home, never inside it."""
    return paths.data_home().parent / "Kestrel-backups"


def reset_everything(*, keep_keys: bool = True, backup: bool = True) -> ResetResult:
    from kestrel.services import unfinished
    from kestrel.services.backup import create_backup

    unfinished.finish()  # so the backup below is of one computer's data (D-DATA-40111)
    home = paths.data_home()
    zip_path: Path | None = None
    if backup and home.exists():
        out = backup_dir()
        out.mkdir(parents=True, exist_ok=True)
        try:
            zip_path = create_backup(out)
        except Exception as exc:  # no backup, no reset: the operator's data is not ours to lose
            log.warning("reset_backup_failed", error_type=type(exc).__name__, error=str(exc))
            raise ResetBackupFailed() from exc

    removed: list[str] = []
    kept: list[str] = []
    if home.exists():
        env = paths.dotenv_path()
        with unfinished.clearing(keep_keys):  # stopped in here, the next start finishes it
            # The database folder first: if anything still holds kestrel.db open, the reset stops
            # there with the config and keys untouched, instead of half way (review finding 8).
            for entry in sorted(home.iterdir(), key=lambda e: (e.name != "data", e.name)):
                if entry.name == unfinished.CLEAR_MARK:
                    continue
                if keep_keys and entry.resolve() == Path(env).resolve():
                    kept.append(entry.name)
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink(missing_ok=True)
                removed.append(entry.name)
    log.info("reset_everything", removed=removed, kept=kept, backup=str(zip_path or ""))
    return ResetResult(backup=zip_path, removed=removed, kept=kept)


# #163 A3 (design 3, owner decision D-QUEUE-15401): one deadline for a restore or a reset to wait
# for the worker and the lane to park and then stop, before it refuses with nothing changed.
MAINTENANCE_WAIT_S = 30.0

# Files under the config dir that are the operator's or seeded from the package. The machine's
# hardware_profile.json and models/ (rendered Modelfiles) are not in this list and stay.
_CONFIG_SUFFIXES = (".yml", ".yaml")
_CONFIG_EXTRA = ("settings.yml.bak", "settings.yml.incoming")
# Every side file of the profile holds the person's text: the Undo copy, one a killed save left
# (profile.yml.editing.<random>) and the ones Start fresh keeps (profile.yml.broken-<time>).
_PROFILE_SIDE = "profile.yml."
# The person's files under the data dir: renders, prep packs, the reranker and its PCA, the
# profile photo and the gold sets made from their judged roles (D-SEC-39633). What stays is
# listed with its reason in tests/test_reset_files.py: a new folder there is added here or there.
_DATA_SUBDIRS = ("documents", "prep_packs", "ml", "profile", "evals")


def _clear_files(keep_keys: bool) -> tuple[list[str], list[str], list[str]]:
    """Remove the operator's files. Never raises for one file: a PDF open in a viewer on Windows
    cannot be deleted, and one locked file must not leave the app half reset (review finding
    5). Returns removed, kept, and the ones that could not be removed."""
    from kestrel.llm import chatgpt_auth
    from kestrel.services import unfinished

    removed: list[str] = []
    kept: list[str] = []
    failed: list[str] = []

    def _gone(label: str, fn) -> None:
        try:
            fn()
            removed.append(label)
        except OSError as exc:
            log.warning("reset_file_kept", path=label, error=str(exc))
            failed.append(label)

    # Clear everything keeps API keys only by request. A personal account is never an API key.
    from kestrel.llm import claude_plan

    if os.path.lexists(paths.secrets_dir() / "claude_plan"):
        _gone("data/secrets/claude_plan", claude_plan.disconnect)
    plan = "data/secrets/chatgpt_plan.json"
    try:
        if chatgpt_auth.forget_for_reset():
            removed.append(plan)
    except OSError:
        log.warning("reset_file_kept", path=plan)
        failed.append(plan)

    cfg = paths.config_dir()
    if cfg.exists():
        for f in sorted(cfg.iterdir()):
            # .yml.bak.N: the files earlier restores saved (backup._save_own_file).
            if f.is_file() and (f.suffix in _CONFIG_SUFFIXES or f.name in _CONFIG_EXTRA
                                or ".yml.bak" in f.name or f.name.startswith(_PROFILE_SIDE)):
                _gone(f"config/{f.name}", lambda f=f: f.unlink(missing_ok=True))
            else:
                kept.append(f"config/{f.name}")
    for sub in _DATA_SUBDIRS:
        d = paths.data_dir() / sub
        if d.exists():
            _gone(f"data/{sub}", lambda d=d: shutil.rmtree(d))
    # Full copies of the database that restore leaves beside it (timestamped, or the older fixed
    # name). A reset that promises to delete every opportunity and pursuit must not leave them; the
    # backup it wrote first, outside the data folder, is the recovery path.
    db = paths.db_path()
    if db.parent.exists():
        for f in sorted(db.parent.glob(f"{db.name}.pre-restore*")):
            if f.is_file():
                _gone(f"data/{f.name}", lambda f=f: f.unlink(missing_ok=True))
    for folder in unfinished.folders():
        _gone(f"data/{folder.name}", lambda folder=folder: shutil.rmtree(folder))
    env = paths.dotenv_path()
    if env.exists():
        if keep_keys:
            kept.append(env.name)
        else:
            _gone(env.name, env.unlink)
    return removed, kept, failed


def _forget_caches() -> None:
    """Process-global caches that would otherwise answer from the data just deleted."""
    from kestrel.config import load_dotenv_into_environ
    from kestrel.services import hosted_models, setup_state, tracks
    from kestrel.web.deps import set_ui_scheme_cache
    from kestrel.web.routes_control import reset_status_caches

    load_dotenv_into_environ()  # a removed .env empties the key store
    tracks.forget_cache()
    set_ui_scheme_cache(None)
    setup_state.forget_ollama_probe()
    reset_status_caches()
    hosted_models.clear_cache()  # a model list fetched with a key that no longer exists


async def put_back(app_mod, first=(), last=(), *, seed_config: bool = False) -> None:
    """Put the app back into a working state after its data was replaced (a restore) or emptied
    (a reset): the config a reset removed, the caches that would answer from the old data, and
    the shipped sources, layouts and tracks. `first` and `last` are the caller's own steps, as
    (name, call) pairs, run before and after these.

    The rows are already written when this runs, so each step runs on its own (#163 A5): one that
    fails is logged by its name and error type only, every later step still runs, and when all
    have run SetupUnfinished (DAT-011) is raised from the first failure, so the caller says the
    data changed but setup needs attention. A cancel (process teardown) is not caught. `app_mod`
    is kestrel.web.app, handed in by the caller."""
    import inspect

    steps = list(first)
    if seed_config:
        steps.append(("seed_config", lambda: asyncio.to_thread(paths.seed_config)))
    steps += [
        ("forget_caches", lambda: _forget_caches()),
        ("seed_shipped_sources", lambda: app_mod._seed_shipped_sources()),
        ("seed_shipped_layouts", lambda: app_mod._seed_shipped_layouts()),
        ("load_enabled_tracks", lambda: app_mod._load_enabled_tracks()),
        *last,
    ]
    first_failure: Exception | None = None
    for name, step in steps:
        try:
            out = step()
            if inspect.isawaitable(out):
                await out
        except Exception as exc:  # noqa: BLE001 - one step must not cost the ones after it
            log.warning("put_back_step_failed", step=name, error_type=type(exc).__name__)
            if first_failure is None:
                first_failure = exc
    if first_failure is not None:
        raise SetupUnfinished() from first_failure


async def _empty_tables(sessionmaker, on_emptied=None, *, keep_keys: bool | None = None) -> int:
    """Delete every row of every table except alembic_version, children first, in one
    transaction: either all of it goes or none of it does. The model downloads and builds this
    computer is running keep their task rows (D-QUEUE-21): the setup loop runs through a reset,
    and its models are this computer's, not the person's data. `on_emptied` is called once the
    commit has succeeded, so a caller knows the rows are gone even if closing the session fails or
    the reset is cancelled. With KEEP_KEYS given, the same transaction leaves the row that has the
    next start clear the files when this process is stopped before it does (D-DATA-40111)."""
    from kestrel.db import models as _models  # (registers every table)
    from kestrel.db.base import Base
    from kestrel.services import unfinished
    from kestrel.services.model_tasks import TYPES as MODEL_TASK_TYPES

    tables = list(reversed(Base.metadata.sorted_tables))
    async with sessionmaker() as s:
        for table in tables:
            if table.name == "task":
                await s.execute(table.delete().where(table.c.type.not_in(MODEL_TASK_TYPES)))
            else:
                await s.execute(table.delete())
        if keep_keys is not None:
            s.add(_models.Setting(key=unfinished.RESET_KEY, value={"keep_keys": keep_keys}))
        # A cancel can land while SQLite is still committing on its own thread, so the commit is
        # shielded and its own outcome, not the cancel, says whether the rows are gone.
        commit = asyncio.ensure_future(s.commit())
        try:
            await asyncio.shield(commit)
        finally:
            await asyncio.wait([commit])
            if on_emptied is not None and not commit.cancelled() and commit.exception() is None:
                on_emptied()
    try:
        await _rewrite_database(sessionmaker)
    except (SQLAlchemyError, sqlite3.Error, OSError) as exc:
        log.warning("reset_database_not_rewritten", error_type=type(exc).__name__)
        raise _TextLeft(len(tables)) from exc
    return len(tables)


class _TextLeft(Exception):
    """The rows are gone, but the file could not be rewritten: their text may still be in it."""

    def __init__(self, tables: int) -> None:
        super().__init__("the database file was not rewritten")
        self.tables = tables


async def _rewrite_database(sessionmaker) -> None:
    """Rewrite the database file so the deleted rows' text is not in it, its WAL or its journal
    (D-SEC-39638): a deleted row's pages stay in the file, readable by a text search, until the
    file is rewritten. Raises when it cannot (a full disk, a file another program holds, a
    reader that keeps the WAL), so the caller reports it instead of saying all is gone."""
    async with sessionmaker() as s:
        conn = await s.connection(execution_options={"isolation_level": "AUTOCOMMIT"})
        await conn.exec_driver_sql("VACUUM")
        busy = (await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")).first()
        if busy is not None and busy[0]:
            raise OSError("the WAL could not be emptied: the database is in use")


async def reset_in_app(sessionmaker, *, keep_keys: bool = True) -> ResetResult:
    """Clear everything while the app runs (D-UI-31). Backup first, outside the data home, and
    no backup means no reset. The worker is paused for the duration and put back the way it was;
    a unit of work already in flight when the rows go fails on its own and is logged, which is
    harmless because there is nothing left for it to finish."""
    from kestrel.services import maintenance, unfinished
    from kestrel.services.backup import create_backup
    from kestrel.web import app as app_mod

    # #163 A1: the owner check comes before the backup, so a reset refused for another owner
    # writes nothing, not even a backup zip. `begin` checks again after the backup.
    if maintenance.owner() is not None:
        raise ResetBusy("A restore or reset is already running. Nothing was deleted.")
    out = backup_dir()
    try:
        out.mkdir(parents=True, exist_ok=True)
        zip_path = await asyncio.to_thread(create_backup, out)
    except Exception as exc:  # no backup, no reset
        log.warning("reset_backup_failed", error_type=type(exc).__name__, error=str(exc))
        raise ResetBackupFailed() from exc

    removed: list[str] = []
    kept: list[str] = []
    failed: list[str] = []
    # #163 A1 (D-QUEUE-15402): "Only `maintenance.begin` closes the hold and only `_run`'s
    # `finally` reopens it. The request owns nothing after `begin`. Nothing in Kestrel cancels
    # `_run`." An overlapping restore or a tray Resume cannot reopen it, and a page that goes
    # away does not stop a reset that was admitted.
    # D-SEC-20, #163 A3: the worker and the online lane finish the unit they hold, park, and are
    # then stopped and awaited (never cancelled, no lease handed back), so nothing made from the
    # deleted data is written into the emptied tables. Started again afterwards.
    async def reset_unit() -> None:
        nonlocal removed, kept, failed
        async with app_mod.work_loops_stopped(MAINTENANCE_WAIT_S) as stopped:
            # Not parked and stopped within MAINTENANCE_WAIT_S: refuse with nothing deleted. The
            # refusal is outside the try below, so a refused reset also writes nothing: no seeded
            # config, no shipped source brought back.
            if (
                not stopped
                # A quit began during the wait: delete nothing (#163 A1, until A4).
                or app_mod.app_stopping()
            ):
                raise ResetBusy(
                    "Kestrel is in the middle of a run. Nothing was deleted. Try again in a minute."
                )
            # Reseeding is for a reset that deleted something. The emptying is one transaction, so
            # when it fails ("database is locked") or is cancelled before its commit, nothing was
            # deleted and nothing is reseeded either: a shipped source the operator removed stays
            # removed. From the commit on, every exit (a failure or cancel clearing the files
            # included) reseeds, because the rows are gone (review finding 5).
            emptied = False
            cleared = False

            def _mark_emptied() -> None:
                nonlocal emptied
                emptied = True

            try:
                try:
                    n_tables = await _empty_tables(
                        sessionmaker, _mark_emptied, keep_keys=keep_keys)
                except _TextLeft as left:
                    # Said as a file that stayed, never as a reset that worked.
                    n_tables = left.tables
                    failed.append("data/kestrel.db")
                removed.append(f"{n_tables} tables emptied")
                from kestrel.llm import chatgpt_auth
                from kestrel.services import claude_login

                claude_login.session.reset()
                await chatgpt_auth.cancel()
                r, k, f = await asyncio.to_thread(_clear_files, keep_keys)
                cleared = True
                removed += r
                kept += k
                failed += f
            except Exception as exc:
                if not emptied:  # the caller reports it as such (D-DATA-32001)
                    vars(exc)["nothing_deleted"] = True
                raise
            finally:
                # Whatever happened once the rows were deleted, the app is put back into a working
                # state: the seeded config, sources, layouts and fresh caches (review finding 5).
                if emptied:
                    # Before anything new is made here, so no later start clears it.
                    await asyncio.to_thread(unfinished.settle)
                    try:
                        await put_back(app_mod, seed_config=True)
                    except SetupUnfinished as exc:
                        # Files that stayed, or a clearing that stopped, make it M7b (F12).
                        exc.files_failed = bool(failed) or not cleared
                        raise

    # The stopping check and `begin` run with no await between them.
    if app_mod.app_stopping():
        raise ResetBusy("A restore or reset is already running. Nothing was deleted.")
    try:
        op = maintenance.begin("reset", reset_unit)
    except maintenance.Busy:
        raise ResetBusy("A restore or reset is already running. Nothing was deleted.") from None
    # A page that goes away cancels this await only; the reset carries on to its own end.
    await asyncio.shield(op.task)
    log.info("reset_in_app", removed=removed, kept=kept, failed=failed, backup=str(zip_path))
    return ResetResult(backup=zip_path, removed=removed, kept=kept, failed=failed)
