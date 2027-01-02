"""ChatGPT plan catalog and inference use account-bound consent and synthetic HTTP only."""

from __future__ import annotations

import asyncio
import json
import sys
from types import ModuleType, SimpleNamespace

import httpx
import pytest
import respx
from pydantic import BaseModel, ValidationError

from kestrel.config import BackendConfig, HostedMode, TierConfig, apply_mode, get_settings
from kestrel.db import send_mark
from kestrel.errors import MODEL_BUSY, MODEL_ONLINE_ERROR
from kestrel.llm import chatgpt_plan, consent, credit, providers
from kestrel.llm.client import LLMClient, OnlineSendHeld, tier_credit_hold
from kestrel.llm.guard import run_guarded
from kestrel.llm.seal import SealRefused
from kestrel.pipeline._shared import SendPlan
from kestrel.queue import TaskQueue
from tests.approval_helper import approved_call

API = "https://api.openai.com/v1"
ACCOUNT = "a" * 24
OTHER_ACCOUNT = "b" * 24
NAME = "chatgpt_" + ACCOUNT
MODEL = "fixture-text-model"
TOKEN = "invented-token"
MESSAGES = [
    {"role": "system", "content": "Follow the synthetic instruction."},
    {"role": "user", "content": "Rate the made-up example."},
]
BASE = {
    "provider": "chatgpt", "protocol": "responses", "base_url": API,
    "external": True, "chatgpt_account_id": ACCOUNT,
}


class Verdict(BaseModel):
    eligible: bool


class FakePlanError(RuntimeError):
    pass


@pytest.fixture
# Keep the auth fixture in this test synthetic even when the real module is loaded elsewhere.
def signed_in(monkeypatch):
    import kestrel.llm

    auth = ModuleType("kestrel.llm.chatgpt_auth")
    state = {"account": ACCOUNT, "token": TOKEN, "lookups": [], "invalidations": [],
             "invalidation_write_failed": False}
    auth.PlanError = FakePlanError
    auth.connected = lambda account: state["account"] == account

    async def access_token(account):
        state["lookups"].append(account)
        if not auth.connected(account):
            raise FakePlanError("untrusted auth exception must stay private")
        return state["token"]

    auth.access_token = access_token

    async def invalidate_access(account, authorization):
        state["invalidations"].append((account, authorization))
        if (account, authorization) == (state["account"], f"Bearer {state['token']}"):
            # Auth hides the exact rejected session in this process even if its write fails.
            state["account"] = None
            if state["invalidation_write_failed"]:
                raise FakePlanError("invented local credential write failure")

    auth.invalidate_access = invalidate_access
    monkeypatch.setitem(sys.modules, auth.__name__, auth)
    monkeypatch.setattr(kestrel.llm, "chatgpt_auth", auth, raising=False)
    return state


def _settings():
    settings = get_settings().model_copy(deep=True)
    settings.llm.backends[NAME] = BackendConfig(**BASE)
    settings.llm.hosted_tiers.update(
        {tier: TierConfig(backend=NAME, model=MODEL) for tier in ("tier1", "tier2")}
    )
    settings.llm.hosted_mode = HostedMode(
        enabled=True,
        acknowledged_at="2026-10-01T00:00:00+00:00",
        acknowledged_terms=HostedMode().disclosure_terms(),
    )
    return apply_mode(settings, "hosted")


def _sealed():
    messages, seal = SendPlan(external=True).seal(MESSAGES)
    return seal.cover(messages)


def _events(*events):
    payload = "\r\n\r\n".join(
        f"event: {event['type']}\r\ndata: {json.dumps(event)}" for event in events
    )
    return httpx.Response(200, content=payload + "\r\n\r\n",
                          headers={"content-type": "text/event-stream"})


def _complete(text='{"eligible":true}', *, part="output_text"):
    return {
        "type": "response.completed",
        "response": {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": part, "text": text}]}],
            "usage": {"input_tokens": 7, "output_tokens": 3},
        },
    }


