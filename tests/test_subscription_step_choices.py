"""Signed-in users can keep separate plan routes for individual online steps."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup

from kestrel.llm import chatgpt_auth, chatgpt_plan, claude_plan, consent, providers
from kestrel.web.pages import models_ui
from tests.test_hosted_mode import _db_settings, _fresh_app
from tests.test_models_chatgpt import CATALOG, _rows, _seed, _stamp
from tests.test_models_claude import _approval

CLAUDE = "c" * 24
CHATGPT = chatgpt_auth.Account("a" * 24, "Synthetic account")
CLAUDE_BACKEND = claude_plan.backend_name(CLAUDE)
CHATGPT_BACKEND = chatgpt_plan.backend_name(CHATGPT.id)
CLAUDE_POST = "/models/online/claude?steps=1"
CHATGPT_POST = "/models/online/chatgpt?panel=inline&steps=1"
CHATGPT_VIEW = "/models/chatgpt?panel=inline&steps=1"


@pytest.fixture
def plans(monkeypatch):
    session = SimpleNamespace(claude=CLAUDE, chatgpt=CHATGPT, pending=False)
    monkeypatch.setattr(claude_plan, "binding", lambda: session.claude)
    monkeypatch.setattr(chatgpt_auth, "current", lambda: session.chatgpt)
    monkeypatch.setattr(chatgpt_auth, "pending", lambda: session.pending)
    monkeypatch.setattr(chatgpt_auth, "generation", lambda: "synthetic-generation")
    monkeypatch.setattr(models_ui, "_chatgpt_catalog", None)
    monkeypatch.setattr(models_ui, "_chatgpt_lock", asyncio.Lock())
    monkeypatch.setattr(models_ui, "_chatgpt_catalog_lock", asyncio.Lock())
    monkeypatch.setattr(chatgpt_plan, "list_models", AsyncMock(return_value=CATALOG))
    return session


def _send(client, path, op, response, **fields):
    return client.post(path, data={"op": op, "stamp": _stamp(response.text, op), **fields})


def _selected():
    assigned = providers.online_assignments(_db_settings())
    return dict(zip(providers.HOSTED_TIERS, assigned, strict=True))


def test_individual_deeper_read_keeps_drafts_and_paused_approval(plans):
    client = _fresh_app()
    _seed(_approval(False) | {consent.CHOICE_KEY: "hosted", consent.MODE_KEY: "hosted"})
    claude_view = client.get("/models/claude")
    all_claude = _send(client, "/models/online/claude", "save", claude_view, model="opus")
    assert "Claude model saved for all online steps." in all_claude.text
    assignments = _selected()
    assert set(assignments.values()) == {(CLAUDE_BACKEND, "opus")}
    before = _rows()

    frontier = providers.FRONTIER_TIER
    initial = client.get(CHATGPT_VIEW + f"&step={frontier}")
    assert 'id="models-chatgpt-inline"' in initial.text
    loaded = _send(client, CHATGPT_POST + f"&step={frontier}", "load", initial)
    panel = BeautifulSoup(loaded.text, "html.parser").select_one("#models-chatgpt-inline")
    assert panel.select_one('select[name="tier"] option[selected]')["value"] == frontier
    assert panel.select_one("#models-chatgpt-inline-model") is not None
    assert panel.select_one('form:has(select[name="tier"])')["hx-target"] == (
        "closest [data-chatgpt-panel]"
    )
    assert _rows() == before

    saved = _send(client, CHATGPT_POST, "save", loaded, model="synthetic-a", tier=frontier)
    assert saved.headers["HX-Trigger-After-Swap"] == "chatgpt-models-saved"
    assert "Model saved." in saved.text
    assert _selected() == assignments | {frontier: (CHATGPT_BACKEND, "synthetic-a")}
    assert (plans.claude, plans.chatgpt) == (CLAUDE, CHATGPT)
    after = _rows()
    changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
    assert changed == {f"llm.backends.{CHATGPT_BACKEND}", *consent.step_keys(frontier, online=True)}

    stale = _send(client, CHATGPT_POST, "save", loaded, model="synthetic-z", tier="tier3")
    assert "changed" in stale.text
    assert _rows() == after

    _seed({consent.ENABLED_KEY: True})
    step_row = BeautifulSoup(client.get("/models").text, "html.parser").select_one(
        '[data-testid="mo-step-tier3"]',
    )
    assert step_row.select_one('[data-testid="mo-change-tier3"]')["hx-get"] == (
        f"/models/chatgpt?steps=1&step={frontier}"
    )
    assert "ChatGPT plan" in step_row.select_one('[data-testid="mo-where-tier3"]').get_text()

    claude_view = client.get(f"/models/claude?steps=1&step={frontier}")
    restored = _send(client, CLAUDE_POST, "save", claude_view, model="haiku", tier=frontier)
    assert "Model saved." in restored.text
    assert _selected() == assignments | {frontier: (CLAUDE_BACKEND, "haiku")}
    status = BeautifulSoup(client.get("/models/claude").text, "html.parser").select_one(
        ".mo-msg.is-good",
    )
    assert status.get_text(strip=True) == "Using Claude for all online steps"


@pytest.mark.parametrize(("chatgpt", "pending"), [(None, False), (CHATGPT, True)])
def test_step_requires_models_scope_and_two_signed_in_accounts(plans, chatgpt, pending):
    client = _fresh_app()
    _seed(_approval(True))
    claude_view = client.get("/models/claude?steps=1")
    assert 'name="tier"' in claude_view.text
    before = _rows()

    invalid = _send(
        client, "/models/online/claude", "save", claude_view, model="opus", tier="tier3",
    )
    assert invalid.status_code == 400
    assert invalid.headers["X-Error-Code"] == "ONL-010"
    plans.chatgpt, plans.pending = chatgpt, pending
    refused = _send(client, CLAUDE_POST, "save", claude_view, model="opus", tier="tier3")
    assert "This Claude setup changed." in refused.text
    assert 'name="tier"' not in refused.text
    assert _rows() == before
