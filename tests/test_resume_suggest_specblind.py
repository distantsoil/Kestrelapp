"""Spec-blind acceptance tests for issue #242, the resume_suggest task: its trigger on every
Shortlist, local and online consent, resumability, and the end-to-end guarantee that a dropped
draft (an invented fact, an overlong line, a refused repeat) is never stored or shown
(SPEC-MODULES 1.7, PROMPTS.md P18, D-DOC-961 to D-DOC-967).

INVARIANT: every line in a generated resume is the person's existing line word for word or a
story-drafted line the person approved; no unapproved or invented text reaches a resume, preview,
PDF or export; and nothing is sent to an online model unless online models are in use at that
moment AND the person confirmed this send, including retries, repairs and resume after a restart.

Written from the spec and the agreed public interface only, before any implementation existed.
Each test imports the not-yet-built names inside its own body, so each fails on its own until the
build lands. The model is a fake handed to `drain(make_client=...)` that records every call; a
transport guard records any request that would leave this computer. The threat model is
accidents by a future contributor; this test code is not a security boundary. Invented text
only."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from sqlalchemy import select, update

from kestrel.config import HostedMode
from kestrel.db.engine import get_sessionmaker
from kestrel.db.models import Setting, Task
from kestrel.llm.client import ChatResult
from tests import role_seed
from tests.letter_helpers import form_fields
from tests.pipeline_fakes import FakeLLM

pytestmark = pytest.mark.usefixtures("_isolate_data_home", "fake_pdf_maker")

_HX = {"HX-Request": "true"}
MODEL = "vendor/invented-resume-model"
OTHER_MODEL = "vendor/another-invented-model"
# The line the fake model drafts from the seeded story ("Forecasts missed by a third.",
# "Rebuilt the model.", "Error fell by half."): every word is in those sentences.
GOOD_LINE = "Rebuilt the model after forecasts missed by a third."
INVENTED_NUMBER_LINE = "Rebuilt the model and cut forecast error 40%."
OVERLONG_LINE = ("Rebuilt the model after forecasts missed by a third and the error fell by half "
                 * 4).strip()

# The ask-first dialog on the role page (SPEC-INTERFACES, role page "Generate tailored resume":
# "Your tailored resume is ready to draft. Confirm what is sent first." with the button to the
# ask-first dialog). QUESTION FOR THE BUILD: the exact routes; these follow the cover letter's
# pattern (GET the panel, post its form with the box ticked).
DIALOG = "/opportunities/{}/role/tailored-resume"
CONFIRM = "/opportunities/{}/role/tailored-resume/generate"


# ------------------------------------------------------------------------------------ plumbing
@pytest.fixture
def ids():
    return asyncio.run(role_seed.seed_async())


@pytest.fixture
def wire(monkeypatch) -> list[httpx.Request]:
    """Every request that reaches a real transport is recorded and refused."""
    sent: list[httpx.Request] = []

    async def ahandle(self, request):
        sent.append(request)
        raise httpx.ConnectError("test: the network is closed")

    def handle(self, request):
        sent.append(request)
        raise httpx.ConnectError("test: the network is closed")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", ahandle)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return sent


def _left_machine(sent: list[httpx.Request]) -> list[str]:
    return [f"{r.method} {r.url}" for r in sent if r.url.host not in ("127.0.0.1", "localhost")]


def _client():
    from fastapi.testclient import TestClient

    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False), raise_server_exceptions=False)


def _fill(schema: dict, root: dict | None = None):
    """A schema-valid value for any schema in the constrained subset (the P3 selection reply)."""
    root = root or schema
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        return _fill((root.get("$defs") or root.get("definitions") or {})[name], root)
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next(k for k in kind if k != "null")
    if kind == "object":
        props = schema.get("properties", {})
        return {k: _fill(v, root) for k, v in props.items()}
    if kind == "array":
        n = schema.get("minItems", 0)
        return [_fill(schema.get("items", {}), root) for _ in range(n)]
    if kind == "integer":
        return int(schema.get("minimum", 0))
    if kind == "number":
        return float(schema.get("minimum", 0))
    if kind == "boolean":
        return False
    return "Invented reason."


class _Model:
    """The fake model: records every call (tier, model the client was built for, repair flag)
    and answers P18 with `line` citing every sentence number it was sent, P3 with a valid
    selection. With `broken=True` every reply is unparseable, which would trigger a repair."""

    def __init__(self, line: str = GOOD_LINE, *, broken: bool = False,
                 on_call=None) -> None:
        self.line = line
        self.broken = broken
        self.on_call = on_call
        self.calls: list[dict] = []
        self.embeds = 0

    def make_client(self, settings):
        outer = self

        class _Client(FakeLLM):
            async def complete(self, *, tier, messages, schema=None, **kw):
                tcfg = self.settings.llm.tiers.get(tier)
                outer.calls.append({"tier": tier, "model": getattr(tcfg, "model", None),
                                    "repair": kw.get("repair", False), "schema": schema})
                if outer.on_call is not None:
                    await outer.on_call(len(outer.calls))
                if outer.broken:
                    return ChatResult(content="not json at all", model="fake")
                props = (schema or {}).get("properties", {})
                if "lines" in props:
                    item = props["lines"]["items"]["properties"]
                    body = {"lines": [{
                        "story": item["story"]["enum"][0],
                        "section": item["section"]["enum"][0],
                        "sentences": list(item["sentences"]["items"]["enum"]),
                        "text": outer.line,
                    }]}
                else:
                    body = _fill(schema or {"type": "object"})
                return ChatResult(content=json.dumps(body), model="fake")

            async def embed(self, texts, **kw):
                outer.embeds += 1
                return await super().embed(texts, **kw)

        return _Client(settings)


class _Stop(asyncio.Event):
    """drain's `stop`: works whether the build reads it as an Event or calls it."""

    def __call__(self) -> bool:
        return self.is_set()


