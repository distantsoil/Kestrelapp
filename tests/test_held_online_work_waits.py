"""Work the person confirmed for an online service is neither lost nor sent while online is off, on
hold or set to this computer (issue 321, D-UI-37609, D-UI-37610): it keeps its try and its
confirmation through every pass and sweep, and runs once. Invented names, addresses and keys."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import update

from kestrel.db.models import Org, Setting, Task
from kestrel.interview import question_task, stories, story_task
from kestrel.llm import consent
from kestrel.llm.client import LLMClient, OnlineSendHeld
from kestrel.queue.queue import release_holds
from kestrel.research import org_summary as osum
from kestrel.services import other_service as svc
from kestrel.services import title_suggest
from kestrel.services.setting_overrides import load_settings_with_db
from kestrel.services.setup_state import run_card_rows
from tests.clock_seed import ago
from tests.test_own_services_held import ACK, URL, _old_install
from tests.test_stories_no_lock import _db_file, _ProbingClient, _three_events

KINDS = ["build_stories", "interview_questions", "title_suggestions", osum.TASK_TYPE]


async def _write(sm, rows) -> None:
    async with sm() as s:
        for key, value in rows.items():
            await s.merge(Setting(key=key, value=value))
        await s.commit()


async def _now(sm):
    async with sm() as s:
        return await load_settings_with_db(s)


async def _on(sm, *, direct: bool):
    """Online on with a valid tick and Full review on the person's own service: through the
    online card, or (`direct`) with the step itself set to the service."""
    _old_install()
    consent.accept_service(svc.KEY_ENV, URL)
    terms = (await _now(sm)).llm.hosted_mode.disclosure_terms()
    rows = dict(consent.turn_on_rows(ACK, terms))
    if not direct:
        rows.update(run_card_rows("hosted", hosted_ready=True))
    for tier in ("tier1", "tier2"):
        rows.update(consent.assign_step_rows(tier, "other", "custom-chat", online=not direct))
    await _write(sm, rows)
    st = await _now(sm)
    assert st.llm.tiers["tier2"].backend == "other"
    return st


async def _stop(sm, how: str) -> None:
    if how == "switch":
        async with sm() as s:
            await consent.turn_off(s)
            await s.commit()
    elif how == "card":  # On this computer chosen
        await _write(sm, run_card_rows("local", hosted_ready=True))
    else:
        assert svc.remove("other", await _now(sm))["ok"]


async def _resume(sm, how: str) -> None:
    if how == "switch":
        await _write(sm, {consent.ENABLED_KEY: True})
    elif how == "card":
        await _write(sm, run_card_rows("hosted", hosted_ready=True))
    else:
        _old_install()
        consent.accept_service(svc.KEY_ENV, URL)


async def _queue(sm, st, kind: str, **changes) -> int:
    """`kind` as the person's confirmed click for `st`'s service queues it."""
    dest = consent.destination_id(st, "tier2")
    async with sm() as s:
        org = Org(name="Harbor Ledger", normalized_name="harbor ledger")
        s.add(org)
        await s.flush()
        task = Task(type=kind, max_attempts=3, payload={
            "org_id": org.id, "reason": "refresh", "automatic": False,
            osum.CONFIRMED_ONLINE_KEY: True, osum.CONFIRMED_MODEL_KEY: "custom-chat",
            osum.CONFIRMED_DEST_KEY: dest,
            consent.CONSENT_KEY: "custom-chat", consent.CONSENT_DEST_KEY: dest,
            consent.APPROVAL_KEY: {"tier2": [dest]}, **changes})
        s.add(task)
        await s.commit()
        return task.id


async def _task(sm, tid: int) -> Task:
    async with sm() as s:
        return await s.get(Task, tid)


async def _asks_again(sm, tid: int) -> bool:
    task = await _task(sm, tid)
    async with sm() as s:
        row = await s.get(Setting, osum._HOLD_KEY.format(org_id=task.payload["org_id"]))
    return task.status == "done" and row is not None


async def _sweep(sm):
    """The next cycle, over a minute later: the settings as stored now, and the release of holds."""
    old = ago(hours=2).isoformat()
    async with sm() as s:
        await s.execute(update(Task).values(updated_at=old))
        await s.commit()
    st = await _now(sm)
    await release_holds(sm, st)
    return st


@pytest.fixture(autouse=True)
def _engine_ready(monkeypatch):
    from kestrel.pipeline import worker

    async def ready(*args, **kwargs):
        return True

    monkeypatch.setattr(worker, "local_engine_ready", ready)


class _Work:
    """The kind's own work: it refuses as the client does while online is not in use, and
    otherwise finishes. `ran` names the backend of each finished run."""

    def __init__(self, monkeypatch, sm, kind: str, during=None) -> None:
        self.sm, self.kind, self.during, self.ran = sm, kind, during, []
        done = {
            "build_stories": (stories, "consolidate_stories", stories.ConsolidationResult()),
            "interview_questions": (question_task, "generate_question_set",
                                    question_task.GenerateOutcome("stored")),
            "title_suggestions": (title_suggest, "generate", title_suggest.Outcome("stored")),
            osum.TASK_TYPE: (osum, "summarize", osum.Outcome("ok")),
        }
        module, name, self.result = done[kind]
        monkeypatch.setattr(module, name, self.work)

    async def work(self, session, client, *args, **kwargs):
        backend = client.settings.llm.tiers["tier2"].backend
        if self.during is not None:
            during, self.during = self.during, None
            await during()
            raise RuntimeError("invented refusal")
        if backend == "other" and await consent.online_stopped_now(
                self.sm, client.settings, "tier2"):
            raise RuntimeError("invented refusal")
        self.ran.append(backend)
        return self.result

    async def drain(self, st, pages=None) -> None:
        async def none(session, org, settings):
            return []

        async with httpx.AsyncClient() as http:
            client = LLMClient(st, http=http)
            if self.kind == osum.TASK_TYPE:
                await osum.drain_org_summaries(self.sm, client, st, acquire=pages or none)
                return
            drains = {"build_stories": story_task.drain_story_builds,
                      "interview_questions": question_task.drain_interview_questions,
                      "title_suggestions": title_suggest.drain_title_suggestions}
            await drains[self.kind](self.sm, client, st)


async def _waits_then_runs_once(sm, work, tid: int, how: str, direct: bool) -> None:
    """Sweeps and passes while online is still stopped, then online again."""
    payload = (await _task(sm, tid)).payload
    if how != "removed" and not direct:
        # The online card is off, so the step is a model on this computer: it runs there.
        for _pass in range(2):
            await work.drain(await _sweep(sm))
        expected = ["local"]
    else:
        for _pass in range(3):
            await work.drain(await _sweep(sm))
            held = await _task(sm, tid)
            assert (held.status, held.attempts, held.retry_at) == ("pending", 0, None)
            assert held.payload["defer_reason"] == ("service" if how == "removed" else "approval")
            for key in (osum.CONFIRMED_DEST_KEY, consent.CONSENT_DEST_KEY, consent.APPROVAL_KEY):
                assert held.payload[key] == payload[key]
        assert work.ran == []
        expected = ["other"]
    await _resume(sm, how)
    for _pass in range(3):
        await work.drain(await _sweep(sm))
    assert work.ran == expected
    assert (await _task(sm, tid)).status == "done"
    assert not await _asks_again(sm, tid)


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("how", ["switch", "card", "removed"])
@pytest.mark.parametrize("kind", KINDS)
async def test_work_stopped_while_it_runs_waits_through_sweeps_and_runs_once(
    sm, monkeypatch, kind, how, direct
):
    st = await _on(sm, direct=direct)
    tid = await _queue(sm, st, kind)

    async def stopped():
        await _stop(sm, how)

    work = _Work(monkeypatch, sm, kind, stopped)
    await work.drain(st)
    held = await _task(sm, tid)
    assert (held.status, held.attempts, held.retry_at) == ("pending", 0, None)
    await _waits_then_runs_once(sm, work, tid, how, direct)


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("how", ["switch", "card", "removed"])
@pytest.mark.parametrize("kind", KINDS)
async def test_work_queued_before_online_stops_waits_and_runs_once(
    sm, monkeypatch, kind, how, direct
):
    st = await _on(sm, direct=direct)
    tid = await _queue(sm, st, kind)
    await _stop(sm, how)
    work = _Work(monkeypatch, sm, kind)
    await work.drain(st)  # a worker that still holds the settings from before
    await _waits_then_runs_once(sm, work, tid, how, direct)
    assert len(work.ran) == 1


# --------------------------------------------------------------------- the company summary
@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("how", ["switch", "card", "removed"])
async def test_a_summary_stopped_while_the_pages_are_read_waits_and_runs_once(
    sm, monkeypatch, how, direct
):
    st = await _on(sm, direct=direct)
    tid = await _queue(sm, st, osum.TASK_TYPE)
    work = _Work(monkeypatch, sm, osum.TASK_TYPE)

    async def pages(session, org, settings):
        await _stop(sm, how)
        return []

    await work.drain(st, pages)
    held = await _task(sm, tid)
    assert (held.status, held.attempts, work.ran) == ("pending", 0, [])
    await _waits_then_runs_once(sm, work, tid, how, direct)


async def test_a_confirmed_summary_waits_for_a_worker_that_started_before_online_was_on(
    sm, monkeypatch
):
    """Online is back on and the cycle under way still holds the settings from before."""
    st = await _on(sm, direct=False)
    tid = await _queue(sm, st, osum.TASK_TYPE)
    await _stop(sm, "switch")
    before = await _now(sm)
    await _resume(sm, "switch")
    work = _Work(monkeypatch, sm, osum.TASK_TYPE)
    await work.drain(before)
    held = await _task(sm, tid)
    assert (held.status, held.attempts, work.ran) == ("pending", 0, [])
    await work.drain(await _sweep(sm))
    assert work.ran == ["other"] and (await _task(sm, tid)).status == "done"


OTHER_DEST = "other|https://elsewhere.example/v1|custom-chat"


@pytest.mark.parametrize("off_first", [False, True])
@pytest.mark.parametrize("payload", [
    {osum.CONFIRMED_ONLINE_KEY: False, osum.CONFIRMED_MODEL_KEY: None,
     osum.CONFIRMED_DEST_KEY: None, consent.APPROVAL_KEY: {}},
    {osum.CONFIRMED_DEST_KEY: OTHER_DEST, consent.APPROVAL_KEY: {"tier2": [OTHER_DEST]}},
    {consent.APPROVAL_KEY: {"tier2": [OTHER_DEST]}},
], ids=["never-confirmed", "another-address", "approval-for-another-address"])
async def test_a_summary_not_confirmed_for_this_service_is_never_sent_and_asks_again(
    sm, monkeypatch, payload, off_first
):
    st = await _on(sm, direct=True)
    tid = await _queue(sm, st, osum.TASK_TYPE, **payload)
    work = _Work(monkeypatch, sm, osum.TASK_TYPE)
    if off_first:
        await _stop(sm, "switch")
        await work.drain(await _sweep(sm))
        await _resume(sm, "switch")
    for _pass in range(2):
        await work.drain(await _sweep(sm))
    assert work.ran == [] and await _asks_again(sm, tid)


async def test_a_summary_whose_model_changes_while_the_pages_are_read_still_asks_again(
    sm, monkeypatch
):
    st = await _on(sm, direct=True)
    tid = await _queue(sm, st, osum.TASK_TYPE)
    work = _Work(monkeypatch, sm, osum.TASK_TYPE)

    async def pages(session, org, settings):
        await _write(sm, consent.assign_step_rows("tier2", "other", "second-chat", online=False))
        return []

    await work.drain(st, pages)
    assert work.ran == [] and await _asks_again(sm, tid)


@pytest.mark.parametrize("how", ["switch", "card"])
async def test_a_confirmed_summary_is_not_asked_again_when_online_returns_during_the_read(
    sm, monkeypatch, how
):
    """Confirmed for the service, then online was stopped, so the pass began on this computer.
    Online comes back while the pages are read: the confirmation names exactly where the
    summary goes now, so it is sent there once and the card does not ask again (D-UI-39201)."""
    st = await _on(sm, direct=False)
    tid = await _queue(sm, st, osum.TASK_TYPE)
    await _stop(sm, how)
    work = _Work(monkeypatch, sm, osum.TASK_TYPE)

    async def pages(session, org, settings):
        await _resume(sm, how)
        return []

    await work.drain(await _sweep(sm), pages)
    for _pass in range(2):
        await work.drain(await _sweep(sm))
    assert not await _asks_again(sm, tid)
    assert work.ran == ["other"]
    assert (await _task(sm, tid)).status == "done"


async def test_the_company_card_says_online_is_off_while_a_confirmed_summary_waits(sm):
    from kestrel.web.pages import orgs

    st = await _on(sm, direct=True)
    tid = await _queue(sm, st, osum.TASK_TYPE)
    org_id = (await _task(sm, tid)).payload["org_id"]
    async with sm() as s:
        ctx = await orgs._summary_ctx(s, await s.get(Org, org_id))
    assert ctx["notice"] is None and ctx["sm"]["live"] is True
    await _stop(sm, "switch")
    async with sm() as s:
        ctx = await orgs._summary_ctx(s, await s.get(Org, org_id))
    # A first request may already have gone out, so the card never says nothing was sent.
    assert ctx["notice"] == "On hold. Online models are off."
    assert ctx["sm"]["live"] is False  # not "writing", and no poll every four seconds


async def test_the_company_card_asks_again_without_saying_nothing_was_sent(sm, monkeypatch):
    """A summary confirmed for one model waits to be confirmed for another. A request may have
    gone under the first confirmation (a send cut off by a quit), so the card asks again and
    does not say nothing was sent (D-UI-39208)."""
    from kestrel.web.pages import orgs

    st = await _on(sm, direct=True)
    tid = await _queue(sm, st, osum.TASK_TYPE)
    await _write(sm, consent.assign_step_rows("tier2", "other", "another-chat", online=False))
    work = _Work(monkeypatch, sm, osum.TASK_TYPE)
    await work.drain(await _sweep(sm))
    assert work.ran == [] and await _asks_again(sm, tid)
    org_id = (await _task(sm, tid)).payload["org_id"]
    async with sm() as s:
        ctx = await orgs._summary_ctx(s, await s.get(Org, org_id))
    assert ctx["notice"] == (
        "This summary now runs on an online model. Refresh again to confirm the online send.")


# ----------------------------------------------------------------- story groups that failed
@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("how", ["switch", "card", "removed"])
async def test_a_group_that_failed_before_the_stop_is_not_sent_again_after_it(
    sm, monkeypatch, how, raises
):
    """Omega's reply cannot be used, then online stops and sigma is refused: after the hold only
    the group that was refused is sent."""
    await _write(sm, {"confidential_mode": False})
    await _three_events(sm, order=("omega", "sigma"))
    st = await _on(sm, direct=True)
    tid = await _queue(sm, st, "build_stories")
    sent: list[str] = []

    class _Client(_ProbingClient):
        async def complete(self, **kw):
            if consent.step_held(st, ("tier2",)) or await consent.online_stopped_now(
                    sm, st, "tier2"):
                raise OnlineSendHeld("invented refusal")
            text = next(m["content"] for m in kw["messages"] if m["role"] == "user").lower()
            sent.append("omega" if "omega" in text else "sigma")
            return await super().complete(**kw)

    def client(settings, **kw):
        out = _Client(_db_file(sm), **kw)
        out.settings = settings
        return out

    real_merge, stops = stories._merge_cluster, [how]

    async def merge(session, model, spec, sketches, *args):
        if stops and any("sigma" in s.text().lower() for s in sketches):
            await _stop(sm, stops.pop())
            if raises:
                raise RuntimeError("invented refusal")
        return await real_merge(session, model, spec, sketches, *args)

    monkeypatch.setattr(stories, "_merge_cluster", merge)
    assert await story_task.drain_story_builds(sm, client(st, fail_on="omega"), st) == 0
    held = await _task(sm, tid)
    assert (held.status, held.attempts) == ("pending", 0)
    assert held.payload["defer_reason"] == ("service" if how == "removed" else "approval")
    assert set(sent) == {"omega"} and len(held.payload[story_task._SKIP_KEY]) == 1
    sent.clear()
    await _resume(sm, how)
    st = await _sweep(sm)
    assert await story_task.drain_story_builds(sm, client(st), st) == 1
    assert sent == ["sigma"]
    async with sm() as s:
        assert (await story_task.last_build(s))["created"] == 1
