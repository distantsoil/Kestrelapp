"""One send mark for every queued online kind (D-QUEUE-40021): text that left this computer and was
cut off is never sent again without a new yes, and no page then says nothing was sent. The real
client, a recording transport, invented text only."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from datetime import date
from html import unescape
from zlib import crc32

import httpx
import pytest
from sqlalchemy import func, select, update

from kestrel.db.engine import get_sessionmaker
from kestrel.db.models import Opportunity, Org, Pursuit, Setting, Story, Task
from kestrel.interview import question_task, story_task
from kestrel.llm.client import LLMClient
from kestrel.queue.queue import REASON_CREDIT, REASON_STOPPED, TaskQueue
from kestrel.research import jobs
from kestrel.research import org_summary as osum
from kestrel.research.excerpts import Excerpt, ExcerptSet
from kestrel.services import follow_up, online_consent, title_suggest
from kestrel.services.setting_overrides import load_settings_with_db
from tests import role_seed
from tests.test_resume_suggest_specblind import _HX, IN_USE, MODEL, NOT_IN_USE, _client, _put
from tests.test_stories_no_lock import _three_events
from tests.test_title_suggestions import _seed_master

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

KINDS = ["title_suggestions", "build_stories", "interview_questions", "org_research",
         "org_contacts", "follow_up", "org_summary"]
MARK = online_consent.SENDING_KEY
PAGES = [Excerpt(n, f"https://larkspur.test/{n}", "company_page", "Larkspur opened a depot.")
         for n in (1, 2, 3)]


# The service has the whole request, and Kestrel gets no answer to it.
NO_ANSWER = {"timeout": httpx.ReadTimeout, "drop": httpx.RemoteProtocolError}


@pytest.fixture
def ids(monkeypatch):
    from kestrel.pipeline import worker

    async def ready(*_a, **_k):
        return True

    async def pages(*_a, **_k):
        return ExcerptSet(list(PAGES))

    async def summary_pages(*_a, **_k):
        return osum.from_excerpt_set(ExcerptSet(list(PAGES)))

    monkeypatch.setattr(worker, "local_engine_ready", ready)
    monkeypatch.setattr(jobs, "acquire_excerpts", pages)
    monkeypatch.setattr(osum, "acquire_public_excerpts", summary_pages)
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    out = asyncio.run(role_seed.seed_async())
    _put(**IN_USE)
    return out


@pytest.fixture
def wire(monkeypatch):
    """Requests that reach the online service. `wire.how` is what happens there."""

    class Wire(list):
        how = "stop"

    seen = Wire()

    async def handle(self, request):
        if request.url.host in ("localhost", "127.0.0.1"):
            if "embed" in request.url.path:  # stories group by local embeddings: all different
                texts = json.loads(await request.aread())["input"]
                rows = [[float(j == crc32(t.encode()) % 997) for j in range(997)] for t in texts]
                return httpx.Response(200, json={
                    "embeddings": rows,
                    "data": [{"index": i, "embedding": r} for i, r in enumerate(rows)],
                }, request=request)
            raise httpx.ConnectError("no engine in this test")
        if seen.how == "refuse":
            raise httpx.ConnectError("the service refused the connection")
        await request.aread()
        seen.append(str(request.url))
        if seen.how == "stop":
            raise asyncio.CancelledError
        if seen.how in NO_ANSWER:
            raise NO_ANSWER[seen.how]("invented")
        status = 429 if seen.how == "busy" else 500
        return httpx.Response(status, json={"error": {"message": "busy"}}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return seen


def _mark():
    from kestrel.db import send_mark

    return send_mark


def _hold_the_send(kind: str, monkeypatch) -> None:
    """The person's change that holds confirmed work. A follow-up reads "the model changed" when
    online goes off, so it is held by confidential mode with no employer chosen instead."""
    async def no_employer(_session):
        return {}

    async def confidential():
        async with get_sessionmaker()() as s:
            await s.merge(Setting(key="confidential_mode", value=True))
            await s.commit()

    if kind == "follow_up":
        monkeypatch.setattr(follow_up, "load_employer_map", no_employer)
        asyncio.run(confidential())
    else:
        _put(**NOT_IN_USE["off"])


def _step_names_the_service() -> None:
    """The drafting step itself names the online model, so turning online off holds its work
    instead of moving it to a model on this computer."""
    async def go():
        async with get_sessionmaker()() as s:
            await s.merge(Setting(key="llm.tiers.tier2.backend", value="frontier"))
            await s.merge(Setting(key="llm.tiers.tier2.model", value=MODEL))
            await s.commit()

    asyncio.run(go())


async def _settings():
    async with get_sessionmaker()() as s:
        return await load_settings_with_db(s)


async def _queue(kind: str, opp_id: int) -> None:
    """The person's confirmed click."""
    sm, st = get_sessionmaker(), await _settings()
    if kind == "title_suggestions":
        await _seed_master(sm)
    elif kind == "build_stories":
        await _three_events(sm)
    async with sm() as s:
        opp = await s.get(Opportunity, opp_id)
        pursuit = (await s.execute(
            select(Pursuit).where(Pursuit.opportunity_id == opp_id))).scalar_one_or_none()
        if pursuit is None:
            pursuit = Pursuit(opportunity_id=opp_id, track="employment", status="applied",
                              applied_at="2026-10-01")
            s.add(pursuit)
        pursuit.next_action, pursuit.next_action_at = "Follow up", date.today().isoformat()
        await s.commit()
        consent = online_consent.consent_payload(
            await online_consent.online_route(s, st, "tier2"))
        assert consent, "the work goes online"
        if kind == "title_suggestions":
            assert await title_suggest.request_title_suggestions(s, "asked", consent=consent)
        elif kind == "build_stories":
            assert await story_task.request_build(s, consent=consent)
        elif kind == "interview_questions":
            assert await question_task.request_interview_questions(
                s, opp_id, pursuit.id, regenerate=True, consent=consent)
        elif kind in jobs.TYPES:
            word = "contacts" if kind == "org_contacts" else "company"
            assert await jobs.enqueue(s, opp, word, st, confirmed_online=True)
        elif kind == "follow_up":
            route = follow_up.routing(st)
            assert await follow_up.request_draft(s, pursuit, st, follow_up.DraftRequest(
                route_stamp=follow_up.stamp(route), model=route["model"], confirmed="1",
                facts_stamp=follow_up.stamp(await follow_up.facts_for(s, pursuit)))) is None
        else:
            assert await osum.request_org_summary(s, opp.org_id, "refresh")
        await s.commit()


