"""Issue #295 (#230 step 7b, D-ARCH-18): Confidential mode turned on while a send is in flight
reaches the repair and the retry.

INVARIANT: no request to an online provider is started on a privacy decision that is no longer
the stored one. The last step before handing every such request to the HTTP client, the first
under a plan included, is a plain read of the stored Confidential mode setting and the marked
employer, with nothing awaited between that read and the hand-off; when they no longer give
the decision the plan made, the request is not sent. A change made after the request has been
handed to the HTTP client, even while it is still connecting, applies from the next request.

The named cases, each for the repair and for the retry of a cut-off reply:
  1. Off when the plan was made, turned on (employer marked) by the real settings route while
     the first request is with the provider: the later request is not sent.
  2. The same with no employer marked: not sent, in the words of a send refused for that.
  3. The stored setting no longer reads as a yes or no: not sent.
  4. On, and the marked employer changes: not sent.
  5. On from the start (the control): every request goes, coded, as before.
  6. Off throughout: every request goes as written, as before.
  7. On when the plan was made, turned off mid-send: every request goes, still coded, as before.
  8. A second call under the same plan (an import's later call) after the switch: not sent.
  9. The switch lands inside the door's one awaited check (the stored online state), for the
     first request and for the repair: that request is not sent.
 10. The switch lands between the plan and the first request: nothing is sent.

All names and text are invented. Nothing reaches the network: the provider is a mock transport
under the real client, so the door (`egress.send`) runs.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.config import HostedMode, load_settings
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, make_async_engine
from kestrel.db.models import DocMaster, DocSection, Setting
from kestrel.errors import (
    STOP_EMPLOYER_CHANGED,
    STOP_TURNED_ON,
    STOP_UNREADABLE,
    SendStop,
)
from kestrel.llm import consent
from kestrel.llm.client import LLMClient
from kestrel.llm.guard import run_guarded
from kestrel.pipeline import _shared
from kestrel.pipeline._shared import (
    HOSTED_REFUSAL,
    UNREADABLE_REFUSAL,
    plan_client_send,
    plan_hosted_send,
    privacy_refusal,
)
from kestrel.privacy import Employer, EmployerMap
from kestrel.web.app import build_app

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

EMPLOYER = "Invented Quillfeather Works"
OTHER = "Invented Marrowgate Press"
KEY = "sk-or-v1-invented-midsend-key-0000000000000000"
MODEL = "vendor/invented-midsend-model"
ASK = [{"role": "system", "content": "Answer in JSON."},
       {"role": "user", "content": f"I run the night desk at {EMPLOYER}."}]
GOOD = '{"ok": true}'
# A first reply that does not validate and names the employer, so the repair quotes it back.
BAD = f"I think you mean {EMPLOYER}."
CUT = "length"  # the provider's finish reason for a reply cut at its cap


class _Answer(BaseModel):
    ok: bool


def _online_settings():
    settings = load_settings()
    backend = settings.llm.backends["frontier"].model_copy(update={"api_key": KEY})
    settings.llm.backends["frontier"] = backend
    settings.llm.tiers["tier2"] = settings.llm.tiers["tier2"].model_copy(
        update={"backend": "frontier", "model": MODEL})
    settings.llm.hosted_mode = HostedMode(
        enabled=True, acknowledged_at="2026-10-01T00:00:00+00:00",
        acknowledged_terms=HostedMode().disclosure_terms())
    return settings


def _reply(content: str, finish: str = "stop") -> httpx.Response:
    message = {"role": "assistant", "content": content}
    if finish == "refusal":  # the provider refuses, OpenAI style: `refusal` set, content null
        message, finish = {"role": "assistant", "content": None,
                           "refusal": json.loads(content)["refusal"]}, "stop"
    return httpx.Response(200, json={
        "id": "invented", "model": MODEL,
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1}})


def _app() -> TestClient:
    migrate.run_migrations()
    forget_engine()
    return TestClient(build_app(worker=False))


async def _seed_employer(sm, employer: str) -> None:
    async with sm() as s:
        m = DocMaster(track="employment", doc_kind="resume", name="Resume")
        s.add(m)
        await s.flush()
        s.add(DocSection(doc_master_id=m.id, section_kind="role", title="Experience",
                         org_label=employer, org_label_redacted="a print workshop",
                         end_date="present"))
        await s.commit()


async def _seed(sm, *, confidential: bool, employer: str | None = EMPLOYER) -> None:
    async with sm() as s:
        s.add(Setting(key="confidential_mode", value=confidential))
        await s.commit()
    if employer:
        await _seed_employer(sm, employer)


# What happens while the first request is with the provider: each takes the app's test client
# and the database, and changes the stored state the way the person (or a fault) would.
async def _nothing(app, sm) -> None:
    return None


def _switch(value: str):
    async def press(app, sm) -> None:
        # The real route, pressed while the send is in flight (the issue's probe).
        r = await asyncio.to_thread(app.post, "/settings/privacy/confidential",
                                    data={"conf_mode": value, "changed": "mode"})
        assert r.status_code == 200
        async with sm() as s:
            stored = (await s.execute(
                select(Setting.value).where(Setting.key == "confidential_mode"))).scalar_one()
        assert stored is (value == "on")

    return press


async def _unreadable(app, sm) -> None:
    async with sm() as s:
        row = await s.get(Setting, "confidential_mode")
        row.value = "sometimes"
        await s.commit()


async def _another_employer(app, sm) -> None:
    async with sm() as s:
        section = (await s.execute(select(DocSection))).scalars().one()
        section.org_label = OTHER
        await s.commit()


async def _plan_on_the_callers_session(s, sm, client):
    return await plan_hosted_send(s, None, "tier2", sender=client)


# Every session `plan_client_send` opened and closed for its plan, in the test that asks.
CLOSED: list = []


async def _plan_on_a_session_closed_since(s, sm, client):
    # The model check and `kestrel bench`: the plan's session is closed before anything is sent.
    def opened():
        CLOSED.append(sm())
        return CLOSED[-1]

    return await plan_client_send(client, "tier2", sm=opened)


class _NoBind:
    """A session that cannot say which database file it reads (no `bind`): there is nothing
    to read again without waiting, so nothing is sent under its plan."""

    def __init__(self, session) -> None:
        self._session = session
        self.execute = session.execute
        self.run_sync = session.run_sync
        self.no_autoflush = session.no_autoflush


async def _plan_on_a_session_with_no_bind(s, sm, client):
    return await plan_hosted_send(_NoBind(s), None, "tier2", sender=client)


async def _plan_confirmed_as_written(s, sm, client):
    # The import's bound confirmation: Confidential mode on, no employer marked, sent as
    # written because the person confirmed exactly that.
    plan = await plan_hosted_send(s, None, "tier2", sender=client)
    assert plan.refuse == HOSTED_REFUSAL
    return plan.as_written()


def _send(*, confidential: bool, employer: str | None = EMPLOYER, meanwhile=_nothing,
          replies: list[tuple[str, str]], calls: int = 1, planner=_plan_on_the_callers_session,
          after_plan=_nothing, in_consent_check: tuple[int, object] = (0, _nothing)):
    """Plan, seal and run `calls` guarded calls under ONE plan on the real client. `meanwhile`
    runs while the first request is with the provider; `after_plan` runs between the plan and
    the first request; `in_consent_check` is (n, what): `what` runs inside the door's n-th
    awaited check of the stored online state, after that check has read its answer. Returns
    (results, request bodies)."""
    seen: list[bytes] = []
    queue = list(replies)
    nth, during_check = in_consent_check
    checks: list[int] = []
    real_check = consent.inference_now

    with _app() as app:
        async def go():
            engine = make_async_engine(paths.db_path())
            sm = async_sessionmaker(engine, expire_on_commit=False)

            async def consent_check(settings):
                answer = await real_check(settings)
                checks.append(1)
                if len(checks) == nth:
                    await during_check(app, sm)
                return answer

            consent.inference_now = consent_check

            async def provider(request: httpx.Request) -> httpx.Response:
                seen.append(request.content)
                if len(seen) == 1:
                    await meanwhile(app, sm)
                content, finish = queue.pop(0) if queue else (GOOD, "stop")
                return _reply(content, finish)

            try:
                await _seed(sm, confidential=confidential, employer=employer)
                async with (sm() as s,
                            httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http):
                    client = LLMClient(_online_settings(), http=http)
                    plan = await planner(s, sm, client)
                    assert plan.external is True and plan.refuse is None
                    await after_plan(app, sm)
                    results = []
                    for _ in range(calls):
                        sent, seal = plan.seal(ASK)
                        results.append(await run_guarded(
                            client, tier="tier2", messages=sent, model_cls=_Answer,
                            max_tokens=200, seal=seal))
                    return results
            finally:
                consent.inference_now = real_check
                _unlock()
                await engine.dispose()

        results = asyncio.run(go())
    return results, seen


def _stopped(res):
    """The typed stop the guard kept for this send (`GuardResult.stop`), or None."""
    return res.stop


def _named(bodies: list[bytes]) -> list[bool]:
    return [EMPLOYER.encode() in body for body in bodies]


# (what the provider answers first, the requests a send with no switch makes)
REPAIR = ([(BAD, "stop"), (GOOD, "stop")], 2)
# A reply cut at its cap is asked again with a larger budget; that answer needs the repair.
RETRY = ([("{", CUT), (BAD, "stop"), (GOOD, "stop")], 3)
LATER = pytest.mark.parametrize("replies,requests", [REPAIR, RETRY], ids=["repair", "retry"])


# --------------------------------------------------------------- the switch, mid-send (cases 1-4)
@LATER
def test_confidential_mode_turned_on_mid_send_stops_the_later_request(replies, requests):
    """The issue's probe. The first request went as written (Confidential mode was off); the
    route turns it on while that request is with the provider; nothing more is sent."""
    (res,), bodies = _send(confidential=False, meanwhile=_switch("on"), replies=replies)
    assert _named(bodies) == [True], (
        f"{len(bodies)} requests were sent and {sum(_named(bodies))} carry the employer's "
        "name; only the first, made before Confidential mode was on, may")
    assert (res.ok, res.refused, res.quarantined) == (False, True, False)
    assert res.egressed is True  # the first request reached the provider
    assert res.stop == SendStop(STOP_TURNED_ON, True)


@LATER
def test_turned_on_with_no_employer_marked_stops_the_later_request(replies, requests):
    (res,), bodies = _send(confidential=False, employer=None, meanwhile=_switch("on"),
                           replies=replies)
    assert len(bodies) == 1
    assert (res.ok, res.refused, res.egressed) == (False, True, True)
    assert res.stop == SendStop(STOP_TURNED_ON, True)


@LATER
def test_a_setting_that_no_longer_reads_stops_the_later_request(replies, requests):
    (res,), bodies = _send(confidential=False, meanwhile=_unreadable, replies=replies)
    assert len(bodies) == 1
    assert (res.ok, res.refused, res.egressed, _stopped(res)) == (
        False, True, True, SendStop(STOP_UNREADABLE, True))


@LATER
def test_another_employer_marked_mid_send_stops_the_later_request(replies, requests):
    (res,), bodies = _send(confidential=True, meanwhile=_another_employer, replies=replies)
    assert _named(bodies) == [False]  # the first went coded; the plan no longer holds
    assert (res.ok, res.refused, res.egressed, _stopped(res)) == (
        False, True, True, SendStop(STOP_EMPLOYER_CHANGED, True))


# ------------------------------------------- the last moment before a request (review round)
@pytest.mark.parametrize("nth,sent", [(1, 0), (2, 1)], ids=["the first request", "the repair"])
def test_a_switch_during_the_doors_awaited_consent_check_stops_that_request(nth, sent):
    """The door waits once before a request: its check of the stored online state. The route
    turns Confidential mode on inside that wait. The setting is read after it, with nothing
    awaited between that read and the request, so the request does not go."""
    (res,), bodies = _send(confidential=False, in_consent_check=(nth, _switch("on")),
                           replies=REPAIR[0])
    assert _named(bodies) == [True] * sent, (
        f"posts={len(bodies)} named={_named(bodies)}: the request whose consent check the "
        "switch landed in was sent")
    assert (res.ok, res.refused, _stopped(res)) == (
        False, True, SendStop(STOP_TURNED_ON, bool(sent)))
    assert res.egressed is bool(sent)


@LATER
def test_a_switch_between_the_plan_and_the_first_request_sends_nothing(replies, requests):
    """A plan is not sent at once: scoring gathers examples, pay notes and resume lines
    between its plan and its first request. A switch in that gap stops the first request."""
    (res,), bodies = _send(confidential=False, after_plan=_switch("on"), replies=replies)
    assert bodies == [], f"posts={len(bodies)} named={_named(bodies)}"
    assert (res.ok, res.refused, res.egressed, _stopped(res)) == (
        False, True, False, SendStop(STOP_TURNED_ON, False))


def test_a_switch_before_the_first_request_with_no_employer_marked_sends_nothing():
    (res,), bodies = _send(confidential=False, employer=None, after_plan=_switch("on"),
                           replies=REPAIR[0])
    assert bodies == []
    assert (res.ok, res.refused, res.egressed, _stopped(res)) == (
        False, True, False, SendStop(STOP_TURNED_ON, False))


def test_confidential_mode_turned_off_before_the_first_request_still_sends_coded():
    (res,), bodies = _send(confidential=True, after_plan=_switch("off"), replies=REPAIR[0])
    assert _named(bodies) == [False, False]
    assert (res.ok, res.repaired) == (True, True)


async def _online_off(app, sm) -> None:
    async with sm() as s:
        await s.merge(Setting(key="llm.hosted_mode.enabled", value=False))
        await s.commit()


def test_a_retry_held_because_online_went_off_says_a_request_had_left():
    """A reply cut at its cap, then online sending turned off before the retry: the retry is
    not sent, and the result still says the first request reached the provider."""
    (res,), bodies = _send(confidential=False, meanwhile=_online_off, replies=RETRY[0])
    assert len(bodies) == 1
    assert (res.ok, res.refused) == (False, True)
    assert res.egressed is True


# -------------------------------------------------------- what does not change (cases 5 to 7)
@LATER
def test_confidential_mode_on_from_the_start_sends_every_request_coded(replies, requests):
    (res,), bodies = _send(confidential=True, replies=replies)
    assert _named(bodies) == [False] * requests
    assert (res.ok, res.repaired, res.refused) == (True, True, False)


@LATER
def test_confidential_mode_off_throughout_sends_every_request_as_written(replies, requests):
    (res,), bodies = _send(confidential=False, replies=replies)
    assert _named(bodies) == [True] * requests
    assert (res.ok, res.repaired, res.refused) == (True, True, False)


@LATER
def test_confidential_mode_turned_off_mid_send_keeps_the_later_requests_coded(
        replies, requests):
    """The other direction: what the plan hid stays hidden in the repair and the retry, as
    before. Sending less than the setting now allows is safe."""
    (res,), bodies = _send(confidential=True, meanwhile=_switch("off"), replies=replies)
    assert _named(bodies) == [False] * requests
    assert (res.ok, res.repaired, res.refused) == (True, True, False)


# ------------------------------------------------------- one plan, several calls (case 8)
def test_a_later_call_under_the_same_plan_is_not_sent_after_the_switch():
    """An import makes several calls under one plan. The first call answers at once; the
    switch is pressed meanwhile; the second call's first request is not sent."""
    results, bodies = _send(confidential=False, meanwhile=_switch("on"),
                            replies=[(GOOD, "stop")], calls=2)
    first, second = results
    assert first.ok is True
    assert _named(bodies) == [True]
    assert (second.ok, second.refused, _stopped(second)) == (
        False, True, SendStop(STOP_TURNED_ON, False))
    # Nothing of the second call left this computer.
    assert second.egressed is False


