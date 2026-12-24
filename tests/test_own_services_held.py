"""Work that waits for a service of your own (issue 321, review round 2): nothing is sent to a
service the person has not accepted for that exact address, and work that has to wait for that
approval is never lost, spends no try, and says so. Invented names, addresses and keys."""

from __future__ import annotations

import asyncio
import json
from html import unescape

import httpx
import pytest
import respx
from sqlalchemy import select, update

from kestrel.config import load_settings
from kestrel.db.models import Opportunity, Quarantine, Setting, Task
from kestrel.llm import consent
from kestrel.llm import providers as prov
from kestrel.llm.client import ExternalBackendError, LLMClient
from kestrel.pipeline.tier1 import handle_t1
from kestrel.pipeline.tier2 import handle_t2
from kestrel.pipeline.worker import TierStats, Worker
from kestrel.queue.queue import TaskQueue, release_holds
from kestrel.services import other_service as svc
from tests.pipeline_fakes import _p1, _p2c
from tests.test_disclosure_names_what_is_sent_363 import (  # noqa: F401 - _profile is a fixture
    _profile,
    _reply,
    _seed,
    _write_consent,
)
from tests.test_disclosure_names_what_is_sent_363 import _settings as _on_a_shipped_provider

URL, KEY = "https://old-models.example/v1", "private-test-key-123456789"
ACK = "2026-12-01T00:00:00+00:00"
STEPS = ("tier1", "tier2", "tier3", "docsel", "trigger")
NOT_SENT = f"Nothing was sent. {consent.SERVICE_NOT_ACCEPTED}"


def _old_install():
    """Address and key as the version before this one stored them: no acceptance entry."""
    prov.write_secret(svc.URL_ENV, URL)
    prov.write_secret(svc.KEY_ENV, KEY)


def _settings():
    """Online models on with a valid tick, and every step on the first service."""
    s = load_settings()
    s.confidential_mode = False
    for tier in STEPS:
        s.llm.tiers[tier].backend, s.llm.tiers[tier].model = "other", "custom-chat"
    hm = s.llm.hosted_mode
    hm.enabled, hm.acknowledged_at = True, ACK
    hm.acknowledged_terms = hm.disclosure_terms()
    return svc.apply(s)  # the backend as the stored step rows would have built it


async def _queued(sm) -> tuple[int, int, int, int]:
    """One Quick screen task (a retry: one earlier try failed) and one Full review task."""
    job, trig = await _seed(sm, "t0_pass")
    async with sm() as s:
        await s.execute(update(Opportunity).where(Opportunity.id == trig).values(stage="t1_pass"))
        await s.commit()
    q = TaskQueue(sm)
    t1 = await q.enqueue("t1", {"opportunity_id": job})
    t2 = await q.enqueue("t2", {"opportunity_id": trig})
    async with sm() as s:
        await s.execute(update(Task).where(Task.id == t1).values(
            attempts=1, last_error="request error: invented timeout"))
        await s.commit()
    return job, trig, t1, t2


async def _drain(sm, settings, kind, handler=None) -> int:
    """One pass of a new worker (as after a restart); the number of requests that went out."""
    handler = handler or (handle_t1 if kind == "t1" else handle_t2)
    reply = _p1(None) if kind == "t1" else _p2c(None)
    with respx.mock(assert_all_called=False) as router:
        route = router.post(URL + "/chat/completions").mock(return_value=_reply(reply))
        async with httpx.AsyncClient() as http:
            await Worker(sm, LLMClient(settings, http=http), settings).drain_tier(
                kind, 1, handler, TierStats())
        return route.call_count


async def _rows(sm):
    async with sm() as s:
        tasks = {t.id: t for t in (await s.execute(select(Task))).scalars()}
        stages = {o.id: o.stage for o in (await s.execute(select(Opportunity))).scalars()}
        quarantined = (await s.execute(select(Quarantine))).scalars().all()
    return tasks, stages, quarantined


