"""The installed Claude client receives work only through the sealed inference doorway."""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import update

from kestrel.config import HostedMode, TierConfig, apply_mode, get_settings
from kestrel.db import send_mark
from kestrel.db.models import Task
from kestrel.errors import MODEL_ONLINE_ERROR
from kestrel.llm import claude_cli, claude_plan, consent, egress
from kestrel.llm.client import ClaudePlanLimit, LLMClient, ModelDeclined, OnlineSendHeld, in_flight
from kestrel.llm.guard import run_guarded
from kestrel.llm.seal import SealRefused
from kestrel.pipeline._shared import SendPlan
from kestrel.queue import TaskQueue
from tests.approval_helper import approved_call
from tests.test_claude_cli import _api_rejection

ACCOUNT = "a" * 24
MODEL = "sonnet"
MESSAGES = [{"role": "user", "content": "Review the invented opening."}]


class Verdict(BaseModel):
    eligible: bool


class Mark:
    def __init__(self):
        self.calls = []
        self.unanswered = False

    async def sending(self):
        self.calls.append("sending")
        return True

    async def not_sent(self):
        self.calls.append("not_sent")


@pytest.fixture
def plan(monkeypatch):
    state = {"account": ACCOUNT, "held": False, "verified": [], "sent": [], "failure": None}
    monkeypatch.setattr(claude_plan, "connected", lambda account: state["account"] == account)
    monkeypatch.setattr(claude_plan, "plan_hold",
                        lambda account, *, read_only=False: account == ACCOUNT and state["held"])

    def mark_limit(account):
        state["held"] = account == ACCOUNT

    monkeypatch.setattr(claude_plan, "mark_limit", mark_limit)

    async def cli_complete(account, model, messages, schema, timeout_s, before_send):
        state["verified"].append(account)
        if state["failure"] == "unavailable":
            raise claude_cli.ClaudeUnavailable("invented local error")
        if state["failure"] == "disconnected":
            state["account"] = None
        if state["failure"] == "limited_late":
            state["held"] = True
        if after_verify := state.get("after_verify"):
            after_verify()
        await before_send()
        state["sent"].append((account, model, list(messages), schema, timeout_s))
        if state["failure"] == "limited":
            raise claude_cli.ClaudeLimit("invented quota error")
        if state["failure"] == "failed":
            raise claude_cli.ClaudeFailed("invented provider details")
        if state["failure"] == "temporary":
            return claude_cli._result(json.dumps(_api_rejection()).encode(), 1)
        if state["failure"] == "repair-temporary":
            if len(state["sent"]) == 1:
                return '{"incorrect":true}', 9, 4
            return claude_cli._result(json.dumps(_api_rejection()).encode(), 1)
        return '{"eligible":true}', 9, 4

    async def forbid_http(_client, _request):
        pytest.fail("A Claude plan call reached HTTP")

    monkeypatch.setattr(claude_cli, "complete", cli_complete)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid_http)
    return state


@pytest.fixture
def mark():
    trace = Mark()
    token = send_mark.LEASED.set(trace)
    try:
        yield trace
    finally:
        send_mark.LEASED.reset(token)


def _settings():
    settings = get_settings().model_copy(deep=True)
    name = claude_plan.backend_name(ACCOUNT)
    settings.llm.backends[name] = claude_plan.backend(ACCOUNT)
    for tier in ("tier1", "tier2"):
        settings.llm.hosted_tiers[tier] = TierConfig(backend=name, model=MODEL)
    settings.llm.hosted_mode = HostedMode(
        enabled=True,
        acknowledged_at="2026-10-01T00:00:00+00:00",
        acknowledged_terms=HostedMode().disclosure_terms(),
    )
    return apply_mode(settings, "hosted")


def _sealed():
    messages, seal = SendPlan(external=True).seal(MESSAGES)
    return seal.cover(messages)


