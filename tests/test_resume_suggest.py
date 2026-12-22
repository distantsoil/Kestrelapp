"""Issue #242, the builder's own tests beside the spec-blind ones: the Tailor page's Suggested
lines panel and its routes, the role sheet, the consent edges the spec-blind file does not reach
(a changed input after confirmation, Generate on this computer replacing a task confirmed for an
online model, the queue's own release pass leaving the hold alone), and the run summary's words.

INVARIANT: no unapproved or invented text reaches a resume, preview, PDF or export; nothing is
sent to an online model unless online models are in use at that moment AND the person confirmed
this send. Invented text only; nothing reaches the network."""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import select, update

from kestrel.db.engine import get_sessionmaker
from kestrel.db.models import DocRender, Story, StoryLineDraft, Task
from tests import role_seed
from tests.test_resume_suggest_specblind import (
    _HX,
    GOOD_LINE,
    IN_USE,
    NOT_IN_USE,
    _client,
    _confirm,
    _drain,
    _held,
    _left_machine,
    _live,
    _Model,
    _put,
    _shortlist,
    _tasks,
)
from tests.test_resume_suggest_specblind import wire as wire  # noqa: F401  the fixture

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


@pytest.fixture(autouse=True)
def _no_real_browser(monkeypatch):
    """No test here starts a real browser; _fake_pdf and the no-browser test replace this."""
    _fake_pdf(monkeypatch)


def test_no_test_here_starts_a_real_browser():
    from kestrel.docs import render as docrender
    from kestrel.docs import service

    assert service.render_pdf is not docrender.render_pdf


@pytest.fixture
def ids():
    return asyncio.run(role_seed.seed_async())


def _draft_row() -> StoryLineDraft:
    async def go():
        async with get_sessionmaker()() as s:
            return (await s.execute(select(StoryLineDraft))).scalars().one()

    return asyncio.run(go())


def _ready(c, ids) -> StoryLineDraft:
    _shortlist(c, ids["second"])
    _drain(_Model(GOOD_LINE))
    d = _draft_row()
    assert (d.text, d.status) == (GOOD_LINE, "pending")
    return d


# ================================================================== the Tailor page's panel
def test_the_tailor_page_lists_a_pending_line_only_in_its_panel(ids, wire):
    from bs4 import BeautifulSoup

    with _client() as c:
        d = _ready(c, ids)
        page = c.get(f"/renders/{d.doc_render_id}")
    assert page.status_code == 200
    soup = BeautifulSoup(page.text, "html.parser")
    panel = soup.select_one("[data-testid=tl-story-lines]")
    assert panel is not None
    assert "Suggested lines from your stories" in panel.get_text()
    assert 'Drafted from your story "Demand forecast rebuild"' in panel.get_text()
    assert "Not on your resume until you use it." in panel.get_text()
    assert [b.get_text() for b in panel.select("[data-tl-sug-acts] button")] == [
        "Use this line", "Edit", "Not this"]
    # Nowhere else on the page: not the preview, not the cards, not What Kestrel chose.
    panel.decompose()
    assert GOOD_LINE not in str(soup)


def test_use_this_line_puts_it_on_this_resume_word_for_word(ids, wire, monkeypatch):
    from kestrel.docs.catalog import load_catalog, resolve

    made = _fake_pdf(monkeypatch)
    with _client() as c:
        d = _ready(c, ids)
        r = c.post(f"/renders/{d.doc_render_id}/story-lines/{d.id}/use", headers=_HX)
        assert r.status_code == 200
        assert "Added to your resume lines." in r.headers.get("HX-Trigger", "")
        again = c.post(f"/renders/{d.doc_render_id}/story-lines/{d.id}/use", headers=_HX)
        assert again.status_code == 200

    async def printed():
        async with get_sessionmaker()() as s:
            render = await s.get(DocRender, d.doc_render_id)
            doc = resolve(await load_catalog(s, render.doc_master_id), render.config or {})
            return doc.bullet_texts(), render.config.get("stale")

    lines, stale = asyncio.run(printed())
    assert lines.count(GOOD_LINE) == 1
    # The PDF was made again with the line (review round 1, finding 3), so it is not stale.
    assert not stale and GOOD_LINE in made[-1]