# ----------------------------------------------------------------- the reviewer's case
@pytest.mark.usefixtures("_profile")
async def test_an_old_installs_queued_scoring_waits_for_connect_and_then_runs(sm):
    """An old install with address, key and a valid tick, a Quick screen and a Full review
    queued, then the upgrade: nothing is sent, no try is spent, both are held and say why, a
    restart in between loses nothing, and after Connect both run by themselves."""
    _old_install()
    st = _settings()
    await _write_consent(sm, st)
    job, trig, t1, t2 = await _queued(sm)

    for _restart in range(4):  # more passes than a task has tries
        for kind in ("t1", "t2"):
            assert await _drain(sm, st, kind) == 0, f"{kind} was sent to a held service"
    tasks, stages, quarantined = await _rows(sm)
    assert {tasks[t1].status, tasks[t2].status} == {"pending"}
    assert (tasks[t1].attempts, tasks[t2].attempts) == (1, 0)  # the earlier try, and none
    assert stages == {job: "t0_pass", trig: "t1_pass"} and quarantined == []
    for held in (tasks[t1], tasks[t2]):
        assert held.payload.get("deferred") and held.payload.get("defer_reason") == "service"
        assert held.last_error == f"held: {consent.SERVICE_NOT_ACCEPTED}"
    assert await release_holds(sm, st) == 0  # the per-cycle release keeps them held

    consent.accept_service(svc.KEY_ENV, URL)  # the person connects it on Models
    assert await release_holds(sm, _settings()) == 2
    assert await _drain(sm, _settings(), "t1") >= 1
    assert await _drain(sm, _settings(), "t2") >= 1
    tasks, _stages, quarantined = await _rows(sm)
    assert (tasks[t1].status, tasks[t2].status) == ("done", "done")
    # The job's own Full review, queued by its Quick screen just now, got the consulting reply
    # this test answers every Full review with; nothing else may be set aside.
    assert all(q.opportunity_id == job and q.tier == 2 for q in quarantined)


@pytest.mark.usefixtures("_profile")
async def test_work_for_a_removed_service_waits_for_another_model(sm):
    """A service removed (or moved) while its work is queued: the work is held, says the step
    needs another model, and goes on when one is chosen."""
    _old_install()
    consent.accept_service(svc.KEY_ENV, URL)
    st = _settings()  # the worker's settings, read before the remove
    await _write_consent(sm, st)
    _job, _trig, t1, t2 = await _queued(sm)
    assert svc.remove("other", st)["ok"]

    for kind in ("t1", "t2"):
        assert await _drain(sm, st, kind) == 0
        assert await _drain(sm, _settings(), kind) == 0  # and with the settings read after it
    tasks, _stages, quarantined = await _rows(sm)
    assert (tasks[t1].attempts, tasks[t2].attempts) == (1, 0) and quarantined == []
    for held in (tasks[t1], tasks[t2]):
        assert held.status == "pending" and held.payload.get("defer_reason") == "service"
        assert held.last_error == f"held: {consent.SERVICE_GONE}"
    assert await release_holds(sm, _settings()) == 0

    chosen = _on_a_shipped_provider()  # another model is chosen for the steps
    await _write_consent(sm, chosen)
    assert await release_holds(sm, chosen) == 2


@pytest.mark.usefixtures("_profile")
async def test_a_service_removed_while_its_work_runs_holds_that_work_without_a_try(sm):
    """The remove lands after the worker's check and before the request: the client refuses,
    nothing is sent, and the task is held like the rest, not failed toward Needs another try."""
    _old_install()
    consent.accept_service(svc.KEY_ENV, URL)
    st = _settings()
    await _write_consent(sm, st)
    _job, _trig, _t1, t2 = await _queued(sm)

    async def removed_meanwhile(sm_, client, settings, **kwargs):
        assert svc.remove("other", st)["ok"]
        await client.complete(tier="tier2", messages=[{"role": "user", "content": "test"}],
                              schema={"type": "object", "properties": {}})
        raise AssertionError("the client sent to a removed service")

    for _pass in range(4):
        assert await _drain(sm, st, "t2", removed_meanwhile) == 0
    tasks, _stages, quarantined = await _rows(sm)
    assert (tasks[t2].status, tasks[t2].attempts) == ("pending", 0) and quarantined == []
    assert tasks[t2].payload.get("defer_reason") == "service"
    assert tasks[t2].last_error == f"held: {consent.SERVICE_GONE}"


