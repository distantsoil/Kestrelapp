"""Issues 368 and 369 (D-PRIV-36801, D-PRIV-36802): the 0.7.9 notice about past online sends is
never lost.

Invariant: a notice owed to a person about past sends is never lost by a restore or a settings
change. Which notices this computer has closed is this computer's own record, so a backup never
brings it in (a backup that lists the notice as closed cannot hide it here), and the notice is
owed to every install that ever accepted online models, including one whose tick was withdrawn
when the Other service address changed. Cloud-safe: a migrated SQLite file, no network."""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from kestrel import paths
from kestrel.config import HostedMode
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, reset_engine
from kestrel.services.backup import create_backup, restore_backup
from tests.test_disclosure_notice_363 import FULL_TEXT, ID, PAUSED, REVIEW, _notice, _shows, _text

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

DISMISSED = "ui.announcements_dismissed"
OLDER = "provider-reads-0.7.7"
FIRST = "https://first-service.example/v1"
SECOND = "https://second-service.example/v1"
THIRD = "https://third-service.example/v1"


def _fresh_db() -> None:
    asyncio.run(reset_engine())
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)
    migrate.run_migrations()
    forget_engine()


def _put(key: str, value) -> None:
    con = sqlite3.connect(str(paths.db_path()))
    try:
        con.execute(
            "INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, '2026-12-01')",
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


def _accepted() -> None:
    """An install that accepted online models, under the disclosure as it reads now."""
    _put("llm.hosted_mode.enabled", True)
    _put("llm.hosted_mode.acknowledged_at", "2026-11-20T00:00:00Z")
    _put("llm.hosted_mode.acknowledged_terms", HostedMode().disclosure_terms())


def _backup_that_closed_the_notice(tmp_path, shape: str):
    _fresh_db()
    _accepted()
    if shape == "row":
        _put(DISMISSED, [ID])
    else:  # the same value nested in the section row above it
        _put("ui", {"announcements_dismissed": [ID]})
    return create_backup(tmp_path)


def _accepted_with_the_older_notice_closed() -> None:
    """Saving a service key makes the 0.7.7 provider-reads notice apply, and it shows first: it is
    closed here so the slot shows the notice these tests are about."""
    _accepted()
    _put(DISMISSED, [OLDER])


def _app() -> TestClient:
    from kestrel.web.app import build_app

    forget_engine()
    return TestClient(build_app(worker=False))


# ------------------------------------------------------------------------------ issue 368
@pytest.mark.parametrize("opt_in", [False, True])
@pytest.mark.parametrize("shape", ["row", "section"])
def test_a_backup_that_closed_the_notice_does_not_hide_it_where_it_was_never_shown(
    tmp_path, opt_in, shape
):
    archive = _backup_that_closed_the_notice(tmp_path, shape)
    _fresh_db()
    _accepted()  # this install accepted online models and has not been shown the notice
    restore_backup(archive, restore_local_settings=opt_in)
    assert ID not in (_get(DISMISSED) or [])
    with _app() as c:
        body = _notice(c)
        assert _shows(body)
        assert FULL_TEXT in _text(body)


@pytest.mark.parametrize("opt_in", [False, True])
def test_a_notice_closed_here_stays_closed_after_the_same_restore(tmp_path, opt_in):
    archive = _backup_that_closed_the_notice(tmp_path, "row")
    _fresh_db()
    _accepted()
    _put(DISMISSED, [ID])
    restore_backup(archive, restore_local_settings=opt_in)
    assert _get(DISMISSED) == [ID]
    with _app() as c:
        assert not _shows(_notice(c))


def test_a_notice_closed_here_stays_closed_when_the_backup_never_closed_it(tmp_path):
    _fresh_db()
    _accepted()
    archive = create_backup(tmp_path)  # made before the notice was closed
    _put(DISMISSED, [ID])
    restore_backup(archive)
    assert _get(DISMISSED) == [ID]
    with _app() as c:
        assert not _shows(_notice(c))


# ------------------------------------------------------------------------------ issue 369
def _save_address(c: TestClient, url: str) -> None:
    r = c.post(
        "/settings/computer/key",
        data={"provider": "other", "base_url": url, "api_key": "invented-key-0123456789",
              "op": "save"},
    )
    assert r.status_code == 200 and "saved" in r.text, r.text[:500]


def test_changing_the_other_service_address_still_shows_the_notice_once():
    _fresh_db()
    _accepted_with_the_older_notice_closed()
    with _app() as c:
        _save_address(c, FIRST)
        _save_address(c, SECOND)  # a new destination: the tick is cleared
        assert _get("llm.hosted_mode.acknowledged_at") is None
        body = _notice(c)
        assert _shows(body)
        # It names what earlier versions sent and nothing else: no address, no ask to approve.
        words = _text(body)
        assert FULL_TEXT in words
        assert PAUSED not in words and REVIEW not in body
        for address in (FIRST, SECOND, "first-service", "second-service"):
            assert address not in body
        assert c.post(f"/announcements/{ID}/dismiss").status_code == 200
        assert not _shows(_notice(c))


def test_changing_the_address_twice_shows_it_until_closed_and_never_again():
    _fresh_db()
    _accepted_with_the_older_notice_closed()
    with _app() as c:
        _save_address(c, FIRST)
        _save_address(c, SECOND)
        _save_address(c, THIRD)
        assert _get("llm.hosted_mode.acknowledged_at") is None
        assert _shows(_notice(c))
        assert c.post(f"/announcements/{ID}/dismiss").status_code == 200
        _save_address(c, FIRST)
        assert not _shows(_notice(c))


def test_an_install_that_never_accepted_sees_no_notice_after_changing_the_address():
    _fresh_db()
    with _app() as c:
        _save_address(c, FIRST)
        _save_address(c, SECOND)
        assert not _shows(_notice(c))
        assert not _shows(c.get("/").text)


def test_the_notice_grants_nothing_after_the_tick_is_cleared():
    """Being owed the notice is not consent: with the tick cleared, online sends stay held."""
    from kestrel.llm import consent
    from tests.test_hosted_mode import _db_settings

    _fresh_db()
    _accepted_with_the_older_notice_closed()
    with _app() as c:
        _save_address(c, FIRST)
        _save_address(c, SECOND)
        assert _shows(_notice(c))
        settings = _db_settings()
    assert not settings.llm.hosted_mode.acknowledgement_current
    assert consent.may_send(consent.state_of(settings), "inference").reason
