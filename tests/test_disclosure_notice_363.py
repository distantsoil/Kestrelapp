"""Issue 363 (D-PRIV-36303): the one-time notice that earlier versions sent more than the online
disclosure named.

Since 0.4.0 the Quick screen request carried a short form of the profile, and the Full review
request the job's history in Kestrel and the pay recorded on similar jobs, while the disclosure
named neither. The disclosure now names them, so every earlier tick is void and online models are
paused until the new wording is accepted. Every install that ever accepted online models is told
once, in the same announcement slot on Today as the 0.7.7 provider-reads notice. Reading or
dismissing the notice changes no consent row. Cloud-safe: a migrated SQLite file, no network."""
from __future__ import annotations

import asyncio
import html
import json
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, reset_engine
from tests._crawl_support import stale_terms

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

ID = "sends-named-0.7.9"
REVIEW = "/settings/hosted/review"
# The exact copy the owner asked for, checked against the code (see D-PRIV-36303).
FULL_TEXT = (
    "Before 0.7.9, Kestrel didn't say it sends your profile summary, job history and recorded "
    "pay to online models. It does now."
)
PAUSED = "Approve to turn online models back on."


async def _prepare() -> None:
    await reset_engine()
    for suffix in ("", "-wal", "-shm"):
        paths.db_path().with_name(paths.db_path().name + suffix).unlink(missing_ok=True)
    migrate.run_migrations()
    forget_engine()


def _rows(rows: dict[str, object]) -> None:
    con = sqlite3.connect(paths.db_path())
    try:
        for k, v in rows.items():
            con.execute(
                "INSERT OR REPLACE INTO setting(key, value, updated_at) VALUES (?, ?, ?)",
                (k, json.dumps(v), "2026-12-01T00:00:00+00:00"),
            )
        con.commit()
    finally:
        con.close()


def _consent_rows() -> dict[str, str]:
    con = sqlite3.connect(paths.db_path())
    try:
        return dict(con.execute(
            "SELECT key, value FROM setting WHERE key LIKE 'llm.%' OR key LIKE 'setup.%'"
        ).fetchall())
    finally:
        con.close()


def _world(*, enabled: bool, acked: bool, stale: bool = True) -> TestClient:
    """The stored rows an install would have. No key is saved: unlike the provider-reads
    notice, this one applies to every install that accepted online models."""
    from kestrel.config import HostedMode
    from kestrel.web.app import build_app

    asyncio.run(_prepare())
    rows: dict[str, object] = {"llm.hosted_mode.enabled": enabled}
    if acked:
        rows["llm.hosted_mode.acknowledged_at"] = "2026-11-20T00:00:00Z"
        rows["llm.hosted_mode.acknowledged_terms"] = (
            stale_terms() if stale else HostedMode().disclosure_terms())
    _rows(rows)
    return TestClient(build_app(worker=False))


def _notice(c: TestClient) -> str:
    r = c.get("/announcements")
    assert r.status_code == 200
    return r.text


def _shows(body: str) -> bool:
    return f'data-announcement-id="{ID}"' in body


def _text(body: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body))).strip()


def test_an_install_paused_by_the_new_wording_sees_the_notice_and_the_way_back() -> None:
    c = _world(enabled=True, acked=True)
    body = _notice(c)
    assert _shows(body)
    words = _text(body)
    assert FULL_TEXT + " " + PAUSED in words
    assert f'href="{REVIEW}"' in body
    assert "—" not in body  # no em dashes in UI copy


def test_an_install_that_already_approved_the_new_wording_is_still_told_without_a_pause() -> None:
    c = _world(enabled=True, acked=True, stale=False)
    body = _notice(c)
    assert _shows(body)
    assert FULL_TEXT in _text(body)
    assert "paused" not in _text(body)
    assert REVIEW not in body


def test_online_switched_off_after_accepting_still_counts_as_ever_accepted() -> None:
    c = _world(enabled=False, acked=True)
    assert _shows(_notice(c))


def test_online_switched_off_gets_the_plain_notice_without_an_approve_prompt() -> None:
    # Switching online models off is a choice; the notice must not ask to turn them back on.
    c = _world(enabled=False, acked=True)
    body = _notice(c)
    assert _shows(body)
    assert FULL_TEXT in _text(body)
    assert PAUSED not in _text(body)
    assert REVIEW not in body


def test_an_install_that_never_accepted_online_models_never_sees_it() -> None:
    c = _world(enabled=False, acked=False)
    assert not _shows(_notice(c))
    assert not _shows(c.get("/").text)


def test_it_shows_until_got_it_and_never_after() -> None:
    c = _world(enabled=True, acked=True)
    assert _shows(_notice(c))
    assert _shows(_notice(c))  # being shown does not dismiss it
    r = c.post(f"/announcements/{ID}/dismiss")
    assert r.status_code == 200 and r.text == ""
    assert not _shows(_notice(c))


def test_showing_and_dismissing_it_changes_no_consent_row() -> None:
    c = _world(enabled=True, acked=True)
    before = _consent_rows()
    _notice(c)
    c.post(f"/announcements/{ID}/dismiss")
    assert _consent_rows() == before


def test_got_it_lets_the_notice_fade_before_it_goes() -> None:
    """The dismiss waits for the leave transition (as #253's notices do); reduced motion turns the
    transition off through the global rule in components.css."""
    from importlib import resources

    c = _world(enabled=True, acked=True)
    body = _notice(c)
    assert 'hx-swap="innerHTML swap:200ms"' in body
    assert 'class="sf-notice k-leave"' in body
    static = resources.files("kestrel.web") / "static/css"
    components = (static / "components.css").read_text("utf-8")
    assert ".htmx-swapping > .k-leave { opacity: 0;" in components
    assert "#announcement-slot .sf-notice { animation:" in (
        static / "pages/surfaces.css").read_text("utf-8")