@pytest.mark.asyncio
async def test_claude_plan_returns_usage_for_exact_sealed_prompt(plan, mark):
    schema = {"type": "object", "properties": {"eligible": {"type": "boolean"}}}
    response = await LLMClient(_settings()).complete(tier="tier1", messages=_sealed(),
                                                    schema=schema, timeout=7)
    assert plan["sent"] == [(ACCOUNT, MODEL, MESSAGES, schema, 7)]
    assert (response.content, response.prompt_tokens, response.completion_tokens) == (
        '{"eligible":true}', 9, 4,
    )
    assert response.request_body == {"messages": MESSAGES, "model": MODEL}
    assert mark.calls == ["sending"]


@pytest.mark.parametrize("reason", ["paused", "snapshot_off", "unsealed", "tampered", "privacy",
                                    "changed_model", "disconnected", "unavailable", "limited_late"])
@pytest.mark.asyncio
async def test_claude_plan_refuses_before_prompt_and_unmarks_its_lease(plan, mark, monkeypatch,
                                                                      reason):
    messages = _sealed()
    settings = _settings()
    failure = OnlineSendHeld
    if reason == "paused":
        async def paused(_settings):
            return consent.Decision(False, "off", "Paused in the test.")

        monkeypatch.setattr(consent, "inference_now", paused)
    elif reason == "snapshot_off":
        settings.llm.hosted_mode.enabled = False
    elif reason == "unsealed":
        messages = MESSAGES.copy()
    elif reason == "tampered":
        messages.append({"role": "user", "content": "New unapproved work."})
        failure = SealRefused
    elif reason == "privacy":
        messages, seal = SendPlan(external=True).seal(MESSAGES)
        messages = replace(seal, again=lambda: "Privacy changed in the test.").cover(messages)
        failure = SealRefused
    elif reason == "changed_model":
        settings.llm.tiers["tier1"].model = "opus"
    else:
        plan["failure"] = reason
        if reason == "limited_late":
            failure = ClaudePlanLimit
    with pytest.raises(failure):
        await LLMClient(settings).complete(tier="tier1", messages=messages)
    assert plan["sent"] == []
    late = reason in ("paused", "tampered", "privacy", "disconnected", "limited_late")
    assert mark.calls == (["sending", "not_sent"] if late else [])
    assert plan["verified"] == ([ACCOUNT] if late or reason == "unavailable" else [])
    assert mark.unanswered is False


@pytest.mark.asyncio
async def test_claude_plan_deeper_read_needs_its_matching_reservation(plan, mark):
    settings = _settings()
    settings.llm.hosted_mode.enabled = False
    settings.llm.tiers["frontier"] = TierConfig(
        backend=claude_plan.backend_name(ACCOUNT), model=MODEL,
    )
    client = LLMClient(settings)
    with pytest.raises(OnlineSendHeld):
        await client.complete(tier="frontier", messages=_sealed())
    args = approved_call(MESSAGES)
    await client.complete(tier="frontier", **args)
    assert plan["sent"] == [(ACCOUNT, MODEL, MESSAGES, None, 180.0)]
    assert mark.calls == ["sending"]


@pytest.mark.parametrize("failure,error", [("failed", ModelDeclined), ("limited", ClaudePlanLimit)])
@pytest.mark.asyncio
async def test_claude_plan_terminal_errors_are_safe_and_do_not_repeat(plan, mark, failure, error):
    plan["failure"] = failure
    client = LLMClient(_settings())
    with pytest.raises(error) as caught:
        await client.complete(tier="tier1", messages=_sealed())
    assert "invented" not in str(caught.value)
    assert mark.unanswered is True
    second_sent = None
    if failure == "limited":
        with pytest.raises(ClaudePlanLimit) as held:
            await client.complete(tier="tier1", messages=_sealed())
        second_sent = held.value.sent
    assert second_sent is (False if failure == "limited" else None)
    assert len(plan["sent"]) == 1


