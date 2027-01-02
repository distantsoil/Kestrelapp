"""Subscription binding is local to one data home and cannot become a key route."""
import pytest
from pydantic import ValidationError

from kestrel import netloc, paths
from kestrel.config import BackendConfig
from kestrel.llm import claude_plan as plan
from kestrel.llm import consent, credit, providers
from kestrel.services.other_service import backend_label

ACCOUNT = "a" * 24
OTHER = "b" * 24


def test_binding_consent_and_usage_are_tied_to_one_claude_account():
    backend = plan.backend(ACCOUNT)
    name = plan.backend_name(ACCOUNT)
    assert backend.external and backend.location == netloc.INTERNET
    assert backend_label(name) == "Claude plan"
    assert not providers.credential_present(backend, name)
    assert consent.service_held(backend, confirmed=True)
    plan.connect(ACCOUNT)
    assert plan.binding() == ACCOUNT
    assert providers.credential_present(backend, name)
    assert not providers.credential_present(backend, plan.backend_name(OTHER))
    assert not consent.service_held(backend)
    try:
        plan.mark_limit(ACCOUNT)
        assert plan.plan_hold(ACCOUNT)
        assert credit.credit_message(plan.PROVIDER) in credit.notices()
        plan.connect(OTHER)
        assert not plan.connected(ACCOUNT) and not plan.plan_hold(OTHER)
        assert credit.credit_message(plan.PROVIDER) not in credit.notices()
        assert consent.service_held(backend)
        plan.disconnect()
        assert plan.binding() is None
    finally:
        credit.clear(name)


@pytest.mark.parametrize("edit", [
    {"base_url": "https://example.test"}, {"api_key_env": "ANTHROPIC_API_KEY"},
    {"engine": "http"}, {"external_flag": False}, {"api_key": "fixture"},
    {"provider": "anthropic"}, {"extra_headers": {"x": "invalid"}},
    {"claude_account_id": "not-a-binding"}, {"protocol": "responses"},
])
def test_claude_subscription_cannot_be_repurposed(edit):
    model = plan.backend(ACCOUNT)
    with pytest.raises(ValidationError):
        BackendConfig.model_validate(model.model_dump() | edit)
    assert not providers.credential_present(model.model_copy(update=edit),
                                            plan.backend_name(ACCOUNT))


def test_invalid_binding_is_never_accepted():
    plan.connect(ACCOUNT)
    (paths.secrets_dir() / "claude_plan").write_bytes(b"bad")
    assert not plan.connected(ACCOUNT)
    with pytest.raises(ValueError):
        plan.connect("../x")


@pytest.mark.asyncio
async def test_claude_deeper_read_preview_is_tied_to_the_account(sm):
    from kestrel.config import TierConfig, get_settings
    from kestrel.llm.client import LLMClient
    from kestrel.pipeline import tier3
    from tests.test_tier3 import _seed_opp

    settings = get_settings().model_copy(deep=True)

    def select_account(account):
        plan.connect(account)
        name = plan.backend_name(account)
        settings.llm.backends[name] = plan.backend(account)
        settings.llm.tiers["frontier"] = TierConfig(backend=name, model="opus")

    async with sm() as session:
        oid = await _seed_opp(session)
        select_account(ACCOUNT)
        preview = await tier3.build_escalation_preview(session, settings, oid)
        assert not preview.unavailable and preview.plan_label == "Claude plan"
        assert "Claude allowance" in preview.plan_cost
        select_account(OTHER)
        result = await tier3.transmit_escalation(
            session, LLMClient(settings), settings, oid,
            confirmation_token=preview.confirmation_token,
        )
        assert not result.sent and result.error == tier3.NOT_THE_CONFIRMED_PAYLOAD
        plan.disconnect()
        assert (await tier3.build_escalation_preview(session, settings, oid)).unavailable


@pytest.mark.asyncio
async def test_claude_native_route_accepts_every_online_prompt_schema(monkeypatch):
    import json

    from kestrel.config import HostedMode, TierConfig, apply_mode, get_settings
    from kestrel.llm import claude_cli
    from kestrel.llm.client import LLMClient, json_schema_for
    from kestrel.llm.docselect import build_doc_select_schema
    from kestrel.llm.prompts import all_versions, load_prompt
    from tests.test_chatgpt_plan import MESSAGES, _sealed
    from tests.test_docselect import CATALOG

    settings = get_settings().model_copy(deep=True)
    name = plan.backend_name(ACCOUNT)
    settings.llm.backends[name] = plan.backend(ACCOUNT)
    plan.connect(ACCOUNT)
    for tier in providers.HOSTED_TIERS:
        if tier != providers.FRONTIER_TIER:
            settings.llm.hosted_tiers[tier] = TierConfig(backend=name, model="opus")
    settings.llm.hosted_mode = HostedMode(enabled=True, acknowledged_at="2026-10-01T00:00:00Z",
                                          acknowledged_terms=HostedMode().disclosure_terms())
    received = []

    async def receive(account, model, messages, schema, timeout_s, before_send):
        assert account == ACCOUNT and model == "opus"
        data = claude_cli._prompt(messages, schema)
        await before_send()
        received.append(json.loads(data.split(b"\n", 1)[1]))
        return "{}", 12, 2

    monkeypatch.setattr(claude_cli, "complete", receive)
    client = LLMClient(apply_mode(settings, "hosted"))
    tiers = set()
    for version in all_versions():
        spec = load_prompt(version)
        schema = (build_doc_select_schema(**CATALOG) if version == "doc_select/v1"
                  else json_schema_for(spec.model_cls))
        await client.complete(tier=spec.tier, messages=_sealed(), schema=schema)
        assert received[-1]["messages"] == MESSAGES
        assert received[-1]["output_schema"] == schema
        tiers.add(spec.tier)
    assert tiers == set(providers.HOSTED_TIERS) - {providers.FRONTIER_TIER}
    assert len(received) == len(all_versions())