def test_edit_then_save_uses_the_edited_text_and_never_the_draft(ids, wire):
    from kestrel.docs.catalog import load_catalog, resolve

    edited = "Rebuilt the forecast model after it missed by a third."
    with _client() as c:
        d = _ready(c, ids)
        r = c.post(f"/renders/{d.doc_render_id}/story-lines/{d.id}/use",
                   data={"text": edited}, headers=_HX)
        assert r.status_code == 200

    async def printed():
        async with get_sessionmaker()() as s:
            render = await s.get(DocRender, d.doc_render_id)
            catalog = await load_catalog(s, render.doc_master_id)
            return resolve(catalog, render.config).bullet_texts()

    lines = asyncio.run(printed())
    assert edited in lines and GOOD_LINE not in lines


def test_not_this_removes_it_and_says_so(ids, wire):
    with _client() as c:
        d = _ready(c, ids)
        r = c.post(f"/renders/{d.doc_render_id}/story-lines/{d.id}/refuse", headers=_HX)
        assert r.status_code == 200
        assert "Kestrel won" in r.headers.get("HX-Trigger", "")
        page = c.get(f"/renders/{d.doc_render_id}")
    assert _draft_row().status == "refused"
    assert "No story adds a new line for this role." in page.text
    assert GOOD_LINE not in page.text


def test_a_line_for_another_render_is_refused(ids, wire):
    with _client() as c:
        d = _ready(c, ids)
        r = c.post(f"/renders/{ids['render']}/story-lines/{d.id}/use", headers=_HX)
    assert r.status_code == 404
    assert _draft_row().status == "pending"


# ===================================================================== the role page's sheet
def test_the_role_actions_offer_generate_tailored_resume(ids):
    with _client() as c:
        page = c.get(f"/opportunities/{ids['second']}")
    assert 'data-testid="generate-tailored"' in page.text
    assert "Generate tailored resume" in page.text


def test_on_this_computer_the_sheet_starts_at_once_and_says_so(ids, wire):
    with _client() as c:
        sheet = c.get(f"/opportunities/{ids['second']}/role/tailored-resume", headers=_HX)
        assert "Drafting a tailored resume." in sheet.text
        assert "tailored-resume/generate" in sheet.text
        r = c.post(f"/opportunities/{ids['second']}/role/tailored-resume/generate", headers=_HX)
        assert r.status_code == 200
        assert "data-watching" in r.text
    assert len(_tasks(ids["second"])) == 1
    _drain(_Model(GOOD_LINE))
    with _client() as c:
        done = c.get(f"/opportunities/{ids['second']}/role/tailored-resume/status", headers=_HX)
    assert "Your tailored resume is ready." in done.text
    assert _left_machine(wire) == []