@pytest.mark.asyncio
async def test_claude_plan_is_ineligible_for_http_and_embeddings(plan):
    settings = _settings()
    step = settings.llm.tiers["tier1"]
    backend = settings.llm.backends[step.backend]
    settings.llm.tiers["embed"] = step
    async with httpx.AsyncClient() as client:
        with pytest.raises(egress.NoPurpose):
            await egress.send(client, "https://example.invalid/v1/messages", purpose="inference",
                              backend=backend)
    with pytest.raises(RuntimeError, match="embeddings have no online path"):
        await LLMClient(settings).embed(["invented data"])
    assert plan["verified"] == []


@pytest.mark.parametrize("changed", ["consent", "account", "model", "unchanged"])
@pytest.mark.asyncio
async def test_claude_retry_backoff_preserves_send_mark_and_rechecks_approval(sm, plan, monkeypatch,
                                                                              changed):
    queue = TaskQueue(sm)
    task_id = await queue.enqueue("t1", {"opportunity_id": 1})
    await queue.lease("worker", types=["t1"])
    settings = _settings()
    client = LLMClient(settings)
    plan["failure"] = "temporary"
    first = await run_guarded(client, tier="tier1", messages=_sealed(), model_cls=Verdict)
    assert (first.ok, first.quarantined, first.egressed) == (False, False, True)
    assert first.error == f"request error: {MODEL_ONLINE_ERROR}"
    assert len(plan["sent"]) == 1
    sending = await queue.get(task_id)
    assert sending.payload[send_mark.KEY] is True
    assert send_mark.LEASED.get().unanswered is False
    assert await queue.fail(task_id, first.error, worker_id="worker", retry=True) == "pending"
    pending = await queue.get(task_id)
    assert (pending.attempts, pending.payload[send_mark.KEY], bool(pending.retry_at)) == (
        1, send_mark.ENDED, True,
    )
    assert await queue.lease("worker", types=["t1"]) is None

    # Make the backoff due without changing wall time or reusing the previous lease.
    async with sm() as session:
        await session.execute(update(Task).where(Task.id == task_id).values(retry_at=None))
        await session.commit()
    next_task = await queue.lease("worker", types=["t1"])
    assert (next_task.id, next_task.attempts) == (task_id, 2)

    plan["failure"] = None
    if changed == "consent":
        async def paused(_settings):
            return consent.Decision(False, "switched_off", "Paused in the test.")

        monkeypatch.setattr(consent, "inference_now", paused)
    elif changed == "account":
        plan["failure"] = "disconnected"
    elif changed == "model":
        def replace_model():
            settings.llm.tiers["tier1"].model = "opus"

        plan["after_verify"] = replace_model
    second = await run_guarded(client, tier="tier1", messages=_sealed(), model_cls=Verdict)
    assert (second.ok, second.egressed, len(plan["sent"])) == (
        (True, True, 2) if changed == "unchanged" else (False, False, 1)
    )
    assert (in_flight(MODEL), in_flight("opus")) == (0, 0)


@pytest.mark.parametrize("case", ["deeper-read", "repair"])
@pytest.mark.asyncio
async def test_claude_temporary_reply_never_replays_deeper_read_or_completed_first_attempt(
    plan, mark, case,
):
    settings = _settings()
    if case == "deeper-read":
        settings.llm.hosted_mode.enabled = False
        settings.llm.tiers["frontier"] = TierConfig(
            backend=claude_plan.backend_name(ACCOUNT), model=MODEL,
        )
        plan["failure"] = "temporary"
        result = await run_guarded(LLMClient(settings), tier="frontier", model_cls=Verdict,
                                   **approved_call(MESSAGES))
    else:
        plan["failure"] = "repair-temporary"
        messages, seal = SendPlan(external=True).seal(MESSAGES)
        result = await run_guarded(LLMClient(settings), tier="tier1", model_cls=Verdict,
                                   messages=messages, seal=seal)
    assert (result.ok, result.quarantined, result.egressed) == (False, True, True)
    assert "completed response" in result.error
    assert len(plan["sent"]) == (1 if case == "deeper-read" else 2)
    assert mark.unanswered is False
