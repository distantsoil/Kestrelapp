"""The install ID's history on this computer (#204 part 2, D-INST-33 to D-INST-36).

One row per event the About this install page lists, in the table `install_history`: the ID made,
a restore, a backup made, a new install ID. This module is the only code that writes the table.

The invariant it serves: the ID and its history never leave this computer unless the person
copies them, and details read from a restored backup are shown as the backup gives them and are
never taken as this install's own past. So:
- the archive carries one history row, its own (so a restore can say when the backup was made and
  by which version, D-INST-37), and this computer's database gets the same row once the archive is
  written; it holds the file name only, never the folder (Q2);
- a restore never imports the backup's rows (backup.NOT_RESTORED_TABLES): the restored database
  gets this computer's rows back (`carry_across_restore`) and one new row describing the backup,
  read from its newest backup row through an allowlist (`backup_details`, D-SEC-20);
- nothing here logs a value or makes a request.

Every read goes through `_row`, an allowlist of the kinds and column shapes this module writes, so
a damaged or hostile row is skipped, never shown."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import kestrel

log = structlog.get_logger()

TABLE = "install_history"
MADE, RESTORED, BACKUP, NEW_ID = "made", "restored", "backup", "new_id"
KINDS = (MADE, RESTORED, BACKUP, NEW_ID)
# Whose install a restored backup came from: another one, this one, or one with no install ID.
SOURCES = ("other", "this", "none")
COLUMNS = ("kind", "at", "version", "source", "other_short", "file_name", "backup_at",
           "backup_version", "settings_count", "documents_count")

_MAX_TEXT = 255
_SHORT = re.compile(r"^K-[0-9A-F]{4}-[0-9A-F]{4}$")
# A Kestrel version as __version__ writes it (0.7.7, 0.8.0rc1, 1.2.3.dev4+abc): anything else a
# backup carries reads "an unknown version".
_VERSION = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}[0-9A-Za-z.+-]{0,40}$")


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _stamp(value: object) -> str | None:
    """An ISO date and time with a zone, normalized to UTC, else None."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return when.astimezone(UTC).isoformat(timespec="seconds")


def version_of(value: object) -> str | None:
    return value if isinstance(value, str) and _VERSION.match(value) else None


def _short(value: object) -> str | None:
    return value if isinstance(value, str) and _SHORT.match(value) else None


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10**9:
        return None
    return value


def _file_name(value: object) -> str | None:
    """A bare file name: no folder of any kind, nothing invisible."""
    if not isinstance(value, str) or not value or len(value) > _MAX_TEXT:
        return None
    if any(c in value for c in "/\\:") or not value.isprintable():
        return None
    return value


def _row(raw: dict[str, Any]) -> dict[str, Any] | None:
    """A stored row through the allowlist, or None when it is not one this module writes."""
    kind, at = raw.get("kind"), _stamp(raw.get("at"))
    if kind not in KINDS or at is None:
        return None
    out: dict[str, Any] = {"kind": kind, "at": at}
    if kind == MADE:
        out["version"] = version_of(raw.get("version"))
    elif kind == BACKUP:
        out["file_name"] = _file_name(raw.get("file_name"))
        if out["file_name"] is None:
            return None
    elif kind == NEW_ID:
        out["other_short"] = _short(raw.get("other_short"))
        if out["other_short"] is None:
            return None
    else:
        source = raw.get("source")
        if source not in SOURCES:
            return None
        out["source"] = source
        out["other_short"] = _short(raw.get("other_short")) if source == "other" else None
        if source == "other" and out["other_short"] is None:
            return None
        out["backup_at"] = _stamp(raw.get("backup_at"))
        out["backup_version"] = version_of(raw.get("backup_version"))
        out["settings_count"] = _count(raw.get("settings_count"))
        out["documents_count"] = _count(raw.get("documents_count"))
    return out


_SELECT = f"SELECT id, {', '.join(COLUMNS)} FROM {TABLE} ORDER BY id"  # noqa: S608 - constants


def _insert(con: sqlite3.Connection, row: dict[str, Any]) -> None:
    cols = [c for c in COLUMNS if row.get(c) is not None]
    con.execute(f"INSERT INTO {TABLE} ({', '.join(cols)}) "  # noqa: S608 - names are constants
                f"VALUES ({', '.join('?' for _ in cols)})", [row[c] for c in cols])