# ------------------------------------------------------------ every other queued kind
def test_one_owner_holds_confirmed_and_unconfirmed_work_alike():
    """`held_for_approval` and `held_for_consent` ask the service: work the person confirmed
    for this destination is held too (the client would refuse it), until it is connected."""
    _old_install()
    st = _settings()
    stamped = {consent.APPROVAL_KEY: consent.approval_for(st, ("tier1", "tier2"))}
    confirmed = {consent.CONSENT_KEY: "custom-chat",
                 consent.CONSENT_DEST_KEY: consent.destination_id(st, "tier2")}
    assert consent.step_held(st, ("tier1",)) == consent.SERVICE_NOT_ACCEPTED
    assert consent.held_for_approval(st, ("tier1",), None)
    assert consent.held_for_approval(st, ("tier1", "tier2"), stamped)
    assert consent.held_for_consent(st, "tier2", confirmed)
    consent.accept_service(svc.KEY_ENV, URL)
    assert consent.step_held(st, STEPS) is None
    assert not consent.held_for_approval(st, ("tier1",), None)
    assert not consent.held_for_approval(st, ("tier1", "tier2"), stamped)
    assert not consent.held_for_consent(st, "tier2", confirmed)


async def test_every_dialog_and_every_confirmed_kind_refuses_with_the_same_words(sm):
    """Scan now and Score again (approval_problem), every ask-first action (consent_problem:
    letters, stories, questions, titles), a suggested resume, a follow-up and company research
    answer with the service's own sentence while it is not connected, and pass once it is."""
    from kestrel.research import jobs
    from kestrel.services import follow_up, resume_suggest
    from kestrel.services import online_consent as oc

    _old_install()
    st = _settings()
    await _write_consent(sm, st)
    approval = consent.approval_for(st, ("tier1", "tier2"))
    form = {"confirmed": "1", consent.APPROVAL_KEY: json.dumps(approval)}
    research = {"destination": jobs.destination(st), jobs.CONFIRMED_ONLINE_KEY: True}
    suggest = {consent.APPROVAL_KEY: consent.approval_for(st, resume_suggest.TIERS)}

    async def answers():
        async with sm() as s:
            route = await oc.online_route(s, st, "tier2")
            ok = {"confirmed": "1", "model": route["model"], "dest": route["dest"]}
            return (
                await oc.approval_problem(s, st, ("tier1", "tier2"), form),
                oc.consent_problem(route, ok),
                await follow_up.send_problem(s, st),
                await jobs._approval_error(s, st, research),
                resume_suggest.hold_reason(st, suggest),
            )

    held = await answers()
    assert held[:4] == (NOT_SENT,) * 4
    assert consent.SERVICE_NOT_ACCEPTED in str(held[4])
    consent.accept_service(svc.KEY_ENV, URL)
    assert await answers() == (None,) * 5


@pytest.mark.parametrize("kind", ["build_stories", "interview_questions", "title_suggestions"])
async def test_a_queued_story_question_or_title_task_is_held_not_tried(sm, kind):
    """Queued and confirmed before the upgrade: the task is given back unstarted with the
    reason, no request goes out, no try is spent, and it runs after Connect."""
    from kestrel.interview.question_task import drain_interview_questions
    from kestrel.interview.story_task import drain_story_builds
    from kestrel.services.title_suggest import drain_title_suggestions

    drain = {"build_stories": drain_story_builds, "interview_questions": drain_interview_questions,
             "title_suggestions": drain_title_suggestions}[kind]
    _old_install()
    st = _settings()
    await _write_consent(sm, st)
    async with sm() as s:
        task = Task(type=kind, max_attempts=3, payload={
            consent.CONSENT_KEY: "custom-chat",
            consent.CONSENT_DEST_KEY: consent.destination_id(st, "tier2")})
        s.add(task)
        await s.commit()
        tid = task.id
    with respx.mock(assert_all_called=False) as router:
        route = router.post(URL + "/chat/completions").mock(return_value=_reply("{}"))
        async with httpx.AsyncClient() as http:
            for _pass in range(4):
                await drain(sm, LLMClient(st, http=http), st)
        assert route.call_count == 0
    async with sm() as s:
        held = await s.get(Task, tid)
    assert (held.status, held.attempts) == ("pending", 0)
    assert held.payload.get("defer_reason") == "service"
    assert held.last_error == f"held: {consent.SERVICE_NOT_ACCEPTED}"
    assert await release_holds(sm, st) == 0
    consent.accept_service(svc.KEY_ENV, URL)
    assert await release_holds(sm, st) == 1