def test_a_later_call_under_the_same_plan_goes_when_nothing_changed():
    results, bodies = _send(confidential=False, replies=[(GOOD, "stop")], calls=2)
    assert [r.ok for r in results] == [True, True]
    assert _named(bodies) == [True, True]


# ------------------------------------------------------------------- however the plan was made
PLANNERS = pytest.mark.parametrize("planner", [
    _plan_on_the_callers_session, _plan_on_a_session_closed_since,
], ids=["the caller's session", "a session closed since"])


def test_a_plan_whose_database_cannot_be_read_again_sends_nothing():
    (res,), bodies = _send(confidential=False, replies=REPAIR[0],
                           planner=_plan_on_a_session_with_no_bind)
    assert bodies == []
    assert (res.ok, res.refused, res.egressed, _stopped(res)) == (
        False, True, False, SendStop(STOP_UNREADABLE, False))


@PLANNERS
def test_the_switch_stops_the_repair_however_the_plan_was_made(planner):
    (res,), bodies = _send(confidential=False, meanwhile=_switch("on"), replies=REPAIR[0],
                           planner=planner)
    assert _named(bodies) == [True]
    assert (res.ok, res.refused, res.egressed, _stopped(res)) == (
        False, True, True, SendStop(STOP_TURNED_ON, True))


