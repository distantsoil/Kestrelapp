"""Generate tailored resume and the suggested lines from stories (issue #242, SPEC-MODULES 1.7,
SPEC-INTERFACES role page and Tailor page, D-DOC-961 to D-DOC-967).

Routes follow the cover letter's: `GET .../role/tailored-resume` (and `/start`) opens the sheet,
which on an online model is the ask-first dialog and on this computer starts at once; `POST
.../generate` queues or confirms; `GET .../status` answers the role's state. The Tailor page's
panel posts Use this line, Edit and Not this.

INVARIANT: nothing is sent to an online model unless online models are in use at that moment AND
the person confirmed THIS send in the ask-first dialog; the confirmation is checked again here
against the settings in effect now (`approval_problem`), and the task checks it again when it
runs (kestrel.docs.resume_suggest_task). Nothing goes on a resume until the person presses Use
this line. Nothing here applies, sends or submits anything (hard rule 1)."""

from __future__ import annotations

import json
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from kestrel.db.models import DocRender, Opportunity
from kestrel.llm.consent import step_held
from kestrel.services import resume_suggest as rs
from kestrel.services.setting_overrides import load_settings_with_db
from kestrel.web.deps import sessionmaker, templates
from kestrel.web.pages.pipeline import _events, _toast

log = structlog.get_logger()
router = APIRouter()

# The owner-approved texts (item 81, "Approve all"; D-DOC-966). Each one constant.
S1_GENERATE = "Generate tailored resume"
S2_PANEL = "Suggested lines from your stories"
S3_FROM = 'Drafted from your story "{title}"'
S4_USE, S4_EDIT, S4_NOT = "Use this line", "Edit", "Not this"
S5_NOT_YET = "Not on your resume until you use it."
S6_DRAFTING = "Drafting a tailored resume."
S7_CONFIRM = "Your tailored resume is ready to draft. Confirm what is sent first."
S8_READY = "Your tailored resume is ready."
S9_NONE = "No story adds a new line for this role."
S10_ADDED = "Added to your resume lines."
S11_REFUSED = "Kestrel won't suggest this line again."
S13_STORIES = "Story sentences"
S14_POSTING = "From the posting"
WAITING_LOCAL = (
    "This was confirmed for an online model, and your models run on this computer now. Nothing "
    "was sent. Generate it here, or switch online models back on to send it as confirmed."
)

TEXTS = {
    "S1": S1_GENERATE, "S2": S2_PANEL, "S3": S3_FROM, "S4_use": S4_USE, "S4_edit": S4_EDIT,
    "S4_not": S4_NOT, "S5": S5_NOT_YET, "S6": S6_DRAFTING, "S7": S7_CONFIRM, "S8": S8_READY,
    "S9": S9_NONE, "S10": S10_ADDED, "S11": S11_REFUSED, "S13": S13_STORIES,
    "S14": S14_POSTING,
}


def _fragment(request: Request, part: str, ctx: dict[str, Any], events=None) -> HTMLResponse:
    html = templates().get_template(f"partials/{part}.html").render(
        **{"request": request, "texts": TEXTS, **ctx})
    return HTMLResponse(html, headers=_events(events))


async def _route(s, settings, opp: Opportunity) -> dict[str, Any]:
    """Where the two steps go, for the dialog: online or not, and per online step the provider,
    model and destination (the approval the form carries)."""
    from kestrel.llm.consent import approval_for, configured_model
    from kestrel.services.online_consent import employer_state, step_disclosures

    approval = approval_for(settings, rs.TIERS)
    if not approval:
        return {"online": False}
    steps = step_disclosures(settings, rs.TIERS)
    names = {"docsel": "Pick your resume lines", "tier3": "Draft lines from your stories"}
    for step in steps:
        step["label"] = names.get(step["tier"], step["label"])
    provider = steps[0]["provider"] if steps else "the online service"
    return {
        "online": True, "approval": approval, "approval_json": json.dumps(approval),
        "steps": steps, "provider": provider,
        "model": configured_model(settings, "tier3") or configured_model(settings, "docsel"),
        "employer": await employer_state(s, settings),
    }


