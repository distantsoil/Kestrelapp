"""After a send that was under way when Kestrel quit or crashed, no text says nothing was sent
(D-UI-39208). The first request reaches the wire through the real client and a recording
transport, then the process stops; the pages are read after that. Invented text only."""

from __future__ import annotations

import asyncio
import contextlib
import re
from html import unescape

import httpx
import pytest
from sqlalchemy import update

from kestrel.db.engine import get_sessionmaker
from kestrel.db.models import Setting, Task
from kestrel.queue.queue import TaskQueue
from kestrel.services import resume_suggest as rs
from tests import role_seed
from tests.letter_helpers import form_fields
from tests.test_resume_suggest_specblind import (
    _HX,
    CONFIRM,
    DIALOG,
    IN_USE,
    NOT_IN_USE,
    OTHER_MODEL,
    _client,
    _confirm,
    _put,
    _shortlist,
    _tasks,
)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

LINE = "/opportunities/{}/role/tailored-resume/line"
AGAIN = "/opportunities/{}/role/tailored-resume/start?again=1"
SIDE = "/opportunities/{}/role/side"


@pytest.fixture
def ids():
    return asyncio.run(role_seed.seed_async())


def _words(html: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def _record_and_stop(monkeypatch) -> list[str]:
    """Every request that reaches the wire is recorded, and the process stops there."""
    wire: list[str] = []

    async def handle(self, request):
        await request.aread()
        wire.append(str(request.url))
        raise asyncio.CancelledError

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return wire


def _stop_mid_send(how: str) -> None:
    """The worker's own pass: `quit` hands the lease back, `crash` lets it run out."""

    async def go():
        with contextlib.suppress(asyncio.CancelledError):
            await rs.drain(get_sessionmaker())
        queue = TaskQueue(get_sessionmaker())
        if how == "quit":
            await queue.release_all_leased()
        else:
            async with get_sessionmaker()() as s:
                await s.execute(update(Task).values(lease_until="2000-01-01T00:00:00+00:00"))
                await s.commit()
            await queue.reclaim_expired()

    asyncio.run(go())


def _change(change: str) -> None:
    if change == "model":
        _put(**IN_USE, model=OTHER_MODEL)
    elif change != "none":
        _put(**NOT_IN_USE[change])


def _killed_tailored(c, monkeypatch, opp_id: int, how: str) -> list[str]:
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    _shortlist(c, opp_id)
    _confirm(c, opp_id)
    wire = _record_and_stop(monkeypatch)
    _stop_mid_send(how)
    assert len(wire) == 1, "the first request reached the wire"
    return wire


@pytest.mark.parametrize("how", ["quit", "crash"])
@pytest.mark.parametrize("change", ["model", "off", "local", "none"])
def test_the_tailored_resume_sheet_never_says_nothing_was_sent_after_a_killed_send(
    ids, monkeypatch, fake_pdf_maker, how, change
):
    with _client() as c:
        _killed_tailored(c, monkeypatch, ids["second"], how)
        _change(change)
        page = _words(c.get(DIALOG.format(ids["second"]), headers=_HX).text)
    assert "othing was sent" not in page
    assert rs.STOPPED_ONLINE in page


@pytest.mark.parametrize("change", ["model", "off"])
def test_the_role_page_line_does_not_ask_to_confirm_a_send_that_stopped_partway(
    ids, monkeypatch, fake_pdf_maker, change
):
    from kestrel.web.pages.tailored_resume import S7_CONFIRM

    with _client() as c:
        _killed_tailored(c, monkeypatch, ids["second"], "quit")
        _change(change)
        line = _words(c.get(LINE.format(ids["second"]), headers=_HX).text)
        role = _words(c.get(SIDE.format(ids["second"]), headers=_HX).text)
    assert S7_CONFIRM not in line
    assert "othing was sent" not in line + role


def test_a_locked_database_still_opens_the_pages_and_saves_nothing(
    ids, monkeypatch, fake_pdf_maker
):
    """Another writer holds the database: the sheet and the role line still open, show the
    draft as stopped partway and save nothing; the next read closes the row (D-UI-39210)."""
    import sqlite3

    from kestrel import paths

    with _client() as c:
        _killed_tailored(c, monkeypatch, ids["second"], "quit")
        other = sqlite3.connect(paths.db_path(), isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            sheet = c.get(DIALOG.format(ids["second"]), headers=_HX)
            line = c.get(LINE.format(ids["second"]), headers=_HX)
            (task,) = _tasks(ids["second"])
        finally:
            other.execute("ROLLBACK")
            other.close()
        assert sheet.status_code == 200 and line.status_code == 200
        assert rs.STOPPED_ONLINE in _words(sheet.text)
        assert "othing was sent" not in _words(sheet.text) + _words(line.text)
        assert task.status == "pending"  # nothing was saved while the database was locked
        c.get(LINE.format(ids["second"]), headers=_HX)
        (task,) = _tasks(ids["second"])
    assert (task.status, task.last_error) == ("dead", rs.STOPPED_ONLINE)


def test_confirming_again_after_a_killed_send_sends_again(ids, monkeypatch, fake_pdf_maker):
    """The person's new confirmation is a new send: the stopped task is closed as stopped
    partway and a new one goes out, once. The old send mark is never carried over."""
    with _client() as c:
        wire = _killed_tailored(c, monkeypatch, ids["second"], "quit")
        _change("model")
        form = form_fields(c.get(DIALOG.format(ids["second"]), headers=_HX).text)
        if not form.get("shown"):  # the stopped-partway card: Try again asks first
            form = form_fields(c.get(AGAIN.format(ids["second"]), headers=_HX).text)
        assert form.get("shown"), "the ask-first dialog is shown"
        assert c.post(CONFIRM.format(ids["second"]), data=form, headers=_HX).status_code < 400
        _stop_mid_send("quit")
        tasks = _tasks(ids["second"])
    assert len(wire) == 2
    assert [(t.status, t.last_error) for t in tasks[:-1]] == [("dead", rs.STOPPED_ONLINE)]


def test_a_deeper_read_blocked_by_an_earlier_try_never_says_nothing_was_sent(monkeypatch):
    """A deeper read that was cut off is on record and is never sent twice. Pressing Send again
    is refused, and neither page calls that "nothing was sent": the earlier try may have gone."""
    import json
    from types import SimpleNamespace

    from kestrel import paths
    from kestrel.db import migrate
    from kestrel.pipeline import tier3
    from kestrel.web.pages import escalate

    blocked = ("this payload may already have reached the provider (record #7, failed) and is "
               "never sent twice.")

    async def transmit(*_a, **_k):
        return SimpleNamespace(sent=False, evaluation_id=None, transmission_id=7, error=blocked)

    migrate.run_migrations(paths.db_path())
    monkeypatch.setattr(escalate, "transmit_escalation", transmit)
    monkeypatch.setattr(tier3, "transmit_escalation", transmit)
    with _client() as c:
        page = _words(c.post("/opportunities/1/escalate/confirm",
                             data={"confirmation_token": "t"}).text)
        r = c.post("/opportunities/1/role/deeper/send",
                   data={"confirmed": "1", "confirmation_token": "t"})
        toast = json.loads(r.headers["HX-Trigger"])["k-toast"]["message"]
    for shown in (page, toast):
        assert "othing was sent" not in shown
        assert f"Not sent again: {blocked}" in shown


def test_the_cover_letter_pages_never_say_nothing_was_sent_after_a_killed_send(
    ids, monkeypatch
):
    from kestrel.docs import letter_task
    from kestrel.web.pages import role as role_page
    from tests.test_cover_letter_review_fixes import GEN, SHEET, _go_online
    from tests.test_cover_letter_review_fixes import _confirm as letter_confirm

    _go_online()
    with _client() as c:
        c.post(GEN.format(ids["strong"]), data=letter_confirm(c, ids["strong"]))
        wire = _record_and_stop(monkeypatch)

        async def go():
            with contextlib.suppress(asyncio.CancelledError):
                await role_page.run_letter_drafts()
            await TaskQueue(get_sessionmaker()).release_all_leased()
            async with get_sessionmaker()() as s:
                await s.merge(Setting(key="llm.tiers.tier3.model", value="vendor/moved"))
                await s.commit()

        asyncio.run(go())
        assert len(wire) == 1
        sheet = _words(c.get(SHEET.format(ids["strong"]), headers=_HX).text)
        side = _words(c.get(SIDE.format(ids["strong"]), headers=_HX).text)
    assert "othing was sent" not in sheet and "nothing was sent" not in side
    assert letter_task.STOPPED_ONLINE in sheet