@pytest.mark.parametrize("change", [
    {"base_url": "https://example.invalid/v1"},
    {"base_url": API + "/"},
    {"external": False},
    {"engine": "inprocess"},
    {"server_kind": "ollama"},
    {"protocol": "chat_completions"},
    {"extra_headers": {"Host": "example.invalid"}},
    {"api_key": "invented-api-secret"},
    {"api_key_env": "OPENAI_API_KEY"},
    {"chatgpt_account_id": ""},
    {"chatgpt_account_id": ACCOUNT + "\n"},
    {"chatgpt_account_id": "é" * 24},
    {"chatgpt_account_id": "a" * 2000},
    {"provider": "openai"},
])
def test_plan_config_rejects_unsafe_shape_and_hides_values(change):
    with pytest.raises(ValidationError, match="invalid ChatGPT plan backend") as caught:
        BackendConfig(**(BASE | change))
    assert "invented-api-secret" not in str(caught.value)


@pytest.mark.asyncio
@respx.mock
async def test_plan_inference_sends_only_supported_sealed_fields_and_compiled_schema(signed_in):
    route = respx.post(f"{API}/responses").mock(return_value=_events(
        {"type": "response.output_text.delta", "delta": "untrusted partial text"}, _complete(),
    ))
    schema = Verdict.model_json_schema()
    result = await LLMClient(_settings()).complete(
        tier="tier1", messages=_sealed(), schema=schema, temperature=0.1, max_tokens=23,
    )
    request = route.calls.last.request
    body = json.loads(request.content)
    assert set(body) == {"model", "input", "instructions", "text", "store", "stream"}
    assert body["input"] == MESSAGES[1:]
    assert body["instructions"].startswith(MESSAGES[0]["content"])
    assert body["model"] == MODEL
    assert body["store"] is False
    assert body["stream"] is True
    assert body["text"]["format"] == {
        "type": "json_schema", "name": "response", "strict": True,
        "schema": {"type": "object", "additionalProperties": False, "required": ["eligible"],
                   "properties": {"eligible": {"type": "boolean"}}},
    }
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert route.call_count == 1
    assert (result.content, result.prompt_tokens, result.completion_tokens) == (
        '{"eligible":true}', 7, 3,
    )


@pytest.mark.parametrize("problem", [
    "bad_name", "spoofed_provider", "local_mode", "changed_model", "unsafe_config",
    "tier3", "embed", "confirmed", "approval_off", "consent_changed",
])
@pytest.mark.asyncio
@respx.mock
async def test_plan_route_refuses_ineligible_destinations_and_stale_consent(
    signed_in, monkeypatch, problem,
):
    route = respx.post(f"{API}/responses").mock(return_value=_events(_complete()))
    embed = respx.post(f"{API}/embeddings").mock(return_value=httpx.Response(200, json={}))
    settings = _settings()
    tier = "tier1"
    args = {"messages": _sealed()}
    if problem == "bad_name":
        settings.llm.backends["alternate"] = settings.llm.backends[NAME]
        settings.llm.tiers[tier].backend = "alternate"
        settings.llm.hosted_tiers[tier].backend = "alternate"
    elif problem == "spoofed_provider":
        settings.llm.backends[NAME] = BackendConfig(base_url=API, protocol="responses")
    elif problem == "local_mode":
        settings.llm.mode = "local"
    elif problem == "changed_model":
        settings.llm.tiers[tier].model = "another-model"
    elif problem == "unsafe_config":
        settings.llm.backends[NAME].api_key = "invented-api-key"
    elif problem in ("tier3", "embed"):
        tier = "frontier" if problem == "tier3" else "embed"
        settings.llm.tiers[tier] = TierConfig(backend=NAME, model=MODEL)
        settings.llm.hosted_tiers[tier] = TierConfig(backend=NAME, model=MODEL)
    elif problem == "confirmed":
        args = approved_call(MESSAGES)
    elif problem == "approval_off":
        settings.llm.hosted_mode.enabled = False
    elif problem == "consent_changed":
        async def held(_settings):
            return consent.Decision(False, "off", "online paused in synthetic test")

        monkeypatch.setattr(consent, "inference_now", held)
    client = LLMClient(settings)
    if problem == "embed":
        with pytest.raises(RuntimeError, match="embeddings have no online path"):
            await client.embed(["invented embed text"])
    else:
        with pytest.raises(OnlineSendHeld):
            await client.complete(tier=tier, **args)
    assert (route.call_count, embed.call_count) == (0, 0)
    assert signed_in["lookups"] == ([ACCOUNT] if problem == "consent_changed" else [])