async def _entry(
    request: Request, s, opp: Opportunity, *, shell: bool, again: bool = False,
    show_failed: bool = False, events=None, master_id: int | None = None,
):
    """What opening the sheet shows: a task on its way (the drafting card, which watches it); a
    held task (the ask-first dialog online, or a waiting note when it was confirmed online and
    the steps are local now); the finished resume; the reason the last try failed; else the
    ask-first dialog (online) or the drafting card that starts at once (this computer). Opening
    it sends nothing."""
    settings = await load_settings_with_db(s)
    route = await _route(s, settings, opp)
    ctx: dict[str, Any] = {"opp": opp, "opp_id": opp.id, "route": route, "texts": TEXTS}
    masters = await rs.resume_masters(s, opp.track)
    ctx["masters"] = masters
    ctx["master_id"] = master_id or (masters[0].id if masters else None)
    live = await rs.live_task(s, opp.id)
    latest = live or await rs.latest_task(s, opp.id)
    state = rs.summary(latest)
    if not masters:
        ctx["reason"] = rs.NO_MASTER
        part = "role_tailored_failed"
    elif live is not None and live.status == "pending" and (
            rs.is_held(live) or rs.hold_reason(settings, live.payload) is not None):
        # Held, or about to be held by the drain (judged on the settings now).
        if route["online"]:
            part = await _ask(s, settings, opp, ctx, held=rs.is_online(live))
        elif rs.is_online(live):
            ctx["waiting_note"] = WAITING_LOCAL
            part = "role_tailored_waiting"
        else:  # unconfirmed and local now: nothing to confirm, it runs here
            await rs.release_holds(sessionmaker())
            ctx["watching"] = True
            part = "role_tailored_drafting"
    elif live is not None:
        ctx["watching"] = True
        part = "role_tailored_drafting"
    elif state["state"] == "done" and not again:
        ctx["render_id"] = state["render_id"]
        part = "role_tailored_done"
    elif show_failed and state["state"] == "failed" and not again:
        ctx["reason"] = state["reason"]
        part = "role_tailored_failed"
    elif len(masters) > 1 and master_id is None:
        part = "role_tailored_choose"
    elif route["online"]:
        part = await _ask(s, settings, opp, ctx, held=False)
    else:
        part = "role_tailored_drafting"
    ctx["part"] = part
    if shell:
        html = templates().get_template("partials/role_tailored.html").render(
            **{"request": request, **ctx})
        return HTMLResponse(html, headers=_events(events))
    return _fragment(request, part, ctx, events)


async def _ask(s, settings, opp: Opportunity, ctx: dict[str, Any], *, held: bool) -> str:
    """The ask-first dialog: exactly what each step would send, built by the same code the task
    runs (`build_inputs`), so the person reads what goes out."""
    inputs = await rs.build_inputs(s, settings, opp, master_id=ctx.get("master_id"))
    ctx["held"] = held
    ctx["held_why"] = step_held(settings, rs.TIERS)  # its service has to be connected first
    if inputs is not None:
        ctx["posting"] = inputs.posting
        ctx["resume_lines"] = inputs.resume_lines
        ctx["story_groups"] = [
            {"title": inputs.titles.get(k, ""), "sentences": list(v.items())}
            for k, v in inputs.numbered.items()
        ]
        ctx["sections"] = list(inputs.section_labels.values())
        ctx["p3_user"] = inputs.p3_user
        ctx["shown"] = inputs.digest()
    return "role_tailored_ask"


async def _opp(s, opp_id: int) -> Opportunity | None:
    return await s.get(Opportunity, opp_id)


def _master_param(raw: object) -> int | None:
    text = str(raw or "")
    return int(text) if text.isdigit() else None


@router.get("/opportunities/{opp_id}/role/tailored-resume", response_class=HTMLResponse)
async def tailored_dialog(request: Request, opp_id: int):
    """Generate tailored resume, from the role's actions: opens the sheet. Nothing is sent."""
    async with sessionmaker()() as s:
        opp = await _opp(s, opp_id)
        if opp is None:
            return HTMLResponse("", status_code=404)
        return await _entry(request, s, opp, shell=True, show_failed=True,  # noqa: S604  kwarg named shell, not a subprocess
                            master_id=_master_param(request.query_params.get("master_id")))


