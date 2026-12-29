"""Practice (SPEC-INTERFACES 2.1, "/mock/{opportunity_id}"; the Practice tab of Interview prep,
D-UI-121). A conversational loop: the operator picks a mode and starts a session, answers one
question at a time, and sees the critique, including any claim not in their own proof points or
stories (SPEC-MODULES 3.3). The answer is typed; voice is not part of the spec.

The model is asked only inside `submit_answer` (kestrel.interview.mock); starting, skipping and
ending never call it, so only the answer route needs to guard against a model that is not running.

Where it runs: on this computer by default. An online model is used only when the operator says so
in the ask-first dialog (it lists exactly what is sent, the provider and the cost) or when the
Models settings already point the full-review tier at one; either way the answer route checks the
confirmation, Hosted mode and the model on the server, and holds the send under confidential mode
when no employer is chosen (the same rule as the offers draft)."""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.models import MockSession, Opportunity
from kestrel.interview.mock import (
    MODES,
    QuestionMoved,
    acknowledge_claim,
    end_session,
    keep_draft,
    skip_question,
    start_session,
    submit_answer,
)
from kestrel.interview.prep import live_view
from kestrel.llm.consent import (
    confirmation_matches,
    online_send_held,
    send_refusal,
    settings_with_override,
    tier_is_hosted,
)
from kestrel.services.online_consent import HOSTED_OFF
from kestrel.services.setting_overrides import load_settings_with_db
from kestrel.web import prep_view as pv
from kestrel.web.auth import LOCAL_ONLY
from kestrel.web.deps import sessionmaker, templates
from kestrel.web.error_page import role_gone
from kestrel.web.errors import plain_error
from kestrel.web.pages.prep import events, page_response, toast

log = structlog.get_logger()

router = APIRouter()

TIER = pv.PRACTICE_TIER
route_info = pv.route_info


async def _client_settings(session: AsyncSession, form) -> tuple[object | None, str | None, str]:
    """(settings for this answer, why not, where it ran). The server decides from the settings and
    the posted confirmation; the page's own state is never trusted. A refusal says that nothing
    was sent."""
    settings = await load_settings_with_db(session)
    route = await route_info(session, settings)
    confirmed = str(form.get("confirmed") or "") == "1"
    pick = str(form.get("route_model") or "").strip()
    if pick:
        from kestrel.web.pages.needs_try import _offered_models
        from kestrel.web.pages.rescore import HOSTED_PREFIX, _override_for

        if not confirmed:
            return None, "Nothing was sent. Confirm the online model first.", ""
        why_not = online_send_held(settings)
        if why_not is not None:
            return None, send_refusal(why_not, _HOSTED_OFF), ""
        if not pick.startswith(HOSTED_PREFIX):
            return None, "Nothing was sent. That is not a model on the online list.", ""
        offered, _ = await _offered_models(settings, None)
        if pick.removeprefix(HOSTED_PREFIX) not in {m["id"] for m in offered}:
            return None, "Nothing was sent. That model is not on the online list.", ""
        override, _label, why = await _override_for(settings, pick)
        if override is None:
            return None, f"Nothing was sent. {why}", ""
        if route["employer"] == "held":
            return None, _HELD, ""
        effective = settings_with_override(settings, TIER, override)
        from kestrel.llm.consent import approval_covers, approval_for

        if not approval_covers(approval_for(effective, (TIER,)), form.get("online_approval")):
            return None, "Nothing was sent. The online service changed. Open the dialog again.", ""
        return effective, None, "online"
    if route["native"]:
        if not confirmed or not confirmation_matches(route, form, model_field="route_model_native"):
            return None, "Nothing was sent. Confirm the online model first.", ""
        if route["employer"] == "held":
            return None, _HELD, ""
        return settings, None, "online"
    return settings, None, "computer"


_HOSTED_OFF = HOSTED_OFF  # one sentence (online_consent.HOSTED_OFF)
_HELD = (
    "Nothing was sent. Confidential mode is on and no current employer is chosen, so Kestrel "
    "will not send this. Choose your employer in Settings, or practice on your computer."
)