def _read_sync(con: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for raw in con.execute(_SELECT).fetchall():
        row = _row(dict(zip(("id", *COLUMNS), raw, strict=True)))
        if row is not None:
            out.append(row)
    return out


def _connect(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(db), timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con


# ------------------------------------------------------------------------------------ backup
def note_backup(db: Path, file_name: str, at: str) -> None:
    """A backup row in DB (the snapshot the archive carries, then this computer's database once
    the archive is written): the file name only, never the folder (Q2)."""
    name = _file_name(Path(file_name).name)
    if name is None:
        return
    con = _connect(db)
    try:
        with con:
            _insert(con, {"kind": BACKUP, "at": at, "version": kestrel.__version__,
                          "file_name": name})
    finally:
        con.close()


def stamp_snapshot(snapshot: Path, file_name: str, at: str) -> None:
    """The archive's own history (D-INST-37): only the row for this backup. A restore reads
    nothing else from it (`backup_details`) and never adopts the rest (D-INST-34), so this
    install's past (earlier backups, restores, previous IDs) is removed from the copy the person
    keeps and may share, then the backup's own row is written. The caller runs the backup's
    scrub after this (backup._strip_secrets: secure_delete and VACUUM), so the removed rows leave
    no bytes in the archive either (D-INST-38)."""
    con = _connect(snapshot)
    try:
        with con:
            con.execute(f"DELETE FROM {TABLE}")  # noqa: S608 - constant name
    finally:
        con.close()
    note_backup(snapshot, file_name, at)


def backup_details(source_db: Path) -> tuple[str | None, str | None]:
    """When the backup in SOURCE_DB was made and by which version, from its newest backup row,
    through the allowlist; (None, None) for a backup that has none (one made before this history
    existed). The backup's database is hostile input: opened read only, never written."""
    try:
        con = sqlite3.connect(f"file:{source_db.as_posix()}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return None, None
    try:
        con.execute("PRAGMA query_only=ON")
        raw = con.execute(
            f"SELECT at, version FROM {TABLE} WHERE kind = ? "  # noqa: S608 - constant name
            "ORDER BY id DESC LIMIT 1", (BACKUP,)).fetchone()
    except sqlite3.Error:
        return None, None
    finally:
        con.close()
    if raw is None:
        return None, None
    return _stamp(raw[0]), version_of(raw[1])


# ----------------------------------------------------------------------------------- restore
def carry_across_restore(fresh: Path, live: Path) -> None:
    """The restored database keeps this computer's history, never the backup's (D-INST-34):
    FRESH (built from our migrations, the backup's rows never imported) gets the live rows,
    each through the allowlist."""
    rows: list[dict[str, Any]] = []
    if live.exists() and live.stat().st_size:
        con = sqlite3.connect(f"file:{live.as_posix()}?mode=ro", uri=True, timeout=30)
        try:
            rows = _read_sync(con)
        except sqlite3.Error as exc:
            # This computer's history could not be read: the restore goes on without it.
            log.warning("install_history_not_carried", error_type=type(exc).__name__)
        finally:
            con.close()
    con = _connect(fresh)
    try:
        with con:
            con.execute(f"DELETE FROM {TABLE}")  # noqa: S608 - constant name
            for row in rows:
                _insert(con, row)
    finally:
        con.close()


def note_restore(db: Path, *, source: str, other_short: str | None, backup_at: str | None,
                 backup_version: str | None, settings: int, documents: int) -> None:
    """A restore row in this computer's database, after the restore wrote it (H6 to H9)."""
    row = _row({"kind": RESTORED, "at": now_iso(), "source": source,
                "other_short": other_short, "backup_at": backup_at,
                "backup_version": backup_version, "settings_count": settings,
                "documents_count": documents})
    if row is None:
        return
    con = _connect(db)
    try:
        with con:
            _insert(con, row)
    finally:
        con.close()


# ------------------------------------------------------------------------- the live session
async def rows(session: AsyncSession) -> list[dict[str, Any]]:
    """This computer's history, oldest first, through the allowlist."""
    result = await session.execute(text(_SELECT))
    out = []
    for raw in result.all():
        row = _row(dict(zip(("id", *COLUMNS), tuple(raw), strict=True)))
        if row is not None:
            out.append(row)
    return out


async def _add(session: AsyncSession, row: dict[str, Any]) -> None:
    cols = [c for c in COLUMNS if row.get(c) is not None]
    await session.execute(
        text(f"INSERT INTO {TABLE} ({', '.join(cols)}) "  # noqa: S608 - names are constants
             f"VALUES ({', '.join(':' + c for c in cols)})"),
        {c: row[c] for c in cols})


async def note_new_id(session: AsyncSession, old: dict[str, Any], old_short: str) -> None:
    """A new install ID replaced OLD (H12). The first row, "Install ID made", is stored from OLD
    first when it was not yet, so the history keeps it (H15)."""
    stored = await rows(session)
    if not any(r["kind"] == MADE for r in stored):
        made = _stamp(old.get("created_at"))
        if made is not None:
            await _add(session, {"kind": MADE, "at": made,
                                 "version": version_of(old.get("version"))})
    await _add(session, {"kind": NEW_ID, "at": now_iso(), "other_short": old_short})


def with_made(stored: list[dict[str, Any]], rec: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The history to show, oldest first by time (a made row stored when the ID is first
    replaced has a later row id than the events after it): the stored rows, with "Install ID
    made" from the current record when none is stored yet."""
    rows_ = list(stored)
    if rec and not any(r["kind"] == MADE for r in rows_):
        made = _stamp(rec.get("created_at"))
        if made is not None:
            rows_.insert(0, {"kind": MADE, "at": made, "version": version_of(rec.get("version"))})
    # Stamps are normalized to UTC ISO (_stamp), so they sort as text; the sort is stable, so
    # rows with the same second keep the order they were written in.
    return sorted(rows_, key=lambda r: r["at"])