@PLANNERS
def test_the_repair_goes_however_the_plan_was_made_when_nothing_changed(planner):
    (res,), bodies = _send(confidential=False, replies=REPAIR[0], planner=planner)
    assert _named(bodies) == [True, True]
    assert (res.ok, res.repaired) == (True, True)


def test_reading_again_does_not_reopen_a_session_its_owner_closed():
    """The read before a request is a read of its own on the plan's database file. Asked of
    the plan's own session, it would begin a transaction on a session `plan_client_send`
    already closed, and nothing would ever end it."""
    CLOSED.clear()
    (res,), bodies = _send(confidential=False, replies=REPAIR[0],
                           planner=_plan_on_a_session_closed_since)
    assert res.ok is True and len(bodies) == 2  # both went, so the setting was read again
    assert len(CLOSED) == 1 and not CLOSED[0].in_transaction()


def test_a_send_confirmed_as_written_keeps_its_repair_while_no_employer_is_marked():
    (res,), bodies = _send(confidential=True, employer=None, replies=REPAIR[0],
                           planner=_plan_confirmed_as_written)
    assert _named(bodies) == [True, True]  # as the person confirmed, and as before
    assert (res.ok, res.repaired) == (True, True)


async def _mark_the_employer(app, sm) -> None:
    await _seed_employer(sm, EMPLOYER)