@pytest.mark.asyncio
@respx.mock
async def test_catalog_reads_explicitly_and_preserves_visible_server_order(signed_in):
    from kestrel.llm import chatgpt_plan

    route = respx.get(f"{API}/models").mock(return_value=httpx.Response(200, json={"models": [
        {"visibility": "list", "slug": "second-alphabetically", "display_name": "Second (Fast)"},
        {"visibility": "hidden", "slug": "unlisted", "display_name": "Hidden"},
        {"visibility": "list", "slug": "first", "display_name": "<noisy label>"},
        {"visibility": "list", "slug": "first", "display_name": "Duplicate"},
        {"visibility": "list", "slug": "bad\nslug", "display_name": "Bad"},
        {"visibility": "list", "slug": "x" * 129, "display_name": "Huge"},
        {"visibility": "list", "slug": "ñ", "display_name": "Unicode"},
    ]}))
    backend = chatgpt_plan.backend(ACCOUNT)
    assert providers.credential_present(backend, NAME)
    assert not providers.credential_present(backend, "chatgpt_" + OTHER_ACCOUNT)
    with pytest.raises(FakePlanError):
        await providers.list_models(backend, purpose="provider_read")
    assert route.call_count == 0
    assert list((await chatgpt_plan.list_models(ACCOUNT)).items()) == [
        ("second-alphabetically", "Second (Fast)"), ("first", "first"),
    ]
    request = route.calls.last.request
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.content == b""
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_stale_account_does_not_substitute_active_token(signed_in):
    signed_in["account"] = OTHER_ACCOUNT
    route = respx.post(f"{API}/responses").mock(return_value=_events(_complete()))
    with pytest.raises(OnlineSendHeld):
        await LLMClient(_settings()).complete(tier="tier1", messages=_sealed())
    assert (route.call_count, signed_in["lookups"]) == (0, [])


@pytest.mark.asyncio
@respx.mock
async def test_plan_refuses_messages_changed_after_they_were_sealed(signed_in):
    route = respx.post(f"{API}/responses").mock(return_value=_events(_complete()))
    messages = _sealed()
    messages.append({"role": "user", "content": "Invented text added after approval."})
    with pytest.raises(SealRefused):
        await LLMClient(_settings()).complete(tier="tier1", messages=messages)
    assert route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_plan_refuses_a_redirect_even_to_another_openai_endpoint(signed_in):
    origin = respx.post(f"{API}/responses").mock(return_value=httpx.Response(
        307, headers={"location": f"{API}/chat/completions"},
    ))
    redirected = respx.post(f"{API}/chat/completions").mock(return_value=_events(_complete()))
    with pytest.raises(RuntimeError, match="completed response"):
        await LLMClient(_settings()).complete(tier="tier1", messages=_sealed())
    assert (origin.call_count, redirected.call_count) == (1, 0)


@pytest.mark.asyncio
@respx.mock
async def test_plan_completed_json_uses_existing_schema_validation_and_repair(signed_in):
    route = respx.post(f"{API}/responses").mock(side_effect=[
        _events(_complete('{"invented":true}')), _events(_complete()),
    ])
    messages, seal = SendPlan(external=True).seal(MESSAGES)
    result = await run_guarded(
        LLMClient(_settings()), tier="tier1", messages=messages, seal=seal, model_cls=Verdict,
    )
    assert (result.ok, result.repaired, result.value) == (True, True, Verdict(eligible=True))
    assert route.call_count == 2


