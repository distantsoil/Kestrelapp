"""REST API under /api (SPEC-INTERFACES 3). Everything the UI does is here as JSON; the UI is a
consumer of this surface, not a privileged path, so the CLI, MCP server, and extension get full
capability. The override endpoint content-negotiates: an HTMX form post gets an HTML partial back,
a JSON client gets JSON."""

from __future__ import annotations

from typing import Literal

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kestrel import __version__
from kestrel.db.enums import VERDICTS
from kestrel.db.models import Opportunity
from kestrel.ingest.manual import NAME_MAX, TEXT_MAX, URL_MAX
from kestrel.services.export_terms import RESTRICTED_SENTENCE
from kestrel.web.auth import LOCAL_ONLY
from kestrel.web.deps import sessionmaker, templates
from kestrel.web.errors import authored_error, json_error, route_of
from kestrel.web.fit import fit_word_for_verdict, verdict_for_fit
from kestrel.web.queries import (
    OppFilters,
    get_detail,
    list_opportunities,
    list_runs,
    live_activity,
    lookup_by_urls,
    record_override,
)
from kestrel.web.redact import confidential, redact_name, redact_text

router = APIRouter()
_log = structlog.get_logger("kestrel.web.diag")


def filters_from_query(params) -> OppFilters:
    def num(name):
        v = params.get(name)
        try:
            return float(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    def integer(name, default):
        try:
            return int(params.get(name) or default)
        except (TypeError, ValueError):
            return default

    return OppFilters(
        track=params.get("track") or None,
        stage=params.get("stage") or None,
        verdict=params.get("verdict") or None,
        score_min=num("score_min"),
        score_max=num("score_max"),
        org=params.get("org") or None,
        source=params.get("source") or None,
        needs_review=params.get("needs_review") in ("1", "true", "on", "True"),
        include_archived=params.get("archived") in ("1", "true", "on", "True"),
        hidden_only=params.get("hidden") in ("1", "true", "on", "True"),
        ghost_min=num("ghost_min"),
        q=params.get("q") or None,
        sort=params.get("sort") or "score",
        page=integer("page", 1),
        page_size=integer("page_size", 50),
    )


def _row_json(row, mapping: dict[str, str] | None = None, *, conf: bool = False) -> dict:
    """Serialize one row. `conf`/`mapping` carry confidential mode.

    The UI is a CONSUMER of this API, not a privileged path, so the two disagreeing about what the
    operator's current employer is called was the bug: /opportunities rendered "[Confidential]"
    while /api/opportunities returned the real name to anything that asked.
    """
    o, e = row.opp, row.ev
    return {
        "id": o.id,
        "track": o.track,
        "title": redact_text(o.title, mapping or {}, enabled=conf),
        "org": redact_name(row.org_name or o.org_name, mapping or {}, enabled=conf),
        "source": row.source_name,
        "stage": o.stage,
        "verdict": e.verdict if e else None,
        "score": e.score if e else None,
        "weighted_score": e.weighted_score if e else None,
        "needs_review": bool(e.needs_review) if e else False,
        "ghost_score": o.ghost_score,
        "pre_score": o.pre_score,
        "url": o.url,
    }


@router.get("/health")
async def health():
    # `service` is the identity marker the browser extension probes for. The extension POSTs the
    # text of the page the operator is reading, so before it sends anything it must confirm the
    # thing listening on a candidate port is actually Kestrel and not some unrelated local server
    # that happens to answer /health.
    return {"status": "ok", "service": "kestrel", "version": __version__}


@router.get("/api/updates/status")
async def updates_status():
    """What the tray polls: is a newer version worth advertising right now? Honors the Settings
    toggle, Skip and Remind me, exactly like the banner. No network call."""
    from kestrel.db.base import utcnow_iso
    from kestrel.services import updater
    from kestrel.services.setting_overrides import load_settings_with_db

    async with sessionmaker()() as s:
        enabled = (await load_settings_with_db(s)).updates.enabled
        state = await updater.load_state(s)
    version = updater.banner_version(state, __version__, utcnow_iso()) if enabled else None
    return {"available": version is not None, "version": version}


class PageChange(BaseModel):
    """One page change in the desktop window, as the new page saw it (D-UI-204). Numbers only and
    two in-app paths: nothing about roles or the person."""

    to: str = Field(default="", max_length=200)
    came_from: str = Field(default="", max_length=200)
    vt: bool = False
    ttfb_ms: float = 0
    reveal_ms: float = 0
    hidden: bool = False
    # What the page being left saw as it was swapped out (pageswap), when it saw anything: whether
    # Chromium gave it a transition, how many animations were running, whether a background
    # update was in flight, and how long its main thread was busy in the last second.
    out_vt: bool | None = None
    out_anims: int = 0
    out_htmx: int = 0
    out_busy_ms: float = 0
    # An in-place page change (D-UI-210): no new document, so no navigation timing; instead how
    # long the page took to arrive and how long the swap itself took.
    inplace: bool = False
    fetch_ms: float = 0
    swap_ms: float = 0


@router.post("/api/diag/page")
async def diag_page(change: PageChange) -> JSONResponse:
    """The page-change recorder (owner round 13: an occasional black flash between pages): whether
    the cross-fade ran and how long the new page took to draw, written to Kestrel's own log so the
    diagnostics file carries it. Never leaves the computer."""
    _log.info(
        "page_change", to=change.to[:200], came_from=change.came_from[:200], vt=change.vt,
        ttfb_ms=round(max(0.0, min(change.ttfb_ms, 600000.0))),
        reveal_ms=round(max(0.0, min(change.reveal_ms, 600000.0))), hidden=change.hidden,
        out_vt=change.out_vt, out_anims=max(0, min(change.out_anims, 10000)),
        out_htmx=max(0, min(change.out_htmx, 1000)),
        out_busy_ms=round(max(0.0, min(change.out_busy_ms, 600000.0))),
        inplace=change.inplace, fetch_ms=round(max(0.0, min(change.fetch_ms, 600000.0))),
        swap_ms=round(max(0.0, min(change.swap_ms, 600000.0))),
    )
    return JSONResponse({"ok": True})


@router.post("/api/quit", dependencies=[LOCAL_ONLY])
async def quit_app():
    """The in-app "Quit Kestrel" button: the same real quit as the tray's Quit (D-UI-27), never
    the close-to-tray hide. Headless serve has no shell to quit and says so."""
    from kestrel.web.desktop_bridge import request_quit

    return {"quitting": request_quit()}


from kestrel.ui_events import router as _ui_event_router  # noqa: E402  (D-DIAG-701)

router.include_router(_ui_event_router, dependencies=[LOCAL_ONLY])


@router.post("/api/focus")
async def focus():
    # A second launch POSTs here to raise the running window (SPEC-INTERFACES 1.1 F5). The desktop
    # shell registers show_window via desktop_bridge; headless `kestrel serve` has no handler, so
    # this is a harmless no-op there.
    from kestrel.web.desktop_bridge import request_focus

    return {"focused": request_focus()}


@router.post("/api/opportunities/lookup")
async def opportunities_lookup(request: Request):
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return json_error("invalid JSON body", "NET-005", 400, route=route_of(request))
    urls = body.get("urls") if isinstance(body, dict) else None
    # The extension sends at most 100 per page; anything past that is not a board page's links.
    urls = [u[:INGEST_URL_MAX] for u in (urls if isinstance(urls, list) else [])
            if isinstance(u, str)][:100]
    async with sessionmaker()() as s:
        return await lookup_by_urls(s, urls)


# The capture body's allowlist (issue #186 review round 5, D-EXT-777). Overlong strings are cut,
# never refused, like every other hostile-input boundary here; a wrong type is refused.
# The limits live with manual_ingest, which every caller passes through (D-EXT-777).
INGEST_TEXT_MAX, INGEST_URL_MAX, INGEST_TITLE_MAX = TEXT_MAX, URL_MAX, NAME_MAX


class IngestBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    url: str | None = None
    text: str | None = None
    title: str | None = None
    org_name: str | None = None
    track: Literal["employment", "consulting"] | None = None
    score_now: bool = False


def _cut(value: str | None, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) else None


@router.post("/api/opportunities/ingest")
async def opportunities_ingest(request: Request):
    """Ingest one captured page (the extension's capture button; the MCP ingest_opportunity tool):
    a url and/or the readable text of a page the operator is already viewing. It enters the pipeline
    like any scraped posting. Reads a handed-over page only; never crawls or acts externally."""
    from kestrel.ingest.manual import manual_ingest

    try:
        raw = await request.json()
    except (ValueError, TypeError):
        return json_error("invalid JSON body", "NET-005", 400, route=route_of(request))
    # Page text is hostile input (D-SEC-20): only these fields, only these types, and each one cut
    # to a length a real posting fits in (the extension reads at most 40,000 characters).
    try:
        body = IngestBody.model_validate(raw if isinstance(raw, dict) else None, strict=True)
    except ValidationError:
        return json_error("a field has the wrong type", "NET-005", 400, route=route_of(request))
    url, text = _cut(body.url, INGEST_URL_MAX), _cut(body.text, INGEST_TEXT_MAX)
    if not (url or text):
        return json_error("provide a url or text", "NET-007", 400, route=route_of(request))
    from kestrel.services.extension import is_linkedin

    origin = request.headers.get("origin") or ""
    # The extension is known by its Origin or by the key header it always sends, so the refusal
    # does not depend on how a browser fills in Origin (D-EXT-772).
    from_extension = bool(request.headers.get("x-kestrel-key")) or origin.split(":", 1)[0] in (
        "chrome-extension", "moz-extension", "safari-web-extension")
    if from_extension and is_linkedin(url):
        # D-SRC-5: the extension never reads LinkedIn; a LinkedIn posting is pasted by hand.
        return json_error("linkedin", "NET-010", 422, route=route_of(request))
    # The "from the browser extension" label follows the key check, never the Origin or the mere
    # presence of the header: only a request that carries the shared key (the check every
    # /api/extension route makes) is labeled (D-EXT-885).
    from kestrel.web.auth import current_key, key_is_valid

    key_ok = key_is_valid(request.headers.get("X-Kestrel-Key"), await current_key())
    async with sessionmaker()() as s:
        opp = await manual_ingest(
            s, url=url, text=text, title=_cut(body.title, INGEST_TITLE_MAX),
            org_name=_cut(body.org_name, INGEST_TITLE_MAX), track=body.track or "employment",
            captured_via="extension" if key_ok else None,
        )
        if opp is not None and body.score_now:
            # Capture and score now (issue #186, D-EXT-746): the role's queued embed moves to the
            # front of its own queue. Priority only orders claims within a tier, so a tier that
            # is mid-drain is never interrupted.
            from sqlalchemy import func, update

            from kestrel.db.models import Task
            from kestrel.queue.rescore import RESCORE_PRIORITY

            await s.execute(
                update(Task)
                .where(Task.type == "embed", Task.status == "pending",
                       func.json_extract(Task.payload, "$.opportunity_id") == opp.id)
                .values(priority=RESCORE_PRIORITY)
            )
            await s.commit()
        if opp is None:
            return json_error("nothing to ingest", "NET-007", 400, route=route_of(request))
        # The answer, read now as plain values: nothing after this point can expire them.
        answer = {"id": opp.id, "title": opp.title, "stage": opp.stage, "track": opp.track}
        notify = key_ok and s.info.get("manual_ingest_new") == opp.id
    if notify:
        # Role received and being scored (issue #267): a bell row, in its own session after the
        # role is stored, so a failure here is logged and never changes the capture's answer.
        from sqlalchemy.exc import SQLAlchemyError

        from kestrel.services import capture_notice

        try:
            async with sessionmaker()() as s:
                await capture_notice.record(s, answer["id"], answer["title"])
                await s.commit()
        except SQLAlchemyError as exc:
            structlog.get_logger(__name__).warning(
                "capture_notice_failed", opp_id=answer["id"], error=type(exc).__name__)
        else:
            capture_notice.tell_the_window()
    return answer


@router.get("/api/opportunities")
async def api_opportunities(request: Request):
    f = filters_from_query(request.query_params)
    f.shareable = True  # a source whose terms forbid passing postings on stays out (D-SRC-19)
    async with sessionmaker()() as s:
        page = await list_opportunities(s, f)
        conf, mapping = await confidential(s)
    return {
        "total": page.total,
        "page": page.page,
        "pages": page.pages,
        "page_size": page.page_size,
        "rows": [_row_json(r, mapping, conf=conf) for r in page.rows],
    }


@router.get("/api/opportunities/{opp_id}")
async def api_opportunity(opp_id: int):
    async with sessionmaker()() as s:
        detail = await get_detail(s, opp_id)
        if detail is None:
            return json_error("not found", "NET-008", 404, route="/api/opportunities/{opp_id}")
        from kestrel.services.export_terms import restricted_ids

        if await restricted_ids(s, [opp_id]):
            return json_error(
                RESTRICTED_SENTENCE, "NET-009", 403, route="/api/opportunities/{opp_id}"
            )
        hidden = await restricted_ids(s, [m.id for m in detail["dedup_members"]])
        conf, mapping = await confidential(s)
    o, e = detail["opp"], detail["ev"]
    org = detail["org"].name if detail.get("org") else o.org_name
    return {
        "id": o.id,
        "title": redact_text(o.title, mapping, enabled=conf),
        "org": redact_name(org, mapping, enabled=conf),
        "track": o.track,
        "stage": o.stage,
        "verdict": e.verdict if e else None,
        "verdict_model": e.verdict_model if e else None,
        "score": e.score if e else None,
        "weighted_score": e.weighted_score if e else None,
        "needs_review": bool(e.needs_review) if e else False,
        # The redacted display copy from get_detail: the Tier 2 prose names the employer.
        "dimensions": detail["ev_json"]["dimensions"],
        "blockers": detail["ev_json"]["blockers"],
        "legitimacy": detail["ev_json"]["legitimacy"],
        "dedup_members": [m.id for m in detail["dedup_members"] if m.id not in hidden],
        "override": _override_json(detail["override"]),
    }


@router.get("/api/pursuits")
async def api_pursuits(request: Request):
    """The person's applications, read only (D-IMPORT-10): `id` is the Kestrel ID, the same one
    the applications export carries. Filters: `track`, `status`, `since` (an ISO date or time, on
    the last change). Pages: `limit` (up to 500) and `cursor` (the previous `next_cursor`).
    The shared key and Confidential mode apply as they do to /api/opportunities."""
    from kestrel.services import pursuit_api

    q = request.query_params
    try:
        limit = int(q.get("limit") or pursuit_api.DEFAULT_LIMIT)
    except ValueError:
        return json_error("limit must be a whole number", "NET-006", 400, route=route_of(request))
    async with sessionmaker()() as s:
        try:
            page = await pursuit_api.list_applications(
                s, track=q.get("track") or None, status=q.get("status") or None,
                since=q.get("since"), cursor=q.get("cursor"), limit=limit,
            )
        except pursuit_api.BadQuery as exc:
            _log.info("pursuits_query_refused", error_type=type(exc).__name__, error=str(exc))
            said = authored_error(exc, pursuit_api.QUERY_REFUSALS, pursuit_api.QUERY_FALLBACK)
            return json_error(said, "NET-006", 400, route=route_of(request))
    return {"rows": page.rows, "next_cursor": page.next_cursor}


async def oob_nav_counts(session) -> str:
    """The sidebar count badges as out-of-band swaps (the /status/counts markup), for a write
    response whose change moves a badge."""
    from kestrel.web.routes_control import _nav_counts

    counts = await _nav_counts(session)
    return "".join(
        f'<span id="nav-count-{key}" class="n" hx-swap-oob="true">{n if n else ""}</span>'
        for key, n in counts.items()
    )


def _override_json(row) -> dict | None:
    if row is None:
        return None
    return {
        "operator_verdict": row.operator_verdict,
        "operator_score": row.operator_score,
        "reason": row.reason,
        "created_at": row.created_at,
    }


@router.post("/api/opportunities/{opp_id}/override")
async def api_override(opp_id: int, request: Request):
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("application/json"):
        try:
            data = await request.json()
        except (ValueError, TypeError):
            return json_error("invalid JSON body", "NET-005", 400, route=route_of(request))
    else:
        data = dict(await request.form())
    if not isinstance(data, dict):
        return json_error("body must be an object", "NET-005", 400, route=route_of(request))
    mode = str(data.get("mode") or "agree")
    reason = (data.get("reason") or "").strip() or None
    # The Disagree control sends a fit word (D-UI-45); it is mapped to the stored verdict and a
    # training score below, once the opportunity's track is known. Anything outside the four
    # words is refused like an unknown verdict.
    fit_word = (data.get("fit") or "").strip().lower() or None
    if fit_word is not None:
        mode = "override"
        try:
            verdict_for_fit(fit_word)
        except ValueError:
            return json_error(
                f"not a fit word: {fit_word}", "NET-006", 422, route=route_of(request)
            )
    if mode == "override" and not reason:
        # A full verdict override is a disagreement label; the "why" is the point (learning loop).
        return json_error("override requires a reason", "NET-006", 400, route=route_of(request))
    operator_verdict = data.get("operator_verdict") or None
    if operator_verdict is not None and operator_verdict not in VERDICTS:
        # The override is a label the learning loop trains on; an arbitrary string here would
        # poison calibration silently rather than fail loudly.
        return json_error(
            f"operator_verdict must be one of {', '.join(VERDICTS)}", "NET-006", 422,
            route=route_of(request),
        )
    score = data.get("operator_score")
    try:
        score = float(score) if score not in (None, "") else None
    except (TypeError, ValueError):
        score = None
    async with sessionmaker()() as s:
        if fit_word is not None:
            opp = await s.get(Opportunity, opp_id)
            if opp is None:
                return json_error("not found", "NET-008", 404, route=route_of(request))
            operator_verdict, score = verdict_for_fit(fit_word, opp.track)
        row = await record_override(
            s,
            opp_id=opp_id,
            mode=mode,
            operator_verdict=operator_verdict,
            operator_score=score,
            reason=reason,
        )
        if row is None:
            return json_error("not found", "NET-008", 404, route=route_of(request))
        override_json = _override_json(row)
        word = fit_word_for_verdict(row.operator_verdict, row.operator_score)
        # The row's "you said" pill and the badges follow the save (D-UI-45): the badges out of
        # band, the list through its pipelineRefresh listener.
        oob = await oob_nav_counts(s) if request.headers.get("HX-Request") else ""
    if request.headers.get("HX-Request"):
        body = templates().TemplateResponse(
            request, "partials/override_done.html", {"override": row, "word": word}
        ).body.decode("utf-8")
        return HTMLResponse(body + oob, headers={"HX-Trigger": "pipelineRefresh"})
    override_json["fit_word"] = word
    return {"ok": True, "override": override_json}


@router.get("/api/runs")
async def api_runs():
    async with sessionmaker()() as s:
        runs = await list_runs(s)
    return {
        "runs": [
            {
                "id": r.id, "name": r.name, "track": r.track, "status": r.status,
                "started_at": r.started_at, "finished_at": r.finished_at, "counts": r.counts,
            }
            for r in runs
        ]
    }


@router.get("/api/runs/active")
async def api_runs_active():
    async with sessionmaker()() as s:
        return await live_activity(s)
