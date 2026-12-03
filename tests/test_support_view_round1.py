"""Details for support, review round 1 (#214, D-PRIV-953, D-PRIV-954).

1. Each shown value is checked by its own field: an e-mail, an address, a Windows or Unix path, a
   key-shaped string, a name with spaces or an oversize value is "hidden" in every field.
2. The switch is this computer's alone: a backup never carries it out and a restore never
   changes it (ticked or not), another device cannot write it, and the diagnostics file leaves it
   out.
3. A stored value of the wrong type (a list, a dict, None, a number, a very long string) is
   "hidden" or "none", never a server error.

Invented text only. Nothing reaches the network."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import zipfile
from html import unescape

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from kestrel import paths
from kestrel.services import diagnostics
from kestrel.web import auth, support_view
from kestrel.web.auth import LOCAL_ONLY_CHANGE
from tests.test_support_view import _seed, _switch

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

KEY = "s3cret-key-for-214-r1"
LAN_PEER = "192.168.1.51"
HIDDEN = "hidden"

# The reviewer's cases and the brief's list, for every field.
HOSTILE = {
    "email": "someone@example.com",
    "url": "https://example.com/private/page",
    "windows path": "C:\\Users\\someone\\notes.txt",
    "windows path, forward slashes": "C:/Users/someone/notes.txt",
    "windows drive, short": "D:/notes.txt",  # within the model shape's segment limit
    "unix path": "/home/someone/notes.txt",
    "key-shaped": "sk-or-v1-abcdefghijklmnopqrstuvwxyz0123",
    "name with spaces": "Jordan Example",
    "oversize": "a" * 81,
}
# Stored values of the wrong type or size for any field.
WRONG_TYPES = {
    "list": ["upheld"],
    "dict": {"kind": "comp"},
    "number": 7,
    "long string": "x" * 5000,
}


@pytest.fixture(autouse=True)
def _reset_key():
    yield
    auth.reset_cache()


def _client(peer: str = "127.0.0.1") -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False), base_url="http://127.0.0.1",
                      raise_server_exceptions=False, client=(peer, 12345))


def _lines(html: str) -> str:
    pre = BeautifulSoup(html, "html.parser").select_one('[data-testid="support-text"]')
    assert pre is not None, html[:400]
    return unescape(pre.get_text())


def _sql(statement: str, args: tuple = ()) -> None:
    con = sqlite3.connect(str(paths.db_path()))
    try:
        con.execute(statement, args)
        con.commit()
    finally:
        con.close()


# ------------------------------------------------------------------- 1: a check per field
def test_every_field_has_its_own_check():
    assert {s: set(f) for s, f in support_view.FIELDS.items()} == {
        s: set(v) for s, v in support_view.VALIDATORS.items()}


@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_no_field_shows_an_address_a_path_a_key_or_prose(case):
    value = HOSTILE[case]
    for section, fields in support_view.FIELDS.items():
        picked = support_view._pick(section, dict.fromkeys(fields, value))
        assert picked == dict.fromkeys(fields, HIDDEN), (section, case)


def test_the_values_the_app_writes_still_show():
    ok = {
        "header": {"version": "0.7.8.dev1", "role": 12},
        "role": {"id": 12, "stage": "t2_done", "set_aside_by": "custom"},
        "evaluation": {"tier": 2, "model": "hf.co/org/model-7b:Q4_K_M", "prompt": "evaluate/v4",
                       "verdict": "keep", "score": 3.8, "weighted_score": 4,
                       "needs_review": False, "created_at": "2026-01-05T10:00:00+00:00"},
        "blocker": {"kind": "comp", "check": "upheld", "reason": "no_band"},
        "task": {"id": 3, "type": "ollama_pull", "status": "dead", "attempts": 3,
                 "flags": ["rescore"], "updated_at": "2026-01-05T10:00:00", "code": "STA-001"},
        "quarantine": {"id": 4, "tier": 1, "model": "qwen3:14b", "attempts": 2,
                       "created_at": "2026-01-05", "kind": "unreadable", "code": "STA-001"},
        "settings": {"run_mode": "both", "confidential_mode": True, "scoring_prompt": "v4",
                     "tier1_model": "kestrel-tier1", "tier2_model": "openrouter/model-a",
                     "tier3_model": "kestrel-tier3"},
    }
    # A model name with a slash shows only when this computer's settings name it (D-PRIV-955).
    configured = frozenset({"hf.co/org/model-7b:Q4_K_M", "openrouter/model-a"})
    for section, values in ok.items():
        assert support_view._pick(section, values, configured) == values, section


@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_a_stored_prompt_version_that_is_not_a_version_is_hidden(case):
    """The reviewer's end-to-end case: the prompt version column holding something else."""
    ids = asyncio.run(_seed())
    _switch(True)
    _sql("UPDATE evaluation SET prompt_version = ? WHERE opportunity_id = ?",
         (HOSTILE[case], ids["role"]))
    with _client() as c:
        r = c.get(f"/opportunities/{ids['role']}/role/support")
    assert r.status_code == 200
    text = _lines(r.text)
    assert HOSTILE[case] not in text and "prompt hidden" in text