async def _drain(kind: str) -> None:
    sm, st = get_sessionmaker(), await _settings()
    client = LLMClient(st)
    if kind == "title_suggestions":
        await title_suggest.drain_title_suggestions(sm, client, st)
    elif kind == "build_stories":
        await story_task.drain_story_builds(sm, client, st)
    elif kind == "interview_questions":
        await question_task.drain_interview_questions(sm, client, st)
    elif kind in jobs.TYPES:
        await jobs.drain(sm, settings=st)
    elif kind == "follow_up":
        await follow_up.drain(sm, LLMClient, settings=st)
    else:
        await osum.drain_org_summaries(sm, client, st)


async def _stopped(how: str) -> None:
    """The process ends: `quit` hands leases back, `crash` leaves them to run out, and
    `relaunch` finds the lease run out only when it next looks for work."""
    queue = TaskQueue(get_sessionmaker())
    if how == "quit":
        await queue.release_all_leased()
        return
    async with get_sessionmaker()() as s:
        await s.execute(update(Task).where(Task.status == "leased").values(
            lease_until="2000-01-01T00:00:00+00:00"))
        await s.commit()
    if how == "crash":
        await queue.reclaim_expired()


async def _newest(kind: str) -> Task:
    async with get_sessionmaker()() as s:
        return (await s.execute(select(Task).where(Task.type == kind)
                                .order_by(Task.id.desc()).limit(1))).scalar_one()


async def _cut_off(kind: str, opp_id: int, how: str = "quit") -> None:
    await _queue(kind, opp_id)
    with contextlib.suppress(asyncio.CancelledError):
        await _drain(kind)
    await _stopped(how)


async def _due_now() -> None:
    async with get_sessionmaker()() as s:
        await s.execute(update(Task).values(retry_at=None))
        await s.commit()


