"""run_guarded never raises for any model reply (D-LLM-990).

Invariant: a reply too deeply nested to parse, or a `message.content` that is not a string, takes
the normal path: one repair attempt, then a quarantine row that keeps the raw reply; a Tier 1
role whose reply was unusable is promoted to Tier 2 (hard rules 3 and 4). No network: client
doubles and `httpx.MockTransport` only.
"""
from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import select

from kestrel.config import load_settings
from kestrel.db.models import Evaluation, Opportunity, Quarantine, Source
from kestrel.llm.client import ChatResult, LLMClient
from kestrel.llm.guard import run_guarded
from kestrel.llm.schemas import P1Triage
from kestrel.pipeline.worker import Worker

DEEP = "[" * 20000
GOOD = {"verdict": "keep", "confidence": 0.9, "reason": "plausible", "signals": []}
MSGS = [{"role": "system", "content": "x"}, {"role": "user", "content": "y"}]


class Double:
    def __init__(self, settings, content):
        self.settings, self.content, self.calls = settings, content, 0

    async def complete(self, **kw):
        self.calls += 1
        return ChatResult(content=self.content, prompt_tokens=1, completion_tokens=1, model="m")


async def _guarded(client):
    rows: list[tuple[str, str]] = []

    async def hook(messages, raw, reason, model):
        rows.append((raw, str(reason)))

    result = await run_guarded(
        client, tier="tier1", messages=MSGS, model_cls=P1Triage, on_quarantine=hook
    )
    return result, rows


def _client(content, finish="stop"):
    sent: list[int] = []

    def handler(request):
        sent.append(1)
        return httpx.Response(200, json={
            "choices": [{"index": 0, "finish_reason": finish,
                         "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
    return LLMClient(load_settings(), http_local=http), sent


async def test_deeply_nested_reply_is_repaired_once_then_quarantined_with_the_reply():
    double = Double(load_settings(), DEEP)
    result, rows = await _guarded(double)
    assert result.ok is False
    assert result.quarantined is True
    assert double.calls == 2
    assert len(rows) == 1
    assert rows[0][0] == DEEP


@pytest.mark.parametrize("finish", ["stop", "length"])
async def test_deeply_nested_reply_through_the_client_is_quarantined_not_a_request_error(finish):
    client, sent = _client(DEEP, finish)
    result, rows = await _guarded(client)
    assert result.quarantined is True
    assert not str(result.error).startswith("request error")
    assert len(rows) == 1
    assert len(sent) == (1 if finish == "length" else 2)


async def test_object_then_deep_nesting_is_quarantined():
    content = '{"verdict":"keep","confidence":0.9,"reason":"r","signals":' + DEEP
    result, rows = await _guarded(Double(load_settings(), content))
    assert result.quarantined is True
    assert len(rows) == 1


async def test_list_of_text_parts_is_joined_and_validated():
    text = json.dumps(GOOD)
    half = len(text) // 2
    parts = [{"type": "text", "text": text[:half]}, {"type": "text", "text": text[half:]}]
    client, sent = _client(parts)
    result, rows = await _guarded(client)
    assert result.ok is True
    assert result.value.verdict == "keep"
    assert rows == []
    assert len(sent) == 1


@pytest.mark.parametrize(
    "content",
    [None, 42, True, {"verdict": "keep"}, [1, 2], [{"type": "image", "url": "u"}], [None, "x"]],
)
async def test_content_that_is_not_text_takes_the_repair_then_quarantine_path(content):
    client, sent = _client(content)
    result, rows = await _guarded(client)
    assert result.ok is False
    assert result.quarantined is True
    assert len(sent) == 2
    assert len(rows) == 1


async def _seed_one(sm) -> int:
    async with sm() as s:
        src = Source(track="employment", kind="greenhouse", name="emp", enabled=True)
        s.add(src)
        await s.flush()
        opp = Opportunity(
            track="employment", opp_type="job_posting", source_id=src.id,
            title="VP of IT [QUAR1]", comp_max=250000, comp_source="parsed",
            remote_type="hybrid", state="OH", city="Columbus", location_raw="Columbus, OH",
            seen_count=1, ghost_score=0.1, stage="new",
            description_md="Own IT leadership, budget and vendor accountability. "
            + "Details follow. " * 20,
        )
        s.add(opp)
        await s.commit()
        return opp.id


async def test_tier1_role_with_a_too_deep_reply_is_promoted_to_tier2(sm, monkeypatch):
    from tests import pipeline_fakes
    from tests.pipeline_fakes import FakeLLM

    monkeypatch.setattr(pipeline_fakes, "_p1", lambda marker: DEEP)
    opp_id = await _seed_one(sm)
    settings = load_settings()
    await Worker(sm, FakeLLM(settings), settings).run()
    async with sm() as s:
        evals = (await s.execute(
            select(Evaluation).where(Evaluation.opportunity_id == opp_id, Evaluation.tier == 1)
        )).scalars().all()
        quarantined = (await s.execute(select(Quarantine))).scalars().all()
    assert [e.forced_by for e in evals] == ["t1_quarantine_promoted"]
    assert len(quarantined) >= 1


@pytest.mark.parametrize(
    ("content", "raw"),
    [
        ({"verdict": "keep", "confidence": 0.9}, '{"verdict": "keep", "confidence": 0.9}'),
        (42, "42"),
        ([1, 2], "[1, 2]"),
        (None, "null"),
    ],
)
async def test_non_text_content_is_kept_as_the_raw_reply_in_the_quarantine_row(content, raw):
    client, sent = _client(content)
    result, rows = await _guarded(client)
    assert result.quarantined is True
    assert [r[0] for r in rows] == [raw]
    assert result.raw == raw