async def test_a_model_check_on_a_held_service_is_held_before_any_request(sm):
    from kestrel.bench import check

    _old_install()
    st = _settings()
    await _write_consent(sm, st)
    pick = {"model": "custom-chat", "backend": "other"}
    approval = consent.approval_for(
        check._settings_for(st, "quick_screen", "custom-chat", "other"), ["tier1"])
    async with sm() as s:
        task = Task(type=check.TASK_TYPE, max_attempts=3, payload={
            "steps": ["quick_screen"], "models": {"quick_screen": [pick]},
            "online_approval": approval})
        s.add(task)
        await s.commit()

    async def never(*a, **k):
        raise AssertionError("a model check ran against a held service")

    outcome = await check.run_check(sm, task, st, never, set(), None)
    assert outcome.status == "held" and outcome.error == NOT_SENT


# ------------------------------------------------------------------- what the person sees
def _held_role(why: str) -> int:
    """A role whose Quick screen task the worker held for the service, in the app's database."""
    from kestrel.db.engine import get_sessionmaker

    async def go():
        sm = get_sessionmaker()
        job, _trig = await _seed(sm, "t0_pass")
        q = TaskQueue(sm)
        tid = await q.enqueue("t1", {"opportunity_id": job})
        task = await q.lease("held-test", types=["t1"], lease_seconds=60)
        assert task is not None and task.id == tid
        await q.defer(tid, f"held: {why}", worker_id="held-test", reason="service")
        return job

    return asyncio.run(go())


def _steps_on_the_first_service():
    """The rows an old Connect left: the tick and every scoring step on `other`."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services.setup_state import run_card_rows
    from tests.test_hosted_mode import _db_settings

    terms = _db_settings().llm.hosted_mode.disclosure_terms()

    async def go():
        async with get_sessionmaker()() as s:
            rows = {**consent.turn_on_rows(ACK, terms),
                    **run_card_rows("hosted", hosted_ready=True)}
            for tier in ("tier1", "tier2"):
                rows.update(consent.assign_step_rows(tier, "other", "custom-chat", online=True))
            for key, value in rows.items():
                await s.merge(Setting(key=key, value=value))
            await s.commit()

    asyncio.run(go())


@pytest.mark.parametrize(("why", "state", "label"), [
    (consent.SERVICE_NOT_ACCEPTED, "service", "Connect on Models"),
    (consent.SERVICE_GONE, "service_gone", "Open Models"),
])
def test_a_held_role_says_nothing_was_sent_and_links_to_models(why, state, label):
    """Pipeline, the role page and the Runs card read the same state: nothing was sent, what
    to do, and a link to Models. Never a blank Waiting, and never Could not reach the AI."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.web import unscored
    from kestrel.web.fit import scoring_chip
    from tests.test_settings_page import _client

    with _client():
        job = _held_role(why)

        async def read():
            async with get_sessionmaker()() as s:
                return (await unscored.unscored_rows(s), await unscored.role_state(s, job),
                        await unscored.summary(s))

        rows, role, card = asyncio.run(read())
    assert [r.scoring for r in rows if r.opp.id == job] == [state]
    words = f"Nothing was sent. {why}"
    action = {"label": label, "href": "/models"}
    assert scoring_chip(state)["tip"] == words and unscored.row_line(state) == words
    assert unscored.action_for(state, job) == action
    assert role["state"] == state and role["text"] == words and role["action"] == action
    group = next(x for x in card["reasons"] if x["key"] == state)
    assert (group["count"], group["tip"], group["action"], group["href"]) == (
        1, words, label, "/models")


def test_today_and_models_say_that_work_waits_for_the_service():
    """The held notice, on Today (the announcement slot) and on Models: it names the service,
    says nothing was sent and links to Models, and it goes once the service is connected."""
    from tests.test_settings_page import _client

    _old_install()
    words = f"Work for Other service is waiting. {NOT_SENT}"
    with _client() as c:
        _steps_on_the_first_service()
        today, models = unescape(c.get("/announcements").text), unescape(c.get("/models").text)
        assert words in today and 'href="/models"' in today
        assert "Connect on Models" in today and "Got it" not in today  # it stays until done
        assert words in models and 'data-testid="mo-service-held"' in models
        consent.accept_service(svc.KEY_ENV, URL)
        assert "is waiting" not in unescape(c.get("/announcements").text)
        assert "mo-service-held" not in c.get("/models").text


