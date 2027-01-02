"""The wizard, authorization callback, account-bound scoring and disconnect in one data home.

Only the browser and the remote servers are simulated. The callback uses a transient loopback
listener. The test makes no request to any real provider.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa

from kestrel.db.models import Opportunity
from kestrel.llm import chatgpt_auth as auth
from kestrel.llm import chatgpt_plan, consent, profiles, providers
from kestrel.llm.client import LLMClient, OnlineSendHeld
from kestrel.services import setup_state as ss
from kestrel.services.other_service import backend_label
from tests.pipeline_fakes import _p2
from tests.test_chatgpt_auth import _callback, _Provider, _request_callback
from tests.test_chatgpt_plan import API, MODEL, Verdict, _complete, _events, _sealed
from tests.test_hosted_mode import _db_settings
from tests.test_models_chatgpt import ACK, PATH, _act, _load, _rows, _seed, _stamp
from tests.test_onboarding import HX, _app, _jump
from tests.test_setup_page import HW_4080, FakeOllama

TITLE = "Director of Engineering"
COMPANY = "Alder Bay Robotics (fictional)"
DESCRIPTION = (
    "Lead three engineering teams building warehouse software. Remote within the US. "
    "Report to the CTO and manage three experienced engineering managers. Set hiring plans, "
    "mentor new leaders and own the security mandate. Work with operations and product teams "
    "to improve reliability across multiple warehouses."
)
PROFILE = {"headline": "Engineering director leading 30 developers",
           "employment_terms": {"target_titles": [TITLE], "seniority_floor": "Director"}}


def _role() -> Opportunity:
    return Opportunity(track="employment", opp_type="job_posting", title=TITLE, org_name=COMPANY,
                       location_raw="United States", remote_type="remote",
                       employment_type="full-time",
                       description_md=DESCRIPTION, stage="t0_pass", pre_score=0.8)


async def _full_review(settings, oid, model, usage):
    """Follow the queued role through the real full review and reload both saved results."""
    from sqlalchemy import select

    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import Evaluation
    from kestrel.pipeline.tier2 import handle_t2

    sm = get_sessionmaker()
    result = await handle_t2(sm, LLMClient(settings), settings, opportunity_id=oid,
                             profiles={"employment": PROFILE})
    assert result.action == "t2_done", result
    async with sm() as session:
        stored = await session.get(Opportunity, oid)
        assert stored.stage == result.action
        first, full = (await session.scalars(select(Evaluation).where(
            Evaluation.opportunity_id == oid).order_by(Evaluation.tier))).all()
        assert (first.tier, full.tier) == (1, 2)
        assert first.model == full.model == model
        assert full.score == pytest.approx(4.2)
        assert full.verdict == result.verdict
        assert (full.prompt_tokens, full.completion_tokens) == usage


@pytest.mark.parametrize("approved", [False, True])
@respx.mock
def test_wizard_sign_in_scoring_and_sign_out(monkeypatch, approved):
    from kestrel.web.routes_control import _hosted_row, readout

    fake = _Provider((rsa.generate_private_key(public_exponent=65537, key_size=2048),))
    monkeypatch.setattr(auth.webbrowser, "open", fake.browser)
    monkeypatch.setattr(profiles, "detect_hardware", lambda: HW_4080)
    monkeypatch.setattr(ss, "OllamaClient", FakeOllama)
    monkeypatch.setattr(FakeOllama, "state", {"up": False, "tags": []})
    monkeypatch.setenv("KESTREL_USE_SYSTEM_KEYS", "")
    ss.forget_hardware()
    provider = respx.route(host="auth.openai.com").mock(side_effect=fake.serve)
    catalog = respx.get(f"{API}/models").mock(return_value=httpx.Response(200, json={
        "models": [{"visibility": "list", "slug": MODEL, "display_name": "Test model"}],
    }))
    scoring = respx.post(f"{API}/responses").mock(return_value=_events(_complete()))
    with _app() as client:
        _jump("models", visited=["welcome"])
        form = client.post("/onboarding/models/mode", data={"mode": "hosted"}, headers=HX)
        assert 'data-testid="ob-chatgpt"' in form.text
        if approved:
            _seed({consent.ENABLED_KEY: True, consent.ACKED_AT_KEY: ACK,
                   consent.ACKED_TERMS_KEY: _db_settings().llm.hosted_mode.disclosure_terms()})
        baseline = _rows()
        initial = client.get(PATH)
        assert "Continue with ChatGPT" in initial.text
        assert not provider.called and not catalog.called and not scoring.called
        pending = _act(client, "start", _stamp(initial.text, "start"))
        assert "Check sign-in" in pending.text
        attempt = fake.authorization[-1]
        asyncio.run(_request_callback(attempt, _callback(attempt)))
        account = auth.current()
        assert account is not None
        assert _rows() == baseline
        connected = _act(client, "check", _stamp(pending.text, "check")) if approved else None
        assert (connected is not None and "Signed in to ChatGPT as" in connected.text) is approved
        assert not catalog.called
        if connected is not None:
            ready = _act(client, "finish", _stamp(connected.text, "finish"))
        else:
            ready = _load(client)
        assert _rows() == baseline
        operation, fields = ("apply", {}) if approved else (
            "save", {"model": MODEL, "ack": "on", "enable": "on"},
        )
        saved = _act(client, operation, _stamp(ready.text, operation), **fields)
        after = _rows()
        receipt = {k: baseline[k] for k in consent.CONSENT_ROWS if k in baseline}
        assert {k: after[k] for k in receipt} == receipt
        assert catalog.call_count == 1 and not scoring.called
        assert saved.headers.get("HX-Trigger-After-Swap") == "chatgpt-models-saved"
        settings = _db_settings()
        assert settings.llm.mode == "hosted" and consent.tick_current(settings)
        assert settings.llm.tiers["embed"].backend == "inprocess"
        destination = chatgpt_plan.backend_name(account.id)
        assert settings.llm.tiers["tier1"].backend == destination
        assert set(providers.online_assignments(settings)) == {(destination, MODEL)}
        assert all(settings.llm.tiers[name].backend == destination
                   for name in providers.HOSTED_TIERS)
        assert backend_label(destination) == "ChatGPT plan"
        assert not consent.step_held(settings, ["tier1", "tier2"])
        assert "Online service connected" in client.get("/onboarding/step").text
        panel = client.get(PATH).text
        assert "Using ChatGPT plan" in panel
        rail = readout({"settings_mode": "hosted", "hosted": _hosted_row(settings)})
        assert rail["engine"]["text"] == "Using ChatGPT plan"
        assert rail["engine"]["href"] == "/models"
        assert "ChatGPT plan" in client.get("/models").text
        assert "Manage ChatGPT plan in Models" in client.get("/settings/hosted").text
        assert 'name="ack"' not in client.get(PATH).text
        assert "access-original" not in json.dumps(_rows(), default=str)
        assert not scoring.called

        async def score():
            return await LLMClient(settings).complete(
                tier="tier1", messages=_sealed(), schema=Verdict.model_json_schema(),
            )

        result = asyncio.run(score())
        assert json.loads(result.content) == {"eligible": True}
        assert scoring.call_count == 1
        assert scoring.calls[0].request.headers["authorization"] == "Bearer access-original"
        # Exercise real routing, the prompt guard and the committed next step on
        # a synthetic role shared by the subscription tests.
        from sqlalchemy import select

        from kestrel.db.engine import get_sessionmaker
        from kestrel.db.models import Evaluation, Task
        from kestrel.pipeline.tier1 import handle_t1

        reply = {"verdict": "kill", "confidence": 0.42, "reason": "Not enough detail",
                 "signals": ["description_too_vague"]}
        scoring.mock(return_value=_events(_complete(json.dumps(reply))))

        async def screen():
            sm = get_sessionmaker()
            async with sm() as session:
                role = _role()
                session.add(role)
                await session.commit()
                oid = role.id
            outcome = await handle_t1(sm, LLMClient(settings), settings, opportunity_id=oid,
                                      profiles={"employment": PROFILE})
            assert outcome.action == "t1_pass" and outcome.forced and not outcome.quarantined
            async with sm() as session:
                stored = await session.get(Opportunity, oid)
                ev = (await session.scalars(select(Evaluation).where(
                    Evaluation.opportunity_id == oid))).one()
                queued = (await session.scalars(select(Task).where(Task.type == "t2"))).one()
                assert stored.stage == outcome.action
                assert ev.prompt_version == "triage/v3" and ev.model == MODEL
                assert ev.verdict_model == "kill" and ev.verdict == "keep"
                assert ev.forced_by == "low_confidence_forced_keep"
                assert queued.payload["opportunity_id"] == oid and queued.status == "pending"

            return oid

        oid = asyncio.run(screen())
        assert scoring.call_count == 2
        body = json.loads(scoring.calls.last.request.content)
        assert TITLE in body["input"][-1]["content"]
        scoring.mock(return_value=_events(_complete(_p2(None))))
        asyncio.run(_full_review(settings, oid, MODEL, (7, 3)))
        assert scoring.call_count == 3
        before = _rows()
        _act(client, "disconnect", _stamp(client.get(PATH).text, "disconnect"))
        assert _rows() == before
        assert auth.current() is None and consent.tick_current(_db_settings())
        assert consent.step_held(settings, ["tier1", "tier2"])
        assert _hosted_row(settings)["label"] == "ChatGPT plan needs sign-in"
        with pytest.raises(OnlineSendHeld):
            asyncio.run(score())
        assert scoring.call_count == 3 and catalog.call_count == 1
    ss.forget_hardware()


@pytest.mark.parametrize("status,body", [
    (401, {"detail": "synthetic admission refusal"}),
    (401, {"error": {"code": "subscription_sharing_invalid_user"}}),
    (403, {"error": {"code": "chatpass_v2_scope_not_authorized"}}),
    (200, {"models": []}),
])
@respx.mock
def test_catalog_withdraws_stale_choices_until_a_successful_reload(monkeypatch, status, body):
    from kestrel.web.pages import models_ui
    from tests.test_chatgpt_plan import ACCOUNT, TOKEN
    from tests.test_hosted_mode import _fresh_app

    async def access(account):
        assert account == ACCOUNT
        return TOKEN

    monkeypatch.setattr(auth, "current", lambda: auth.Account(ACCOUNT, "Synthetic account"))
    monkeypatch.setattr(auth, "connected", lambda account: account == ACCOUNT)
    monkeypatch.setattr(auth, "access_token", access)
    monkeypatch.setattr(models_ui, "_chatgpt_catalog", None)
    client = _fresh_app()
    models = {"models": [{"visibility": "list", "slug": MODEL, "display_name": "Test model"}]}
    catalog = respx.get(f"{API}/models").respond(json=models)
    initial = _load(client)
    old_save = _stamp(initial.text, "save")
    assert old_save
    before = _rows()

    settings = _db_settings()

    pending = []

    async def denied(request):
        pending.append(models_ui._chatgpt_context(settings)["cg_models"])
        return httpx.Response(status, json=body)

    # A 503 may keep the last confirmed list, but only with fresh form stamps.
    catalog.respond(503)
    transient = _stamp(_load(client).text, "save")
    assert transient and transient != old_save
    catalog.mock(side_effect=denied)
    refused = _load(client)
    assert pending == [{}]
    assert not _stamp(refused.text, "save")
    assert _stamp(refused.text, "disconnect")
    _act(client, "save", transient, model=MODEL, ack="on", enable="on")
    assert before == _rows()
    catalog.mock(side_effect=None, return_value=httpx.Response(200, json=models))
    fresh = _stamp(_load(client).text, "save")
    assert fresh and fresh != old_save


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["account", "limit"])
async def test_last_account_and_quota_checks_undo_the_send_mark(monkeypatch, event):
    """A change during the last consent read holds the work before it leaves the machine."""
    from kestrel.db import send_mark
    from kestrel.llm import egress
    from kestrel.llm.client import ChatGPTPlanLimit
    from tests.test_chatgpt_plan import ACCOUNT, _settings

    marks = []
    state = {"connected": True, "held": False}

    async def write(value):
        marks.append(value)
        return True

    async def read_state(settings):
        state.update(connected=event != "account", held=event == "limit")
        return consent.ALLOWED

    def unexpected(request):
        pytest.fail("A held request reached the network")

    monkeypatch.setattr(consent, "inference_now", read_state)
    monkeypatch.setattr(auth, "connected", lambda account: state["connected"])
    monkeypatch.setattr(chatgpt_plan, "plan_hold",
                        lambda account, *, read_only=False: state["held"])
    mark = send_mark.SendMark(1, write, False)
    lease = send_mark.LEASED.set(mark)
    error = OnlineSendHeld if event == "account" else ChatGPTPlanLimit
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
            with pytest.raises(error):
                await egress.send(client, f"{API}/responses", purpose="inference", json={},
                                  settings=_settings(), backend=chatgpt_plan.backend(ACCOUNT),
                                  online=True, covered=_sealed())
        assert marks == [True, False]
        assert not mark.unanswered
    finally:
        send_mark.LEASED.reset(lease)


def test_claude_wizard_to_saved_evaluation_via_native_process(monkeypatch):
    """Only substitute the installed program. Exercise stdin, result, guard, DB and next task."""
    import sys

    from sqlalchemy import select

    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import Evaluation, Task
    from kestrel.llm import claude_cli, claude_plan
    from kestrel.pipeline.tier1 import handle_t1
    from kestrel.services import claude_login
    from kestrel.web.routes_control import _hosted_row

    # An isolated Python child stands in for the installed executable, never a real account.
    status = dict(loggedIn=True, authMethod="claude.ai", apiProvider="firstParty",
                  subscriptionType="max", email="fixture@example.test", orgId="example")
    child = """