@router.get("/opportunities/{opp_id}/role/tailored-resume/start", response_class=HTMLResponse)
async def tailored_start(request: Request, opp_id: int):
    """The ask-first dialog (online) or the drafting card that starts at once (this computer), as
    a fragment; `again=1` generates a new one beside the finished one. Nothing is sent."""
    async with sessionmaker()() as s:
        opp = await _opp(s, opp_id)
        if opp is None:
            return HTMLResponse("", status_code=404)
        return await _entry(
            request, s, opp, shell=request.query_params.get("shell") == "1",
            again=request.query_params.get("again") == "1",
            master_id=_master_param(request.query_params.get("master_id")),
        )


@router.get("/opportunities/{opp_id}/role/tailored-resume/status", response_class=HTMLResponse)
async def tailored_status(request: Request, opp_id: int):
    """The drafting card asks this every few seconds. It starts nothing and sends nothing."""
    async with sessionmaker()() as s:
        opp = await _opp(s, opp_id)
        if opp is None:
            return HTMLResponse("", status_code=404)
        done = await rs.live_task(s, opp_id) is None
        return await _entry(request, s, opp, shell=False, show_failed=True,
                            events={"rl-refresh": True} if done else None)


@router.post("/opportunities/{opp_id}/role/tailored-resume/generate",
             response_class=HTMLResponse)
async def tailored_generate(request: Request, opp_id: int):
    """Queue the role's suggested tailored resume, or confirm the held one. Online, the posted
    form must carry confirmed=1 and an approval covering every destination the two steps reach
    now, checked here (`approval_problem`) and again when the task runs; without it nothing is
    queued to send and the dialog is shown again. Only the worker sends."""
    from kestrel.llm.consent import approval_for
    from kestrel.services.online_consent import approval_problem

    form = await request.form()
    async with sessionmaker()() as s:
        opp = await _opp(s, opp_id)
        if opp is None:
            return HTMLResponse("", status_code=404)
        settings = await load_settings_with_db(s)
        master_id = _master_param(form.get("master_id"))
        approval = approval_for(settings, rs.TIERS)
        digest = None
        if approval:
            problem = await approval_problem(s, settings, rs.TIERS, form)
            if problem:
                return await _entry(request, s, opp, shell=False, master_id=master_id,
                                    events={"k-toast": _toast(problem, tone="warn")})
            inputs = await rs.build_inputs(s, settings, opp, master_id=master_id)
            digest = inputs.digest() if inputs is not None else None
            if not digest or str(form.get("shown") or "") != digest:
                # The confirmation is for what the dialog showed, and that is not what would be
                # sent now (or the form did not say what it showed): nothing is queued to send.
                from kestrel.services.online_consent import CHANGED

                return await _entry(request, s, opp, shell=False, master_id=master_id,
                                    events={"k-toast": _toast(CHANGED, tone="warn")})
        live = await rs.live_task(s, opp_id)
        if live is not None and live.status == "leased":
            return await _entry(request, s, opp, shell=False)  # already running: join it
        await rs.ask_for(s, opp_id, approval=approval or None, master_id=master_id,
                         digest=digest)
        return await _entry(request, s, opp, shell=False)


# ------------------------------------------------------------------ Tailor page: the panel
async def panel_ctx(s, render: DocRender | None) -> dict[str, Any]:
    """The Tailor page's Suggested lines panel: each pending draft with the sentences it came
    from and its marks. A pending draft is shown only here, never in the preview, the PDF, the
    What Kestrel chose tab or any export."""
    from kestrel.docs import story_lines as sl

    if render is None or render.opportunity_id is None:
        return {"story_lines": None}
    drafts = await sl.pending(s, render.id)
    ran = bool(drafts) or await rs.render_has_drafts(s, render.id)
    if not ran:
        return {"story_lines": None}
    rows = []
    for d in drafts:
        marked = {str(m.get("phrase")) for m in (d.marks or []) if isinstance(m, dict)}
        rows.append({"id": d.id, "text": d.text, "title": d.story_title or "",
                     "cited": list(d.cited or []), "marked": sorted(marked)})
    return {"story_lines": rows, "texts": TEXTS}


async def _panel_answer(request: Request, s, render: DocRender, toast: str, tone: str = "ok"):
    from kestrel.web.pages.renders import _page_response

    ctx = await _page_response(request, s, render)
    ctx.update(await panel_ctx(s, render))
    return templates().TemplateResponse(
        request, "partials/render_review.html", ctx,
        headers=_events({"tl-toast": _toast(toast, tone=None if tone == "ok" else "warn")}),
    )


