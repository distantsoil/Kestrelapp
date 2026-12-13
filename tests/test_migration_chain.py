"""The migration chain is one straight line (D-DB-4). Two branches built in parallel both added a
revision 0043 (#204 install_history, #242 story_line_draft); the Wave 6 merge renumbered #242's to
0044. These tests fail if two revisions ever share a parent again, and prove the renumbered pair
upgrades from empty and from 0042 and downgrades back to 0042. No network, no model."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic import command
from alembic.script import ScriptDirectory

from kestrel import paths
from kestrel.db import migrate


def _script() -> ScriptDirectory:
    with paths.resource_path(paths.packaged_migrations()) as mig_dir:
        return ScriptDirectory.from_config(migrate._config(str(mig_dir), ":memory:"))


def _go(db: Path, direction: str, rev: str) -> None:
    with paths.resource_path(paths.packaged_migrations()) as mig_dir:
        cfg = migrate._config(str(mig_dir), db)
        (command.upgrade if direction == "up" else command.downgrade)(cfg, rev)


def _state(db: Path) -> tuple[str, set[str]]:
    con = sqlite3.connect(db)
    try:
        rev = con.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()
    return rev, tables


def test_the_chain_has_exactly_one_head():
    assert len(_script().get_heads()) == 1


def test_no_two_revisions_share_a_parent_and_ids_are_unique():
    revs = list(_script().walk_revisions())
    ids = [r.revision for r in revs]
    assert len(ids) == len(set(ids))
    parents = [r.down_revision for r in revs]
    assert len(parents) == len(set(parents))
    assert parents.count(None) == 1


def test_story_line_draft_sits_on_install_history():
    script = _script()
    assert script.get_revision("0044").down_revision == "0043"
    assert script.get_revision("0043").down_revision == "0042"
    assert migrate.head_revision() == "0045"  # 0045 (D-SCORE-920) sits on 0044


def test_upgrade_from_empty_reaches_head_with_both_tables(tmp_path):
    db = tmp_path / "empty.db"
    _go(db, "up", "head")
    rev, tables = _state(db)
    assert rev == "0045"
    assert {"install_history", "story_line_draft"} <= tables


def test_upgrade_from_0042_then_downgrade_to_0042(tmp_path):
    db = tmp_path / "from42.db"
    _go(db, "up", "0042")
    rev, tables = _state(db)
    assert rev == "0042"
    assert "install_history" not in tables and "story_line_draft" not in tables
    _go(db, "up", "head")
    rev, tables = _state(db)
    assert rev == "0045"
    assert {"install_history", "story_line_draft"} <= tables
    _go(db, "down", "0042")
    rev, tables = _state(db)
    assert rev == "0042"
    assert "install_history" not in tables and "story_line_draft" not in tables
