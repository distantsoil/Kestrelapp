"""A restore or Clear everything that was stopped part way ends whole at the next start
(D-DATA-40111).

Both replace the database first and the files after it, so a kill in between used to leave the
database of one computer with the files of another. Now the database itself says what is still
owed: the write that replaces or empties it also writes one setting row, so the row is there
exactly when the change is. A restore keeps everything it will install in one folder beside the
database until it has, and its row lists each file it prepared with its digest: only a file on that
list, unchanged, is ever put in place later (D-DATA-40115). The next start then either finishes the
files (the row is there) or removes the folder (it is not), and leaves one word for the notice that
says which. The command line's clear deletes the database itself, so its mark is a file beside the
folders it deletes.

Every start calls `open_database`, which runs `finish` before anything reads the settings. Every
step can be repeated, so a stop in the middle of it is finished by the start after that."""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import structlog

from kestrel import paths
from kestrel.db.base import utcnow_iso

log = structlog.get_logger()

RESTORE_KEY = "restore.unfinished"  # what `backup._ready_files` returned
RESET_KEY = "reset.unfinished"  # {"keep_keys": bool}
NOTICE_KEY = "ui.stopped_notice"  # one of the words below, until the person closes the notice
KEYS = (RESTORE_KEY, RESET_KEY, NOTICE_KEY)  # never taken from a backup

RESTORED, KEPT, WAITING, PARTLY = "restored", "kept", "waiting", "partly"
# These two are also codes in kestrel.web.flash: after a clear, Kestrel opens on the setup.
RESET_FINISHED, RESET_FILES_IN_USE = "reset_finished", "reset_files_in_use"

_FOLDER = re.compile(r"restore-[0-9]{8}T[0-9]{12}Z")
PLAN = "plan.json"  # in the folder for as long as the restore still needs it; never read
LOCK_NAME = "restore.lock"
CLEAR_MARK = "reset.unfinished"  # in the data home, while the command line's clear deletes
LOCK_WAIT_S = 30.0


def _try_lock(fd: int) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def _held() -> Iterator[bool]:
    """One restore or repair at a time on this data folder, in any process. The system drops the
    lock when the process ends, however it ends. False when another held it all of LOCK_WAIT_S."""
    fd = os.open(paths.data_home() / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + LOCK_WAIT_S
        while not (mine := _try_lock(fd)) and time.monotonic() < end:
            time.sleep(0.1)
        yield mine
    finally:
        os.close(fd)


def _rows(db: Path) -> dict[str, object]:
    """The rows of KEYS in DB. A database that cannot be read raises: nothing is decided on it."""
    if not db.is_file() or not db.stat().st_size:
        return {}
    con = sqlite3.connect(str(db), timeout=30)
    try:
        if not _has_settings(con):
            return {}
        found = con.execute(
            "SELECT key, value FROM setting WHERE key IN (?, ?, ?)", KEYS).fetchall()
    finally:
        con.close()
    return {key: _read(value) for key, value in found}


def _read(raw: object) -> object:
    """None for what is not JSON: the row is still there, and its work ends as not finished."""
    try:
        return json.loads(raw) if isinstance(raw, (str, bytes)) else None
    except ValueError:
        return None


def _has_settings(con: sqlite3.Connection) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'setting'"
    ).fetchone() is not None


def _put(con: sqlite3.Connection, key: str, value: object) -> None:
    con.execute("INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, ?)",
                (key, json.dumps(value), utcnow_iso()))


def mark_restore(db: Path, owed: dict) -> None:
    """Into the NEW database, before it is written into the live one: OWED is still to do."""
    con = sqlite3.connect(str(db), timeout=30)
    try:
        with con:
            _put(con, RESTORE_KEY, owed)
    finally:
        con.close()