@pytest.mark.parametrize("token", ["", "ñ", "token\nnewline", "t" * 16385])
@pytest.mark.asyncio
@respx.mock
async def test_plan_refuses_malformed_credentials_before_http(signed_in, token):
    signed_in["token"] = token
    route = respx.post(f"{API}/responses").mock(return_value=_events(_complete()))
    with pytest.raises(OnlineSendHeld, match="Connect the selected ChatGPT account"):
        await LLMClient(_settings()).complete(tier="tier1", messages=_sealed())
    assert route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_plan_explicit_key_check_counts_catalog_without_generating(signed_in):
    from kestrel.llm import chatgpt_plan

    route = respx.get(f"{API}/models").mock(return_value=httpx.Response(200, json={"models": [
        {"visibility": "list", "slug": MODEL, "display_name": "Fixture model"},
    ]}))
    resp = respx.post(f"{API}/responses").mock(return_value=_events(_complete()))
    verified = await providers.verify_key(chatgpt_plan.backend(ACCOUNT), purpose="key_check")
    assert verified == providers.KeyStatus(True, "chatgpt", "ChatGPT connected; 1 models listed")
    assert (route.call_count, resp.call_count) == (1, 0)


@pytest.mark.parametrize("failure,reason", [
    ("closed_early", "completed response"),
    ("incomplete", "incomplete response"),
    ("refusal", "declined"),
    ("bad_status", "completed response"),
    ("unterminated_event", "completed response"),
    ("non_sse", "completed response"),
    ("read_timeout", "completed response"),
    ("admission", "permission"),
    ("unsupported", "request option"),
    ("ambiguous_gateway", "temporarily unavailable"),
    ("unavailable_after_output", "temporarily unavailable"),
    ("unavailable_with_output", "temporarily unavailable"),
])
@pytest.mark.asyncio
@respx.mock
async def test_terminal_failures_are_safe_quarantine_without_extra_requests(
    signed_in, failure, reason,
):
    private = "invented-private-provider-details"
    if failure == "closed_early":
        response = _events({"type": "response.output_text.delta", "delta": '{"eligible":true}'})
    elif failure == "incomplete":
        response = _events({"type": "response.incomplete", "response": {"output_text": private}})
    elif failure == "refusal":
        response = _events(_complete(private, part="refusal"))
    elif failure == "bad_status":
        event = _complete()
        event["response"]["status"] = "in_progress"
        response = _events(event)
    elif failure == "unterminated_event":
        source = _events(_complete())
        response = httpx.Response(200, content=source.content.rstrip(), headers=source.headers)
    elif failure == "non_sse":
        response = httpx.Response(200, content=_events(_complete()).content,
                                  headers={"content-type": "application/json"})
    elif failure == "read_timeout":
        response = httpx.ReadTimeout(private)
    elif failure == "admission":
        response = httpx.Response(403, json={"detail": private})
    elif failure == "unsupported":
        response = httpx.Response(400, json={"error": {
            "code": "subscription_sharing_unsupported_capability", "param": private,
        }})
    elif failure == "ambiguous_gateway":
        response = httpx.Response(504, json={"detail": private})
    elif failure == "unavailable_with_output":
        failed = _complete(private)["response"]
        failed["status"] = "failed"
        failed["error"] = {"code": "subscription_sharing_usage_unavailable", "message": private}
        response = _events({"type": "response.failed", "response": failed})
    else:
        response = _events(
            {"type": "response.output_text.delta", "delta": private},
            {"type": "response.failed", "response": {"error": {
                "code": "subscription_sharing_usage_unavailable", "message": private,
            }}},
        )
    route = respx.post(f"{API}/responses")
    if isinstance(response, httpx.ReadTimeout):
        route.mock(side_effect=response)
    else:
        route.mock(return_value=response)
    result = await run_guarded(LLMClient(_settings()), tier="tier1", messages=_sealed(),
                               model_cls=Verdict)
    assert result.quarantined is True
    assert reason in result.error
    assert private not in (result.error + result.raw)
    assert route.call_count == 1
    assert signed_in["invalidations"] == []


