"""D-UI-993 amendment 7 (KF-032): a research summary reads as a refused send only when the
application itself marked the record as failed.

A successful P5 answer is the model's text. When its summary_md happens to be exactly Kestrel's
old failed-summary form ("Research failed: hosted send refused: ..."), the Orgs page, the API and
MCP show it as written, never as "nothing was sent". A record research.company marked failed
(insufficient_sources=True) that holds that form, as an older version stored it, still shows the
refusal in the person's words. The model is the real client over a mocked HTTP transport; nothing
touches the network. Invented values only.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import errors, paths
from kestrel.config import HostedMode, load_settings
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, make_async_engine
from kestrel.db.models import Org, OrgResearch, Setting
from kestrel.llm.client import LLMClient
from kestrel.research.company import research_org

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

FAILED_FORM = "Research failed: " + errors.UNREADABLE_REFUSAL
PASTE = ("Invented Larkspur Mills opened a second plant last spring.\n\n"
         "Invented Larkspur Mills is hiring a plant controller.")


def _online_settings():
    """P5 runs on tier3, here on the online backend with an invented key and Hosted mode on."""
    settings = load_settings()
    backend = settings.llm.backends["frontier"].model_copy(
        update={"api_key": "sk-or-v1-invented-research-key-0000000000000000"})
    settings.llm.backends["frontier"] = backend
    settings.llm.tiers["tier3"] = settings.llm.tiers["tier3"].model_copy(
        update={"backend": "frontier", "model": "invented/model"})
    settings.llm.hosted_mode = HostedMode(
        enabled=True, acknowledged_at="2026-10-01T00:00:00+00:00",
        acknowledged_terms=HostedMode().disclosure_terms())
    return settings


def _p5(summary_md: str) -> str:
    return json.dumps({
        "summary_md": summary_md,
        "signals": [{"category": "growth", "statement": "A second plant opened.",
                     "source_index": 1, "implication": "Hiring is likely."}],
        "unknowns": [], "angle_for_candidate": "Lead with plant finance.", "sources_used": [1],
    })


def _research(summary_md: str) -> tuple[int, OrgResearch, int]:
    """Run P5 for a new org through the real client; the provider answers once with a valid P5
    reply whose summary is `summary_md`. Returns (org id, the record, POSTs made)."""
    posts: list[bytes] = []

    def provider(request: httpx.Request) -> httpx.Response:
        if request.method != "POST":
            return httpx.Response(404)
        posts.append(request.content)
        return httpx.Response(200, json={
            "id": "invented", "model": "invented-model",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": summary_md}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    async def go():
        migrate.run_migrations()
        forget_engine()
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sm() as s:
                s.add(Setting(key="confidential_mode", value=False))
                org = Org(name="Invented Larkspur Mills", normalized_name="invented larkspur mills")
                s.add(org)
                await s.flush()
                settings = _online_settings()
                async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
                    client = LLMClient(settings, http=http)
                    record = await research_org(s, client, org, settings=settings,
                                                operator_paste=PASTE)
                await s.commit()
                return org.id, record
        finally:
            await engine.dispose()

    org_id, record = asyncio.run(go())
    return org_id, record, len(posts)


def _seed_record(summary_md: str, *, failed: bool) -> int:
    async def go():
        migrate.run_migrations()
        forget_engine()
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sm() as s:
                org = Org(name="Invented Fernhill Co", normalized_name="invented fernhill co")
                s.add(org)
                await s.flush()
                s.add(OrgResearch(org_id=org.id, summary_md=summary_md, signals=[], unknowns=[],
                                  angle=None, sources=[], insufficient_sources=failed))
                await s.commit()
                return org.id
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _three_readers(org_id: int) -> dict[str, str]:
    """The stored summary as the Orgs page, the Organization tab's JSON and MCP get_org show it."""
    from sqlalchemy import select

    from kestrel.web.company_view import redact_research
    from kestrel.web.queries import org_context

    async def read():
        engine = make_async_engine(paths.db_path())
        sm = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sm() as s:
                row = (await s.execute(select(OrgResearch).where(
                    OrgResearch.org_id == org_id))).scalars().one()
                page = redact_research(row, lambda text: text)["summary_md"]
                tab = (await org_context(s, org_id))["research"]["summary_md"]
                return page, tab
        finally:
            await engine.dispose()

    async def mcp():
        from fastmcp import Client

        from kestrel.mcp.server import build_mcp

        async with Client(build_mcp()) as c:
            return (await c.call_tool("get_org", {"org_id": org_id})).data

    page, tab = asyncio.run(read())
    forget_engine()
    data = asyncio.run(mcp())
    return {"orgs page": page, "organization tab": tab, "mcp": data["research"]["summary_md"]}


@pytest.mark.parametrize("summary", [
    pytest.param(FAILED_FORM, id="unreadable"),
    pytest.param("Research failed: " + errors.HOSTED_REFUSAL, id="held"),
    pytest.param("Research failed: " + errors.SWITCHED_OFF_REFUSAL, id="switched off"),
], )
def test_a_successful_answer_that_reads_like_a_failure_is_shown_as_written(summary):
    """The reviewer's probe: one POST, a valid P5 answer whose summary is Kestrel's old failed
    form. The record is a success, so every reader shows the model's text as it is."""
    org_id, record, posts = _research(_p5(summary))
    assert posts == 1
    assert record.insufficient_sources is False and record.summary_md == summary
    shown = _three_readers(org_id)
    assert shown == dict.fromkeys(shown, summary), shown
    for words in shown.values():
        assert "nothing was sent" not in words.lower()