def test_a_send_confirmed_as_written_stops_once_an_employer_is_marked():
    (res,), bodies = _send(confidential=True, employer=None, meanwhile=_mark_the_employer,
                           replies=REPAIR[0], planner=_plan_confirmed_as_written)
    assert _named(bodies) == [True]
    assert (res.ok, res.refused, res.egressed, _stopped(res)) == (
        False, True, True, SendStop(STOP_EMPLOYER_CHANGED, True))


@pytest.mark.parametrize("fails_at,sent", [(2, 0), (3, 1)],
                         ids=["before the first request", "before the repair"])
def test_a_reread_that_fails_sends_nothing(fails_at, sent, monkeypatch):
    """The database cannot be read when a request is due: an unreadable setting, so the
    request is not sent (D-PRIV-801). The plan's own read is the first; each request adds one."""
    from sqlalchemy.exc import OperationalError

    real = _shared.employer_hiding
    asked: list[int] = []

    async def fails_once_asked_enough(*a, **kw):
        asked.append(1)
        if len(asked) >= fails_at:
            raise OperationalError("select", {}, Exception("invented: database is locked"))
        return await real(*a, **kw)

    monkeypatch.setattr(_shared, "employer_hiding", fails_once_asked_enough)
    (res,), bodies = _send(confidential=False, replies=REPAIR[0])
    assert len(bodies) == sent
    assert (res.ok, res.refused, res.egressed, _stopped(res)) == (
        False, True, bool(sent), SendStop(STOP_UNREADABLE, bool(sent)))


def test_a_reread_that_would_wait_sends_nothing(monkeypatch):
    """The read before a request must answer at once. If the rule it asks ever waits (a
    change to it that awaits something), there is no answer in time and nothing is sent."""
    real = _shared.employer_hiding
    asked: list[int] = []

    async def waits_after_the_plan(*a, **kw):
        asked.append(1)
        if len(asked) > 1:
            await asyncio.sleep(0)
        return await real(*a, **kw)

    monkeypatch.setattr(_shared, "employer_hiding", waits_after_the_plan)
    (res,), bodies = _send(confidential=False, replies=REPAIR[0])
    assert bodies == []
    assert (res.ok, res.refused, res.egressed, _stopped(res)) == (
        False, True, False, SendStop(STOP_UNREADABLE, False))


# Connections that hold the database locked, in the test that asks; released by `_unlock`.
LOCKS: list[sqlite3.Connection] = []
# Room for a loaded machine on top of the read's own bound (a database call has taken well
# over a second under four test workers); still far under the 5 s the read waited before.
LOADED_MACHINE_S = 2.0


def _lock_exclusively() -> None:
    """Another connection takes the whole database for itself and keeps it (an exclusive
    locking mode, inside a write): nothing else can read until it lets go."""
    con = sqlite3.connect(paths.db_path(), isolation_level=None)
    con.execute("PRAGMA locking_mode=EXCLUSIVE")
    con.execute("BEGIN EXCLUSIVE")
    con.execute("UPDATE setting SET updated_at = updated_at WHERE key = 'confidential_mode'")
    LOCKS.append(con)


def _unlock() -> None:
    while LOCKS:
        con = LOCKS.pop()
        con.execute("ROLLBACK")
        con.close()


async def _lock_the_database(app, sm) -> None:
    _lock_exclusively()


def test_the_read_gives_up_quickly_on_a_locked_database():
    """The read runs on the event loop, so it must not wait long for a lock. Against a
    database another connection holds exclusively it answers within its own bound, and the
    answer is the refusal: a setting that cannot be read sends nothing."""
    plan = asyncio.run(_plan_for_inspection(confidential_row=True))
    assert plan.again() is None  # readable, and unchanged, before the lock
    _lock_exclusively()
    try:
        started = time.monotonic()
        answer = plan.again()
        took = time.monotonic() - started
    finally:
        _unlock()
    assert answer == UNREADABLE_REFUSAL
    bound = _shared.PRIVACY_READ_WAIT_MS / 1000
    assert took < bound + LOADED_MACHINE_S, (
        f"the read waited {took * 1000:.1f} ms on a locked database; its bound is "
        f"{bound * 1000:.0f} ms")
    assert plan.again() is None  # and it reads again once the lock is gone


