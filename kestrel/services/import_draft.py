"""The data epoch the import paste box's local draft belongs to (#310, D-UI-998 amendments 1, 2).

The draft lives only in the page's localStorage, saved with the epoch of the data the page was
rendered from. Every page carries the current epoch on <html data-k-epoch>; a draft whose epoch
differs belongs to data that a reset or a restore replaced, so k-head.js discards it, the import
script never restores it, and a tab still showing the old data stops saving. The epoch is a
random token kept in one setting row, so it travels with the data; a reset and a restore each
write a new one. It holds nothing of the person's, and the draft itself is never sent here.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3

import structlog

from kestrel import paths
from kestrel.db.base import utcnow_iso

log = structlog.get_logger()

EPOCH_KEY = "import_draft_epoch"
_TOKEN = re.compile(r"[0-9a-f]{32}")
_TIMEOUT_S = 2.0


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(paths.db_path()), timeout=_TIMEOUT_S)
    conn.execute(f"PRAGMA busy_timeout={int(_TIMEOUT_S * 1000)}")
    return conn


def _write(conn: sqlite3.Connection, verb: str) -> str:
    token = secrets.token_hex(16)
    conn.execute(
        f"INSERT OR {verb} INTO setting (key, value, updated_at) VALUES (?, ?, ?)",  # noqa: S608  verb is a code constant
        (EPOCH_KEY, json.dumps(token), utcnow_iso()),
    )
    conn.commit()
    return token


# The epoch of data no reset or restore has replaced yet (no row). A page view only reads: it never
# writes the row, because a page view writes nothing (D-UI-998 amendment 5). Every change of the
# data that matters (a reset, a stopped reset, a restore) writes a new random epoch.
START_EPOCH = "0" * 32


def page_epoch() -> str:
    """The current data epoch for a page: the stored one, or START_EPOCH when there is none
    (or it is not a token). "" when the database cannot be read: the page then keeps and
    restores no draft. Reads only."""
    if not paths.db_path().exists():
        return ""
    try:
        conn = _connect()
        try:
            row = conn.execute("SELECT value FROM setting WHERE key = ?", (EPOCH_KEY,)).fetchone()
        finally:
            conn.close()
        value = json.loads(row[0]) if row and isinstance(row[0], str) else None
    except (sqlite3.Error, ValueError) as exc:  # no table yet, or locked past the timeout
        log.warning("import_draft_epoch_unreadable", error_type=type(exc).__name__)
        return ""
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else START_EPOCH


def new_epoch() -> str:
    """A reset or a restore replaced the data: every draft saved before it is now stale.
    Returns the new epoch, which a restore's in-place answer hands to its tab (amendment 3)."""
    conn = _connect()
    try:
        return _write(conn, "REPLACE")
    finally:
        conn.close()