# ---------------------------------------------------------- 3: wrong types never fail
@pytest.mark.parametrize("case", sorted(WRONG_TYPES))
def test_a_blocker_of_the_wrong_type_is_hidden_not_an_error(case):
    ids = asyncio.run(_seed())
    _switch(True)
    bad = WRONG_TYPES[case]
    _sql("UPDATE evaluation SET blockers = ? WHERE opportunity_id = ?",
         (json.dumps([{"kind": bad, "check": bad, "check_reason": bad},
                      bad, {"kind": None, "check": None, "check_reason": None}]), ids["role"]))
    with _client() as c:
        r = c.get(f"/opportunities/{ids['role']}/role/support")
    assert r.status_code == 200, r.text[:300]
    text = _lines(r.text)
    assert "Blocker check: kind hidden, check hidden, reason hidden" in text
    assert "Blocker check: kind none, check none, reason none" in text
    assert "x" * 100 not in text


@pytest.mark.parametrize("case", ["number", "long string", "list text", "dict text", "none"])
def test_stored_columns_of_the_wrong_type_are_hidden_not_an_error(case):
    """Every stored column the view reads, through the zip's builders, holding a value of the
    wrong type: SQLite keeps whatever was written, whatever the column's declared type."""
    value = {"number": 7, "long string": "y" * 5000, "list text": '["a", 1]',
             "dict text": '{"a": 1}', "none": None}[case]
    ids = asyncio.run(_seed())
    _switch(True)
    role = ids["role"]
    columns = {
        "opportunity": ("id", ("stage", "stage_reason")),
        "evaluation": ("opportunity_id", ("tier", "model", "prompt_version", "verdict", "score",
                                          "weighted_score", "needs_review", "created_at")),
        "task": ("opportunity_id", ("type", "status", "attempts", "last_error", "updated_at")),
        "quarantine": ("opportunity_id", ("tier", "model", "attempts", "error", "created_at")),
    }
    stored = 0
    for table, (key, names) in columns.items():
        for name in names:
            try:
                _sql(f"UPDATE {table} SET {name} = ? WHERE {key} = ?", (value, role))  # noqa: S608  test constants
                stored += 1
            except sqlite3.IntegrityError:
                continue  # a NOT NULL column cannot hold None, so no stored row can either
    # The value really is stored (only the nullable columns can hold None).
    assert stored >= (9 if value is None else 15), stored
    _sql("UPDATE task SET payload = ? WHERE opportunity_id = ?",
         (json.dumps({"opportunity_id": role, "rescore": value}), role))
    with _client() as c:
        r = c.get(f"/opportunities/{role}/role/support")
    assert r.status_code == 200, r.text[:300]
    text = _lines(r.text)
    assert "y" * 100 not in text and '["a"' not in text and '{"a"' not in text


# ------------------------------------------------------- 2: the switch is this computer's
def test_the_switch_is_a_local_only_setting():
    from kestrel.web.settings_io import needs_local

    assert needs_local(support_view.SETTING_KEY, True)
    assert needs_local(support_view.SETTING_KEY, False)


def test_another_device_cannot_write_the_switch():
    asyncio.run(_seed())
    _switch(False)
    auth.set_cached_key(KEY)
    with _client(LAN_PEER) as c:
        h = {"X-Kestrel-Key": KEY}
        r = c.post("/settings/ui", json={"key": support_view.SETTING_KEY, "value": True},
                   headers=h)
        page = c.get("/settings", headers=h)
    assert r.status_code == 403 and r.text == LOCAL_ONLY_CHANGE
    switch = BeautifulSoup(page.text, "html.parser").select_one(
        '[data-testid="st-support-switch"]')
    assert switch is not None and switch.has_attr("disabled")
    assert not asyncio.run(support_view.is_on())