def test_the_read_itself_runs_under_the_short_wait(monkeypatch):
    """The engine's own connection set-up ends by setting the app's 5 s wait. The read's
    connection must be back on the short one by the time the setting is read."""
    plan = asyncio.run(_plan_for_inspection(confidential_row=True))
    real = _shared.employer_hiding
    waits: list[int] = []

    async def noting_the_wait(session, *a, **kw):
        waits.append((await session.execute(text("PRAGMA busy_timeout"))).scalar())
        return await real(session, *a, **kw)

    monkeypatch.setattr(_shared, "employer_hiding", noting_the_wait)
    assert plan.again() is None
    assert waits == [_shared.PRIVACY_READ_WAIT_MS]


def test_a_request_due_while_the_database_is_locked_is_not_sent():
    """The lock is taken inside the door's awaited check, so it is the privacy read that
    meets it: the request is refused in the unreadable-setting words and nothing is posted.
    The plan's own session is closed by then, as the model check's is: a connection that is
    still open would keep the other one from taking the database for itself."""
    (res,), bodies = _send(confidential=False, in_consent_check=(1, _lock_the_database),
                           replies=REPAIR[0], planner=_plan_on_a_session_closed_since)
    assert bodies == []
    assert (res.ok, res.refused, res.egressed, _stopped(res)) == (
        False, True, False, SendStop(STOP_UNREADABLE, False))


def test_the_last_look_is_not_a_coroutine():
    """Nothing may be awaited between the read and the request, so neither the seal's last
    look nor the plan's read is something that can be awaited."""
    import inspect

    from kestrel.llm import seal as seal_mod

    plan = asyncio.run(_plan_for_inspection())
    assert plan.again is not None and not inspect.iscoroutinefunction(plan.again)
    assert not inspect.iscoroutinefunction(seal_mod.Seal.last_look)
    assert not inspect.iscoroutinefunction(seal_mod.last_look)


async def _plan_for_inspection(*, confidential_row: bool = False):
    from kestrel.db import migrate as _migrate

    _migrate.run_migrations()
    forget_engine()
    engine = make_async_engine(paths.db_path())
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            if confidential_row:
                s.add(Setting(key="confidential_mode", value=False))
                await s.commit()
            return await plan_hosted_send(s, None, "tier2", sender=_online_settings())
    finally:
        await engine.dispose()


# --------------------------------------------------------------------------- the one rule
def _map(name: str) -> EmployerMap:
    return EmployerMap([Employer(name=name, shown_as="a print workshop")])


OFF = (None, None)
NO_EMPLOYER = ("no_employer", None)
UNREADABLE = ("invalid", None)


@pytest.mark.parametrize("was,now,refusal", [
    (OFF, OFF, None),
    (OFF, (None, _map(EMPLOYER)), UNREADABLE_REFUSAL),          # turned on, employer marked
    (OFF, NO_EMPLOYER, HOSTED_REFUSAL),                         # turned on, none marked
    (OFF, UNREADABLE, UNREADABLE_REFUSAL),
    ((None, _map(EMPLOYER)), (None, _map(EMPLOYER)), None),     # on throughout
    ((None, _map(EMPLOYER)), OFF, None),                        # turned off: stays coded
    ((None, _map(EMPLOYER)), (None, _map(OTHER)), UNREADABLE_REFUSAL),
    ((None, _map(EMPLOYER)), NO_EMPLOYER, HOSTED_REFUSAL),      # the mark was taken away
    ((None, _map(EMPLOYER)), UNREADABLE, UNREADABLE_REFUSAL),
    (NO_EMPLOYER, NO_EMPLOYER, None),                           # confirmed as written
    (NO_EMPLOYER, OFF, None),
    (NO_EMPLOYER, (None, _map(EMPLOYER)), UNREADABLE_REFUSAL),
    (NO_EMPLOYER, UNREADABLE, UNREADABLE_REFUSAL),
])
def test_the_rule_for_a_changed_decision(was, now, refusal):
    assert privacy_refusal(was, now) == refusal


# ----------------------------------------------------------------------- the reads that are added
@pytest.mark.parametrize("replies,requests", [REPAIR, RETRY, ([(GOOD, "stop")], 1)],
                         ids=["repair", "retry", "one request"])
def test_the_setting_is_read_once_for_the_plan_and_once_per_request(replies, requests,
                                                                   monkeypatch):
    """One read of Confidential mode for the plan, then one as the last step before each
    request, the first included."""
    reads: list[int] = []
    real = _shared.employer_hiding

    async def counted(*a, **kw):
        reads.append(1)
        return await real(*a, **kw)

    monkeypatch.setattr(_shared, "employer_hiding", counted)
    (res,), bodies = _send(confidential=False, replies=replies)
    assert res.ok is True and len(bodies) == requests
    assert len(reads) == 1 + requests


def test_the_plan_of_a_send_that_stays_on_this_computer_reads_nothing_again():
    plan = asyncio.run(plan_hosted_send(None, None, "tier2", sender=load_settings()))
    assert plan.external is False
    _sent, seal = plan.seal(ASK)
    assert seal.again is None


def test_the_body_of_the_first_request_is_what_the_plan_sealed():
    (_res,), bodies = _send(confidential=False, replies=[(GOOD, "stop")])
    assert json.loads(bodies[0])["messages"] == ASK


# ------------- what the person reads, through the real guard (D-UI-993, W-20, round 2)
def _every_surface(res) -> dict[str, str]:
    """The sentence each page would show for this guard result."""
    from kestrel import errors
    from kestrel.docs.assess import failure_error
    from kestrel.web.pages.documents import refusal_words
    from kestrel.web.pages.role import _failure_sentence

    return {"stored": errors.shown_failure(res.error), "documents": refusal_words(res.error),
            "assess": failure_error(res), "role": _failure_sentence(res)}


