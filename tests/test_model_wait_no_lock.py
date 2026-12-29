"""D-DB-39841, D-DB-39845: nothing holds the database write lock while a model, an employer's page
or an online service is answering or a PDF is being made, so a page save made then goes through.

The probe is a second plain SQLite connection that takes the write lock with no wait, from inside
the model call, the web request or the PDF maker. Offline: the model and the web are fakes;
invented text only."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from datetime import time
from html import unescape

import pytest
import respx
from httpx import ASGITransport, AsyncClient, ConnectError, ReadTimeout, Response
from sqlalchemy import select

from kestrel import paths
from kestrel.config import get_settings
from kestrel.db.base import utcnow_iso
from kestrel.db.engine import get_sessionmaker
from kestrel.db.models import (
    DocMaster,
    DocRender,
    Evaluation,
    Notification,
    Opportunity,
    Org,
    Source,
    StoryLineDraft,
)
from kestrel.ingest import board_discovery as bd
from kestrel.ingest.base import RawPosting
from kestrel.ingest.http import HttpClient
from kestrel.ingest.runner import run_source
from kestrel.llm import consent
from kestrel.pipeline.tasks import enqueue_once
from kestrel.pipeline.tier1 import handle_t1
from kestrel.pipeline.worker import Worker
from kestrel.queue.rescore import enqueue_rescore
from kestrel.services import hosted_models as hm
from kestrel.services import tier0_override
from tests import test_hosted_overrides as ho
from tests import test_remoterocketship as rr
from tests import test_resume_suggest_specblind as rs
from tests.test_board_discovery import _posting, _search, _StubJobSpy
from tests.test_notifications import _quiet_settings
from tests.test_resume_suggest_specblind import ids, wire  # noqa: F401 - fixtures
from tests.test_score_again import _drain, _RecordingLLM
from tests.test_score_anyway import _REASON, _director

# These tests need a populated profile; with no profile.yml it is empty (D-PROF-4).
pytestmark = pytest.mark.usefixtures("example_operator_profile")


def _db_file(sm) -> str:
    return sm.kw["bind"].url.database


def _can_save(db_file: str) -> str:
    """"free", or what SQLite says to a page that wants to save right now."""
    conn = sqlite3.connect(db_file, timeout=0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return "free"
    except sqlite3.OperationalError as exc:
        return str(exc)
    finally:
        conn.close()


async def _role(sm, **kw) -> int:
    """A role with its company, as a scan stores it: the step looks the company up."""
    async with sm() as s:
        org = Org(name="Larkspur Logistics", normalized_name="larkspur logistics")
        s.add(org)
        await s.commit()
    return await _director(sm, org_id=org.id, org_name=org.name, **kw)


class _Killed(BaseException):
    """What a process kill looks like to the code: nothing in the step catches it."""


class _Probing(_RecordingLLM):
    """Records whether a page could save while each model call was waiting."""

    def __init__(self, settings, db_file: str, *, die: bool = False) -> None:
        super().__init__(settings)
        self.db_file, self.die = db_file, die
        self.seen: list[tuple[str, str]] = []

    async def complete(self, *, tier, messages, **kw):
        self.seen.append((tier, _can_save(self.db_file)))
        if self.die:
            raise _Killed
        return await super().complete(tier=tier, messages=messages, **kw)


# ----------------------------------------------------------------------- Score this role anyway
async def test_score_anyway_lets_a_page_save_while_the_model_answers(sm):
    settings = get_settings()
    oid = await _role(sm)
    async with sm() as s:
        await enqueue_rescore(s, [oid], tier0_anyway=True)
        await s.commit()
    llm = _Probing(settings, _db_file(sm))
    await _drain(Worker(sm, llm, settings), "t1")
    assert llm.seen == [("tier1", "free")]
    async with sm() as s:  # recorded with the result, as before
        rec = await tier0_override.get(s, oid)
        assert rec["rule"] == "seniority_floor" and rec["reason"] == _REASON
        assert (await s.get(Opportunity, oid)).stage in ("t1_pass", "t1_reject")


async def test_score_anyway_killed_in_the_model_call_leaves_nothing_behind(sm):
    settings = get_settings()
    oid = await _role(sm)
    with pytest.raises(_Killed):
        await handle_t1(
            sm, _Probing(settings, _db_file(sm), die=True), settings, opportunity_id=oid,
            profiles={}, rescore=True, tier0_override=True,
        )
    async with sm() as s:
        assert await tier0_override.get(s, oid) is None
        role = await s.get(Opportunity, oid)
        assert (role.stage, role.stage_reason) == ("t0_reject", _REASON)
        assert (await s.execute(select(Evaluation))).scalars().all() == []


async def test_score_anyway_records_the_choice_with_a_reply_nobody_can_read(sm):
    """The result that is kept without a verdict carries the record too."""
    settings = get_settings()
    oid = await _role(sm)
    async with sm() as s:
        await enqueue_rescore(s, [oid], tier0_anyway=True)
        await s.commit()

    class _Prose(_Probing):
        async def complete(self, *, tier, messages, **kw):
            from kestrel.llm.client import ChatResult

            await super().complete(tier=tier, messages=messages, **kw)
            return ChatResult(content="not json at all", model="fake")

    llm = _Prose(settings, _db_file(sm))
    await _drain(Worker(sm, llm, settings), "t1")
    assert len(llm.seen) >= 1 and {state for _t, state in llm.seen} == {"free"}
    async with sm() as s:
        assert (await tier0_override.get(s, oid))["reason"] == _REASON
        assert (await s.get(Opportunity, oid)).stage == "t1_pass"  # kept, hard rule 4


async def test_ordinary_scoring_lets_a_page_save_and_records_no_choice(sm):
    settings = get_settings()
    oid = await _role(sm, stage="t0_pass", stage_reason=None, pre_score=0.5)
    async with sm() as s:
        await enqueue_once(s, "t1", oid)
        await s.commit()
    llm = _Probing(settings, _db_file(sm))
    worker = Worker(sm, llm, settings)
    await _drain(worker, "t1")
    await _drain(worker, "t2")
    assert llm.seen == [("tier1", "free"), ("tier2", "free")]
    async with sm() as s:
        assert await tier0_override.get(s, oid) is None
        assert (await s.get(Opportunity, oid)).stage == "t2_done"


# ------------------------------------------------------------------------------ tailored resume
def _resume_rows(opp_id: int) -> tuple[list, list]:
    async def go():
        async with get_sessionmaker()() as s:
            return tuple([
                list((await s.execute(select(m).where(m.opportunity_id == opp_id))).scalars())
                for m in (DocRender, StoryLineDraft)
            ])

    return asyncio.run(go())


@pytest.mark.usefixtures("fake_pdf_maker")
def test_drafting_a_tailored_resume_lets_a_page_save(ids, wire):  # noqa: F811
    seen: list[str] = []

    async def on_call(_n: int) -> None:
        seen.append(_can_save(str(paths.db_path())))

    with rs._client() as c:
        rs._shortlist(c, ids["second"])
    before = len(_resume_rows(ids["second"])[0])
    model = rs._Model(on_call=on_call)
    rs._drain(model)
    asked = ["lines" in (c["schema"] or {}).get("properties", {}) for c in model.calls]
    assert asked == [False, True]  # the selection, then the story lines
    assert seen == ["free", "free"]
    renders, drafts = _resume_rows(ids["second"])
    assert len(renders) == before + 1
    assert [d.text for d in drafts] == [rs.GOOD_LINE]
    assert drafts[0].doc_render_id == max(r.id for r in renders)


@pytest.mark.usefixtures("fake_pdf_maker")
def test_a_tailored_resume_whose_lines_fail_is_still_stored(ids, wire):  # noqa: F811
    """Unchanged: the selection is kept when the story lines cannot be read."""
    class _LinesBroken(rs._Model):
        def make_client(self, settings):
            client = super().make_client(settings)
            real = client.complete

            async def complete(*, tier, messages, schema=None, **kw):
                self.broken = "lines" in (schema or {}).get("properties", {})
                return await real(tier=tier, messages=messages, schema=schema, **kw)

            client.complete = complete
            return client

    with rs._client() as c:
        rs._shortlist(c, ids["second"])
    before = len(_resume_rows(ids["second"])[0])
    rs._drain(_LinesBroken())
    renders, drafts = _resume_rows(ids["second"])
    assert len(renders) == before + 1 and drafts == []


# --------------------------------------------------------------------------------------- a scan
@respx.mock
async def test_reading_employer_pages_in_a_scan_lets_a_page_save(sm, monkeypatch):
    monkeypatch.setenv("REMOTEROCKETSHIP_API_KEY", rr.KEY)
    seen: list[str] = []

    def page(_request):
        seen.append(_can_save(_db_file(sm)))
        return Response(200, text=rr.LDJSON, headers={"content-type": "text/html"})

    respx.post(rr.API).mock(return_value=Response(200, json=rr._page(1, False)))
    respx.get("https://careers.fabrikam.example.com/robots.txt").mock(
        return_value=Response(200, text="User-agent: *\nDisallow:\n"))
    respx.get(rr.EMPLOYER_URL).mock(side_effect=page)
    src = await rr._source(sm)
    async with rr._http(robots=True) as http:
        out = await run_source(sm, src.id, http=http)
    assert seen == ["free"]
    assert (out.status, out.counts["boards_found"], out.counts["pages_read"]) == ("ok", 2, 1)


@pytest.mark.parametrize("failures", [0, 2])
@respx.mock
async def test_following_a_short_link_after_a_search_lets_a_page_save(sm, monkeypatch, failures):
    """A search that failed before and works now has its failure count to clear."""
    import kestrel.ingest.runner as runner_mod

    seen: list[str] = []

    def hop(_request):
        seen.append(_can_save(_db_file(sm)))
        return Response(302, headers={
            "location": "https://boards.greenhouse.io/northwind/jobs/4012345"})

    respx.get("https://grnh.se/abc123").mock(side_effect=hop)
    search = await _search(sm)
    async with sm() as s:
        (await s.get(Source, search.id)).consecutive_failures = failures
        await s.commit()
    monkeypatch.setattr(
        runner_mod, "get_adapter", lambda kind: _StubJobSpy([_posting(1, "https://grnh.se/abc123")]))
    async with HttpClient(user_agent="test", respect_robots=False) as http:
        out = await run_source(sm, search.id, http=http)
    assert seen == ["free"]
    assert (out.status, out.counts["boards_found"]) == ("ok", 1)
    async with sm() as s:
        assert (await s.get(Source, search.id)).consecutive_failures == 0


@respx.mock
async def test_an_employer_page_that_fails_still_leaves_the_boards(sm):
    """Unchanged: a page that does not answer costs that page, never the boards beside it."""
    from kestrel.ingest import employer_links

    respx.get("https://careers.example.com/jobs/1").mock(side_effect=ConnectError("down"))
    search = await _search(sm)
    links = [RawPosting(url="https://jobs.lever.co/ridgeline/abc"),
             RawPosting(url="https://careers.example.com/jobs/1")]
    async with HttpClient(user_agent="test", respect_robots=False) as http, sm() as s:
        postings, counts = await employer_links.resolve(
            s, links, source=await s.get(Source, search.id), http=http)
        await s.commit()
    assert postings == [] and (counts["boards_found"], counts["unreadable"]) == (1, 1)
    async with sm() as s:
        found = (await s.execute(select(Source).where(Source.origin == bd.DISCOVERED))).scalars()
        assert [f.kind for f in found] == ["lever"]


# ------------------------------------------------------------- Settings: the model a step runs
_OTHER = "invented/saved-meanwhile"


@pytest.fixture
def connected(monkeypatch):
    """The app with OpenRouter connected and no model list in memory, as after a restart."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key")
    client = ho._fresh_app()
    with respx.mock as router:
        ho._connect(client, router)
    hm.clear_cache()
    monkeypatch.setattr(hm, "STATE_LOCK", asyncio.Lock())  # not bound to another test's loop
    yield client
    hm.clear_cache()