async def _settings():
    from kestrel.services.setting_overrides import load_settings_with_db

    async with get_sessionmaker()() as s:
        return await load_settings_with_db(s)


def _drain(model: _Model, settings=None) -> None:
    from kestrel.docs.resume_suggest_task import drain

    async def go():
        cfg = settings if settings is not None else await _settings()
        await asyncio.wait_for(
            drain(get_sessionmaker(), cfg, make_client=model.make_client, stop=_Stop()),
            timeout=120)

    asyncio.run(go())


def _tasks(opp_id: int) -> list[Task]:
    from kestrel.docs.resume_suggest_task import TASK_TYPE

    async def go():
        async with get_sessionmaker()() as s:
            return list((await s.execute(
                select(Task).where(Task.type == TASK_TYPE, Task.opportunity_id == opp_id)
                .order_by(Task.id))).scalars())

    return asyncio.run(go())


def _live(opp_id: int):
    from kestrel.docs.resume_suggest_task import live_task

    async def go():
        async with get_sessionmaker()() as s:
            return await live_task(s, opp_id)

    return asyncio.run(go())


def _held(opp_id: int) -> bool:
    from kestrel.docs.resume_suggest_task import is_held

    task = _live(opp_id)
    assert task is not None, "no live resume_suggest task"
    return is_held(task)


def _drafts(text_part: str) -> list[tuple[str, str]]:
    from kestrel.db.models import StoryLineDraft

    async def go():
        async with get_sessionmaker()() as s:
            rows = (await s.execute(select(StoryLineDraft.text, StoryLineDraft.status))).all()
            return [(t, st) for t, st in rows if text_part in t]

    return asyncio.run(go())


def _shortlist(c, opp_id: int) -> None:
    r = c.post(f"/opportunities/{opp_id}/role/shortlist", headers=_HX)
    assert r.status_code < 400, r.text[:300]


IN_USE = {"enabled": True, "choice": "hosted", "mode": "hosted"}
NOT_IN_USE = {
    "local": {"enabled": True, "choice": "local", "mode": "local"},
    "off": {"enabled": False, "choice": "hosted", "mode": "hosted"},
}


def _put(*, enabled=True, choice=None, mode=None, model=MODEL) -> None:
    """Online acknowledged, the selection and drafting tiers on an online model, the card rows
    as given (the same rows tests/test_online_send_gate.py drives)."""

    async def go():
        rows = {
            "llm.hosted_mode.enabled": enabled,
            "llm.hosted_mode.acknowledged_at": "2026-10-01T00:00:00+00:00",
            "llm.hosted_mode.acknowledged_terms": HostedMode().disclosure_terms(),
        }
        for tier in ("tier1", "tier2", "tier3", "trigger", "docsel"):
            rows[f"llm.hosted_tiers.{tier}.backend"] = "frontier"
            rows[f"llm.hosted_tiers.{tier}.model"] = model
        if choice is not None:
            rows["setup.run_choice"] = choice
        if mode is not None:
            rows["llm.mode"] = mode
        async with get_sessionmaker()() as s:
            for key, value in rows.items():
                await s.merge(Setting(key=key, value=value))
            await s.commit()

    asyncio.run(go())