AFTER_SEND = ("Kestrel stopped this because your privacy setting changed after the first request "
              "was sent. The first request already went to the online model.")
TURNED_ON = ("Confidential mode was turned on while this was sending, so Kestrel stopped it. "
             "Nothing more was sent.")


@LATER
@pytest.mark.parametrize("employer", [EMPLOYER, None], ids=["employer marked", "none marked"])
def test_turning_it_on_mid_send_reads_the_approved_sentence_on_every_surface(
        replies, requests, employer):
    (res,), bodies = _send(confidential=False, employer=employer, meanwhile=_switch("on"),
                           replies=replies)
    assert (res.refused, res.egressed, len(bodies)) == (True, True, 1)
    from kestrel import errors

    assert errors.REFUSED_CONFIDENTIAL_CHANGED == TURNED_ON
    assert errors.refused_send_words(res.error) == TURNED_ON
    assert set(_every_surface(res).values()) == {TURNED_ON}


@pytest.mark.parametrize("nth", [1, 2], ids=["the first request", "the repair"])
def test_turning_it_on_in_the_consent_wait_reads_the_approved_sentence(nth):
    (res,), _bodies = _send(confidential=False, in_consent_check=(nth, _switch("on")),
                            replies=REPAIR[0])
    assert set(_every_surface(res).values()) == {TURNED_ON}


@LATER
@pytest.mark.parametrize("meanwhile,kwargs", [(_unreadable, {}), (_another_employer,
                                                                {"confidential": True})],
                         ids=["unreadable", "employer changed"])
def test_a_later_request_stopped_after_a_first_one_never_claims_nothing_was_sent(
        replies, requests, meanwhile, kwargs):
    """The first request reached the provider. No page may say nothing was sent; the owner has
    not approved wording for these two, so the existing general failure sentence stands in
    (OWNER-ONLY DRAFT, D-UI-993 amendment 2)."""
    kwargs = {"confidential": False, **kwargs}
    (res,), bodies = _send(meanwhile=meanwhile, replies=replies, **kwargs)
    assert (res.refused, res.egressed, len(bodies)) == (True, True, 1)
    from kestrel import errors

    shown = _every_surface(res)
    assert errors.STOPPED_AFTER_SEND == AFTER_SEND  # owner, item 31 (e2742)
    assert set(shown.values()) == {AFTER_SEND}, shown
    for words in shown.values():
        low = words.lower()
        assert "nothing was sent" not in low and "not sent" not in low
        assert "so nothing was sent" not in low


@pytest.mark.parametrize("after_plan,kwargs,words", [
    (_unreadable, {}, "Kestrel could not read your privacy setting, so nothing was sent."),
    (_another_employer, {"confidential": True},
     "Nothing was sent. Kestrel refused this online send."),
], ids=["unreadable", "employer changed"])
def test_a_first_request_stopped_before_it_went_may_say_nothing_was_sent(
        after_plan, kwargs, words):
    kwargs = {"confidential": False, **kwargs}
    (res,), bodies = _send(after_plan=after_plan, replies=REPAIR[0], **kwargs)
    assert bodies == [] and res.egressed is False
    from kestrel import errors

    assert errors.refused_send_words(res.error) == words
    assert errors.shown_failure(res.error) == words


# ------ the pages that read the stored line: retry badges, hold note, Deep Read toast (round 3)
def _row_page(error: str, *, egressed: bool) -> str:
    """The Needs another try page with one row holding `error`, as the real guard stored it."""
    from datetime import UTC, datetime

    from kestrel.db.base import iso
    from kestrel.db.models import Quarantine

    async def put():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                s.add(Quarantine(opportunity_id=None, tier=2, model="m", error=error,
                                 attempts=1 if egressed else 0,
                                 created_at=iso(datetime.now(UTC))))
                await s.commit()
        finally:
            await engine.dispose()

    asyncio.run(put())
    with _app() as app:
        return app.get("/quarantine").text


STOPS = [
    # (id, send kwargs, expected sentence for a stop that came after a sent request)
    ("on, none marked", dict(confidential=False, employer=None, meanwhile=_switch("on")),
     TURNED_ON),
    ("on, marked", dict(confidential=False, meanwhile=_switch("on")), TURNED_ON),
    ("unreadable", dict(confidential=False, meanwhile=_unreadable), "STOPPED"),
    ("employer changed", dict(confidential=True, meanwhile=_another_employer), "STOPPED"),
]


@pytest.mark.parametrize("name,kwargs,sentence", STOPS, ids=[s[0] for s in STOPS])
def test_a_stop_after_a_sent_request_is_never_held_or_not_sent_on_the_retry_page(
        name, kwargs, sentence):
    from kestrel.web import retry_words

    (res,), bodies = _send(replies=REPAIR[0], **kwargs)
    assert (res.refused, res.egressed, len(bodies)) == (True, True, 1)
    want = AFTER_SEND if sentence == "STOPPED" else sentence
    assert retry_words.is_held(res.error) is False
    assert retry_words.not_sent(res.error) is False  # a request went: it counts as a try
    assert retry_words.recorded_words(res.error) == want
    assert retry_words.plain_reason(res.error).rstrip(".") == want.rstrip(".")
    from kestrel.web import fit

    assert fit.failure_sentence(res.error) == want  # the Pipeline row and the role page
    page = _row_page(res.error, egressed=True)
    assert 'data-testid="rt-held"' not in page and "Held, not sent" not in page
    assert "Waiting for you to choose" not in page and "choose your employer" not in page.lower()
    assert "Not sent" not in page
    assert want in page.replace("&#39;", "'")  # the row shows the stop's own sentence


