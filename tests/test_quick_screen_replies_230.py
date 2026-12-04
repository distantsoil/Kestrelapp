"""#230 step 7, the one visible change (D-ARCH-17; owner item 88, question 5): the model check's
quick screen restores and checks its replies like every other online send (D-PRIV-1).

Before, the quick screen coded the employer for the send and then read the reply as it came.
Now the send plan's seal carries the code book into the guard, so:
  - a reply that carries a piece of a stand-in code is a failed attempt (one repair, then
    quarantine), where it used to be accepted as a valid first answer;
  - a reply that carries a whole code has it restored and is accepted, as before;
  - what the repair quotes back (the model's reply, the reason) goes coded, where a reply that
    named the employer used to go back by name.

All names and text are invented. A client double stands in for the model; nothing is sent.
"""

from __future__ import annotations

import json

import pytest

from kestrel.bench import check
from kestrel.config import load_settings
from kestrel.llm.client import ChatResult
from kestrel.pipeline import _shared
from kestrel.pipeline._shared import SendPlan
from kestrel.privacy import _LIVE, Employer, EmployerMap
from tests.test_bench import _consulting_rows, _employment_rows, _write_goldset

EMPLOYER = "Invented Quillfeather Works"
ITEMS = 4


@pytest.fixture
def settings():
    s = load_settings()
    s.llm.tiers["tier1"] = s.llm.tiers["tier1"].model_copy(update={"model": "cur-quick"})
    return s


@pytest.fixture
def online_plan(monkeypatch, tmp_path):
    """Gold roles that name the employer, and a send plan that hides it: what the quick screen
    gets when the candidate is an online model and Confidential mode is on."""
    for track, rows in (("employment", _employment_rows()), ("consulting", _consulting_rows())):
        for row in rows:
            row["description_md"] += f" The night desk is run by {EMPLOYER}."
        _write_goldset(tmp_path, track, rows)

    async def plan_client_send(client, tier, **_kw):
        return SendPlan(external=True, mapping=EmployerMap(
            [Employer(name=EMPLOYER, shown_as="a print workshop")]))

    monkeypatch.setattr(_shared, "plan_client_send", plan_client_send)
    return tmp_path


def _triage(reason: str) -> str:
    return json.dumps({"verdict": "keep", "confidence": 0.9, "reason": reason, "signals": []})


class _Model:
    """A client double. `answer(code, is_repair)` writes each reply from the stand-in code the
    request carried."""

    def __init__(self, settings, answer) -> None:
        self.settings, self.answer = settings, answer
        self.sent: list[str] = []

    async def complete(self, *, tier, messages, **_kw) -> ChatResult:
        text = "\n".join(m.get("content") or "" for m in messages)
        self.sent.append(text)
        code = next(c for c in _LIVE if c in text)
        is_repair = any(m.get("role") == "assistant" for m in messages)
        return ChatResult(content=self.answer(code, is_repair), prompt_tokens=1,
                          completion_tokens=1, latency_ms=1, model="m")


async def _screen(settings, gold_dir, answer):
    made: list[_Model] = []

    def make(s):
        made.append(_Model(s, answer))
        return made[-1]

    out = await check.default_runner(make, gold_dir=gold_dir)("quick_screen", "m", settings, None)
    return out, made[0]


async def test_a_reply_with_a_piece_of_a_code_is_a_failed_attempt(settings, online_plan):
    def answer(code, is_repair):
        return _triage("a plain reason" if is_repair else f"it mentions {code[:6]} twice")

    out, model = await _screen(settings, online_plan, answer)
    assert out.n == ITEMS
    assert len(model.sent) == 2 * ITEMS  # each first reply got its one repair
    assert out.first_attempt_valid == 0.0
    assert out.quarantined == 0
    assert all(EMPLOYER not in text for text in model.sent)


async def test_a_piece_of_a_code_in_both_replies_is_quarantined_and_counts_as_keep(
        settings, online_plan):
    out, model = await _screen(
        settings, online_plan, lambda code, _repair: _triage(f"it mentions {code[:6]}"))
    assert (out.n, out.quarantined, out.first_attempt_valid) == (ITEMS, ITEMS, 0.0)
    assert len(model.sent) == 2 * ITEMS
    keeps = sum(1 for r in _employment_rows() + _consulting_rows() if r["gold_verdict"] != "pass")
    assert out.agreement == keeps / ITEMS  # hard rule 4: a quarantined screen says keep