CASES = [
    pytest.param(FAILED_FORM, "Research failed: " + errors.REFUSED_UNREADABLE, id="unreadable"),
    pytest.param("Research failed: " + errors.HOSTED_REFUSAL,
                 "Research failed: " + errors.REFUSED_HELD, id="held"),
    pytest.param("Research failed: " + errors.SWITCHED_OFF_REFUSAL,
                 "Research failed: " + errors.REFUSED_OFF, id="switched off"),
]


@pytest.mark.parametrize("stored,shown_as", CASES)
def test_a_failed_record_an_older_version_stored_shows_the_refusal_in_words(stored, shown_as):
    """A record the application marked failed, holding the internal refusal as an older version
    wrote it, reads in the person's words on all three readers."""
    org_id = _seed_record(stored, failed=True)
    shown = _three_readers(org_id)
    assert shown == dict.fromkeys(shown, shown_as), shown


@pytest.mark.parametrize("stored,_shown_as", CASES)
def test_the_same_text_on_a_successful_record_is_never_translated(stored, _shown_as):
    org_id = _seed_record(stored, failed=False)
    shown = _three_readers(org_id)
    assert shown == dict.fromkeys(shown, stored), shown


def test_a_failed_run_today_stores_the_words_and_shows_them_unchanged():
    """A run refused today: research.company.failed_summary writes the words itself, the record
    is marked failed, and the readers show those words as they are."""
    org_id, record, posts = _research("not json at all")
    assert posts == 2  # the answer and its repair were both unreadable
    assert record.insufficient_sources is True
    assert record.summary_md.startswith("Research failed: ")
    shown = _three_readers(org_id)
    assert shown == dict.fromkeys(shown, record.summary_md), shown


# ------------------------------- the research job's own progress line (KF-032, round 3)
def _jobs_world(monkeypatch, client_factory):
    from kestrel.research import jobs
    from kestrel.research.excerpts import Excerpt, ExcerptSet

    async def acquire(*_a, **_k):
        return ExcerptSet([
            Excerpt(1, "https://larkspur.example/about", "company_page", "A second plant."),
            Excerpt(2, "https://larkspur.example/jobs", "company_page", "Hiring a controller."),
        ])

    monkeypatch.setattr(jobs, "acquire_excerpts", acquire)
    monkeypatch.setattr(jobs, "LLMClient", client_factory)
    return jobs


async def _drain_company_job(sm, jobs) -> tuple[str, OrgResearch, list[dict]]:
    """Queue company research for a role, run the real worker drain, and return the task's
    progress, the record and the role tab's job list (research.jobs.states)."""
    from sqlalchemy import select

    from kestrel.db.models import Opportunity, Task

    async with sm() as s:
        org = Org(name="Invented Larkspur Mills", normalized_name="invented larkspur mills")
        s.add(org)
        await s.flush()
        opp = Opportunity(track="employment", opp_type="job_posting", title="Plant controller",
                          org_id=org.id)
        s.add(opp)
        await s.flush()
        await jobs.enqueue(s, opp, "company", load_settings())
        opp_id = opp.id
    await jobs.drain(sm)
    async with sm() as s:
        task = (await s.scalars(select(Task))).one()
        record = (await s.scalars(select(OrgResearch))).one()
        shown = await jobs.states(s, opp_id)
    return task.payload["progress"], record, shown


@pytest.mark.parametrize("summary", [
    pytest.param(FAILED_FORM, id="unreadable"),
    pytest.param("Research failed: " + errors.HOSTED_REFUSAL, id="held"),
    pytest.param("Research failed: anything at all", id="any text"),
])
async def test_a_successful_answer_that_reads_like_a_failure_finishes_as_complete(
        sm, monkeypatch, summary):
    """The worker runs P5 and the model answers well, with a summary that happens to start like
    Kestrel's failed form. The record is a success, so the job reads "Research complete.", never
    "needs another try", on the task and on the role's Organization tab."""
    from tests.test_research_company import _FakeP5LLM, _payload

    jobs = _jobs_world(monkeypatch, lambda settings, **_k: _FakeP5LLM(
        settings, _payload(summary_md=summary)))
    progress, record, shown = await _drain_company_job(sm, jobs)
    assert record.insufficient_sources is False and record.summary_md == summary
    assert progress == "Research complete."
    assert [job["progress"] for job in shown] == ["Research complete."]


async def test_a_failed_model_reply_still_asks_for_another_try(sm, monkeypatch):
    """The model's answer cannot be read, even after the repair: the record is marked failed and
    the job says so."""
    from tests.test_research_contacts import _FakeClient

    jobs = _jobs_world(monkeypatch, lambda *_a, **_k: _FakeClient("not json {"))
    progress, record, _shown = await _drain_company_job(sm, jobs)
    assert record.insufficient_sources is True
    assert progress == "The model reply needs another try. See Needs another try."


async def test_too_few_sources_still_reads_too_few(sm, monkeypatch):
    from kestrel.research.excerpts import ExcerptSet

    jobs = _jobs_world(monkeypatch, lambda *_a, **_k: None)

    async def one_source(*_a, **_k):
        return ExcerptSet()

    monkeypatch.setattr(jobs, "acquire_excerpts", one_source)
    progress, record, _shown = await _drain_company_job(sm, jobs)
    assert record.insufficient_sources is True and record.summary_md is None
    assert progress == "Too few public sources to rely on."