@pytest.mark.parametrize("name,kwargs,words", [
    ("on, none marked", dict(confidential=False, employer=None, after_plan=_switch("on")),
     TURNED_ON),
    ("unreadable", dict(confidential=False, after_plan=_unreadable),
     "Kestrel could not read your privacy setting, so nothing was sent."),
], ids=["on, none marked", "unreadable"])
def test_a_stop_before_any_request_is_not_held_but_may_say_not_sent(name, kwargs, words):
    from kestrel.web import retry_words

    (res,), bodies = _send(replies=REPAIR[0], **kwargs)
    assert bodies == [] and res.egressed is False
    assert retry_words.is_held(res.error) is False
    assert retry_words.not_sent(res.error) is True
    page = _row_page(res.error, egressed=False)
    assert 'data-testid="rt-held"' not in page and "Held, not sent" not in page
    assert "Choose your employer in Settings" not in page


@pytest.mark.parametrize("name,kwargs,sentence", STOPS, ids=[s[0] for s in STOPS])
def test_the_deep_read_toast_reads_the_stop_in_the_approved_words(name, kwargs, sentence):
    from types import SimpleNamespace

    from kestrel.web.pages.role import _unusable_answer_message

    (res,), _bodies = _send(replies=REPAIR[0], **kwargs)
    want = AFTER_SEND if sentence == "STOPPED" else sentence
    shown = _unusable_answer_message(SimpleNamespace(error=res.error))
    assert shown == want
    assert "hosted send refused" not in shown.lower() and "Sent, but" not in shown


def test_a_real_unusable_answer_keeps_its_own_toast():
    from types import SimpleNamespace

    from kestrel.web.pages.role import _unusable_answer_message

    assert _unusable_answer_message(SimpleNamespace(error="reply was not valid JSON")) == (
        "Sent, but no usable answer came back: reply was not valid JSON")


# ---------- round 5: typed provenance, no reading of stored text (D-UI-993 amendment 5)
def _six_surfaces(res) -> dict[str, str]:
    """What each of the six surfaces shows for this guard result, read only through the
    surfaces' own functions (so the same test runs against any implementation): the Documents
    page, the assessment, the role draft, the Needs another try row (its reason and its Show
    details line), the Pipeline sentence, and the Deep Read toast."""
    from kestrel.web import fit, retry_words
    from kestrel.web.pages.role import _unusable_answer_message

    shown = dict(_every_surface(res))
    shown["retry reason"] = retry_words.plain_reason(res.error) + "."
    shown["retry details"] = retry_words.recorded_words(res.error) or ""
    shown["pipeline"] = fit.failure_sentence(res.error)
    if res.egressed:
        shown["deep read"] = _unusable_answer_message(res)
    else:
        from kestrel.errors import refused_send_words

        shown["deep read"] = refused_send_words(res.error) or f"Nothing was sent: {res.error}"
    return shown


_NOT_SENT = ("nothing was sent", "not sent", "held, not sent", "waiting for you to choose",
             "nothing left this machine", "nothing more was sent")


def _says_nothing_was_sent(text: str, echo: str = "") -> bool:
    """True when `text` claims nothing (or nothing more) was sent in words of Kestrel's own: a
    phrase that is only there because the model's echoed reply holds it is not a claim. Every
    Kestrel sentence that makes the claim begins with it or is one of the fixed sentences."""
    from kestrel import errors
    from kestrel.web.retry_words import HELD_REASON

    low = text.lower().replace("&#39;", "'")
    if any(p in low and p not in echo.lower() for p in _NOT_SENT):
        return True
    claims = {errors.REFUSED_OFF, errors.REFUSED_HELD, errors.REFUSED_UNREADABLE,
              errors.REFUSED_OTHER, errors.REFUSED_OFF_AFTER_SEND, TURNED_ON, AFTER_SEND,
              HELD_REASON + "."}
    return text.strip() in claims or low.startswith(("not sent", "nothing was sent"))


# The model's reply quotes Kestrel's own refusal and stop words: the reviewer's case
# ({"ok": "x hosted send refused"}), every refusal the plan writes, and every line a stop stores.
def _echoes() -> list:
    from kestrel.llm.consent import REPAIR_OFF_REFUSAL, SWITCHED_OFF_REFUSAL

    lines = [
        ("the reviewer's reply", "x hosted send refused"),
        ("held", HOSTED_REFUSAL), ("unreadable", UNREADABLE_REFUSAL),
        ("switched off", SWITCHED_OFF_REFUSAL), ("repair off", REPAIR_OFF_REFUSAL),
        ("an old stop line", "hosted send refused: invalid confidential mode (Confidential mode "
                             "was turned on after the send plan was made)"),
        ("an old sent stop line", "hosted send refused: confidential mode is on but no redaction "
                                  "map is configured (the marked employer changed after the "
                                  "send plan was made); a request of this call had already "
                                  "been sent"),
        ("turned on before", "online send stopped: confidential mode was turned on before any "
                             "request of this call was sent"),
        ("employer before", "online send stopped: the marked employer changed before any "
                            "request of this call was sent"),
        ("unreadable before", "online send stopped: the privacy setting could not be read "
                              "before any request of this call was sent"),
        ("no echo", "nothing here"),
    ]
    return [pytest.param(text, id=name) for name, text in lines]