async def test_a_reply_with_a_whole_code_is_restored_and_accepted(settings, online_plan):
    out, model = await _screen(
        settings, online_plan, lambda code, _repair: _triage(f"a role at {code}"))
    assert (out.n, out.quarantined, out.first_attempt_valid) == (ITEMS, 0, 1.0)
    assert len(model.sent) == ITEMS


async def test_the_repair_quotes_the_reply_back_coded(settings, online_plan):
    def answer(_code, is_repair):
        return _triage("fine") if is_repair else f"I think this is {EMPLOYER}, not JSON."

    out, model = await _screen(settings, online_plan, answer)
    assert (out.n, out.quarantined) == (ITEMS, 0)
    assert len(model.sent) == 2 * ITEMS
    named = [text for text in model.sent if EMPLOYER in text]
    assert named == []


async def test_with_nothing_to_hide_the_quick_screen_is_as_it_was(settings, tmp_path):
    _write_goldset(tmp_path, "employment", _employment_rows())
    _write_goldset(tmp_path, "consulting", _consulting_rows())

    class Plain(_Model):
        async def complete(self, *, tier, messages, **_kw) -> ChatResult:
            self.sent.append("\n".join(m.get("content") or "" for m in messages))
            return ChatResult(content=_triage("r"), prompt_tokens=1, completion_tokens=1,
                              latency_ms=1, model="m")

    made: list[Plain] = []

    def make(s):
        made.append(Plain(s, None))
        return made[-1]

    out = await check.default_runner(make, gold_dir=tmp_path)("quick_screen", "m", settings, None)
    assert (out.n, out.quarantined, out.first_attempt_valid) == (ITEMS, 0, 1.0)
    assert len(made[0].sent) == ITEMS


# ------------------------------------------------- review round 1 (D-ARCH-17 addendum)
async def test_the_first_request_is_the_one_sent_before_the_seal(monkeypatch, tmp_path):
    """Only the reply handling changed: each first request of a quick screen is byte for byte
    what the commit before sent for the same coded messages, the schema included. The employer
    here is named like a schema word ("keep"), the one case where coding the schema would show."""
    import httpx

    from kestrel.config import HostedMode
    from kestrel.llm import guard
    from kestrel.llm.client import LLMClient

    for track, rows in (("employment", _employment_rows()), ("consulting", _consulting_rows())):
        _write_goldset(tmp_path, track, rows)

    async def plan_client_send(client, tier, **_kw):
        return SendPlan(external=True, mapping=EmployerMap(
            [Employer(name="keep", shown_as="a print workshop")]))

    monkeypatch.setattr(_shared, "plan_client_send", plan_client_send)
    settings = load_settings()
    settings.llm.backends["frontier"] = settings.llm.backends["frontier"].model_copy(
        update={"api_key": "sk-or-v1-invented-quick-screen-key-0000000000"})
    settings.llm.tiers["tier1"] = settings.llm.tiers["tier1"].model_copy(
        update={"backend": "frontier", "model": "vendor/invented-quick-model"})
    settings.llm.hosted_mode = HostedMode(
        enabled=True, acknowledged_at="2026-10-01T00:00:00+00:00",
        acknowledged_terms=HostedMode().disclosure_terms())

    def wire(seen):
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={
                "id": "invented", "model": "m",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": _triage("r")}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
        return httpx.MockTransport(handler)

    asked: list[tuple] = []
    real_run_prompt = guard.run_prompt

    async def recording(client, spec, messages, **kw):
        asked.append((client, spec, list(messages)))
        return await real_run_prompt(client, spec, messages, **kw)

    monkeypatch.setattr(guard, "run_prompt", recording)
    now: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=wire(now)) as http:
        out = await check.default_runner(lambda s: LLMClient(s, http=http), gold_dir=tmp_path)(
            "quick_screen", "vendor/invented-quick-model", settings, None)
    assert out.n == ITEMS and len(now) == ITEMS == len(asked)

    # The commit before: `run_prompt(client, spec, sent)`, the coded messages and nothing else.
    before: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=wire(before)) as http:
        for client, spec, sent in asked:
            await real_run_prompt(LLMClient(client.settings, http=http), spec, sent)
    assert [r.content for r in now] == [r.content for r in before]
    assert [(r.method, str(r.url), dict(r.headers)) for r in now] == [
        (r.method, str(r.url), dict(r.headers)) for r in before]
    schema = json.loads(now[0].content)["response_format"]["json_schema"]["schema"]
    assert schema["properties"]["verdict"]["enum"] == ["keep", "kill"]
