"""The same saved approval can route through a plan or a key. Describe the actual charge."""

import asyncio
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from kestrel.config import disclosure_summary
from kestrel.db.models import Source
from kestrel.llm import chatgpt_auth, chatgpt_plan, claude_plan, consent
from kestrel.services.setting_overrides import load_settings_with_db
from kestrel.web.pages import models_ui, rescore
from tests import role_seed
from tests.test_models_chatgpt import _rows, _seed
from tests.test_models_claude import ACCOUNT, _approval
from tests.test_run_mode import _app_db, _fresh_app

COST = "Uses your plan allowance and may use credits."
METADATA = ("Claude Code may also send Anthropic your operating system version and the path "
            "of a temporary folder outside your user profile.")
SELECTION = ("If online models are on and your approval is current, signing in selects this "
             "plan for all online steps. Deeper reads still ask first.")


@pytest.mark.parametrize("name", ["claude", "chatgpt"])
def test_before_login_names_automatic_selection_and_client_context(name):
    response = _fresh_app().get(f"/models/{name}")
    assert response.status_code == 200
    assert SELECTION in response.text
    assert (METADATA in response.text) == (name == "claude")
    assert "after you approve it" not in response.text


@pytest.mark.parametrize("path", ["/models/claude", "/models/chatgpt", "/models"])
def test_plan_approval_shows_short_points_before_the_full_disclosure(monkeypatch, path):
    client = _fresh_app()
    account = chatgpt_auth.Account(ACCOUNT, "Invented account")
    monkeypatch.setattr(claude_plan, "binding", lambda: ACCOUNT)
    monkeypatch.setattr(chatgpt_auth, "current", lambda: account)
    monkeypatch.setattr(chatgpt_auth, "generation", lambda: "test-generation")
    monkeypatch.setattr(
        models_ui, "_chatgpt_catalog",
        models_ui._ChatGPTCatalog(
            ACCOUNT, "test-generation", "test-revision", {"example": "Example"},
        ),
    )
    mode = _app_db(load_settings_with_db).llm.hosted_mode
    terms = mode.disclosure_terms()
    baseline = _rows()

    response = client.get(path)
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    label = soup.find("summary", string="What leaves this computer")
    assert label is not None
    fold = label.find_parent("details")
    assert not fold.has_attr("open")
    summary = fold.select_one(".ho-summary")
    assert summary is not None
    approved = disclosure_summary(mode)
    assert [line.get_text(" ", strip=True) for line in summary.select("p")] == [
        approved["lead"].replace(", under your own key", ""),
        f'{approved["resume_text"][0]}: {approved["resume_text"][1]}',
        approved["good"][0],
    ]
    steps = fold.select_one('[data-testid="subscription-step-disclosure"]')
    assert steps is not None and not steps.has_attr("open")
    assert steps.select_one("summary").get_text(" ", strip=True) == "What each step sends:"
    assert [line.get_text(" ", strip=True).split(": ", 1)[1] for line in steps.select("li")] == [
        text for _, text in approved["steps"]
    ]
    short = summary.get_text(" ", strip=True)
    assert "OpenRouter" not in short and "your own key" not in short
    full = fold.select_one('[data-testid="subscription-full-disclosure"]')
    assert full is not None and not full.has_attr("open")
    assert full.select_one("summary").get_text(" ", strip=True) == "Full disclosure"
    exact = full.get_text(" ", strip=True)
    assert all(line in exact for line in terms["sends"].values())
    assert len(short.split()) < len(exact.split())
    form = fold.find_parent("form")
    assert form.select_one('input[name="ack"]') is None
    assert form.select_one('input[type="hidden"][name="enable"][value="on"]') is not None
    accept = form.select_one('button[type="submit"][name="ack"][value="on"]')
    assert accept.get_text(strip=True) == "Accept and turn on online models"
    assert _rows() == baseline

    _seed(_approval(True))
    with_receipt = _rows()
    assert 'data-testid="subscription-disclosure"' not in client.get(path).text
    assert _rows() == with_receipt


@pytest.mark.parametrize(("plan", "label", "model"), [
    (claude_plan, "Claude plan", "sonnet"),
    (chatgpt_plan, "ChatGPT plan", "contract-plan"),
])
def test_plan_cost_follows_saved_routes_in_actual_dialogs(monkeypatch, plan, label, model):
    client = _fresh_app()
    monkeypatch.setattr(rescore, "_local_models", lambda settings: ([], None))
    if plan is claude_plan:
        monkeypatch.setattr(claude_plan, "binding", lambda: ACCOUNT)
    else:
        monkeypatch.setattr(chatgpt_auth, "current", lambda: SimpleNamespace(
            id=ACCOUNT, label="Invented account"))
    _seed(_approval(True) | {consent.CHOICE_KEY: "hosted"})

    async def setup(session):
        settings = await load_settings_with_db(session)
        await models_ui._store_plan_assignments(
            session, settings, plan.backend_name(ACCOUNT), plan.backend(ACCOUNT), model,
        )
        source = Source(name="Sample", track="employment", kind="greenhouse",
                        config={"token": "sample"})
        session.add(source)
        await session.flush()
        return source.id

    source_id = _app_db(setup)
    baseline = _rows()
    for path in ("/rescore/choose?opp_ids=1", f"/sources/{source_id}/run-now/choose",
                 "/sources/check-all/choose", "/runs/start/choose"):
        response = client.get(path)
        assert response.status_code == 200
        text = BeautifulSoup(response.text, "html.parser").get_text(" ", strip=True)
        assert label in text and COST in text, (path, text)
        assert "your own key" not in text and "your own credit" not in text
    settings = BeautifulSoup(client.get("/settings/hosted").text, "html.parser")
    disclosure = settings.select_one("#hosted-disclosure")
    assert disclosure and "under your own key" not in str(disclosure)
    assert (METADATA in str(disclosure)) == (plan is claude_plan)
    assert _rows() == baseline


@pytest.mark.parametrize(("plan", "label", "model", "own_key"), [
    (claude_plan, "Claude plan", "sonnet", False),
    (chatgpt_plan, "ChatGPT plan", "contract-plan", False),
    (claude_plan, "Claude plan", "sonnet", True),
])
def test_tailored_resume_discloses_each_billing_route(monkeypatch, plan, label, model, own_key):
    client = _fresh_app()
    ids = asyncio.run(role_seed.seed_async())
    monkeypatch.setattr(claude_plan, "binding", lambda: ACCOUNT)
    monkeypatch.setattr(chatgpt_auth, "current", lambda: SimpleNamespace(
        id=ACCOUNT, label="Invented account"))
    _seed(_approval(True) | {consent.CHOICE_KEY: "hosted"})

    async def setup(session):
        settings = await load_settings_with_db(session)
        await models_ui._store_plan_assignments(
            session, settings, plan.backend_name(ACCOUNT), plan.backend(ACCOUNT), model,
        )
        if own_key:
            consent.save_key("OPENROUTER_API_KEY", "sk-or-fixture")
            await consent.assign_step(session, "docsel", "frontier", "invented-docsel", online=True)

    _app_db(setup)
    response = client.get(f"/opportunities/{ids['second']}/role/tailored-resume")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    disclosure = soup.find("form", attrs={"data-testid": "tailored-ask"})
    assert disclosure is not None
    text = disclosure.get_text(" ", strip=True)
    assert f"{label}. {COST}" in text
    assert ("Cost: charged to your own key." in text) is own_key
    assert "using your own credit" not in text