def settle(said: str | None = None, owed: dict | None = None) -> None:
    """Nothing is owed any more but OWED, a restore's, and SAID is what the notice says.
    Best effort: what this leaves behind is settled by the next start."""
    db = paths.db_path()
    if not db.is_file():
        return
    try:
        con = sqlite3.connect(str(db), timeout=30)
        try:
            if not _has_settings(con):
                return
            with con:
                con.execute("DELETE FROM setting WHERE key = ?", (RESET_KEY,))
                con.execute("DELETE FROM setting WHERE key = ?", (RESTORE_KEY,))
                if owed is not None:
                    _put(con, RESTORE_KEY, owed)
                if said is not None:
                    _put(con, NOTICE_KEY, said)
        finally:
            con.close()
    except sqlite3.Error as exc:
        log.warning("unfinished_not_settled", error_type=type(exc).__name__)


def folders() -> list[Path]:
    """The folders restores that were stopped left in the data folder."""
    try:
        return sorted(p for p in paths.data_dir().iterdir()
                      if _FOLDER.fullmatch(p.name) and p.is_dir() and not p.is_symlink())
    except FileNotFoundError:
        return []


def _drop(folder: Path) -> None:
    """The plan goes first: a folder without one is only leftovers."""
    try:
        (folder / PLAN).unlink(missing_ok=True)
    except OSError as exc:
        log.warning("restore_folder_left", error_type=type(exc).__name__)
    shutil.rmtree(folder, ignore_errors=True)


@contextmanager
def restore_folder() -> Iterator[Path]:
    """The folder one restore works in, removed when it ends. It stays only when the restore is
    stopped after the database was written: the next start finishes it."""
    paths.ensure_dirs()
    finish()  # an earlier one that was stopped is not left half done under this one
    with _held() as mine:
        if not mine:
            raise BlockingIOError(errno.EAGAIN, "another restore is still running")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        folder = paths.data_dir() / f"restore-{stamp}"
        folder.mkdir(mode=0o700)
        try:
            (folder / PLAN).write_text("{}", encoding="utf-8")
            yield folder
        except BaseException:
            owed = _rows(paths.db_path()).get(RESTORE_KEY)
            if not isinstance(owed, dict) or owed.get("folder") != folder.name:
                _drop(folder)
            raise
        for done in folders():  # and one that still waited: this restore replaced it
            _drop(done)
        settle()


def folder_named(name: object) -> Path:
    """The data folder's restore folder NAME, which need not be there. Raises for another name."""
    if not isinstance(name, str) or not _FOLDER.fullmatch(name):
        raise ValueError("not a restore folder")
    return paths.data_dir() / name


def open_database() -> None:
    """The first step of every start, before anything reads the data: end what an earlier stop
    left (D-DATA-40111), then upgrade the database."""
    from kestrel.db import migrate

    paths.ensure_dirs()
    end_stopped()
    migrate.run_migrations()


def end_stopped() -> None:
    """End what an earlier stop left, and nothing else: with nothing owed, no database is made or
    upgraded. The command line runs it before every command (D-DATA-40240)."""
    from kestrel.db import migrate

    said = finish()
    if said is not None:  # the database was deleted, and the word needs one to be kept in
        migrate.run_migrations()
        settle(said)


def finish() -> str | None:
    """Finish what an earlier stop left, if anything. Never raises: what cannot be done now is
    left as it is for the next start, with both copies. Returns the word that is still to be said
    when there is no database yet to keep it in."""
    try:
        cleared = _clear_mark().is_file()
        if not cleared and not folders() and not (
                _rows(paths.db_path()).keys() & {RESTORE_KEY, RESET_KEY}):
            return None
        with _held() as mine:
            if not mine:
                log.warning("unfinished_held_by_another")
                return None
            if _clear_mark().is_file():  # again: another start may have finished it
                return _finish_clear()
            _finish()
    except Exception as exc:  # noqa: BLE001 - Kestrel still has to open
        log.warning("unfinished_not_finished", error_type=type(exc).__name__)
    return None