async def chat_ctx(
    request: Request, s: AsyncSession, opportunity_id: int, *, ms: MockSession | None = None,
    just_answered: bool = False, error: str | None = None, draft: str | None = None,
    **extra: object,
) -> dict:
    """`draft` is what the box must hold, when that is not the text stored for the question."""
    ctx = await pv.body_ctx(request, s, "practice", opportunity_id)
    if ms is not None:
        # a session just answered or ended may no longer be the open one
        ctx["active"] = ms if ms.ended_at is None else None
        pending = pv.pending_question(ms) if ms.ended_at is None else None
        ctx["pending"] = pv.redact_text(pending, ctx["emp"], enabled=ctx["conf"])
        ctx["turns"] = pv.turns_of(ms, ctx["emp"], ctx["conf"])
        ctx["live_mean"] = pv._mean(ms.mean_scores) if ms.ended_at is None else None
        ctx["hint"] = await pv.practice_hint(s, opportunity_id, pending)
        ctx.update(pv.box_of(ms))
    if draft is not None:
        ctx["draft"] = draft
    ctx.update(just_answered=just_answered, error=error, oob=False, **extra)
    return ctx


async def _chat(request: Request, opportunity_id: int, **kw):
    msg = kw.pop("message", None)
    parts = kw.pop("parts", ("pp_chat", "pp_hist"))
    async with sessionmaker()() as s:
        ctx = await chat_ctx(request, s, opportunity_id, **kw)
    ctx.update(oob=True, parts=parts)
    headers = events(**{"k-toast": toast(msg)}) if msg else None
    return templates().TemplateResponse(request, "partials/pp_parts.html", ctx, headers=headers)


@router.get("/mock/{opportunity_id}", response_class=HTMLResponse)
async def page(request: Request, opportunity_id: int):
    async with sessionmaker()() as s:
        if await s.get(Opportunity, opportunity_id) is None:
            return role_gone(request)
    return await page_response(request, opportunity_id, "practice")


def _not_found() -> HTMLResponse:
    return HTMLResponse("not found", status_code=404)


async def _missing(opportunity_id: int) -> bool:
    """True when no role has this id: every route that names a role answers it with 404 (#215)."""
    async with sessionmaker()() as s:
        return await s.get(Opportunity, opportunity_id) is None


@router.post("/mock/{opportunity_id}/start", response_class=HTMLResponse)
async def start(request: Request, opportunity_id: int):
    form = await request.form()
    mode = str(form.get("mode") or "").strip()
    # The role first (issue #215): the mode prompt renders the role's practice panel, which
    # failed with a 500 for a role that does not exist.
    if await _missing(opportunity_id):
        return _not_found()
    if mode not in MODES:
        return await _chat(request, opportunity_id, error="Choose a mode first.")
    async with sessionmaker()() as s:
        opp = await s.get(Opportunity, opportunity_id)
        if opp is None:
            return _not_found()
        first = await pv.question_for(s, opportunity_id, str(form.get("qh") or ""))
        ms = await start_session(s, opportunity_id, mode, first_question=first)
    return await _chat(request, opportunity_id, ms=ms)


@router.post("/mock/session/{mock_session_id}/answer", response_class=HTMLResponse)
async def answer(request: Request, mock_session_id: int):
    """Critique the pending answer (P9). Renders the scores, what worked and what to change, and
    any claim that is not in the operator's own proof points or stories, then the next question.
    A quarantined critique or an unreachable model degrades to a message here, never a 500, and
    the typed text is stored first and stays in the box (D-UI-39961)."""
    import httpx

    from kestrel.llm.client import LLMClient

    form = await request.form()
    answer_text = str(form.get("answer") or "").strip()
    async with sessionmaker()() as s:
        ms = await s.get(MockSession, mock_session_id)
        if ms is None:
            return HTMLResponse("not found", status_code=404)
        opp_id = ms.opportunity_id
    if not answer_text:
        return await _chat(request, opp_id, ms=ms, error="Write an answer before submitting.")
    asked = str(form.get("turn") or "") or None

    async def again(error: str):
        return await _not_added(request, mock_session_id, answer_text, asked, error)

    async with sessionmaker()() as s:
        try:
            asked = await keep_draft(s, mock_session_id, answer_text, turn=asked)
        except QuestionMoved:
            return await again(_MOVED)
        settings, why, ran_on = await _client_settings(s, form)
        if settings is None:
            return await again(why or "Nothing was sent.")
        try:
            async with httpx.AsyncClient() as http:
                client = LLMClient(settings, http=http)
                turn = await submit_answer(
                    s, client, mock_session_id, answer_text, ran_on=ran_on, turn=asked)
        except QuestionMoved:
            return await again(_MOVED)
        except Exception as exc:  # a model that is not running must not 500 the page
            log.warning("mock_answer_failed", mock_session_id=mock_session_id,
                        error_type=type(exc).__name__, error=str(exc))
            return await again(f"Practice needs the model running: {plain_error(exc)}")
        if turn is None:
            return await again("The feedback failed and was set aside for review. Try again.")
        ms = await s.get(MockSession, mock_session_id)
        await s.refresh(ms)
    return await _chat(request, opp_id, ms=ms, just_answered=True)