def test_the_ask_first_dialog_lists_the_story_sentences_and_the_posting(ids, wire, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
        panel = c.get(f"/opportunities/{ids['second']}/role/tailored-resume", headers=_HX)
    text = panel.text
    assert "Your tailored resume is ready to draft. Confirm what is sent first." in text
    assert "Story sentences" in text and "From the posting" in text
    for sentence in ("Forecasts missed by a third.", "Rebuilt the model.", "Error fell by half."):
        assert sentence in text
    assert 'name="confirmed"' in text and 'name="online_approval"' in text


def test_an_unticked_confirmation_sends_nothing_and_leaves_it_held(ids, wire, monkeypatch):
    from tests.letter_helpers import form_fields

    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
        panel = c.get(f"/opportunities/{ids['second']}/role/tailored-resume", headers=_HX)
        form = form_fields(panel.text, ticked=False)
        r = c.post(f"/opportunities/{ids['second']}/role/tailored-resume/generate", data=form,
                   headers=_HX)
        assert "Confirm the online send first" in r.headers.get("HX-Trigger", "")
    assert _held(ids["second"]) is True
    model = _Model()
    _drain(model)
    assert model.calls == []
    assert _left_machine(wire) == []


def test_a_story_changed_after_confirmation_holds_it_again(ids, wire, monkeypatch):
    """The dialog lists exactly what is sent: when a story sentence changed after the person
    confirmed, the task is held for a new confirmation and nothing is sent."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
        _confirm(c, ids["second"])

    async def edit():
        async with get_sessionmaker()() as s:
            await s.execute(update(Story).values(result="Error fell by two thirds."))
            await s.commit()

    asyncio.run(edit())
    model = _Model()
    _drain(model)
    assert model.calls == []
    assert _held(ids["second"]) is True
    assert _left_machine(wire) == []


@pytest.mark.parametrize("state", ["local"])
def test_generate_on_this_computer_replaces_a_task_confirmed_online(ids, wire, monkeypatch,
                                                                     state):
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
        _confirm(c, ids["second"])
    _put(**NOT_IN_USE[state])
    with _client() as c:
        sheet = c.get(f"/opportunities/{ids['second']}/role/tailored-resume", headers=_HX)
        assert 'data-testid="tailored-waiting"' in sheet.text
        r = c.post(f"/opportunities/{ids['second']}/role/tailored-resume/generate", headers=_HX)
        assert r.status_code == 200
    task = _live(ids["second"])
    assert task is not None and not (task.payload or {}).get("online_approval")
    model = _Model()
    _drain(model)
    assert model.calls and all(call["model"] != "vendor/invented-resume-model"
                               for call in model.calls)
    assert _left_machine(wire) == []


def test_the_queue_release_pass_never_releases_a_consent_hold(ids, wire, monkeypatch):
    """queue.release_holds (the worker's own pass and its safety sweep) leaves this type to its
    own drain, as it does letter drafts: a deferred hold stays held."""
    from kestrel.queue.queue import DEFERRED_KEY, release_holds
    from kestrel.services.resume_suggest import TASK_TYPE
    from kestrel.services.setting_overrides import load_settings_with_db

    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])

    async def go():
        sm = get_sessionmaker()
        async with sm() as s:
            await s.execute(update(Task).where(Task.type == TASK_TYPE).values(
                payload={"opportunity_id": ids["second"], DEFERRED_KEY: True},
                updated_at="2000-01-01T00:00:00+00:00"))
            await s.commit()
            settings = await load_settings_with_db(s)
        return await release_holds(sm, settings)

    assert asyncio.run(go()) == 0
    assert _held(ids["second"]) is True


# ============================================================================== run summary
def test_the_run_summary_busy_line_names_the_tailored_resume():
    from kestrel.analytics import run_summary

    assert "resume_suggest" in run_summary._OWN_WORK
    assert run_summary._OWN_WORDS["resume_suggest"] == "Drafting your tailored resume"


def test_a_shortlist_on_another_role_does_not_queue_for_this_one(ids):
    with _client() as c:
        _shortlist(c, ids["strong"])
    assert _tasks(ids["second"]) == []
    assert json.loads(json.dumps([t.status for t in _tasks(ids["strong"])])) == ["pending"]


# ========================================================== the role page's own status line
def test_the_role_page_says_drafting_then_ready_with_open(ids, wire):
    with _client() as c:
        _shortlist(c, ids["second"])
        drafting = c.get(f"/opportunities/{ids['second']}")
        assert "Drafting a tailored resume." in drafting.text
        _drain(_Model(GOOD_LINE))
        ready = c.get(f"/opportunities/{ids['second']}")
    assert "Your tailored resume is ready." in ready.text
    assert 'data-testid="tailored-line-open"' in ready.text


def test_the_role_page_asks_for_the_confirmation_online(ids, wire, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
        page = c.get(f"/opportunities/{ids['second']}")
    assert "Your tailored resume is ready to draft. Confirm what is sent first." in page.text
    assert 'data-testid="tailored-line-confirm"' in page.text
    assert _left_machine(wire) == []


def test_the_worker_step_runs_a_queued_local_task(ids, wire, monkeypatch):
    """run_queued is what the serve worker calls each cycle (and the online lane when a step is
    online): with a real client class whose call is faked, the shortlisted role is drafted."""
    import kestrel.pipeline.worker as worker_mod
    from kestrel.llm.client import ChatResult, LLMClient
    from kestrel.web.pages.tailored_resume import run_queued
    from tests.test_resume_suggest_specblind import _fill

    calls: list[str] = []

    async def complete(self, *, tier, messages, schema=None, **kw):
        calls.append(tier)
        props = (schema or {}).get("properties", {})
        if "lines" in props:
            item = props["lines"]["items"]["properties"]
            body = {"lines": [{"story": item["story"]["enum"][0],
                               "section": item["section"]["enum"][0],
                               "sentences": list(item["sentences"]["items"]["enum"]),
                               "text": GOOD_LINE}]}
        else:
            body = _fill(schema or {"type": "object"})
        return ChatResult(content=json.dumps(body), model="fake")

    async def ready(*_a, **_k):
        return True

    monkeypatch.setattr(LLMClient, "complete", complete)
    monkeypatch.setattr(worker_mod, "local_engine_ready", ready)
    with _client() as c:
        _shortlist(c, ids["second"])
    assert asyncio.run(run_queued()) == 1
    assert set(calls) == {"docsel", "tier3"}
    assert _draft_row().text == GOOD_LINE
    assert _left_machine(wire) == []


def test_an_edited_line_is_stored_exactly_as_approved_spaces_included(ids, wire):
    """Review round 1, finding 3: the variant holds exactly the approved text, byte for byte."""
    from kestrel.db.models import DocVariant

    edited = "  Rebuilt the model after forecasts missed by a third.  "
    with _client() as c:
        d = _ready(c, ids)
        r = c.post(f"/renders/{d.doc_render_id}/story-lines/{d.id}/use",
                   data={"text": edited}, headers=_HX)
        assert r.status_code == 200

    async def stored():
        async with get_sessionmaker()() as s:
            row = await s.get(StoryLineDraft, d.id)
            return (await s.get(DocVariant, row.variant_id)).text

    assert asyncio.run(stored()).encode("utf-8") == edited.encode("utf-8")


def _fake_pdf(monkeypatch) -> list[str]:
    """Making a PDF needs a browser: this one records the HTML it was handed."""
    from kestrel.docs import render as docrender
    from kestrel.docs import service

    made: list[str] = []

    async def fake(html: str):
        made.append(html)
        return docrender.RenderedPdf(pdf=b"%PDF-1.4\n%%EOF\n", page_count=1)

    monkeypatch.setattr(service, "render_pdf", fake)
    return made


def _render_row(render_id: int) -> DocRender:
    async def go():
        async with get_sessionmaker()() as s:
            return await s.get(DocRender, render_id)

    return asyncio.run(go())


def test_the_task_makes_the_pdf_of_the_suggested_resume(ids, wire, monkeypatch):
    """Review round 1, finding 3: SPEC-MODULES 1.7 step 2 stores the render as 1.3 step 6 does,
    with its PDF; Open shows a resume that has one."""
    from pathlib import Path

    made = _fake_pdf(monkeypatch)
    with _client() as c:
        d = _ready(c, ids)
        page = c.get(f"/renders/{d.doc_render_id}")
    row = _render_row(d.doc_render_id)
    assert made and row.pdf_path and Path(row.pdf_path).is_file()
    assert not (row.config or {}).get("stale")
    assert GOOD_LINE not in made[-1]  # the pending line is not in it
    assert "No PDF file is on record yet" not in page.text


def test_use_this_line_makes_the_pdf_again_with_the_line(ids, wire, monkeypatch):
    made = _fake_pdf(monkeypatch)
    with _client() as c:
        d = _ready(c, ids)
        before = len(made)
        r = c.post(f"/renders/{d.doc_render_id}/story-lines/{d.id}/use", headers=_HX)
        assert r.status_code == 200
    assert len(made) == before + 1 and GOOD_LINE in made[-1]
    row = _render_row(d.doc_render_id)
    assert row.pdf_path and not (row.config or {}).get("stale")


def test_without_a_browser_the_line_is_still_used_and_the_render_stays_stale(ids, wire,
                                                                             monkeypatch):
    """A PDF that cannot be made never loses the approval: Download makes it later."""
    from kestrel.docs import service

    async def no_browser(html: str):
        raise RuntimeError("test: no browser")

    monkeypatch.setattr(service, "render_pdf", no_browser)
    with _client() as c:
        d = _ready(c, ids)
        r = c.post(f"/renders/{d.doc_render_id}/story-lines/{d.id}/use", headers=_HX)
        assert r.status_code == 200
    assert _draft_row().status == "approved"
    assert (_render_row(d.doc_render_id).config or {}).get("stale") is True


def _edit_story(result: str) -> None:
    async def go():
        async with get_sessionmaker()() as s:
            await s.execute(update(Story).values(result=result))
            await s.commit()

    asyncio.run(go())


@pytest.mark.parametrize("change", ["edited", "missing"])
def test_a_confirmation_of_what_was_not_shown_sends_nothing(ids, wire, monkeypatch, change):
    """Review round 1, finding 1: the confirmation is bound to the exact text the dialog showed.
    A story edited after the dialog opened, or a form without the shown snapshot, is refused at
    the post, the task stays held, and the model is never called."""
    from tests.letter_helpers import form_fields

    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
        panel = c.get(f"/opportunities/{ids['second']}/role/tailored-resume", headers=_HX)
        form = form_fields(panel.text)
        assert form.get("shown")
        if change == "edited":
            _edit_story("Error fell by two thirds.")
        else:
            form.pop("shown")
        r = c.post(f"/opportunities/{ids['second']}/role/tailored-resume/generate", data=form,
                   headers=_HX)
        assert "Nothing was sent" in r.headers.get("HX-Trigger", "")
    assert _held(ids["second"]) is True
    model = _Model()
    _drain(model)
    assert model.calls == []
    assert _left_machine(wire) == []


def test_the_dialog_shows_the_selection_prompt_the_first_step_sends(ids, monkeypatch):
    """Everything the selection sends is in the dialog: the summary wordings and the role's
    evaluation lines as well as the resume lines."""
    from kestrel.docs.catalog import load_catalog
    from kestrel.services import resume_suggest as rs
    from kestrel.services.setting_overrides import load_settings_with_db

    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)

    async def sent():
        from kestrel.db.models import Opportunity

        async with get_sessionmaker()() as s:
            settings = await load_settings_with_db(s)
            inputs = await rs.build_inputs(s, settings, await s.get(Opportunity, ids["second"]))
            catalog = await load_catalog(s, inputs.master.id)
            return inputs.p3_user, [v.get("text") for v in catalog.summary_variants]

    p3_user, summaries = asyncio.run(sent())
    with _client() as c:
        _shortlist(c, ids["second"])
        panel = c.get(f"/opportunities/{ids['second']}/role/tailored-resume", headers=_HX)
    from bs4 import BeautifulSoup

    shown = BeautifulSoup(panel.text, "html.parser").select_one(
        "[data-testid=tailored-selection-prompt]").get_text()
    assert shown == p3_user
    assert all(t in shown for t in summaries if t)


def test_a_confirmed_task_without_the_shown_snapshot_is_held(ids, wire, monkeypatch):
    """The run checks the snapshot too: a confirmed task that carries none sends nothing."""
    from kestrel.services.resume_suggest import DIGEST_KEY, TASK_TYPE

    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-key-not-real")
    _put(**IN_USE)
    with _client() as c:
        _shortlist(c, ids["second"])
        _confirm(c, ids["second"])

    async def strip():
        async with get_sessionmaker()() as s:
            task = (await s.execute(select(Task).where(Task.type == TASK_TYPE))).scalars().one()
            task.payload = {k: v for k, v in task.payload.items() if k != DIGEST_KEY}
            await s.commit()

    asyncio.run(strip())
    model = _Model()
    _drain(model)
    assert model.calls == []
    assert _held(ids["second"]) is True
    assert _left_machine(wire) == []


def test_up_to_five_accepted_stories_are_drafted_from(ids, wire):
    """Owner, item 81, 2026-12-01: 'Up to 5'. With six accepted stories the drafting step is
    given five, never six."""
    async def more_stories():
        async with get_sessionmaker()() as s:
            for n in range(5):
                s.add(Story(title=f"Invented story {n}", situation=f"Depot {n} ran late.",
                            action="Rebuilt the model.", result="Error fell by half.",
                            is_canonical=True, operator_edited=True, themes=[]))
            await s.commit()

    asyncio.run(more_stories())
    model = _Model(GOOD_LINE)
    with _client() as c:
        _shortlist(c, ids["second"])
    _drain(model)
    drafting = [call for call in model.calls if "lines" in (call["schema"] or {}).get(
        "properties", {})]
    assert drafting
    stories = drafting[0]["schema"]["properties"]["lines"]["items"]["properties"]["story"]["enum"]
    assert len(stories) == 5