import json, os, sys
from pathlib import Path
cwd = Path.cwd()
assert all(Path(os.environ[name]) == cwd for name in ('TMPDIR', 'TMP', 'TEMP'))
assert cwd.parent == (Path(os.environ['SystemRoot']) / 'Temp' if os.name == 'nt' else
                      Path('/private/tmp') if sys.platform == 'darwin' else Path('/tmp'))
prompt = json.loads(sys.stdin.buffer.read().decode('utf-8').split('\\n', 1)[1])
assert 'Director of Engineering' in prompt['messages'][-1]['content']
fields = prompt['output_schema']['properties']
assert sys.argv[-2:] == ['--model', 'sonnet']
if 'blocks' in fields:
    answer = FULL_REVIEW_FIXTURE
else:
    assert 'verdict' in fields
    answer = dict(verdict='keep', confidence=0.94, reason='Plausible match',
                  signals=['level_match'])
print(json.dumps(dict(type='result', is_error=False, subtype='success', stop_reason='end_turn',
                      usage=dict(input_tokens=4, output_tokens=23,
                                 cache_creation_input_tokens=5000,
                                 cache_read_input_tokens=10000),
                      result=json.dumps(answer))))
"""
    from pathlib import Path

    child = child.replace("FULL_REVIEW_FIXTURE", repr(json.loads(_p2(None))))

    def identity():
        args = ("-I", "-c", f"print({json.dumps(status)!r})")
        monkeypatch.setattr(claude_cli, "_AUTH_ARGS", args)

    identity()
    monkeypatch.setattr(claude_cli, "_has_managed_policy", lambda: False)
    monkeypatch.setattr(claude_cli, "_executable", lambda: Path(sys.executable))
    monkeypatch.setattr(claude_cli, "_PRINT_ARGS", ("-I", "-c", child))
    from unittest.mock import Mock

    login_process = Mock()
    login_process.wait.return_value = 0
    launch = Mock(return_value=login_process)
    monkeypatch.setattr(claude_login, "_executable", lambda: Path(sys.executable))
    monkeypatch.setattr(claude_login, "_spawn", launch)
    monkeypatch.setattr(claude_login, "session", claude_login.Login())
    monkeypatch.setattr(profiles, "detect_hardware", lambda: HW_4080)
    monkeypatch.setattr(ss, "OllamaClient", FakeOllama)
    monkeypatch.setattr(FakeOllama, "state", {"up": False, "tags": []})
    ss.forget_hardware()

    async def score(settings):
        sm = get_sessionmaker()
        async with sm() as session:
            role = _role()
            session.add(role)
            await session.commit()
            oid = role.id
        outcome = await handle_t1(sm, LLMClient(settings), settings, opportunity_id=oid,
                                  profiles={"employment": PROFILE})
        assert outcome.action == "t1_pass" and not outcome.forced and not outcome.quarantined
        async with sm() as session:
            ev = (await session.scalars(select(Evaluation).where(
                Evaluation.opportunity_id == oid))).one()
            queued = (await session.scalars(select(Task).where(Task.type == "t2"))).one()
            assert ev.model == "sonnet" and ev.prompt_version == "triage/v3"
            assert ev.verdict_model == ev.verdict == "keep"
            assert (ev.prompt_tokens, ev.completion_tokens) == (15004, 23)
            assert queued.payload["opportunity_id"] == oid and queued.status == "pending"

        await _full_review(settings, oid, "sonnet", (15004, 23))

    with _app() as client:
        _jump("models", visited=["welcome"])
        page = client.post("/onboarding/models/mode", data={"mode": "hosted"}, headers=HX)
        assert 'id="ob-pick-claude"' in page.text
        _seed({consent.ENABLED_KEY: True, consent.ACKED_AT_KEY: ACK,
               consent.ACKED_TERMS_KEY: _db_settings().llm.hosted_mode.disclosure_terms()})
        baseline = _rows()
        def action(panel, op):
            stamp = _stamp(panel.text, op)
            assert stamp, panel.text
            return client.post("/models/online/claude", data={"op": op, "stamp": stamp})

        pending = action(client.get("/models/claude"), "start")
        launch.assert_called_once()
        assert claude_login.session.finished.wait(5)
        panel = action(action(pending, "finish"), "apply")
        settings = _db_settings()
        assert settings.llm.mode == "hosted" and consent.tick_current(settings)
        account = claude_plan.binding()
        assert account and account == claude_plan.current()
        name = claude_plan.backend_name(account)
        assert set(providers.online_assignments(settings)) == {(name, "sonnet")}
        assert settings.llm.tiers["embed"].backend == "inprocess"
        assert _hosted_row(settings)["label"] == "Using Claude plan"
        assert "Manage Claude plan in Models" in client.get("/settings/hosted").text
        assert "Claude plan for all online steps" in client.get("/onboarding/step").text
        assert "fixture@example.test" not in str(_rows()) + panel.text
        assert all(_rows()[k] == baseline[k] for k in consent.CONSENT_ROWS)
        asyncio.run(score(settings))
        status["orgId"] = "changed"
        identity()
        with pytest.raises(OnlineSendHeld):
            asyncio.run(LLMClient(settings).complete(tier="tier1", messages=_sealed()))
        client.post("/models/online/claude", data={"op": "disconnect",
                                                   "stamp": _stamp(panel.text, "disconnect")})
        assert not claude_plan.binding() and consent.tick_current(_db_settings())
        assert consent.step_held(settings, ["tier1", "tier2"])
    ss.forget_hardware()