@router.post("/renders/{render_id}/story-lines/{draft_id}/use", response_class=HTMLResponse)
async def use_line(request: Request, render_id: int, draft_id: int):
    """Use this line (or Edit, then save: the form carries `text`). Adds the line as the person's
    own in one transaction; the preview shows it and the PDF is made again from it."""
    from kestrel.db.models import StoryLineDraft
    from kestrel.docs import story_lines as sl

    form = await request.form()
    edited = form.get("text")
    async with sessionmaker()() as s:
        render = await s.get(DocRender, render_id)
        draft = await s.get(StoryLineDraft, draft_id)
        if render is None or draft is None or draft.doc_render_id != render_id:
            return PlainTextResponse("not found", status_code=404)
        try:
            await sl.approve(s, draft_id, None if edited is None else str(edited))
            await s.commit()
            # The PDF is made again with the line, after the commit, as a swap's is on Download.
            await rs.make_pdf(s, await load_settings_with_db(s), render)
        except (LookupError, ValueError) as exc:
            await s.rollback()
            await s.refresh(render)
            return await _panel_answer(request, s, render, sl.refusal(exc), tone="warn")
        await s.refresh(render)
        return await _panel_answer(request, s, render, S10_ADDED)


@router.post("/renders/{render_id}/story-lines/{draft_id}/refuse", response_class=HTMLResponse)
async def refuse_line(request: Request, render_id: int, draft_id: int):
    """Not this: the draft goes, and that line is never offered again for that story."""
    from kestrel.db.models import StoryLineDraft
    from kestrel.docs import story_lines as sl

    async with sessionmaker()() as s:
        render = await s.get(DocRender, render_id)
        draft = await s.get(StoryLineDraft, draft_id)
        if render is None or draft is None or draft.doc_render_id != render_id:
            return PlainTextResponse("not found", status_code=404)
        try:
            await sl.refuse(s, draft_id)
            await s.commit()
        except (LookupError, ValueError) as exc:
            await s.rollback()
            return await _panel_answer(request, s, render, sl.refusal(exc), tone="warn")
        return await _panel_answer(request, s, render, S11_REFUSED)


# ------------------------------------------------------------ the role page's status line
async def role_state(s, opp_id: int) -> dict[str, Any]:
    """What the role page says about its suggested tailored resume (SPEC-INTERFACES role page):
    drafting, waiting for a confirmation, or ready with Open. Nothing else is shown there."""
    settings = await load_settings_with_db(s)
    live = await rs.live_task(s, opp_id)
    if live is not None and live.status == "pending" and (
            rs.is_held(live) or rs.hold_reason(settings, live.payload) is not None):
        return {"state": "confirm", "text": S7_CONFIRM, "button": S1_GENERATE}
    if live is not None:
        return {"state": "drafting", "text": S6_DRAFTING}
    state = rs.summary(await rs.latest_task(s, opp_id))
    if state["state"] == "done":
        return {"state": "done", "text": S8_READY, "render_id": state["render_id"]}
    return {"state": None}


@router.get("/opportunities/{opp_id}/role/tailored-resume/line", response_class=HTMLResponse)
async def tailored_line(request: Request, opp_id: int):
    """The role page's status line, asked again every few seconds while it drafts."""
    async with sessionmaker()() as s:
        if await _opp(s, opp_id) is None:
            return HTMLResponse("", status_code=404)
        state = await role_state(s, opp_id)
    return _fragment(request, "role_tailored_line", {"opp_id": opp_id, "tailored": state})


# ------------------------------------------------------------------------- the worker's step
async def run_queued(*, stop: Any = None, task_id: int | None = None, settings=None) -> int:
    """The serve worker's step (after the tiers, never while paused) and the online lane's: drain
    the queued suggested resumes with a real client, waiting for a local engine instead of
    failing. Each task is still judged on the setting rows when it runs (rs.drain)."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.pipeline.worker import engine_lost_for, local_engine_ready
    from kestrel.web.app import is_paused

    sm = get_sessionmaker()
    if settings is None:
        async with sm() as s:
            settings = await load_settings_with_db(s)
    if not await local_engine_ready(settings, "tier3"):
        return 0

    def held() -> bool:
        return is_paused() or engine_lost_for(settings, "tier3")

    return await rs.drain(sm, settings, stop=stop, task_id=task_id, paused=held)