@pytest.mark.parametrize("failure", ["admission", "busy", "usage_unavailable", "user_unavailable"])
@pytest.mark.asyncio
@respx.mock
async def test_unavailable_plan_uses_worker_backoff_without_inline_replay(sm, signed_in, failure):
    queue = TaskQueue(sm)
    task_id = await queue.enqueue("t1", {"opportunity_id": 1})
    await queue.lease("worker", types=["t1"])
    if failure == "admission":
        response = httpx.Response(503, json={"detail": "invented admission error"})
    elif failure == "busy":
        response = httpx.Response(429, json={"detail": "invented rate limit"})
    else:
        response = _events(
            {"type": "response.created"},
            {"type": "response.failed", "response": {"error": {
                "code": f"subscription_sharing_{failure}", "message": "invented provider details",
            }}},
        )
    route = respx.post(f"{API}/responses").mock(return_value=response)
    client = LLMClient(_settings())
    result = await run_guarded(client, tier="tier1", messages=_sealed(), model_cls=Verdict)
    assert (result.ok, result.quarantined, result.egressed) == (False, False, True)
    sentence = MODEL_BUSY if failure == "busy" else MODEL_ONLINE_ERROR
    assert result.error == f"request error: {sentence}"
    assert (route.call_count, signed_in["invalidations"], signed_in["account"]) == (1, [], ACCOUNT)
    sending = await queue.get(task_id)
    assert sending.payload[send_mark.KEY] is True
    assert not await queue.hold_if_stopped(task_id, client.settings, "tier1", worker_id="worker")
    assert await queue.fail(task_id, result.error, worker_id="worker", retry=True) == "pending"
    pending = await queue.get(task_id)
    assert (pending.attempts, pending.payload[send_mark.KEY], bool(pending.retry_at)) == (
        1, send_mark.ENDED, True,
    )
    assert await queue.lease("other-worker", types=["t1"]) is None


@pytest.mark.parametrize("repair,streamed,local_write_failed", [
    (False, False, False), (False, True, False), (True, False, False), (True, True, False),
    pytest.param(False, False, True, id="local-invalidation-write-failed"),
])
@pytest.mark.asyncio
@respx.mock
async def test_plan_auth_rejection_reports_reconnect_without_quarantine_or_replay(
    sm, signed_in, repair, streamed, local_write_failed,
):
    signed_in["invalidation_write_failed"] = local_write_failed
    queue = TaskQueue(sm)
    task_id = await queue.enqueue("t1", {"opportunity_id": 1})
    await queue.lease("worker", types=["t1"])
    error = {"code": "subscription_sharing_invalid_user", "message": "invented private detail"}
    rejected = (
        _events({"type": "response.failed", "response": {"error": error}})
        if streamed else httpx.Response(401, json={"detail": "invented private detail"})
    )
    responses = [_events(_complete('{"invalid":true}')), rejected] if repair else [rejected]
    route = respx.post(f"{API}/responses").mock(side_effect=responses)
    messages, seal = SendPlan(external=True).seal(MESSAGES)
    client = LLMClient(_settings())
    result = await run_guarded(client, tier="tier1", messages=messages, seal=seal,
                               model_cls=Verdict)
    assert (result.ok, result.quarantined, result.egressed) == (False, False, True)
    assert chatgpt_plan.SIGN_IN in result.error
    assert (signed_in["account"], signed_in["invalidations"]) == (
        None, [(ACCOUNT, f"Bearer {TOKEN}")],
    )
    assert await queue.hold_if_stopped(task_id, client.settings, "tier1", worker_id="worker")
    held = await queue.get(task_id)
    assert (held.status, held.attempts, held.payload[send_mark.KEY]) == (
        "pending", 0, send_mark.ENDED,
    )
    assert await queue.lease("other-worker", types=["t1"]) is None
    assert route.call_count == len(responses)


@pytest.mark.parametrize("status,code,keep_new_token", [
    (401, None, False),
    (403, "subscription_sharing_invalid_user", False),
    (401, None, True),
])
@pytest.mark.asyncio
@respx.mock
async def test_catalog_auth_rejection_invalidates_only_the_sent_credential(
    signed_in, status, code, keep_new_token,
):
    def rejected(_request):
        if keep_new_token:
            signed_in["token"] = "new-invented-token"
        return httpx.Response(status, json={"error": {"code": code, "message": "invented detail"}})

    route = respx.get(f"{API}/models").mock(side_effect=rejected)
    result = await providers.verify_key(chatgpt_plan.backend(ACCOUNT), purpose="key_check")
    assert result == providers.KeyStatus(False, "chatgpt", chatgpt_plan.SIGN_IN)
    assert signed_in["invalidations"] == [(ACCOUNT, f"Bearer {TOKEN}")]
    assert signed_in["account"] == (ACCOUNT if keep_new_token else None)
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_plan_absolute_deadline_terminates_a_nonresponsive_transport(signed_in, monkeypatch):
    from kestrel.llm import client as client_module

    # Drive the real timeout at the transport. A fixed short sleep can expire while
    # the pre-send consent read is still pending on a loaded host.
    requests = []
    deadlines = []

    def arm(seconds):
        assert seconds == 15.0
        deadlines.append(asyncio.timeout(seconds))
        return deadlines[-1]

    monkeypatch.setattr(client_module, "asyncio", SimpleNamespace(timeout=arm))

    async def no_answer(request):
        requests.append(request.method)
        deadlines[0].reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    respx.post(f"{API}/responses").mock(side_effect=no_answer)
    client = LLMClient(_settings())
    with pytest.raises(RuntimeError, match="completed response"):
        await asyncio.wait_for(client.complete(tier="tier1", messages=_sealed(), timeout=15.0),
                               timeout=30.0)
    assert requests == ["POST"]