@pytest.mark.parametrize("echo", _echoes())
def test_a_quarantined_reply_quoting_the_refusal_after_two_posts_never_says_nothing_was_sent(
        echo):
    """Two requests went and both replies fail the schema while quoting Kestrel's own words; the
    call is quarantined. No surface may say nothing was sent, held it for the employer or count
    it as no try: the reply is the model's text, never a refusal Kestrel made."""
    from kestrel.web import retry_words

    reply = json.dumps({"ok": echo})
    (res,), bodies = _send(confidential=True, replies=[(reply, "stop"), (reply, "stop")])
    assert (res.quarantined, res.refused, res.egressed, len(bodies)) == (True, False, True, 2)
    assert retry_words.is_held(res.error) is False
    assert retry_words.not_sent(res.error) is False
    for surface, shown in _six_surfaces(res).items():
        assert not _says_nothing_was_sent(shown, echo), (surface, shown)
    page = _row_page(res.error, egressed=True)
    assert 'data-testid="rt-held"' not in page and "Held, not sent" not in page
    assert not _says_nothing_was_sent(page.split("<main", 1)[-1], echo), "Needs another try"


@pytest.mark.parametrize("prefix", [
    "request error: invented provider text ",
    "schema validation failed: ok: Input should be a valid integer, input_value='",
    "the provider declined this request: ",
    "invalid JSON: invented ",
], ids=["request error", "schema", "provider decline", "json"])
@pytest.mark.parametrize("line", [p.values[0] for p in _echoes()[1:-1]],
                         ids=[p.id for p in _echoes()[1:-1]])
def test_an_ordinary_error_ending_in_a_refusal_or_stop_line_never_spoofs_one(prefix, line):
    """An ordinary failure whose text ends in a complete refusal or stop line (a model's reply
    or a provider's message quoted back) is an ordinary failure on every surface."""
    from types import SimpleNamespace

    from kestrel import errors
    from kestrel.web import retry_words

    error = prefix + line
    res = SimpleNamespace(ok=False, error=error, refused=False, quarantined=True,
                          out_of_credit=False, egressed=True, third_person=False)
    assert errors.refused_send_words(error) is None
    assert retry_words.is_held(error) is False and retry_words.not_sent(error) is False
    for surface, shown in _six_surfaces(res).items():
        assert shown not in {TURNED_ON, AFTER_SEND}, (surface, shown)
        assert not _says_nothing_was_sent(shown, line), (surface, shown)


# (id, send kwargs, posts, the sentence every surface shows)
SIX = [
    ("on at zero posts", dict(confidential=False, after_plan=_switch("on")), 0, TURNED_ON),
    ("on at zero posts, none marked",
     dict(confidential=False, employer=None, after_plan=_switch("on")), 0, TURNED_ON),
    ("on after one post", dict(confidential=False, meanwhile=_switch("on")), 1, TURNED_ON),
    ("on after one post, none marked",
     dict(confidential=False, employer=None, meanwhile=_switch("on")), 1, TURNED_ON),
    ("employer changed after one post",
     dict(confidential=True, meanwhile=_another_employer), 1, AFTER_SEND),
    ("unreadable after one post", dict(confidential=False, meanwhile=_unreadable), 1, AFTER_SEND),
]


@pytest.mark.parametrize("name,kwargs,posts,sentence", SIX, ids=[s[0] for s in SIX])
def test_each_stop_reads_its_approved_sentence_on_all_six_surfaces(name, kwargs, posts, sentence):
    from kestrel.web import retry_words

    (res,), bodies = _send(replies=REPAIR[0], **kwargs)
    assert (res.refused, res.egressed, len(bodies)) == (True, bool(posts), posts)
    shown = _six_surfaces(res)
    assert set(shown.values()) == {sentence}, shown
    assert retry_words.is_held(res.error) is False
    assert retry_words.not_sent(res.error) is (posts == 0)  # a post made it a try
    page = _row_page(res.error, egressed=bool(posts)).replace("&#39;", "'")
    assert 'data-testid="rt-held"' not in page and "Held, not sent" not in page
    assert sentence.rstrip(".") in page  # the row and its note say the stop's own sentence


@pytest.mark.parametrize("name,kwargs,posts,sentence", SIX, ids=[s[0] for s in SIX])
def test_the_stop_is_typed_on_the_result_and_its_stored_line(name, kwargs, posts, sentence):
    """The guard keeps which change stopped the send and whether a request had gone as a typed
    field; the stored line is the one fixed line for exactly that stop."""
    from kestrel import errors

    (res,), _bodies = _send(replies=REPAIR[0], **kwargs)
    kind = {"on": STOP_TURNED_ON, "em": STOP_EMPLOYER_CHANGED, "un": STOP_UNREADABLE}[name[:2]]
    assert res.stop == SendStop(kind, bool(posts))
    assert res.error == res.stop.line
    assert errors.stop_of(res.error) == res.stop
    assert res.stop.words == sentence


@pytest.mark.parametrize("after_plan,kwargs", [
    (None, dict(confidential=False, meanwhile=_switch("on"))),
], ids=["turned on after one request"])
def test_turning_it_on_after_one_request_reads_the_approved_turn_on_sentence(after_plan, kwargs):
    """The owner's ruling: W-20 says "Nothing more was sent", true after one request, so it is
    the sentence for turn-on whether or not a request had gone; STOPPED_AFTER_SEND is for the
    other two changes only."""
    from kestrel import errors

    (res,), bodies = _send(replies=REPAIR[0], **kwargs)
    assert (res.egressed, len(bodies)) == (True, 1)
    assert errors.refused_send_words(res.error) == TURNED_ON
    assert errors.refused_send_words(res.error) != AFTER_SEND
    assert set(_every_surface(res).values()) == {TURNED_ON}


@pytest.mark.parametrize("meanwhile,confidential", [(_unreadable, False),
                                                    (_another_employer, True)],
                         ids=["unreadable", "employer changed"])
def test_the_turn_on_sentence_is_never_shown_for_the_other_two_changes(meanwhile, confidential):
    (res,), _bodies = _send(confidential=confidential, meanwhile=meanwhile, replies=REPAIR[0])
    assert TURNED_ON not in set(_every_surface(res).values())