def test_this_computer_still_writes_the_switch():
    asyncio.run(_seed())
    with _client() as c:
        r = c.post("/settings/ui", json={"key": support_view.SETTING_KEY, "value": True})
        page = c.get("/settings")
    assert r.status_code == 200 and r.json()["ok"] is True
    switch = BeautifulSoup(page.text, "html.parser").select_one(
        '[data-testid="st-support-switch"]')
    assert not switch.has_attr("disabled") and switch.has_attr("checked")


def _setting_rows(db) -> dict:
    con = sqlite3.connect(str(db))
    try:
        return {k: json.loads(v) for k, v in con.execute("SELECT key, value FROM setting")}
    finally:
        con.close()


def test_a_backup_never_carries_the_switch_out(tmp_path):
    from kestrel.services.backup import DB_NAME, create_backup

    asyncio.run(_seed())
    _switch(True)
    archive = create_backup(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        member = next(n for n in zf.namelist() if n.endswith(DB_NAME))
        (tmp_path / "out").mkdir()
        zf.extract(member, tmp_path / "out")
    assert support_view.SETTING_KEY not in _setting_rows(tmp_path / "out" / member)


def _archive_with_the_switch_on(tmp_path):
    """A backup that carries the switch ON anyway (made by an older Kestrel, or by hand)."""
    from kestrel.services.backup import DB_NAME, create_backup

    asyncio.run(_seed())
    archive = create_backup(tmp_path / "made")
    work = tmp_path / "work"
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(work)
        names = zf.namelist()
    db = next(work / n for n in names if n.endswith(DB_NAME))
    con = sqlite3.connect(str(db))
    con.execute("INSERT OR REPLACE INTO setting (key, value, updated_at) "
                "VALUES (?, 'true', '2026-01-01')", (support_view.SETTING_KEY,))
    con.commit()
    con.close()
    crafted = tmp_path / "crafted.zip"
    with zipfile.ZipFile(crafted, "w", zipfile.ZIP_DEFLATED) as zf:
        for n in names:
            zf.write(work / n, n)
    return crafted


@pytest.mark.parametrize("ticked", [False, True], ids=["unticked", "ticked"])
def test_a_restore_keeps_this_computers_choice(tmp_path, ticked):
    from kestrel.db.engine import forget_engine, reset_engine
    from kestrel.services.backup import restore_backup

    crafted = _archive_with_the_switch_on(tmp_path)
    asyncio.run(reset_engine())
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)
    asyncio.run(_seed())
    _switch(False)
    forget_engine()
    restore_backup(crafted, restore_local_settings=ticked)
    forget_engine()
    assert _setting_rows(paths.db_path()).get(support_view.SETTING_KEY, False) is False
    assert not asyncio.run(support_view.is_on())


def test_the_diagnostics_file_leaves_the_switch_out(tmp_path, monkeypatch):
    from kestrel import doctor as doctor_mod
    from kestrel.config import get_settings

    def _no_doctor(*, quick: bool = False):
        raise RuntimeError("doctor skipped in this test")

    monkeypatch.setattr(doctor_mod, "run_doctor", _no_doctor)
    asyncio.run(_seed())
    _switch(True)
    base = get_settings()
    settings = base.model_copy(update={
        "ui": base.ui.model_copy(update={"support_details": True})})
    paths.ensure_dirs()
    archive = diagnostics.build_bundle(settings, out_dir=tmp_path / "bundle")
    with zipfile.ZipFile(archive) as zf:
        everything = b"".join(zf.read(n) for n in zf.namelist())
    assert b"support_details" not in everything


def test_settings_yml_in_a_backup_never_brings_the_switch_on(tmp_path):
    """The switch written into a backup's settings.yml by hand is not adopted either."""
    import yaml

    from kestrel.db.engine import forget_engine
    from kestrel.services.backup import create_backup, restore_backup

    asyncio.run(_seed())
    paths.seed_config()
    live = paths.config_dir() / "settings.yml"
    if not live.is_file():
        shutil.copy2(str(paths.packaged_config() / "settings.yml"), live)
    doc = yaml.safe_load(live.read_text(encoding="utf-8")) or {}
    doc.setdefault("ui", {})["support_details"] = True
    live.write_text(yaml.safe_dump(doc), encoding="utf-8")
    archive = create_backup(tmp_path)
    doc["ui"]["support_details"] = False
    live.write_text(yaml.safe_dump(doc), encoding="utf-8")
    forget_engine()
    restore_backup(archive, restore_local_settings=True)
    forget_engine()
    after = yaml.safe_load(live.read_text(encoding="utf-8")) or {}
    assert (after.get("ui") or {}).get("support_details", False) is False


