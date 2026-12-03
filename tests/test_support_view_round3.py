"""Details for support: stored values nested too deep to parse (#214, D-PRIV-956).

A backup is still made when a setting row or settings.yml is nested past the parser's limit, and
the Details for support switch still never rides out in it; the support view shows a deeply
nested stored value as "hidden", never a server error. Invented text only; nothing reaches the
network."""

from __future__ import annotations

import asyncio
import sqlite3
import zipfile
from html import unescape

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from kestrel import paths
from tests.test_support_view import _seed, _switch

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

DEEP = "[" * 200_000 + "]" * 200_000  # past every parser's nesting limit


def _sql(statement: str, args: tuple = ()) -> None:
    con = sqlite3.connect(str(paths.db_path()))
    try:
        con.execute(statement, args)
        con.commit()
    finally:
        con.close()


def _backup_rows(tmp_path) -> list[tuple[str, str]]:
    from kestrel.services.backup import DB_NAME, create_backup

    archive = create_backup(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        member = next(n for n in zf.namelist() if n.endswith(DB_NAME))
        zf.extract(member, tmp_path / "out")
    con = sqlite3.connect(str(tmp_path / "out" / member))
    try:
        return [(k, v if isinstance(v, str) else v.decode("latin-1"))
                for k, v in con.execute("SELECT key, value FROM setting")]
    finally:
        con.close()


@pytest.mark.parametrize("key", ["", "ui"], ids=["root", "ui"])
def test_a_row_nested_too_deep_is_carried_as_it_was_and_the_backup_is_made(tmp_path, key):
    """Like a row that is not JSON: the copy keeps it unchanged (a restore drops what it
    cannot check, D-INST-12), and making the backup does not stop."""
    asyncio.run(_seed())
    raw = '{"theme": "dark", "deep": ' + DEEP + "}"
    _sql("INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, 'x')", (key, raw))
    rows = dict(_backup_rows(tmp_path))
    assert rows[key] == raw


@pytest.mark.parametrize("spelling", ["support_details", "support\\u005fdetails"],
                         ids=["plain", "escaped"])
@pytest.mark.parametrize("key", ["", "ui"], ids=["root", "ui"])
def test_a_row_too_deep_to_check_that_names_the_switch_is_not_carried(tmp_path, key, spelling):
    asyncio.run(_seed())
    raw = '{"' + spelling + '": true, "deep": ' + DEEP + "}"
    _sql("INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, 'x')", (key, raw))
    rows = _backup_rows(tmp_path)
    assert key not in dict(rows)
    assert not any("support" in v for _k, v in rows)


def test_a_settings_yml_nested_too_deep_does_not_stop_the_backup(tmp_path):
    from kestrel.services.backup import CONFIG_PREFIX, SETTINGS_FILE, create_backup

    asyncio.run(_seed())
    paths.seed_config()
    deep_yml = "ui:\n  scheme: teal\ndeep: " + "[" * 50_000 + "]" * 50_000 + "\n"
    # write_text turns the test's LF into CRLF on Windows; write the exact bytes.
    (paths.config_dir() / "settings.yml").write_bytes(deep_yml.encode("utf-8"))
    archive = create_backup(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        carried = zf.read(f"{CONFIG_PREFIX}{SETTINGS_FILE}").decode("utf-8")
    assert carried == deep_yml


def _view(ids) -> tuple[int, str]:
    from kestrel.web.app import build_app

    with TestClient(build_app(worker=False), base_url="http://127.0.0.1",
                    raise_server_exceptions=False, client=("127.0.0.1", 12345)) as c:
        r = c.get(f"/opportunities/{ids['role']}/role/support")
    return r.status_code, r.text


def test_blockers_nested_too_deep_show_hidden_not_an_error():
    ids = asyncio.run(_seed())
    _switch(True)
    _sql("UPDATE evaluation SET blockers = ? WHERE opportunity_id = ?",
         ("[" * 99_000 + "]" * 99_000, ids["role"]))  # inside the view's size limit
    status, html = _view(ids)
    assert status == 200, html[:300]
    pre = BeautifulSoup(html, "html.parser").select_one('[data-testid="support-text"]')
    assert "Blocker check: kind hidden, check hidden, reason hidden" in unescape(pre.get_text())


def test_a_task_payload_nested_too_deep_is_not_an_error():
    ids = asyncio.run(_seed())
    _switch(True)
    _sql("UPDATE task SET payload = ? WHERE opportunity_id = ?",
         ('{"rescore": ' + DEEP + "}", ids["role"]))
    status, html = _view(ids)
    assert status == 200, html[:300]
    pre = BeautifulSoup(html, "html.parser").select_one('[data-testid="support-text"]')
    assert "flags none" in unescape(pre.get_text())  # an unreadable payload names no flag


def _backup_members(tmp_path) -> dict[str, bytes]:
    from kestrel.services.backup import create_backup

    archive = create_backup(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        return {n: zf.read(n) for n in zf.namelist()}


def test_a_settings_yml_too_deep_to_read_that_names_the_switch_is_left_out(tmp_path):
    from kestrel.services.backup import CONFIG_PREFIX, LEFT_OUT_NOTE, SETTINGS_FILE

    asyncio.run(_seed())
    paths.seed_config()
    deep_yml = ("ui:\n  support_details: true\ndeep: " + "[" * 50_000 + "]" * 50_000 + "\n")
    # write_text turns the test's LF into CRLF on Windows; write the exact bytes.
    (paths.config_dir() / "settings.yml").write_bytes(deep_yml.encode("utf-8"))
    members = _backup_members(tmp_path)
    assert f"{CONFIG_PREFIX}{SETTINGS_FILE}" not in members
    assert not any(b"support_details" in data for data in members.values())
    assert b"settings.yml" in members[LEFT_OUT_NOTE]


def test_a_settings_yml_that_cannot_be_written_back_without_the_switch_is_left_out(
        tmp_path, monkeypatch):
    """A file YAML can read but not write back (nesting near the limit): never half-stripped."""
    import yaml

    from kestrel.services.backup import CONFIG_PREFIX, LEFT_OUT_NOTE, SETTINGS_FILE

    asyncio.run(_seed())
    paths.seed_config()
    (paths.config_dir() / "settings.yml").write_text(
        "ui:\n  support_details: true\n  scheme: teal\n", encoding="utf-8")

    def too_deep(*_a, **_k):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(yaml, "safe_dump", too_deep)
    members = _backup_members(tmp_path)
    assert f"{CONFIG_PREFIX}{SETTINGS_FILE}" not in members
    assert b"settings.yml" in members[LEFT_OUT_NOTE]