_MOVED = (
    "That question is no longer waiting for an answer, so nothing was added. "
    "Your text is still here."
)


async def _not_added(
    request: Request, mock_session_id: int, typed: str, asked: str | None, error: str
):
    """The page as the session is now, after a press that added no answer. Text the session does
    not hold is handed back in the box. When the question waiting now has text of its own, the box
    still belongs to the question it was typed for (`asked`), so no press can replace that text."""
    async with sessionmaker()() as s:
        ms = await s.get(MockSession, mock_session_id)
    if ms is None:
        return _not_found()
    if not typed or any(typed in (t.get("answer"), t.get("draft")) for t in ms.transcript or []):
        return await _chat(request, ms.opportunity_id, ms=ms,
                           error=None if error == _MOVED else error)
    own = {"turn_id": asked} if pv.box_of(ms)["draft"] else {}
    return await _chat(request, ms.opportunity_id, ms=ms, draft=typed, error=_MOVED, **own)


@router.post("/mock/session/{mock_session_id}/skip", response_class=HTMLResponse)
async def skip(request: Request, mock_session_id: int):
    """Another question. Text already in the box is kept with the question it was typed for."""
    form = await request.form()
    typed, asked = str(form.get("answer") or "").strip(), str(form.get("turn") or "") or None
    async with sessionmaker()() as s:
        ms = await s.get(MockSession, mock_session_id)
        if ms is None:
            return HTMLResponse("not found", status_code=404)
        lv = await live_view(s, ms.opportunity_id)
        try:
            new = await skip_question(
                s, mock_session_id, [q["question"] for q in (lv.questions if lv else [])],
                answer=typed, turn=asked,
            )
        except QuestionMoved:
            await s.rollback()
            return await _not_added(request, mock_session_id, typed, asked, _MOVED)
        await s.refresh(ms)
    return await _chat(
        request, ms.opportunity_id, ms=ms,
        message=None if new else "No other question to ask. This one stays.",
    )


@router.post("/mock/session/{mock_session_id}/end", response_class=HTMLResponse)
async def end(request: Request, mock_session_id: int):
    form = await request.form()
    typed, asked = str(form.get("answer") or "").strip(), str(form.get("turn") or "") or None
    moved = False
    async with sessionmaker()() as s:
        if typed:  # what is in the box now, kept in the session (D-UI-39961)
            try:
                await keep_draft(s, mock_session_id, typed, turn=asked)
            except QuestionMoved:  # another question waits, or it already ended in another tab
                moved = True
        ms = await end_session(s, mock_session_id)
    if ms is None:
        return HTMLResponse("not found", status_code=404)
    if moved:
        return await _not_added(request, mock_session_id, typed, asked, _MOVED)
    n = ms.question_count or 0
    return await _chat(
        request, ms.opportunity_id,
        message=f"Session saved: {n} {'answer' if n == 1 else 'answers'}. "
        "You can review it later.",
    )


@router.get("/mock/session/{mock_session_id}", response_class=HTMLResponse)
async def review(request: Request, mock_session_id: int):
    """A finished session, read-only, in the chat area."""
    async with sessionmaker()() as s:
        ms = await s.get(MockSession, mock_session_id)
        if ms is None:
            return HTMLResponse("not found", status_code=404)
        ctx = await chat_ctx(request, s, ms.opportunity_id, ms=ms)
    ctx.update(oob=False, review=ms, active=None, pending=None)
    return templates().TemplateResponse(request, "partials/pp_chat.html", ctx)