@pytest.mark.asyncio
@respx.mock
async def test_plan_parser_enforces_a_reply_size_limit(signed_in, monkeypatch):
    from kestrel.llm import chatgpt_plan

    monkeypatch.setattr(chatgpt_plan, "_REPLY_BYTES", 1)
    route = respx.post(f"{API}/responses").mock(return_value=_events(_complete()))
    with pytest.raises(RuntimeError, match="completed response"):
        await LLMClient(_settings()).complete(tier="tier1", messages=_sealed())
    assert route.call_count == 1


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.asyncio
@respx.mock
async def test_plan_limit_holds_exact_account_across_access_token_rotation(signed_in, streamed):
    error = {"code": "subscription_sharing_usage_limit_exceeded"}
    response = (
        _events({"type": "response.failed", "response": {"error": error}})
        if streamed else httpx.Response(429, json={"error": error})
    )
    route = respx.post(f"{API}/responses").mock(return_value=response)
    settings = _settings()
    client = LLMClient(settings)
    first = await run_guarded(client, tier="tier1", messages=_sealed(), model_cls=Verdict)
    signed_in["token"] = "another-invented-token"
    second = await run_guarded(client, tier="tier2", messages=_sealed(), model_cls=Verdict)
    assert [(first.out_of_credit, first.egressed), (second.out_of_credit, second.egressed)] == [
        (True, True), (True, False),
    ]
    assert tier_credit_hold(settings, "tier2") == "chatgpt"
    assert credit.notices() == [credit.credit_message("chatgpt")]
    assert (route.call_count, signed_in["lookups"]) == (1, [ACCOUNT])
    another = "chatgpt_" + OTHER_ACCOUNT
    settings.llm.backends[another] = BackendConfig(**(BASE | {"chatgpt_account_id": OTHER_ACCOUNT}))
    settings.llm.tiers["tier2"].backend = another
    settings.llm.hosted_tiers["tier2"].backend = another
    signed_in["account"] = OTHER_ACCOUNT
    assert tier_credit_hold(settings, "tier2") is None
    assert credit.notices() == []
    signed_in["account"] = ACCOUNT
    assert credit.notices() == [credit.credit_message("chatgpt")]


def _all_steps():
    settings = _settings()
    for step in providers.HOSTED_TIERS:
        assignments = (settings.llm.tiers if step == providers.FRONTIER_TIER
                       else settings.llm.hosted_tiers)
        assignments[step] = TierConfig(backend=NAME, model=MODEL)
    return apply_mode(settings, "hosted")