def _confirm(c, opp_id: int) -> None:
    """The person opens the ask-first dialog and posts it with the box ticked."""
    panel = c.get(DIALOG.format(opp_id), headers=_HX)
    assert panel.status_code == 200, panel.text[:300]
    form = form_fields(panel.text)
    assert form, "the dialog has no form to confirm"
    r = c.post(CONFIRM.format(opp_id), data=form, headers=_HX)
    assert r.status_code < 400, r.text[:300]


def _abandon(opp_id: int) -> None:
    """The process died while the task was leased: the lease is long expired."""
    from kestrel.docs.resume_suggest_task import TASK_TYPE

    async def go():
        async with get_sessionmaker()() as s:
            await s.execute(
                update(Task).where(Task.type == TASK_TYPE, Task.opportunity_id == opp_id)
                .values(status="leased", worker_id="a-worker-that-died", attempts=1,
                        lease_until="2000-01-01T00:00:00+00:00"))
            await s.commit()

    asyncio.run(go())


# ================================================================================ I. the trigger
def test_i_role_page_shortlist_queues_exactly_one_task_and_a_second_joins(ids):
    with _client() as c:
        _shortlist(c, ids["second"])
        assert len(_tasks(ids["second"])) == 1
        _shortlist(c, ids["second"])
    assert len(_tasks(ids["second"])) == 1
    assert _live(ids["second"]) is not None
    # Only that role.
    assert _tasks(ids["strong"]) == []


def test_i_pipeline_decision_shortlist_queues_one_task(ids):
    with _client() as c:
        r = c.post(f"/opportunities/{ids['maybe']}/decide/shortlist", headers=_HX)
        assert r.status_code < 400
        c.post(f"/opportunities/{ids['maybe']}/decide/shortlist", headers=_HX)
    assert len(_tasks(ids["maybe"])) == 1


def test_i_bulk_shortlist_of_three_roles_queues_three(ids):
    roles = [ids["strong"], ids["second"], ids["maybe"]]
    with _client() as c:
        r = c.post("/pipeline/bulk/shortlist", data={"ids": ",".join(map(str, roles))},
                   headers=_HX)
        assert r.status_code < 400
    for oid in roles:
        assert len(_tasks(oid)) == 1, oid


def test_i_removing_from_the_shortlist_cancels_a_task_that_has_not_started(ids):
    from kestrel.queue.queue import LIVE_STATUSES

    with _client() as c:
        _shortlist(c, ids["second"])
        assert _live(ids["second"]) is not None
        r = c.post(f"/opportunities/{ids['second']}/role/unshortlist", headers=_HX)
        assert r.status_code < 400
    assert _live(ids["second"]) is None
    assert all(t.status not in LIVE_STATUSES for t in _tasks(ids["second"]))
    model = _Model()
    _drain(model)
    assert model.calls == []


# ============================================================================ J. consent, local
def test_j_on_this_computer_the_task_runs_with_no_confirmation(ids, wire):
    with _client() as c:
        _shortlist(c, ids["second"])
    assert _held(ids["second"]) is False
    model = _Model()
    _drain(model)
    assert model.calls, "the local task never called the model"
    assert {call["tier"] for call in model.calls} <= {"docsel", "tier3"}
    assert _live(ids["second"]) is None
    assert _left_machine(wire) == []