# --------------------------------------------------------------------- small, while there
def test_a_key_typed_for_a_service_without_its_address_is_refused():
    """/settings/hosted/key has no address field, so a typed key for a service of your own is
    refused there and the saved key stays as it was."""
    from tests.test_settings_page import _client

    _old_install()
    with _client() as c:
        r = c.post("/settings/hosted/key", data={"backend": "other", "api_key": "typed-key-000111"})
        assert "Enter or test this service's key in Settings > This computer" in unescape(
            r.text)
    assert prov.secret_value(svc.KEY_ENV) == KEY


def test_the_doctor_text_and_the_status_answer_name_a_service_never_its_id():
    from kestrel import doctor
    from tests.test_own_services import A_KEY, A_URL, _id, _post
    from tests.test_settings_page import _client

    with _client() as c:
        assert "saved" in _post(c).text
        sid = _id("Alpha")
        consent.accept_service(svc.key_env(sid), A_URL)
        st = load_settings()
        for tier in ("tier1", "tier2"):
            st.llm.tiers[tier].backend, st.llm.tiers[tier].model = sid, "custom-chat"
        st.llm.hosted_mode.enabled, st.llm.hosted_mode.acknowledged_at = True, ACK
        st.llm.hosted_mode.acknowledged_terms = st.llm.hosted_mode.disclosure_terms()
        rep = doctor.DoctorReport()
        doctor._check_hosted(rep, st)
        text = " ".join(f"{r.detail} {r.remediation}" for r in rep.results)
        assert "Alpha" in text and sid not in text
        st.llm.hosted_mode.enabled = False
        rep = doctor.DoctorReport()
        doctor._check_hosted(rep, st)
        text = " ".join(f"{r.detail} {r.remediation}" for r in rep.results)
        assert "Alpha" in text and sid not in text
        status = c.get("/api/status").text
        assert sid not in status and A_KEY not in status


def test_the_client_refusal_is_unchanged_for_a_send_outside_the_queue():
    """The owner check sits in front of queued work; a direct call is still refused."""
    _old_install()
    st = _settings()

    async def go():
        async with httpx.AsyncClient() as http:
            await LLMClient(st, http=http).complete(
                tier="tier1", messages=[{"role": "user", "content": "test"}],
                schema={"type": "object", "properties": {}})

    with respx.mock(assert_all_called=False) as router:
        sent = router.post(URL + "/chat/completions").mock(return_value=_reply("{}"))
        with pytest.raises(ExternalBackendError, match="nothing was sent"):
            asyncio.run(go())
        assert not sent.called


def test_every_ask_first_text_tells_two_services_on_one_host_apart():
    """The Deeper read dialog and the follow-up's confirmation name the service and its exact
    address, as every other text that asks before sending does (D-UI-32112)."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.services import follow_up
    from tests import role_seed
    from tests.test_own_services import _id, _post
    from tests.test_settings_page import _client

    ids = asyncio.run(role_seed.seed_async())
    services = {"One": "https://models.example:8001/team-one/v1",
                "Two": "https://models.example:9002/team-two/v1"}

    async def follow_up_provider(service_id):
        st = _settings()
        st.llm.tiers[follow_up.TIER].backend = service_id
        async with get_sessionmaker()() as s:
            for key, value in consent.assign_step_rows(
                "frontier", service_id, "custom-chat", online=True
            ).items():
                await s.merge(Setting(key=key, value=value))
            await s.commit()
            return (await follow_up.disclosure(s, svc.apply(st)))["provider"]

    with _client() as c:
        for name, url in services.items():
            _post(c, name=name, base_url=url, api_key=f"invented-key-{name}-123456")
        seen = {}
        for name in services:
            provider = asyncio.run(follow_up_provider(_id(name)))
            page = unescape(c.get(f"/opportunities/{ids['strong']}/role/deeper").text)
            where = page.split('data-testid="deeper-where">')[1].split("</p>")[0]
            seen[name] = (provider, where.split("<b>")[1].split("</b>")[0])
    assert seen == {n: (f"{n} ({u})", f"{n} ({u})") for n, u in services.items()}