@pytest.mark.asyncio
@respx.mock
async def test_plan_builds_a_sealed_request_for_every_registered_prompt(signed_in):
    from kestrel.llm.client import json_schema_for
    from kestrel.llm.docselect import build_doc_select_schema
    from kestrel.llm.prompts import all_versions, load_prompt
    from tests.test_docselect import CATALOG

    client = LLMClient(_all_steps())
    seen = set()
    route = respx.post(f"{API}/responses").mock(return_value=_events(_complete()))
    for version in all_versions():
        spec = load_prompt(version)
        seen.add(spec.tier)
        # The real document picker uses per-slot enums, never the permissive
        # dict schema of its validation class (run_doc_select).
        schema = (build_doc_select_schema(**CATALOG) if version == "doc_select/v1"
                  else json_schema_for(spec.model_cls))
        await client.complete(tier=spec.tier, messages=_sealed(), schema=schema,
                              schema_name=spec.version.replace("/", "_"))
        body = json.loads(route.calls.last.request.content)
        assert body["model"] == MODEL and body["input"] == MESSAGES[1:], version
        assert body["text"]["format"]["type"] == "json_schema", version
        assert body["store"] is False and body["stream"] is True
        assert not {"temperature", "max_output_tokens", "top_p"}.intersection(body)
    assert seen == set(providers.HOSTED_TIERS) - {providers.FRONTIER_TIER}
    assert route.call_count == len(all_versions())


@pytest.mark.asyncio
@respx.mock
async def test_plan_deeper_read_needs_its_own_reservation_even_in_hosted_mode(signed_in):
    route = respx.post(f"{API}/responses").mock(return_value=_events(_complete()))
    settings = _all_steps()
    client = LLMClient(settings)
    with pytest.raises(OnlineSendHeld):
        await client.complete(tier="frontier", messages=_sealed())
    assert not signed_in["lookups"]
    args = approved_call(MESSAGES)
    with pytest.raises(SealRefused):
        await client.complete(tier="frontier", messages=_sealed(), approval=args["approval"])
    assert route.call_count == 0
    settings.llm.mode = "local"
    settings.llm.hosted_mode.enabled = False
    await client.complete(tier="frontier", **args)
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_plan_preview_is_bound_to_account_and_billing_route(sm, signed_in):
    from kestrel.llm import chatgpt_plan
    from kestrel.pipeline import tier3
    from tests.pipeline_fakes import _p2
    from tests.test_tier3 import _seed_opp

    route = respx.post(f"{API}/responses").mock(return_value=_events(_complete(_p2(None))))
    settings = _all_steps()
    async with sm() as s:
        oid = await _seed_opp(s)
        preview = await tier3.build_escalation_preview(s, settings, oid)
        assert not preview.unavailable and route.call_count == 0
        assert preview.plan_label == "ChatGPT plan"
        assert "Codex allowance" in preview.plan_cost
        token = preview.confirmation_token
        # Identical model and URL on a different account or the paid API cannot
        # inherit the original preview. No request to any account on a mismatch.
        for name, backend in [
            (chatgpt_plan.backend_name(OTHER_ACCOUNT), chatgpt_plan.backend(OTHER_ACCOUNT)),
            ("openai", BackendConfig(provider="openai", base_url=API, external=True)),
        ]:
            changed = settings.model_copy(deep=True)
            changed.llm.backends[name] = backend
            changed.llm.tiers["frontier"].backend = name
            signed_in["account"] = OTHER_ACCOUNT
            result = await tier3.transmit_escalation(
                s, LLMClient(changed), changed, oid, confirmation_token=token,
            )
            assert not result.sent and result.error == tier3.NOT_THE_CONFIRMED_PAYLOAD
        assert route.call_count == 0
        assert (await tier3.build_escalation_preview(s, settings, oid)).unavailable
        signed_in["account"] = ACCOUNT
        client = LLMClient(settings)
        result = await tier3.transmit_escalation(s, client, settings, oid, confirmation_token=token)
        assert result.sent and result.evaluation_id
        replay = await tier3.transmit_escalation(s, client, settings, oid, confirmation_token=token)
        assert not replay.sent
        assert route.call_count == 1


@pytest.mark.parametrize("body", [
    {"detail": "synthetic, untrusted text"},
    {"error": {"code": "subscription_sharing_invalid_user"}},
])
@pytest.mark.asyncio
@respx.mock
async def test_catalog_admission_refusal_does_not_discard_the_session(signed_in, body):
    route = respx.get(f"{API}/models").mock(return_value=httpx.Response(401, json=body))
    result = await providers.verify_key(chatgpt_plan.backend(ACCOUNT), purpose="key_check")
    assert result == providers.KeyStatus(False, "chatgpt", chatgpt_plan.PERMISSION)
    assert signed_in["account"] == ACCOUNT and signed_in["invalidations"] == []
    assert route.call_count == 1