def _words(html: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def _page(c, kind: str, opp_id: int) -> str:
    async def find():
        async with get_sessionmaker()() as s:
            pid = (await s.execute(select(Pursuit.id).where(
                Pursuit.opportunity_id == opp_id))).scalar_one()
            return pid, (await s.get(Opportunity, opp_id)).org_id

    pid, org_id = asyncio.run(find())
    url = {
        "title_suggestions": "/profile/title-suggestions",
        "build_stories": "/stories",
        "interview_questions": f"/opportunities/{opp_id}/role/side",
        "org_research": f"/opportunities/{opp_id}/role/research",
        "org_contacts": f"/opportunities/{opp_id}/role/research",
        "follow_up": f"/pursuits/{pid}/follow-up",
        "org_summary": f"/orgs/{org_id}/summary",
    }[kind]
    r = c.get(url, headers=_HX)
    assert r.status_code == 200, url
    return _words(r.text)


STOPPED_WORDS = {
    "title_suggestions": "The pass could not finish, so nothing was added. Try Suggest again.",
    "build_stories": "it stopped before it finished",
    "interview_questions": "The list stopped partway. Write it again to try once more.",
    "org_research": "Could not finish. Start again to try another pass.",
    "org_contacts": "Could not finish. Start again to try another pass.",
    "follow_up": "The draft stopped partway. Draft again to try once more.",
    "org_summary": "The summary stopped partway. Refresh to try once more.",
}


# ------------------------------------------------------------------------------ the reported case
@pytest.mark.parametrize("how", ["quit", "crash", "relaunch"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_send_that_was_cut_off_is_never_sent_again(ids, wire, kind, how):
    async def go():
        await _cut_off(kind, ids["strong"], how)
        assert len(wire) == 1, "the first request reached the wire"
        wire.how = "answer"
        await _drain(kind)

    asyncio.run(go())
    assert len(wire) == 1
    assert asyncio.run(_newest(kind)).status == "dead"


@pytest.mark.parametrize("change", ["none", "off", "local"])
@pytest.mark.parametrize("kind", KINDS)
def test_the_page_says_it_stopped_and_never_that_nothing_was_sent(ids, wire, kind, change):
    asyncio.run(_cut_off(kind, ids["strong"]))
    if change != "none":
        _put(**NOT_IN_USE[change])
    with _client() as c:
        page = _page(c, kind, ids["strong"])
    # The follow-up form below the note says why a new press cannot send now; that is about it.
    if kind == "follow_up":
        page = page.split("Facts used for this draft")[0]
    assert "othing was sent" not in page
    assert STOPPED_WORDS[kind] in page


async def _press_again(kind: str, opp_id: int) -> None:
    ask = {"title_suggestions": lambda s, ok: title_suggest.request_title_suggestions(
               s, "asked", consent=ok),
           "build_stories": lambda s, ok: story_task.request_build(s, consent=ok)}.get(kind)
    if ask is None:
        return await _queue(kind, opp_id)
    async with get_sessionmaker()() as s:  # _queue would seed their resume and events twice
        assert await ask(s, online_consent.consent_payload(
            await online_consent.online_route(s, await _settings(), "tier2")))
        await s.commit()


@pytest.mark.parametrize("kind", KINDS)
def test_a_new_confirmation_sends_once_more(ids, wire, kind):
    async def go():
        await _cut_off(kind, ids["strong"])
        await _press_again(kind, ids["strong"])
        with contextlib.suppress(asyncio.CancelledError):
            await _drain(kind)

    asyncio.run(go())
    assert len(wire) == 2


def test_an_automatic_pass_after_a_cut_off_send_does_not_say_nothing_was_sent(ids, wire):
    """The weekly check skips an online pass on its own. Its note is not about the send before."""
    async def go():
        await _cut_off("title_suggestions", ids["strong"])
        assert not await title_suggest.maybe_request(get_sessionmaker(), force=True)

    asyncio.run(go())
    _put(**NOT_IN_USE["off"])
    with _client() as c:
        page = _page(c, "title_suggestions", ids["strong"])
    assert "othing was sent" not in page
    assert STOPPED_WORDS["title_suggestions"] in page


@pytest.mark.parametrize("kind", ["title_suggestions", "follow_up", "org_research"])
def test_a_retry_that_is_held_does_not_say_nothing_was_sent(ids, wire, monkeypatch, kind):
    """The service answered with an error, the task waits to try again, and is then held."""
    wire.how = "answer"
    _step_names_the_service()
    asyncio.run(_queue(kind, ids["strong"]))
    asyncio.run(_drain(kind))
    assert len(wire) == 1
    _hold_the_send(kind, monkeypatch)
    asyncio.run(_due_now())
    asyncio.run(_drain(kind))
    with _client() as c:
        page = _page(c, kind, ids["strong"]).split("Facts used for this draft")[0]
    assert len(wire) == 1
    assert "othing was sent" not in page


# -------------------------------------------------------------------------- what must not change
@pytest.mark.parametrize("how", ["quit", "crash", "relaunch"])
@pytest.mark.parametrize("kind", KINDS)
def test_work_stopped_before_anything_left_still_resumes(ids, wire, kind, how):
    async def go():
        await _queue(kind, ids["strong"])
        assert await TaskQueue(get_sessionmaker()).lease("gone", types=[kind]) is not None
        await _stopped(how)
        assert (await _newest(kind)).status == ("leased" if how == "relaunch" else "pending")
        with contextlib.suppress(asyncio.CancelledError):
            await _drain(kind)

    asyncio.run(go())
    assert len(wire) == 1


@pytest.mark.parametrize("kind", KINDS)
def test_a_connection_that_never_opened_leaves_the_task_unsent(ids, wire, kind):
    wire.how = "refuse"

    async def go():
        await _queue(kind, ids["strong"])
        await _drain(kind)
        return await _newest(kind)

    task = asyncio.run(go())
    assert wire == [] and task.payload[MARK] is False


def test_an_answered_error_still_tries_again_on_its_own(ids, wire):
    """An answer with an error ended the send, so the retry the person confirmed goes on."""
    wire.how = "answer"

    async def go():
        await _queue("title_suggestions", ids["strong"])
        await _drain("title_suggestions")
        await _stopped("quit")
        first = await _newest("title_suggestions")
        await _due_now()
        await _drain("title_suggestions")
        return first

    first = asyncio.run(go())
    assert first.status == "pending" and _mark().may_have_sent(first)
    assert len(wire) == 2


@pytest.mark.parametrize("kind", ["title_suggestions", "follow_up"])
def test_held_work_that_was_never_sent_still_says_nothing_was_sent(ids, wire, monkeypatch, kind):
    _step_names_the_service()
    asyncio.run(_queue(kind, ids["strong"]))
    _hold_the_send(kind, monkeypatch)
    asyncio.run(_drain(kind))
    with _client() as c:
        page = _page(c, kind, ids["strong"]).split("Facts used for this draft")[0]
    assert wire == [] and "Nothing was sent." in page


# ---------------------------------------------------------------------------------- the one mark
def test_every_online_kind_is_marked_at_the_door():
    send_mark = _mark()
    from kestrel.queue.queue import _CONSENT_OWNED_TYPES

    assert send_mark.KINDS | set(_CONSENT_OWNED_TYPES) == online_consent.ONLINE_TASK_TYPES
    assert set(KINDS) == send_mark.ASKS_AGAIN


async def _external_send(sm, *, during=None) -> None:
    from kestrel.llm import egress

    async def answer(request):
        if during is not None:
            await during()
        return httpx.Response(200, json={}, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        await egress.send(http, "https://models.example.test/v1", purpose="inference", json={},
                          covered=[{"role": "user", "content": "invented"}])


@pytest.mark.parametrize("kind", ["t1", "t2", "bench", "org_summary"])
async def test_the_mark_is_on_the_row_while_the_request_is_out(sm, kind):
    queue = TaskQueue(sm)
    tid = await queue.enqueue(kind, {"opportunity_id": 1})
    seen = []

    async def during():
        seen.append((await queue.get(tid)).payload[MARK])

    task = await queue.lease("w", types=[kind])
    assert task.payload[MARK] is False
    await _external_send(sm, during=during)
    assert seen == [True]


async def test_scoring_cut_off_mid_send_still_resumes_and_remembers(sm):
    queue = TaskQueue(sm)
    tid = await queue.enqueue("t2", {"opportunity_id": 1})
    await queue.lease("w", types=["t2"])
    await _external_send(sm)
    await queue.release_all_leased()
    task = await queue.get(tid)
    assert task.status == "pending" and _mark().may_have_sent(task)


async def test_a_worker_that_lost_its_task_sends_nothing(sm):
    from kestrel.llm.client import OnlineSendHeld

    queue = TaskQueue(sm)
    tid = await queue.enqueue("follow_up", {})
    await queue.lease("w", types=["follow_up"])
    async with sm() as s:
        await s.execute(update(Task).where(Task.id == tid).values(worker_id="another"))
        await s.commit()
    sent = []

    async def during():
        sent.append(1)

    with pytest.raises(OnlineSendHeld):
        await _external_send(sm, during=during)
    assert sent == []


async def test_a_give_back_keeps_that_something_went(sm):
    """A story pass writes its own copy of the payload back; the row's own mark wins."""
    queue = TaskQueue(sm)
    tid = await queue.enqueue("build_stories", {})
    task = await queue.lease("w", types=["build_stories"])
    await _external_send(sm)
    await queue.give_back(tid, dict(task.payload), worker_id="w")
    after = await queue.get(tid)
    assert after.status == "pending" and _mark().may_have_sent(after)
    await queue.lease("w", types=["build_stories"])
    await queue.release_all_leased()  # nothing left in this pass, so it goes on by itself
    assert (await queue.get(tid)).status == "pending"


async def test_held_after_a_send_and_cut_off_before_the_next_one_still_waits(sm):
    """The hold ended the first send, so a quit in the next try cut nothing off."""
    queue = TaskQueue(sm)
    tid = await queue.enqueue("title_suggestions", {})
    await queue.lease("w", types=["title_suggestions"])
    await _external_send(sm)
    assert await queue.defer(tid, "no credit", worker_id="w", reason=REASON_CREDIT) == "pending"
    async with sm() as s:  # the hold ends
        await s.execute(update(Task).values(payload=func.json_remove(Task.payload, "$.deferred")))
        await s.commit()
    assert await queue.lease("w", types=["title_suggestions"]) is not None
    await queue.release_all_leased()
    after = await queue.get(tid)
    assert after.status == "pending" and _mark().may_have_sent(after)


async def test_a_stop_after_the_send_closes_and_one_before_it_waits(sm):
    queue = TaskQueue(sm)
    for sends, status in ((True, "dead"), (False, "pending")):
        tid = await queue.enqueue("org_research", {})
        await queue.lease("w", types=["org_research"])
        if sends:
            await _external_send(sm)
        assert await queue.defer(tid, "Stopped", worker_id="w", reason=REASON_STOPPED) == status
        async with sm() as s:
            await s.execute(update(Task).values(status="done"))
            await s.commit()


# --------------------------------------------------------------------- rows from before the mark
async def test_an_old_row_that_ran_makes_no_claim_and_an_untouched_one_does(sm):
    async with sm() as s:
        fresh = Task(type="t2", payload={})
        ran = Task(type="t2", payload={}, created_at="2026-12-01T00:00:00+00:00",
                   updated_at="2026-12-01T00:05:00+00:00")
        s.add_all([fresh, ran])
        await s.commit()
    words = "Nothing was sent. Online models are off."
    assert _mark().unsent_words(words, fresh) == words
    assert _mark().unsent_words(words, ran) == "Online models are off."
    queue = TaskQueue(sm)
    leased = [await queue.lease("w", types=["t2"]) for _ in range(2)]
    assert [_mark().may_have_sent(t) for t in leased] == [False, True]


async def test_an_old_company_summary_hold_makes_no_claim(sm):
    async with sm() as s:
        org = Org(name="Harbor Ledger", normalized_name="harbor ledger")
        s.add(org)
        await s.flush()
        s.add(Setting(key=osum._HOLD_KEY.format(org_id=org.id), value={"at": "2026-12-01"}))
        await s.commit()
        assert await osum.held_after_a_confirmation(s, org.id)
        await osum.hold_for_confirmation(s, org.id, confirmed=False)
        await s.commit()
        assert not await osum.held_after_a_confirmation(s, org.id)


# --------------------------------------------------------------------------------- scoring's words
def _held_score(opp_id: int, mark, **extra) -> None:
    async def go():
        async with get_sessionmaker()() as s:
            s.add(Task(type="t2", payload={"opportunity_id": opp_id, MARK: mark, **extra},
                       last_error=online_consent.APPROVAL_HOLD))
            await s.commit()
            n = (await s.execute(select(func.count()).select_from(Task))).scalar_one()
            assert n >= 1

    asyncio.run(go())


@pytest.mark.parametrize(("mark", "claims"), [(True, False), ("ended", False), (False, True)])
def test_a_held_score_says_nothing_was_sent_only_when_that_is_known(ids, mark, claims):
    _held_score(ids["strong"], mark)
    with _client() as c:
        tab = _words(c.get(f"/opportunities/{ids['strong']}",
                           headers=_HX).text)
        row = unescape(c.get("/opportunities").text)
    assert "Waiting for your confirmation" in tab
    assert ("Nothing was sent." in tab) is claims
    assert "Confirm the online send to score it." in row
    assert ("Nothing was sent. Confirm the online send to score it." in row) is claims


@pytest.mark.parametrize("state", ["approval", "credit", "service", "service_gone"])
def test_a_role_with_no_score_drops_the_claim_after_a_send(state):
    from kestrel.web.fit import scoring_chip
    from kestrel.web.unscored import row_line

    assert "Nothing was sent." in scoring_chip(state)["tip"] + row_line(state)
    after = scoring_chip(state, maybe_sent=True)["tip"], row_line(state, maybe_sent=True)
    assert all(text and "othing was sent" not in text for text in after)


async def test_a_request_after_the_task_ended_is_not_the_tasks(sm):
    """A drain that ends on a failed task hands the same context to the next step."""
    queue = TaskQueue(sm)
    tid = await queue.enqueue("follow_up", {})
    await queue.lease("w", types=["follow_up"])
    assert await queue.fail(tid, "no answer", worker_id="w") == "pending"
    await _external_send(sm)
    assert (await queue.get(tid)).payload[MARK] is False


# ----------------------------------------------------- a request that left and got no answer
@pytest.mark.parametrize("how", sorted(NO_ANSWER))
@pytest.mark.parametrize("kind", KINDS)
def test_a_request_with_no_answer_is_never_sent_again(ids, wire, kind, how):
    """A timeout or a dropped connection after the send: the queue's own retry must not send it
    a second time under the same yes. A story build sends each of its groups once."""
    wire.how = how

    async def go():
        await _queue(kind, ids["strong"])
        await _drain(kind)
        first = len(wire)
        await _due_now()
        await _drain(kind)
        return first

    first = asyncio.run(go())
    assert first >= 1 and len(wire) == first
    assert _mark().cut_off(asyncio.run(_newest(kind)))
    with _client() as c:
        page = _page(c, kind, ids["strong"]).split("Facts used for this draft")[0]
    assert STOPPED_WORDS[kind] in page
    assert "othing was sent" not in page and "closed or crashed" not in page


@pytest.mark.parametrize("how", ["answer", "busy"])
@pytest.mark.parametrize("kind", [k for k in KINDS if k != "build_stories"])
def test_an_answered_error_is_tried_again_by_every_kind(ids, wire, kind, how):
    wire.how = how

    async def go():
        await _queue(kind, ids["strong"])
        await _drain(kind)
        first = len(wire), (await _newest(kind)).status
        await _due_now()
        await _drain(kind)
        return first

    assert asyncio.run(go()) == (1, "pending")
    assert len(wire) == 2


async def _unanswered_send(sm) -> None:
    async def lost():
        raise httpx.ReadTimeout("invented")

    with pytest.raises(httpx.ReadTimeout):
        await _external_send(sm, during=lost)


ENDS = {
    "fail": lambda q, tid: q.fail(tid, "invented", worker_id="w"),
    "defer": lambda q, tid: q.defer(tid, "invented", worker_id="w", reason=REASON_CREDIT),
    "give_back": lambda q, tid: q.give_back(tid, {}, worker_id="w"),
    "complete": lambda q, tid: q.complete(tid, worker_id="w"),
}


@pytest.mark.parametrize(("kind", "closed"), [("build_stories", True), ("t2", False)])
@pytest.mark.parametrize("end", sorted(ENDS))
async def test_however_the_run_ends_an_unanswered_send_closes_the_task(sm, end, kind, closed):
    """One rule for every way a run hands its task back. Scoring keeps its run's approval."""
    queue = TaskQueue(sm)
    tid = await queue.enqueue(kind, {"opportunity_id": 1})
    await queue.lease("w", types=[kind])
    await _unanswered_send(sm)
    await ENDS[end](queue, tid)
    task = await queue.get(tid)
    assert _mark().cut_off(task) is closed
    assert (task.status == "dead") is closed


async def test_a_door_check_that_could_not_read_the_database_sent_nothing(sm, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from kestrel.llm import seal

    async def locked(*_a, **_k):
        raise OperationalError("invented", {}, Exception("database is locked"))

    queue = TaskQueue(sm)
    tid = await queue.enqueue("follow_up", {})
    await queue.lease("w", types=["follow_up"])
    monkeypatch.setattr(seal, "check_at_the_door", locked)
    with pytest.raises(OperationalError):
        await _external_send(sm)
    assert await queue.fail(tid, "invented", worker_id="w") == "pending"
    assert (await queue.get(tid)).payload[MARK] is False


# ----------------------------------------------------------- a run that ends its own row
@pytest.mark.parametrize("kind", ["org_research", "org_contacts", "follow_up"])
def test_a_drain_that_stops_leaves_no_task_behind_in_its_context(ids, wire, monkeypatch, kind):
    """These runs write their own last status. A later send in the context is not theirs."""
    _step_names_the_service()
    asyncio.run(_queue(kind, ids["strong"]))
    _hold_the_send(kind, monkeypatch)
    real, leased = TaskQueue.lease, []

    async def once(self, *a, **k):
        if leased:
            return None  # the drain stops here, before a lease could clear the context
        leased.append(await real(self, *a, **k))
        return leased[0]

    monkeypatch.setattr(TaskQueue, "lease", once)

    async def go():
        await _drain(kind)
        return _mark().LEASED.get()

    assert asyncio.run(go()) is None
    assert leased[0] is not None and asyncio.run(_newest(kind)).status in ("held", "done")


async def test_a_canceled_check_and_a_finished_letter_leave_no_task_behind(sm, monkeypatch):
    from kestrel.bench import check
    from kestrel.docs import letter_task
    from kestrel.pipeline import worker

    real = TaskQueue.lease

    async def ready(*_a, **_k):
        return True

    async def canceled(*_a, **_k):
        return check.RunOutcome("cancelled")

    async def drawn(_task):
        return {"ok": True, "render_id": None}

    async def allowed(_task):
        return None

    async def once(self, *a, **k):
        monkeypatch.setattr(TaskQueue, "lease", none_left)
        return await real(self, *a, **k)

    async def none_left(self, *_a, **_k):
        return None

    queue = TaskQueue(sm)
    async with sm() as s:
        settings = await load_settings_with_db(s)
    await queue.enqueue("bench", {})
    monkeypatch.setattr(check, "run_check", canceled)
    monkeypatch.setattr(worker, "ollama_answering", ready)
    monkeypatch.setattr(check, "_needs_ollama", lambda *_a: False)
    monkeypatch.setattr(TaskQueue, "lease", once)
    await check.drain_checks(sm, settings, make_client=LLMClient, installed=lambda _s: [])
    assert _mark().LEASED.get() is None
    await queue.enqueue("letter_draft", {"opportunity_id": 1})
    monkeypatch.setattr(TaskQueue, "lease", once)
    assert await letter_task.drain(sm, drawn, allowed) == 1
    assert _mark().LEASED.get() is None


def test_a_story_build_keeps_what_it_saved_before_a_group_got_no_answer(ids, wire, monkeypatch):
    saved = json.dumps({
        "title": "Invented event", "situation": "s", "task": "t", "action": "a", "result": "r",
        "reflection": "x", "themes": [], "uncertain_details": [],
        "spoken_seconds_estimate": 60, "source_sketch_ids": []})
    real = httpx.AsyncHTTPTransport.handle_async_request

    async def first_answers(self, request):
        if request.url.host in ("localhost", "127.0.0.1") or wire:
            return await real(self, request)
        await request.aread()
        wire.append(str(request.url))
        return httpx.Response(200, json={"choices": [
            {"message": {"content": saved}, "finish_reason": "stop"}]}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", first_answers)
    wire.how = "timeout"

    async def go():
        await _queue("build_stories", ids["strong"])
        await _drain("build_stories")
        first = len(wire)
        await _due_now()
        await _drain("build_stories")
        async with get_sessionmaker()() as s:
            kept = (await s.execute(select(func.count()).select_from(Story).where(
                Story.title == "Invented event"))).scalar_one()
        return first, kept

    first, kept = asyncio.run(go())
    assert first > 1 and len(wire) == first
    assert kept == 1
    assert _mark().cut_off(asyncio.run(_newest("build_stories")))