def _finish() -> None:
    from kestrel.services.backup import finish_restored_files
    from kestrel.services.import_draft import new_epoch

    rows = _rows(paths.db_path())  # again: another start may have finished it while this waited
    mark = rows.get(RESTORE_KEY)
    name = mark.get("folder") if isinstance(mark, dict) else None
    said: str | None = None
    owed: dict | None = None
    for folder in folders():
        if folder.name != name:
            if (folder / PLAN).exists():
                said = KEPT
            _drop(folder)
    if RESTORE_KEY in rows:
        try:
            if not isinstance(mark, dict):
                raise TypeError("not a mark")
            owed, whole = finish_restored_files(mark)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            # The mark itself cannot be read: trying again would end the same way.
            log.warning("restore_mark_unreadable", error_type=type(exc).__name__)
            whole = False
        said = WAITING if owed else RESTORED if whole else PARTLY
        if owed is None:
            for folder in folders():
                _drop(folder)
    if RESET_KEY in rows:
        said = _finish_reset(_keeps_keys(rows[RESET_KEY]))
    log.info("unfinished_finished", said=said)
    if said not in (None, KEPT):
        new_epoch()  # text typed against the replaced data is stale (D-UI-998)
    settle(said, owed)


def _keeps_keys(owed: object) -> bool:
    return not isinstance(owed, dict) or owed.get("keep_keys") is not False


# ------------------------------------------------------------------ the command line's clear
def _clear_mark() -> Path:
    return paths.data_home() / CLEAR_MARK


@contextmanager
def clearing(keep_keys: bool) -> Iterator[None]:
    """The mark is there from before the first deletion to after the last. A clear that is refused
    while the database is still there (another program holds it) is not finished later."""
    mark = _clear_mark()
    mark.write_text(json.dumps({"keep_keys": keep_keys}), encoding="utf-8")
    try:
        yield
    except BaseException:
        if paths.db_path().exists():
            mark.unlink(missing_ok=True)
        raise
    mark.unlink(missing_ok=True)


def _finish_clear() -> str | None:
    """Delete what the command line's clear had not reached. The logs stay: this start writes them.
    """
    from kestrel.config import load_dotenv_into_environ

    mark, db = _clear_mark(), paths.db_path()
    if db.exists() and db.stat().st_mtime > mark.stat().st_mtime:
        mark.unlink()  # a database written since: the app went on, and this is what was made in it
        return None
    keep_keys = _keeps_keys(_read(mark.read_bytes()))
    db.unlink(missing_ok=True)  # first, and nothing else goes when another program holds it
    for entry in paths.data_home().iterdir():
        if entry.is_dir() and not entry.is_symlink() and entry != paths.logs_dir():
            shutil.rmtree(entry, ignore_errors=True)
    if not keep_keys:
        paths.dotenv_path().unlink(missing_ok=True)
    left = any(f.is_file() for d in (paths.data_dir(), paths.config_dir()) for f in d.rglob("*"))
    mark.unlink()
    paths.ensure_dirs()
    paths.seed_config()
    load_dotenv_into_environ()
    return RESET_FILES_IN_USE if left else RESET_FINISHED


def _finish_reset(keep_keys: bool) -> str | None:
    from kestrel.config import load_dotenv_into_environ
    from kestrel.services.reset import _clear_files

    con = sqlite3.connect(str(paths.db_path()), timeout=30)
    try:
        # The app sets its sources up again right after a clear: with any there, it went on, and
        # what is in the folder now was made since.
        if con.execute("SELECT 1 FROM source LIMIT 1").fetchone():
            return None
    finally:
        con.close()
    _removed, _kept, failed = _clear_files(keep_keys)
    try:
        _rewrite_database()
    except (sqlite3.Error, OSError) as exc:
        log.warning("reset_database_not_rewritten", error_type=type(exc).__name__)
        failed.append("data/kestrel.db")
    paths.seed_config()
    load_dotenv_into_environ()  # a removed .env empties the key store
    return RESET_FILES_IN_USE if failed else RESET_FINISHED


def _rewrite_database() -> None:
    """`reset._rewrite_database` for a start that has no session yet: until the file is rewritten
    the deleted rows' text can still be read in it (D-SEC-39638)."""
    con = sqlite3.connect(str(paths.db_path()), timeout=5, isolation_level=None)
    try:
        con.execute("VACUUM")
        if con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise OSError("the WAL could not be emptied: the database is in use")
    finally:
        con.close()