# ------------------------------------------- the read guard: other roles never come through
def _other_rows(ids) -> None:
    """Rows for the second role in every narrowed table (the seed gives it a task and a
    quarantine row; an evaluation is added here)."""
    _sql("INSERT INTO evaluation (opportunity_id, tier, track, content_version, needs_review, "
         "prompt_tokens, completion_tokens, latency_ms, created_at) "
         "VALUES (?, 2, 'employment', 0, 0, 0, 0, 0, '2026-01-06T00:00:00+00:00')",
         (ids["other"],))


def test_each_narrowed_table_shows_this_role_only():
    from kestrel.web import queries

    ids = asyncio.run(_seed())
    _other_rows(ids)
    conn = diagnostics._connect()
    try:
        queries.support_narrow(conn, ids["role"])
        for table, column in queries.SUPPORT_NARROWED:
            seen = sorted({r[0] for r in conn.execute(f"SELECT {column} FROM {table}")})  # noqa: S608  test constants
            everything = sorted({r[0] for r in conn.execute(
                f"SELECT {column} FROM main.{table}")})  # noqa: S608  test constants
            assert seen == [ids["role"]], (table, seen)
            assert everything == sorted([ids["role"], ids["other"]]), (table, everything)
    finally:
        conn.close()


def test_every_table_the_builders_read_is_narrowed_or_listed(monkeypatch):
    from kestrel.config import get_settings
    from kestrel.web import queries

    ids = asyncio.run(_seed())
    _other_rows(ids)
    read: set[str] = set()
    real = support_view._guard

    def recording(refused):
        inner = real(refused)

        def authorize(action, table, column, db, source):
            if action == sqlite3.SQLITE_READ:
                read.add(table)
            return inner(action, table, column, db, source)
        return authorize

    monkeypatch.setattr(support_view, "_guard", recording)
    conn = diagnostics._connect()
    try:
        rows = support_view.builder_rows(conn, ids["role"], get_settings(), None, False)
    finally:
        conn.close()
    narrowed = {t for t, _c in queries.SUPPORT_NARROWED}
    assert read, "the guard saw no reads"
    assert read <= narrowed | set(support_view.GLOBAL_TABLES), read - narrowed
    assert all(why.strip() for why in support_view.GLOBAL_TABLES.values())
    assert rows["roles"]["rows"]  # the builders really ran under the guard


@pytest.mark.parametrize("query", [
    "SELECT id, opportunity_id FROM main.task",       # a qualified name skips the view
    "SELECT COUNT(*) FROM pursuit",                    # a table no view narrows
    "SELECT opportunity_id FROM main.quarantine",
], ids=["main.task", "new table", "main.quarantine"])
def test_a_read_the_views_do_not_narrow_is_refused_and_the_view_fails_closed(monkeypatch, query):
    ids = asyncio.run(_seed())
    _other_rows(ids)
    _switch(True)
    real = diagnostics.task_rows
    leaked: list = []

    def later_builder(conn, *a, **k):
        try:
            leaked.extend(conn.execute(query).fetchall())
        except sqlite3.DatabaseError:
            pass  # a builder that swallows the refusal must still stop the view
        return real(conn, *a, **k)

    monkeypatch.setattr(diagnostics, "task_rows", later_builder)
    with _client() as c:
        r = c.get(f"/opportunities/{ids['role']}/role/support")
    assert leaked == []
    assert r.status_code == 404 and "support-text" not in r.text


def test_a_backups_settings_yml_leaves_the_switch_out(tmp_path):
    import yaml

    from kestrel.services.backup import CONFIG_PREFIX, SETTINGS_FILE, create_backup

    asyncio.run(_seed())
    paths.seed_config()
    live = paths.config_dir() / "settings.yml"
    if not live.is_file():
        shutil.copy2(str(paths.packaged_config() / "settings.yml"), live)
    doc = yaml.safe_load(live.read_text(encoding="utf-8")) or {}
    doc.setdefault("ui", {})["support_details"] = True
    doc["ui"]["scheme"] = "teal"  # a portable neighbor in the same section, which goes along
    live.write_text(yaml.safe_dump(doc), encoding="utf-8")
    archive = create_backup(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        carried = yaml.safe_load(zf.read(f"{CONFIG_PREFIX}{SETTINGS_FILE}").decode("utf-8"))
    assert "support_details" not in (carried.get("ui") or {})
    assert carried["ui"]["scheme"] == "teal"
