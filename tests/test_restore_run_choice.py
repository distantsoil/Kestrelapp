"""A restore without the opt-in never changes any row `consent.may_send` reads (D-PRIV-990).

Invariant: restoring a backup without ticking "AI and connection settings" leaves
`setup.run_choice` (and every other consent row) as this computer has it, so `may_send` gives the
same answer for every purpose before and after. With the box ticked the choice comes from the
backup, as before.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from kestrel import paths
from kestrel.config import RUN_CARD_KEYS, HostedMode, load_settings
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, get_sessionmaker, reset_engine
from kestrel.llm import consent
from kestrel.llm.consent import HOSTED_ROW_PREFIX
from kestrel.services.backup import (
    _local_only,
    _stays_here,
    create_backup,
    restore_backup,
)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

PURPOSES = ("inference", "provider_read", "connect")


def _fresh_db() -> None:
    asyncio.run(reset_engine())
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)
    migrate.run_migrations()
    forget_engine()


def _put(key: str, value) -> None:
    con = sqlite3.connect(str(paths.db_path()))
    try:
        con.execute("DELETE FROM setting WHERE key = ?", (key,))
        con.execute(
            "INSERT INTO setting (key, value, updated_at) VALUES (?, ?, '2026-01-01')",
            (key, json.dumps(value)),
        )
        con.commit()
    finally:
        con.close()


def _get(key: str):
    con = sqlite3.connect(str(paths.db_path()))
    try:
        row = con.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    finally:
        con.close()
    return None if row is None else json.loads(row[0])


def _consented() -> None:
    terms = load_settings().llm.hosted_mode.disclosure_terms()
    _put("llm.hosted_mode.enabled", True)
    _put("llm.hosted_mode.acknowledged_at", "2026-12-01T00:00:00Z")
    _put("llm.hosted_mode.acknowledged_terms", terms)


def _answers() -> dict[str, str]:
    async def run() -> dict[str, str]:
        from kestrel.services.setting_overrides import load_settings_with_db

        async with get_sessionmaker()() as s:
            settings = await load_settings_with_db(s)
        st = consent.state_of(settings)
        return {p: consent.may_send(st, p).reason or "ALLOWED" for p in PURPOSES}

    out = asyncio.run(run())
    asyncio.run(reset_engine())
    return out


def _backup_with_card(tmp_path, choice: str):
    _fresh_db()
    _consented()
    _put("setup.run_choice", choice)
    _put("llm.mode", "local")
    return create_backup(tmp_path)


def test_restore_without_opt_in_keeps_the_on_this_computer_choice(tmp_path):
    archive = _backup_with_card(tmp_path, "both")
    _fresh_db()
    _consented()
    _put("setup.run_choice", "local")
    _put("llm.mode", "local")
    before = _answers()
    assert before["inference"] != "ALLOWED"  # the person chose On this computer
    restore_backup(archive)  # the box is not ticked
    assert _get("setup.run_choice") == "local"
    assert _answers() == before


def test_restore_without_opt_in_with_no_choice_here_stores_none(tmp_path):
    archive = _backup_with_card(tmp_path, "both")
    _fresh_db()
    _consented()
    before = _answers()
    restore_backup(archive)
    assert _get("setup.run_choice") is None
    assert _answers() == before


def test_restore_with_opt_in_brings_the_backups_choice(tmp_path):
    archive = _backup_with_card(tmp_path, "both")
    _fresh_db()
    _consented()
    _put("setup.run_choice", "local")
    _put("llm.mode", "local")
    result = restore_backup(archive, restore_local_settings=True)
    assert result.local_settings_restored
    assert _get("setup.run_choice") == "both"


def _read_by_may_send() -> list[str]:
    """Every row key `consent.may_send`'s state is built from: the run card rows and one row per
    Hosted mode field (HostedMode is what `state_of` reads them into)."""
    fields = [HOSTED_ROW_PREFIX + name for name in HostedMode.model_fields]
    return [*RUN_CARD_KEYS, *fields]


@pytest.mark.parametrize("key", _read_by_may_send())
def test_every_row_may_send_reads_is_kept_by_a_restore_without_the_opt_in(key):
    assert _local_only(key), key
    assert _stays_here(key, False), key