# =========================================================================== K. consent, online
def test_k_online_task_is_held_and_drain_never_calls_the_model(ids, wire, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
    assert _held(ids["second"]) is True
    model = _Model()
    _drain(model)
    _drain(model)
    assert model.calls == []
    assert _held(ids["second"]) is True
    assert _left_machine(wire) == []


def test_k_after_the_confirmed_form_it_runs_once(ids, wire, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    model = _Model()
    with _client() as c:
        _shortlist(c, ids["second"])
        _confirm(c, ids["second"])
    assert model.calls == []  # confirming queues; only the worker sends
    _drain(model)
    first = len(model.calls)
    assert first >= 1
    assert {call["model"] for call in model.calls} == {MODEL}
    _drain(model)
    assert len(model.calls) == first
    assert _live(ids["second"]) is None


@pytest.mark.parametrize("state", sorted(NOT_IN_USE))
@pytest.mark.parametrize("stale_cycle", [False, True], ids=["fresh", "running-cycle"])
def test_k_online_switched_off_after_confirmation_sends_nothing(
    ids, wire, monkeypatch, state, stale_cycle
):
    """Confirmed, then On this computer chosen or online switched off. Nothing is sent, also
    when the fake reply would trigger a repair, and also for a drain that loaded its settings
    while online was still in use."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
        _confirm(c, ids["second"])
    cycle = asyncio.run(_settings()) if stale_cycle else None
    _put(**NOT_IN_USE[state])
    model = _Model(broken=True)
    _drain(model, cycle)
    assert [call for call in model.calls if call["model"] == MODEL] == []
    assert not any(call["repair"] for call in model.calls if call["model"] == MODEL)
    assert _left_machine(wire) == []


def test_k_a_changed_model_after_confirmation_holds_it_again(ids, wire, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
        _confirm(c, ids["second"])
    _put(**IN_USE, model=OTHER_MODEL)
    model = _Model()
    _drain(model)
    assert model.calls == []
    assert _held(ids["second"]) is True
    assert _left_machine(wire) == []


def test_k_an_online_task_stopped_mid_send_is_not_rerun_by_itself(ids, wire, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
        _confirm(c, ids["second"])
    _abandon(ids["second"])
    model = _Model()
    _drain(model)
    _drain(model)
    assert model.calls == []
    assert _left_machine(wire) == []
    assert all(t.status != "done" for t in _tasks(ids["second"]))


# ============================================================================== L. resumable
def test_l_a_local_task_abandoned_mid_lease_runs_again_on_the_next_drain(ids, wire):
    with _client() as c:
        _shortlist(c, ids["second"])
    _abandon(ids["second"])
    model = _Model()
    _drain(model)
    assert model.calls, "the abandoned local task was not run again"
    assert _live(ids["second"]) is None
    assert [t.status for t in _tasks(ids["second"])] == ["done"]


# =================================== end to end: dropped drafts never stored, refused never back
def test_e2e_a_good_line_is_stored_pending_never_on_the_resume(ids, wire):
    """The positive control for the drop tests below: the same pipeline stores a clean draft."""
    from kestrel.db.models import DocRender, StoryLineDraft
    from kestrel.docs.catalog import load_catalog, resolve
    from kestrel.docs.render import render_html

    with _client() as c:
        _shortlist(c, ids["second"])
    _drain(_Model(GOOD_LINE))
    assert _drafts(GOOD_LINE) == [(GOOD_LINE, "pending")]

    async def printed():
        async with get_sessionmaker()() as s:
            d = (await s.execute(select(StoryLineDraft))).scalars().one()
            render = await s.get(DocRender, d.doc_render_id)
            doc = resolve(await load_catalog(s, render.doc_master_id), render.config or {})
            return doc.bullet_texts(), render_html(doc), json.dumps(render.config)

    lines, html, config = asyncio.run(printed())
    assert GOOD_LINE not in lines
    assert GOOD_LINE not in html
    assert GOOD_LINE not in config


def test_e2e_an_invented_number_is_dropped_and_never_stored(ids, wire):
    with _client() as c:
        _shortlist(c, ids["second"])
    model = _Model(INVENTED_NUMBER_LINE)
    _drain(model)
    assert any(call["tier"] == "tier3" for call in model.calls)
    assert _drafts("40%") == []


def test_e2e_an_overlong_line_is_dropped_never_cut(ids, wire):
    assert len(OVERLONG_LINE) > 220
    with _client() as c:
        _shortlist(c, ids["second"])
    model = _Model(OVERLONG_LINE)
    _drain(model)
    assert any(call["tier"] == "tier3" for call in model.calls)
    assert _drafts("Rebuilt the model after forecasts") == []


def test_h_after_refuse_a_later_run_offering_the_same_text_drops_it(ids, wire):
    from kestrel.db.models import StoryLineDraft
    from kestrel.docs.story_lines import refuse

    with _client() as c:
        _shortlist(c, ids["second"])
        _drain(_Model(GOOD_LINE))
        assert _drafts(GOOD_LINE) == [(GOOD_LINE, "pending")]

        async def no_thanks():
            async with get_sessionmaker()() as s:
                d = (await s.execute(select(StoryLineDraft))).scalars().one()
                await refuse(s, d.id)
                await s.commit()

        asyncio.run(no_thanks())
        # A later run for the same role: off the shortlist and on again.
        c.post(f"/opportunities/{ids['second']}/role/unshortlist", headers=_HX)
        _shortlist(c, ids["second"])
        assert _live(ids["second"]) is not None
    _drain(_Model(GOOD_LINE))
    assert _drafts(GOOD_LINE) == [(GOOD_LINE, "refused")]