def _save_meanwhile() -> str:
    """Another page records a model's abilities and commits: "saved", or what SQLite says."""
    conn = sqlite3.connect(paths.db_path(), timeout=0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        (raw,) = conn.execute("SELECT value FROM setting WHERE key = ?", (hm.CAPS_KEY,)).fetchone()
        caps = {**json.loads(raw), _OTHER: {"json_mode": "schema"}}
        conn.execute("UPDATE setting SET value = ? WHERE key = ?", (json.dumps(caps), hm.CAPS_KEY))
        conn.execute("COMMIT")
        return "saved"
    except sqlite3.OperationalError as exc:
        return str(exc)
    finally:
        conn.close()


def _stored(key: str):
    with contextlib.closing(sqlite3.connect(paths.db_path())) as conn:
        row = conn.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _stored_caps() -> dict:
    return _stored(hm.CAPS_KEY)


_PER_STEP, _ONE_MODEL = "/settings/hosted/tiers", "/settings/hosted/model"
_SAVES = {
    _PER_STEP: ({"backend.tier2": "frontier", "model.tier2": ho._PAID,
                 "backend.docsel": "local"},
                f"Saved: tier2: frontier/{ho._PAID}; docsel: stays local."),
    _ONE_MODEL: ({"backend": "frontier", "model": ho._PAID, "zdr": "on"},
                 f"Deeper reads now use {ho._PAID} on "),
}


def _step_model(path: str) -> str:
    llm = ho._db_settings().llm
    return (llm.hosted_tiers["tier2"] if path == _PER_STEP else llm.tiers["frontier"]).model


@pytest.mark.parametrize("answer", ["the list", "an error", "no answer in time"])
@pytest.mark.parametrize("path", [_PER_STEP, _ONE_MODEL])
def test_saving_a_steps_model_lets_a_page_save_while_the_list_is_fetched(connected, path, answer):
    """The save says and stores the same whatever the service answers, asks it once, and keeps
    what the other page saved meanwhile."""
    seen: list[str] = []

    def listing(_request):
        seen.append(_save_meanwhile())
        if answer == "no answer in time":
            raise ReadTimeout("slow")
        return Response(200, json=ho._FIXTURE) if answer == "the list" else Response(503)

    form, said = _SAVES[path]
    with respx.mock as router:
        ho._mock(router).mock(side_effect=listing)
        page = connected.post(path, data=form)
    assert seen == ["saved"]
    assert page.status_code == 200 and said in unescape(page.text)
    assert _step_model(path) == ho._PAID
    caps = _stored_caps()
    assert caps[_OTHER] == {"json_mode": "schema"}
    assert caps[ho._PAID]["json_mode"] == ("schema" if answer == "the list" else "unknown")


@pytest.mark.parametrize(("path", "form", "said"), [
    (_PER_STEP, {"backend.tier2": "nowhere", "model.tier2": ho._PAID}, "unknown online service"),
    (_PER_STEP, {"backend.tier2": "frontier", "model.tier2": ""}, "a model id is required"),
    (_PER_STEP, {"backend.docsel": "local"}, "Saved: docsel: stays local."),
    (_ONE_MODEL, {"backend": "nowhere", "model": ho._PAID}, "Pick an external backend"),
    (_ONE_MODEL, {"backend": "frontier", "model": ""}, "Pick an external backend"),
])
def test_a_save_with_no_online_model_in_it_asks_the_service_nothing(connected, path, form, said):
    with respx.mock as router:
        route = ho._mock(router)
        page = connected.post(path, data=form)
        assert route.call_count == 0
    assert said in unescape(page.text)


@pytest.mark.parametrize("path", [_PER_STEP, _ONE_MODEL])
def test_with_online_models_off_the_save_is_kept_and_nothing_is_sent(connected, path):
    async def off():
        async with get_sessionmaker()() as s:
            await consent.turn_off(s)
            await s.commit()

    asyncio.run(off())
    form, said = _SAVES[path]
    with respx.mock as router:
        route = ho._mock(router)
        page = connected.post(path, data=form)
        assert route.call_count == 0
    assert said in unescape(page.text) and _step_model(path) == ho._PAID
    assert _stored_caps()[ho._PAID]["json_mode"] == "unknown"


SAVED_SINCE = ("A newer choice was saved while this one was finishing. "
               "This page shows what is saved.")
_ROWS = {_PER_STEP: "llm.hosted_tiers.tier2.model", _ONE_MODEL: "llm.tiers.frontier.model"}


def _while_the_list_is_fetched(client, path: str, form: dict, other) -> tuple:
    """Press Save, and start `other(http)` while the service's list is on its way. The list comes
    when `other` is done, or after 5 s when it had to wait for this save, which fails the test."""
    app, started, in_time = client.app, [], []

    async def during():
        transport = ASGITransport(app=app, client=("127.0.0.1", 5))
        async with AsyncClient(transport=transport, base_url=str(client.base_url)) as http:
            return await other(http)

    async def listing(_request):
        if not started:
            started.append(asyncio.ensure_future(during()))
            done, _waiting = await asyncio.wait(started, timeout=5)
            in_time.append(bool(done))
        return Response(200, json=ho._FIXTURE)

    async def result():
        return await started[0]

    with client, respx.mock as router:
        ho._mock(router).mock(side_effect=listing)
        page = client.post(path, data=form)
        answer = client.portal.call(result)
    assert in_time == [True], "the other press had to wait for the service"
    return page, answer


def _an_older_save_still_waiting(client, path: str, first: dict, second: dict) -> tuple[str, str]:
    """The pages of the older press and of the newer one, saved while the older one waited."""
    async def newer(http):
        return await http.post(path, data=second)

    older, page = _while_the_list_is_fetched(client, path, first, newer)
    assert older.status_code == page.status_code == 200
    said = unescape(older.text)
    assert SAVED_SINCE in said
    assert "Deeper reads now use" not in said and "Saved: " not in said
    return said, unescape(page.text)


@pytest.mark.parametrize("model", [ho._JSON_MODE, ho._PAID])  # PAID: only the options differ
def test_the_choice_saved_last_stays_whole_when_an_older_save_is_still_waiting(connected, model):
    older, page = _an_older_save_still_waiting(
        connected, _ONE_MODEL,
        {"backend": "frontier", "model": ho._PAID, "data_collection": "allow"},
        {"backend": "frontier", "model": model, "zdr": "on", "data_collection": "deny"})
    hosted = ho._db_settings().llm.backends["frontier"].hosted
    assert (_stored(_ROWS[_ONE_MODEL]), hosted.zdr, hosted.data_collection) == (model, True, "deny")
    assert f"Deeper reads now use {model} on " in page
    assert f'name="model" list="hosted-models" value="{model}"' in older


@pytest.mark.parametrize(("second", "stored", "shown"), [
    ({"backend.tier2": "frontier", "model.tier2": ho._JSON_MODE}, ho._JSON_MODE,
     '<option value="frontier" selected>'),
    ({"backend.tier2": "local"}, None, '<option value="local" selected>'),
])
def test_the_step_saved_last_stays_when_an_older_save_is_still_waiting(
    connected, second, stored, shown,
):
    older, page = _an_older_save_still_waiting(
        connected, _PER_STEP, {"backend.tier2": "frontier", "model.tier2": ho._PAID}, second)
    assert _stored(_ROWS[_PER_STEP]) == stored
    assert "Saved: tier2: " in page
    assert shown in older.split('name="backend.tier2"')[1].split("</select>")[0]


@pytest.mark.parametrize("path", [_PER_STEP, _ONE_MODEL])
def test_online_turned_off_while_the_list_is_fetched_is_done_at_once_and_stays_off(
    connected, path,
):
    async def off(http):
        assert not hm.STATE_LOCK.locked()
        page = await http.post("/settings/hosted/mode", data={"action": "off"})
        return page.status_code, _stored(consent.ENABLED_KEY)

    form, _said = _SAVES[path]
    page, during = _while_the_list_is_fetched(connected, path, form, off)
    assert during == (200, False)
    assert page.status_code == 200 and _stored(consent.ENABLED_KEY) is False
    assert _step_model(path) == ho._PAID


@pytest.mark.parametrize("path", [_PER_STEP, _ONE_MODEL])
def test_a_choice_is_stored_whole_before_the_service_is_asked(connected, path):
    """So a Kestrel closed during the wait has the choice, and sends in the safe JSON mode."""
    async def look(_http):
        return _stored(_ROWS[path]), _stored_caps()[ho._PAID]["json_mode"]

    _page, during = _while_the_list_is_fetched(connected, path, _SAVES[path][0], look)
    assert during == (ho._PAID, "unknown")
    assert _stored_caps()[ho._PAID]["json_mode"] == "schema"


@pytest.mark.parametrize("path", [_PER_STEP, _ONE_MODEL])
def test_a_saved_choice_is_not_called_failed_when_only_the_abilities_cannot_be_stored(
    connected, path,
):
    held = sqlite3.connect(paths.db_path(), isolation_level=None, check_same_thread=False)

    async def hold(_http):
        held.execute("BEGIN IMMEDIATE")

    form, said = _SAVES[path]
    try:
        page, _during = _while_the_list_is_fetched(connected, path, form, hold)
    finally:
        held.close()
    assert page.status_code == 200 and said in unescape(page.text)
    assert _step_model(path) == ho._PAID
    assert _stored_caps()[ho._PAID]["json_mode"] == "unknown"


# ---------------------------------------------------------- a PDF after an unreadable selection
@pytest.fixture
def pdf_probe(monkeypatch, fake_pdf_maker) -> list[str]:
    """Whether a page could save while each PDF was being made."""
    from kestrel.docs import service

    seen: list[str] = []
    make = service.render_pdf

    async def probed(html: str):
        seen.append(_can_save(str(paths.db_path())))
        return await make(html)

    monkeypatch.setattr(service, "render_pdf", probed)
    return seen


def test_a_tailored_resume_after_an_unreadable_selection_lets_a_page_save(
    ids, wire, pdf_probe,  # noqa: F811
):
    with rs._client() as c:
        rs._shortlist(c, ids["second"])
    before = len(_resume_rows(ids["second"])[0])
    rs._drain(rs._Model(broken=True))
    assert pdf_probe == ["free"]
    renders, _drafts = _resume_rows(ids["second"])
    assert len(renders) == before + 1 and max(renders, key=lambda r: r.id).defaults_used


def test_the_render_command_after_an_unreadable_selection_lets_a_page_save(
    ids, pdf_probe, monkeypatch,  # noqa: F811
):
    from kestrel import cli
    from kestrel.llm import client as llm_client

    monkeypatch.setattr(
        llm_client, "LLMClient", lambda settings, http=None: rs._Model(broken=True).make_client(
            settings))
    before = {r.id for r in _resume_rows(ids["second"])[0]}
    master = _a_master()
    asyncio.run(cli._render(master, ids["second"], False))
    assert pdf_probe == ["free"]
    (made,) = [r for r in _resume_rows(ids["second"])[0] if r.id not in before]
    assert made.defaults_used and made.pdf_path


def _a_master() -> int:
    async def go():
        async with get_sessionmaker()() as s:
            return (await s.execute(
                select(DocMaster.id).where(DocMaster.doc_kind == "resume").limit(1))).scalar_one()

    return asyncio.run(go())


# ------------------------------------------------------------------------------- a notification
async def test_a_push_beside_a_dismissed_note_lets_a_page_save(sm, monkeypatch):
    from kestrel.services import delivery

    seen: list[str] = []

    async def dispatch(_settings, _title, _body):
        seen.append(_can_save(_db_file(sm)))
        return ["toast"]

    monkeypatch.setattr(delivery, "_dispatch", dispatch)
    async with sm() as s:
        gone = Notification(kind="update", title="Dismissed", severity="info",
                            dismissed_at=utcnow_iso())
        shown = Notification(kind="update", title="Shown", severity="info")
        s.add_all([gone, shown])
        await s.commit()
        out = await delivery.deliver_pending(s, _quiet_settings(), clock=lambda: time(12, 0))
    assert seen == ["free"]
    assert (out.sent, out.suppressed) == (1, 1)
    async with sm() as s:
        assert (await s.get(Notification, gone.id)).delivered_channels == list(delivery._SUPPRESSED)
        assert (await s.get(Notification, shown.id)).delivered_channels == ["toast"]