@router.post("/mock/session/{mock_session_id}/claim", response_class=HTMLResponse)
async def claim_seen(request: Request, mock_session_id: int):
    form = await request.form()
    try:
        turn, claim = int(str(form.get("turn"))), int(str(form.get("claim")))
    except ValueError:
        return HTMLResponse("", status_code=400)
    async with sessionmaker()() as s:
        await acknowledge_claim(s, mock_session_id, turn, claim)
    return HTMLResponse("")


# --------------------------------------------------------------------- where it runs
@router.get("/mock/{opportunity_id}/online", response_class=HTMLResponse)
async def online_dialog(request: Request, opportunity_id: int):
    """The ask-first dialog: the provider, exactly what is sent (the Tier 2 line of the Hosted
    mode disclosure, the text the operator acknowledged), what is not, the cost and the credit
    left. Nothing is sent until the operator presses Use online model."""
    from kestrel.services import hosted_balance

    if await _missing(opportunity_id):
        return _not_found()
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        info = await route_info(s, settings, with_models=True)
        credit = await hosted_balance.rail_row(s, settings)
        sh = await pv.shell_ctx(s, opportunity_id)
    ctx = {
        "opp_id": opportunity_id, "route": info, "credit": credit["label"] if credit else None,
        "role": sh["role_title"] or "this role",
    }
    return templates().TemplateResponse(request, "partials/pp_online.html", ctx)


@router.post("/mock/{opportunity_id}/route", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def set_route(request: Request, opportunity_id: int):
    """Use an online model for this practice session (or confirm the one already configured).
    Nothing is stored: the confirmation rides on the page and the answer route checks it again."""
    if await _missing(opportunity_id):
        return _not_found()
    form = await request.form()
    pick = str(form.get("model") or "").strip()
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        info = await route_info(s, settings, with_models=not tier_is_hosted(settings, TIER))
        problem = None
        if str(form.get("confirmed") or "") != "1":
            problem = "Nothing was sent. Confirm in the dialog first."
        elif info["native"]:
            if not confirmation_matches(info, form):
                problem = (
                    "Nothing was sent. The model or online service changed. "
                    "Open the dialog again."
                )
            pick = ""
        elif (why_not := online_send_held(settings)) is not None:
            problem = send_refusal(why_not, _HOSTED_OFF)
        elif pick.removeprefix("hosted:") not in {m["id"] for m in info.get("models", [])}:
            problem = "Nothing was sent. That model is not on the online list."
        label = ""
        if not problem and pick:
            from kestrel.llm.consent import approval_covers, approval_for
            from kestrel.web.pages.rescore import _override_for

            override, _label, why = await _override_for(settings, pick)
            if override is None:
                problem = f"Nothing was sent. {why}"
            else:
                effective = settings_with_override(settings, TIER, override)
                if not approval_covers(
                    approval_for(effective, (TIER,)), form.get("online_approval")
                ):
                    problem = "Nothing was sent. The online service changed. Open the dialog again."
            label = next(
                (m["name"] for m in info["models"] if m["id"] == pick.removeprefix("hosted:")),
                pick,
            )
    ctx = {
        "opp_id": opportunity_id, "route": info, "oob": False,
        "picked": pick if not problem else "", "picked_name": label,
        "confirmed": not problem, "route_error": problem,
        "online_approval": form.get("online_approval") or "{}",
    }
    headers = events(**{"k-toast": toast(problem or "Online model on for this session only.",
                                         tone="warn" if problem else None)})
    return templates().TemplateResponse(request, "partials/pp_route.html", ctx, headers=headers)


@router.get("/mock/{opportunity_id}/route", response_class=HTMLResponse)
async def local_route(request: Request, opportunity_id: int):
    """Back to this computer: the route line with no confirmation. Nothing more is sent."""
    if await _missing(opportunity_id):
        return _not_found()
    async with sessionmaker()() as s:
        info = await route_info(s, await load_settings_with_db(s))
    ctx = {"opp_id": opportunity_id, "route": info, "oob": False, "picked": "",
           "picked_name": "", "confirmed": False, "route_error": None}
    return templates().TemplateResponse(
        request, "partials/pp_route.html", ctx,
        headers=events(**{"k-toast": toast("Back on your computer. Nothing more is sent.")}),
    )
