"""Models page, the parts that act (D-UI-105, D-UI-147): Health check, downloads, the online key,
the Change model drawer and the speed setting. Each swaps its own section in place.

  GET  /models/health            the Health check card (polled while a check or fix runs)
  POST /models/health/run        Run check: the preflight in a background thread
  POST /models/health/fix        Fix it: rebuild Kestrel's models, then test again (a Scoring
                                 steps row passes ?step= and gets its answer beside the click)
  GET  /models/downloads         the Models on this computer card (polled while work runs)
  POST /models/download          Download what is missing, then tune it automatically
  POST /models/download/pause    Pause (a later Resume continues where it stopped)
  POST /models/online/key        Test, Save or Remove a provider key (never echoed back)
  GET  /models/claude            Local Claude Code login and connection status
  POST /models/online/claude     Explicit account, login continuation or model selection action
  GET  /models/chatgpt           Local ChatGPT account status and saved model choice
  POST /models/online/chatgpt    Explicit account, catalog or model selection action
  GET  /models/change/{tier}     the Change model drawer body
  POST /models/change/{tier}     Save a pick (local, or online after the operator confirmed)
  POST /models/change/{tier}/undo | /reset
  POST /models/speed             roles scored at once

Nothing here sends operator data anywhere: an online model is only recorded, and the ask before
anything is sent stays where the send happens (hard rule 1, Privacy). A model list request carries
only the key."""

from __future__ import annotations

import asyncio
import hmac
import json
import re
import secrets
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel import netloc
from kestrel.config import (
    BackendConfig,
    Concurrency,
    Settings,
    disclosure_summary,
    ever_ticked,
    switched_on,
)
from kestrel.date_display import format_display
from kestrel.db.models import Run, Setting
from kestrel.llm import consent, egress, profiles
from kestrel.llm import providers as prov
from kestrel.services import claude_login, lan_servers
from kestrel.services import hosted_models as hm
from kestrel.services import model_tasks as mt
from kestrel.services import setup_state as ss
from kestrel.services.setting_overrides import load_settings_with_db
from kestrel.web import bench_view
from kestrel.web import models_view as mv
from kestrel.web.auth import LOCAL_ONLY, request_is_local
from kestrel.web.deps import sessionmaker, templates
from kestrel.web.errors import code_headers, fixed_reason, plain_error
from kestrel.web.pages.models_chatgpt_form import action_form

log = structlog.get_logger()
router = APIRouter()

UNDO_PREFIX = "models.undo."
# In-process conveniences only: what to do when the work now running ends. Nothing that matters
# lives here (hard rule 5): a restart just leaves the buttons for the operator to press again.
_after: dict[str, bool] = {"retest": False, "tune": False}


ONLINE_NOTE = "Not needed while Kestrel runs online."
ONLINE_REFUSED = "Not needed while Kestrel runs online. Nothing was started."


async def _online_only() -> bool:
    """True under the Online choice. The routes that start a local check, rebuild or download ask
    this on the server, so a stale page or a hand-made request cannot start local work (D-115)."""
    from kestrel.web.pages.setup import _rows

    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        rows = await _rows(s)
    return consent.run_choice(settings, rows)[0] == "hosted"


# Copyable, never run by Kestrel (#144). Blocks Ollama's outbound traffic, so models must be
# downloaded first. Not verified on a real machine: BLOCKED, requires local (see the report).
FIREWALL_TIP = (
    ("Windows (PowerShell as administrator)",
     'New-NetFirewallRule -DisplayName "Block Ollama outbound" -Direction Outbound '
     '-Program "$env:LOCALAPPDATA\\Programs\\Ollama\\ollama.exe" -Action Block'),
    ("Linux (when Ollama runs as the ollama user)",
     "sudo iptables -A OUTPUT -m owner --uid-owner ollama ! -o lo -j REJECT"),
    ("macOS", "Use an application firewall such as LuLu or Little Snitch to deny ollama "
              "outbound connections."),
)


def _tier_key(tier: str) -> str | None:
    return tier if tier in mv.CHANGEABLE else None


def _frag(request: Request, name: str, ctx: dict) -> HTMLResponse:
    return templates().TemplateResponse(request, f"partials/{name}", ctx)


async def _state() -> tuple[ss.SetupState, dict[str, Any]]:
    from kestrel.web.pages.setup import models_snapshot, setup_state

    return await setup_state(), await models_snapshot()


# ======================================================================================= health
async def health_ctx(message: str = "", ok: bool = True) -> dict[str, Any]:
    from kestrel.web.pages.setup import action_ctx, models_snapshot, setup_state

    snap = await models_snapshot()
    ctx = action_ctx(snap)
    # A fix that finished starts the re-test by itself; one that failed just stops.
    if _after["retest"] and not ctx["running"]:
        _after["retest"] = False
        if not snap.get("failed"):
            try:
                ss.verify()
                ctx = action_ctx(snap)
            except ss.ActionBusy:
                pass
    report = ss.load_report()
    choice = (await setup_state()).choice
    online = choice == "hosted"
    # Under Online the rows of an earlier local check are hidden, not shown as current (D-115).
    rows = [] if online else mv.health_rows(report)
    la_rows = [] if online else mv.local_ai_rows(report)
    return {
        "hc_rows": rows, "la_rows": la_rows,
        "hc_online": online, "hc_both": choice == "both",
        "hc_running": ctx["running"],
        "hc_fixing": bool(snap.get("live") and snap.get("kind") == "build"),
        "hc_percent": next(
            (i["percent"] for i in snap.get("items", []) if i.get("percent") is not None), None),
        "hc_when": format_display((report or {}).get("ran_at"), kind="datetime", time_style="24h"),
        "hc_failed": any(r["state"] == "fail" for r in rows),
        "hc_la_warn": any(r["state"] in ("warn", "fail") for r in la_rows),
        "hc_any_fix": any(r["fixable"] for r in rows),
        "hc_message": message, "hc_ok": ok,
        "hc_log": (ctx["action"] or {}).get("lines", [])[-12:] if ctx["action"] else [],
        "hc_note": ONLINE_NOTE,
        "hc_firewall": FIREWALL_TIP,
        # The standalone re-renders (health poll, run/fix swaps) pass only this dict, so the
        # template's grey-out needs `choice` here too (#115).
        "choice": choice,
    }


@router.get("/models/health", response_class=HTMLResponse)
async def health(request: Request):
    return _frag(request, "models_health.html", await health_ctx())


@router.post("/models/health/run", response_class=HTMLResponse)
async def health_run(request: Request):
    if await _online_only():  # nothing runs while online, whatever the page showed
        return _frag(request, "models_health.html", await health_ctx(ONLINE_REFUSED, True))
    try:
        await asyncio.to_thread(ss.forget_ollama_probe)
        ss.verify()
        msg, ok = "", True
    except ss.ActionBusy:
        msg, ok = "A check is already running.", False
    return _frag(request, "models_health.html", await health_ctx(msg, ok))


@router.post("/models/health/fix", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def health_fix(request: Request):
    from kestrel.web.pages.setup import start_action

    step = request.query_params.get("step", "")
    step = step if step in mv.CHANGEABLE else ""
    if await _online_only():
        message, started = ONLINE_REFUSED, True
    else:
        _state_, message, status = await start_action("build")
        started = status is None
        if started:
            _after["retest"] = True
            message = "Rebuilding Kestrel's models. Kestrel tests again when it finishes."
    ctx = await health_ctx(message or "", started)
    if step:
        # A Scoring steps row asked: the answer goes beside the click, and the Health check card
        # follows out of band (D-114).
        ctx.update(fx_step=step, fx_message=message or "", fx_ok=started, hc_oob=True)
        return _frag(request, "models_fix_result.html", ctx)
    return _frag(request, "models_health.html", ctx)


# ===================================================================================== downloads
SIZES_NOTE = "resumes if interrupted"


async def downloads_ctx(message: str = "", ok: bool = True) -> dict[str, Any]:
    from kestrel.web.pages.setup import start_action

    state, snap = await _state()
    cat = profiles.load_catalog()
    prof = cat.profile(state.profile)
    live = bool(snap.get("live"))
    # Pulls finished and Kestrel's tuned models are still missing: build them without a click.
    if _after["tune"] and not live and not state.missing_tags and state.missing_derived:
        _after["tune"] = False
        _st, msg, status = await start_action("build")
        if status is None:
            snap = (await _state())[1]
            live = bool(snap.get("live"))
    items = {i["target"]: i for i in snap.get("items", [])}
    roles: dict[str, list[str]] = {}
    for key in ("tier1", "tier2", "docsel", "tier3"):
        tag = prof.models.for_tier(key)
        if tag:
            roles.setdefault(tag, []).append(mv.STEP_BY_KEY[key]["name"])
    if prof.models.embed:
        roles.setdefault(prof.models.embed, []).append("Matching similar roles")
    rows = []
    for tag in state.base_tags:
        item = items.get(tag)
        size = cat.model_sizes_gb.get(tag)
        rows.append({
            "tag": tag, "size": f"{size:g} GB" if size else "",
            "what": ", ".join(roles.get(tag, [])).lower().capitalize()
            if len(roles.get(tag, [])) > 1 else (roles.get(tag) or [""])[0],
            "ready": tag not in state.missing_tags,
            "item": item if item and item["status"] in ("pending", "leased") else None,
            "failed": bool(item and item["status"] in ("dead", "failed")),
            "error": (item or {}).get("error", ""),
            "code": (item or {}).get("code"),
        })
    missing = [r for r in rows if not r["ready"]]
    total_gb = sum(cat.model_sizes_gb.get(t, 0) for t in state.missing_tags)
    tuning = [i for i in snap.get("items", []) if i["kind"] == "build"
              and i["status"] in ("pending", "leased")]
    async with sessionmaker()() as session:
        settings = await load_settings_with_db(session)
    return {
        **speed_view(settings),
        "dl_rows": rows, "dl_missing": len(missing), "dl_gb": total_gb,
        "dl_live": live, "dl_stopping": bool(snap.get("stopping")),
        "dl_online": state.choice == "hosted", "dl_note_online": ONLINE_NOTE,
        "dl_hosted": prof.hosted, "dl_engine_down": state.ollama_version is None
        and not prof.hosted,
        "dl_tuning": tuning, "dl_tune_missing": bool(state.missing_derived) and not missing,
        "dl_commands": [f"ollama pull {t}" for t in state.missing_tags],
        "dl_note": SIZES_NOTE, "dl_no_ollama": lan_servers.only_non_ollama(settings),
        "dl_message": message, "dl_ok": ok,
    }


def _downloads(request: Request, ctx: dict) -> HTMLResponse:
    return _frag(request, "models_downloads.html", ctx)


@router.get("/models/downloads", response_class=HTMLResponse)
async def downloads(request: Request):
    return _downloads(request, await downloads_ctx())


@router.post("/models/download", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def download(request: Request):
    from kestrel.web.pages.setup import start_action

    if await _online_only():
        return _downloads(request, await downloads_ctx(ONLINE_REFUSED, True))
    state, message, status = await start_action("pull")
    if status is None:
        _after["tune"] = True
    elif message is None:
        message = ""
    return _downloads(request, await downloads_ctx(message or "", status is None))


@router.post("/models/download/tune", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def tune(request: Request):
    from kestrel.web.pages.setup import start_action

    if await _online_only():
        return _downloads(request, await downloads_ctx(ONLINE_REFUSED, True))
    _s, message, status = await start_action("build")
    return _downloads(request, await downloads_ctx(message or "", status is None))


@router.post("/models/download/pause", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def download_pause(request: Request):
    from kestrel.web.pages.setup import start_action

    _after["tune"] = False
    _s, message, _status = await start_action("cancel")
    return _downloads(request, await downloads_ctx(message or "Paused. Press Resume to continue."))


# ================================================================================ online key
def _disclosure_view(settings: Settings) -> dict[str, Any]:
    mode = settings.llm.hosted_mode
    terms = mode.disclosure_terms()
    return {
        "tier_sends": terms["sends"],
        "provider_reads": terms["provider_reads"],
        "disclosure_summary_data": disclosure_summary(mode),
    }


def _preset_id(provider: str, settings: Settings) -> str | None:
    return provider if provider in prov.presets(settings) else None


async def online_ctx(message: str = "", ok: bool = True, *, open_: bool = False) -> dict[str, Any]:
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
    return online_view(settings, message, ok, open_)


def online_view(settings: Settings, message: str = "", ok: bool = True, open_: bool = False):
    from kestrel.services.other_service import services as own_services
    from kestrel.web.announcements import service_held_notice

    externals = prov.external_backends(settings)
    providers = []
    for pid, preset in prov.presets(settings).items():
        backend = externals.get(preset["backend"])
        saved = bool(backend) and (
            bool(backend.api_key) or prov.secret_present(backend.api_key_env))
        providers.append({
            "id": pid, "label": preset["label"], "saved": saved, "console": preset["console"],
            "mono": preset["label"][:1].upper(), "prefix": preset["key_prefix"],
            "notice": preset.get("notice"),
        })
    connected = [p for p in providers if p["saved"]]
    key_backends = {p["backend"] for p in prov.presets(settings).values()}
    assigned = [name for name, _ in prov.online_assignments(settings)]
    return {
        "on_providers": providers, "on_connected": connected,
        "on_all_plan": bool(assigned) and all(
            name not in key_backends and name in externals
            and externals[name].provider in ("claude-code", "chatgpt") for name in assigned
        ),
        "claude": _claude_context(settings),
        "chatgpt_entry": lambda: _chatgpt_entry(settings),
        "on_waiting": service_held_notice(settings) is not None,  # its work waits for the person
        "on_message": message, "on_ok": ok, "on_open": open_,
        # The person's own services that have an address (issue 321): each gets its own
        # Connect form, which names it and shows the address the tick is for.
        "on_services": [s for s in own_services() if s.address and s.id in externals],
        **_disclosure_view(settings),
    }


@router.post("/models/online/key", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def online_key(request: Request):
    """Test or Save (or Remove) one provider's key. The value is never echoed or logged; only
    its last four characters can appear (settings._keybox_op)."""
    from kestrel.web.pages.settings import _keybox_op

    form = await request.form()
    provider = str(form.get("provider") or "")
    op = str(form.get("op") or "test")
    op = op if op in ("test", "save", "remove") else "test"
    value = str(form.get("api_key") or "").strip()
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        pid = _preset_id(provider, settings)
        preset = prov.presets(settings).get(pid or "")
        backend = prov.external_backends(settings).get(preset["backend"]) if preset else None
        if preset is None or backend is None or not backend.api_key_env:
            ctx = online_view(settings, "Choose a provider first.", False, True)
        else:
            from kestrel.services.other_service import ADDRESS_CHANGED, is_service, key_action

            if is_service(pid) and op != "remove":
                if not backend.base_url:
                    result = {"ok": False, "text": (
                        "Set the Other service address in Settings > Computer first, "
                        "then return here to test the connection."
                    )}
                else:
                    # A typed key is for the address this page showed (issue 321): the form
                    # posts it, and key_action compares it with the saved one as it reads it.
                    # With no typed key the saved pair is used, which is its own.
                    shown = str(form.get(f"address.{pid}") or "") if value else backend.base_url
                    result = await key_action(
                        op, shown, value, s, settings, service=str(pid), edit=False,
                    ) if shown else {"ok": False, "text": ADDRESS_CHANGED}
            elif is_service(pid):
                # Remove saved key: the key alone, under the lock every writer of a service's
                # entries takes (D-UI-37605).
                async with hm.STATE_LOCK:
                    result = await _keybox_op(op, backend, preset["label"], value)
            else:
                result = await _keybox_op(op, backend, preset["label"], value)
            log.info("models_online_key", provider=pid, op=op, ok=result["ok"],
                     pasted=bool(value))
            settings = await load_settings_with_db(s)
            ctx = online_view(settings, result["text"], result["ok"], True)
    ctx["on_selected"] = pid or ""
    ctx["oob"] = True  # the Online card on the page updates beside the drawer
    ctx["choice"] = (await _state())[0].choice
    return _frag(request, "models_online.html", ctx)


@router.post("/models/online/connect", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def online_connect(request: Request) -> HTMLResponse:
    """Connect one of the person's own services through the existing hosted acknowledgement
    gate. The tick is for the address the form showed: when that is no longer the saved one,
    nothing is asked of the service and nothing is saved (issue 321, D-UI-32102)."""
    from kestrel.services.hosted_connect import connect_provider
    from kestrel.services.other_service import BACKEND, is_service
    from kestrel.web.pages.settings import _active_profile_name

    form = await request.form()
    service = str(form.get("service") or BACKEND)
    service = service if is_service(service) else BACKEND
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        out = await connect_provider(
            s, settings, provider=service, api_key="", acknowledged=form.get("ack") == "on",
            free_only=False, switch=form.get("switch") == "on", profile=_active_profile_name(),
            shown_address=str(form.get("address") or ""),  # a form without it accepts nothing
        )
        settings = await load_settings_with_db(s)
    ctx = online_view(settings, out.message, out.ok, True)
    ctx.update(on_selected=service, oob=True, choice=(await _state())[0].choice)
    return _frag(request, "models_online.html", ctx)


@router.get("/models/online", response_class=HTMLResponse)
async def online(request: Request):
    ctx = await online_ctx(open_=request.query_params.get("open") == "1")
    ctx["on_selected"] = ""
    return _frag(request, "models_online.html", ctx)


# ======================================================================= ChatGPT plan
_CHATGPT_CHANGED = "This ChatGPT setup changed. Review the current selections and try again."
_CHATGPT_KEY = secrets.token_bytes(32)
_chatgpt_lock = asyncio.Lock()
_chatgpt_catalog_lock = asyncio.Lock()
_chatgpt_start_epoch = ""
_claude_start_epoch = ""


@dataclass(frozen=True)
class _ChatGPTCatalog:
    account: str
    generation: str
    revision: str
    models: dict[str, str]


_chatgpt_catalog: _ChatGPTCatalog | None = None


def _chatgpt_state():
    from kestrel.llm import chatgpt_auth

    return chatgpt_auth.current(), chatgpt_auth.pending(), chatgpt_auth.generation()


def _chatgpt_form_stamp(*parts: Any) -> str:
    state = json.dumps(parts, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.digest(_CHATGPT_KEY, state, "sha256").hex()


def _chatgpt_entry(settings: Settings) -> str:
    """The local Models page can start a first login directly after showing the notice."""
    ctx = _chatgpt_context(settings)
    if ctx["cg_account"] or ctx["cg_pending"]:
        return ""
    return ctx["cg_account_stamp"]


def _plan_routing_stamp(settings: Settings) -> str:
    return _chatgpt_form_stamp("routes", *hm.routing_state(settings))


def _plan_is_running(settings: Settings) -> bool:
    return settings.llm.mode == "hosted" and consent.online_send_held(settings) is None


def _preferred_plan_model(
    settings: Settings, assigned: list[tuple[str, str]], name: str,
    account: str | None, models: dict[str, str], default: str,
) -> str:
    """Active assignments win. Never carry a model across accounts or trust an old catalog."""
    if not account or not name or not models:
        return default
    for backend, model in assigned:
        if backend == name and model in models:
            return model
    saved = settings.llm.backends.get(name)
    if saved and (saved.plan_account() or saved.claude_account()) == account:
        previous = saved.last_plan_model
        if previous and previous in models:
            return previous
    return default


def _assigned_plan_models(assigned: list[tuple[str, str]], backend_name: str) -> dict[str, str]:
    return {
        tier: model for tier, (backend, model) in zip(prov.HOSTED_TIERS, assigned, strict=True)
        if backend == backend_name and model
    }


def _both_subscriptions_signed_in() -> bool:
    from kestrel.llm import claude_plan

    account, pending, _ = _chatgpt_state()
    return bool(claude_plan.binding() and account and not pending)


def _chatgpt_context(settings: Settings) -> dict[str, Any]:
    from kestrel.llm import chatgpt_auth, chatgpt_plan

    account, pending, generation = _chatgpt_state()
    account_id = account.id if account else ""
    catalog = _chatgpt_catalog
    if catalog and (catalog.account, catalog.generation) != (account_id, generation):
        catalog = None
    assigned = prov.online_assignments(settings)
    name = chatgpt_plan.backend_name(account_id) if account else ""
    configured = bool(name) and all(backend == name for backend, _ in assigned)
    # A login begun before another provider was selected or approval changed
    # cannot replace the newer choice when the browser finally returns.
    routing = _plan_routing_stamp(settings)
    account_stamp = _chatgpt_form_stamp("account", account_id, pending, generation,
                                        routing if not (account or pending) else "")
    catalog_stamp = _chatgpt_form_stamp(
        "catalog", account_stamp, catalog.revision if catalog else "",
    )
    save_stamp = _chatgpt_form_stamp("save", catalog_stamp, routing)
    # A later Claude login in another panel or window supersedes automatic
    # selection only. Manual changes remain explicit independent actions.
    intent = _chatgpt_form_stamp("intent", routing, _claude_start_epoch,
                                 claude_login.session.last_start())
    models = catalog.models if catalog else {}
    preferred = _preferred_plan_model(settings, assigned, name, account_id, models,
                                      next(iter(models), ""))
    previous_account = not account and not pending and chatgpt_auth.has_registration()
    return {
        "cg_account": account_id, "cg_label": account.label if account else "",
        "cg_pending": pending, "cg_error": chatgpt_auth.last_error(),
        "cg_previous_account": previous_account,
        "cg_usage_held": bool(account and chatgpt_plan.plan_hold(account_id)),
        "cg_generation": generation, "cg_account_stamp": account_stamp,
        "cg_revision": _chatgpt_catalog.revision if _chatgpt_catalog else "",
        "cg_catalog_stamp": catalog_stamp, "cg_save_stamp": save_stamp,
        "cg_intent": intent, "cg_models": models, "cg_preferred": preferred,
        "cg_step_models": _assigned_plan_models(assigned, name) if name else {},
        "cg_finish_allowed": catalog is None,
        "cg_configured": configured,
        "cg_selected": assigned[0][1] if configured and len(set(assigned)) == 1 else "",
        "cg_current": consent.tick_current(settings), "cg_enabled": switched_on(settings),
        "cg_first_enable": not switched_on(settings) and not ever_ticked(settings),
        "cg_running": _plan_is_running(settings),
        **_disclosure_view(settings),
    }


def _chatgpt_fragment(
    request: Request, ctx: dict, message: str = "", *, ok: bool = True, step: str | None = None,
):
    response = _frag(request, "models_chatgpt.html", {
        **ctx, "cg_message": message, "cg_ok": ok, "selected_plan_step": step,
        "both_subscriptions": request.query_params.get("steps") == "1"
        and _both_subscriptions_signed_in(),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@dataclass(frozen=True)
class _ClaudeLink:
    revision: str
    routing: str
    login_start: str = ""
    account: str = ""


_claude_link: _ClaudeLink | None = None
_CLAUDE_CHANGED = "This Claude setup changed. Review it and try again."


def _claude_link_stamp(link: _ClaudeLink, operation: str) -> str:
    return _chatgpt_form_stamp("claude-link", operation, link.revision, link.account)


def _claude_context(settings: Settings) -> dict[str, Any]:
    from kestrel.llm import claude_plan

    login = claude_login.session.snapshot()
    account = claude_plan.binding()
    name = claude_plan.backend_name(account) if account else ""
    assigned = prov.online_assignments(settings)
    configured = bool(name) and all(backend == name for backend, _ in assigned)
    models = claude_plan.MODELS
    selected = models.get(assigned[0][1], "") if configured and len(set(assigned)) == 1 else ""
    preferred = _preferred_plan_model(settings, assigned, name, account, models,
                                      claude_plan.DEFAULT_MODEL)
    routing = _chatgpt_form_stamp(
        "claude-routes", _plan_routing_stamp(settings), account, _chatgpt_start_epoch,
    )
    link = _claude_link
    if not link or link.routing != routing:
        link = None
    check = ""
    if link and link.login_start and link.login_start == claude_login.session.last_start():
        check = _claude_link_stamp(link, "finish")
    return {
        **login,
        "account": account, "models": models, "preferred": preferred, "routing": routing,
        "step_models": _assigned_plan_models(assigned, name) if name else {},
        "start": _chatgpt_form_stamp("claude-start", login["stamp"], routing, _claude_start_epoch),
        "save": _chatgpt_form_stamp("claude-save", routing, _claude_start_epoch),
        "disconnect": _chatgpt_form_stamp("claude-disconnect", account, _claude_start_epoch),
        "check": check,
        "current": consent.tick_current(settings), "enabled": switched_on(settings),
        "first_enable": not switched_on(settings) and not ever_ticked(settings),
        "configured": configured,
        "selected": selected,
        "held": bool(account and claude_plan.plan_hold(account)),
        "running": _plan_is_running(settings),
    }


def _claude_fragment(request: Request, settings: Settings, *, message: str = "", ok: bool = True,
                     continuation: str = "", step: str | None = None) -> HTMLResponse:
    ctx = _claude_context(settings)
    link = _claude_link
    if continuation and link and link.routing == ctx["routing"]:
        ctx[continuation] = _claude_link_stamp(link, continuation)
    elif continuation:
        message, ok = _CLAUDE_CHANGED, False
    response = _frag(request, "models_claude.html", {
        "claude": {**ctx, "message": message, "ok": ok},
        "selected_plan_step": step,
        "both_subscriptions": request.query_params.get("steps") == "1"
        and _both_subscriptions_signed_in(),
        **_disclosure_view(settings),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/models/claude", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def claude_status(request: Request):
    if (request.query_params.get("watch") == "1"
            and claude_login.session.snapshot()["state"] == "waiting"):
        return HTMLResponse(status_code=204, headers={"Cache-Control": "no-store"})
    async with sessionmaker()() as session:
        return _claude_fragment(request, await load_settings_with_db(session))


def _valid_claude_account(account: object) -> bool:
    return isinstance(account, str) and re.fullmatch(r"[0-9a-f]{24}", account) is not None


async def _claude_continue(ctx: dict, op: str, stamp: str) -> tuple[str, str]:
    from kestrel.llm import claude_plan

    global _claude_link, _claude_start_epoch
    if op == "start":
        if ctx["account"] or ctx["state"] == "waiting" or not hmac.compare_digest(
            stamp, ctx["start"],
        ):
            return "", _CLAUDE_CHANGED
        _claude_start_epoch = secrets.token_hex(16)
        link = _ClaudeLink(_claude_start_epoch, ctx["routing"])
        # A local CLI session is not a new sign-in. Always request the client's
        # browser login. Only a successful return may identify an account.
        await asyncio.to_thread(claude_login.session.act, "start", ctx["stamp"])
        _claude_link = replace(link, login_start=claude_login.session.last_start())
        if claude_login.session.snapshot()["state"] in ("waiting", "completed"):
            return "finish", ""
        return "", ""
    if not ctx["check"] or not hmac.compare_digest(stamp, ctx["check"]):
        return "", _CLAUDE_CHANGED
    if ctx["state"] == "waiting":
        return "wait", ""
    if ctx["state"] != "completed" or _claude_link is None:
        return "", ""
    link = _claude_link
    # A returned panel can manually resume an already verified result. The
    # apply handler still rechecks this same account and login before saving.
    if link.account:
        return "apply", ""
    _claude_link = None
    account = await asyncio.to_thread(claude_plan.current)
    if not _valid_claude_account(account):
        return "", "Claude Code reported a successful sign-in. Check your Claude Code account."
    _claude_link = replace(link, account=account)
    return "apply", ""


async def _claude_save(session: AsyncSession, settings: Settings, ctx: dict,
                       form: dict[str, str]) -> tuple[bool, str, bool]:
    from kestrel.db.base import utcnow_iso
    from kestrel.llm import claude_plan

    global _claude_link, _claude_start_epoch
    mode = settings.llm.hosted_mode
    account, model = ctx["account"], form.get("model")
    step = form.get("tier")
    if form["op"] == "apply":
        link = _claude_link
        if (not link or not link.account or link.routing != ctx["routing"]
                or not claude_login.session.completed(link.login_start)
                or not hmac.compare_digest(form["stamp"], _claude_link_stamp(link, "apply"))):
            return False, _CLAUDE_CHANGED, False
        _claude_link = None
        account = link.account
        model = _preferred_plan_model(
            settings, prov.online_assignments(settings), claude_plan.backend_name(account),
            account, ctx["models"], claude_plan.DEFAULT_MODEL,
        )
        await asyncio.to_thread(claude_plan.connect, account)
        if not (ctx["current"] and ctx["enabled"]) or claude_plan.plan_hold(account):
            return True, "Connected to Claude Code.", False
    else:
        if not account or not hmac.compare_digest(form["stamp"], ctx["save"]):
            return False, _CLAUDE_CHANGED, False
        if step and not _both_subscriptions_signed_in():
            return False, _CLAUDE_CHANGED, False
        if model is None or model not in ctx["models"]:
            return False, "Choose a Claude model from the list.", False
        if not ctx["current"] and form.get("ack") != "on":
            return False, "Accept the online models disclosure before saving.", False
        if not ctx["current"] and not ctx["enabled"] and form.get("enable") != "on":
            return False, "Choose to turn on online models before saving this approval.", False
        if not ctx["current"]:
            await consent.turn_on(session, utcnow_iso(), mode.disclosure_terms())
        elif not ctx["enabled"] and form.get("enable") == "on":
            receipt = mode.current_receipt()
            if receipt is None:
                return False, _CLAUDE_CHANGED, False
            await consent.turn_on(session, *receipt, resume=True)
        _claude_start_epoch = secrets.token_hex(16)
    await _store_plan_assignments(session, settings, claude_plan.backend_name(account),
                                  claude_plan.backend(account), model, step=step)
    await session.commit()
    return True, "Model saved." if step else "Claude model saved for all online steps.", True


@router.post("/models/online/claude", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def claude_action(request: Request):
    from kestrel.llm import claude_plan

    global _claude_link, _claude_start_epoch
    try:
        form = await action_form(request)
        if form["op"] not in ("start", "cancel", "finish", "apply", "save", "disconnect"):
            raise ValueError
    except ValueError:
        return HTMLResponse("Invalid Claude action.", status_code=400,
                            headers=code_headers("ONL-010"))
    op, stamp = form["op"], form["stamp"]
    continuation = ""
    refresh = False
    async with _chatgpt_lock, sessionmaker()() as session:
        try:
            if op in ("apply", "save"):
                if op == "apply" and _claude_link and hmac.compare_digest(
                    stamp, _claude_link_stamp(_claude_link, "apply"),
                ):
                    # A late form after Clear everything must not even probe the CLI.
                    account = None
                    if claude_login.session.completed(_claude_link.login_start):
                        account = await asyncio.to_thread(claude_plan.current)
                    if account != _claude_link.account:
                        _claude_link = None
                        settings = await load_settings_with_db(session)
                        return _claude_fragment(request, settings, message=_CLAUDE_CHANGED,
                                                ok=False)
                async with hm.STATE_LOCK:
                    conn = await session.connection()
                    await conn.exec_driver_sql("BEGIN IMMEDIATE")
                    settings = await load_settings_with_db(session)
                    ok, message, refresh = await _claude_save(
                        session, settings, _claude_context(settings), form,
                    )
                    if session.in_transaction():
                        await session.rollback()
            else:
                settings = await load_settings_with_db(session)
                ctx = _claude_context(settings)
                if op in ("start", "finish"):
                    continuation, message = await _claude_continue(ctx, op, stamp)
                    if continuation == "wait":
                        return HTMLResponse(status_code=204)
                    ok = not message
                elif (op == "cancel" and _claude_link is not None
                      and await asyncio.to_thread(claude_login.session.cancel, stamp)):
                    _claude_link = None
                    ok, message = True, ""
                elif op == "disconnect" and ctx["account"] and hmac.compare_digest(
                    stamp, ctx["disconnect"],
                ):
                    await asyncio.to_thread(claude_plan.disconnect)
                    _claude_link = None
                    _claude_start_epoch = secrets.token_hex(16)
                    ok, message = True, "Disconnected from Kestrel."
                    refresh = True
                else:
                    ok, message = False, _CLAUDE_CHANGED
        except (OSError, SQLAlchemyError):
            await session.rollback()
            ok, message = False, "Could not complete the Claude setup. Try again."
        fresh = await load_settings_with_db(session)
        response = _claude_fragment(request, fresh, message=message, ok=ok,
                                     continuation=continuation,
                                     step=form.get("tier", "") if op == "save" else None)
        if ok and refresh:
            response.headers["HX-Trigger-After-Swap"] = "chatgpt-models-saved"
        return response


@router.get("/models/chatgpt", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def chatgpt_status(request: Request):
    from kestrel.llm import chatgpt_auth

    if request.query_params.get("watch") == "1" and chatgpt_auth.pending():
        return HTMLResponse(status_code=204, headers={"Cache-Control": "no-store"})
    async with sessionmaker()() as session:
        return _chatgpt_fragment(request, _chatgpt_context(await load_settings_with_db(session)))


async def _plan_local_embedding(session: AsyncSession, settings: Settings) -> None:
    active = profiles.load_active_profile()
    if active is None or active.profile != profiles.HOSTED_PROFILE:
        return
    # The shipped Ollama route is the only default that needs replacing here. Keep a different
    # YAML or environment choice, and even an explicitly saved copy of that default.
    embed = settings.llm.tiers.get("embed")
    if embed and (embed.backend, embed.model) != ("local", "nomic-embed-text"):
        return
    keys = consent.step_keys("embed", online=False)
    if await session.run_sync(consent.state_now, keys):
        return
    route = profiles.embed_route(active.profile)
    if route:
        await consent.assign_step(session, "embed", *route, online=False, stamp=False)


async def _remember_previous_plan(session: AsyncSession, settings: Settings, target: str) -> None:
    """Older review builds stored the chosen model only in the step assignments."""
    assignments = set(prov.online_assignments(settings))
    if len(assignments) != 1:
        return
    previous, model = assignments.pop()
    backend = settings.llm.backends.get(previous)
    if (previous == target or not backend or backend.last_plan_model is not None
            or not (backend.plan_account() or backend.claude_account())
            or not model or len(model) > 128):
        return
    row = await session.get(Setting, f"llm.backends.{previous}")
    if row and isinstance(row.value, dict):
        await consent.save_backend(session, previous, {**row.value, "last_plan_model": model})


async def _store_plan_assignments(session: AsyncSession, settings: Settings, name: str,
                                  backend: BackendConfig, model: str, *,
                                  step: str | None = None) -> None:
    data = backend.model_dump(by_alias=True, mode="json", exclude_none=True)
    if step:
        configured = settings.llm.backends.get(name)
        if configured and configured.last_plan_model:
            data["last_plan_model"] = configured.last_plan_model
    else:
        await _remember_previous_plan(session, settings, name)
        data["last_plan_model"] = model
    saved = await session.get(Setting, f"llm.backends.{name}")
    if saved is None or saved.value != data:
        await consent.save_backend(session, name, data)
    for tier in (step,) if step else prov.HOSTED_TIERS:
        await consent.assign_step(session, tier, name, model, online=True, stamp=False)
    if step:
        return
    await _plan_local_embedding(session, settings)
    await session.flush()
    fresh = await load_settings_with_db(session)
    rows = await session.run_sync(consent.state_now, (consent.MODE_KEY, consent.CHOICE_KEY))
    await ss.apply_pending_hosted_mode(session, fresh, rows)


async def _save_chatgpt_model(session: AsyncSession, settings: Settings, ctx: dict,
                              form: dict[str, str]) -> tuple[bool, str]:
    from kestrel.db.base import utcnow_iso
    from kestrel.llm import chatgpt_plan

    global _chatgpt_catalog
    model = form["model"]
    step = form.get("tier")
    if step and not _both_subscriptions_signed_in():
        return False, _CHATGPT_CHANGED
    if model not in ctx["cg_models"] or _chatgpt_catalog is None:
        return False, "Choose a model from the current list."
    current, enabled = ctx["cg_current"], ctx["cg_enabled"]
    if not current and "ack" not in form:
        return False, "Accept the online models disclosure before saving."
    if not current and not enabled and "enable" not in form:
        return False, "Choose to turn on online models before saving this approval."
    # Spend both the manual and automatic form stamps before any await.
    # Reconnecting the same account may leave every persisted route identical.
    _chatgpt_catalog = replace(_chatgpt_catalog, revision=secrets.token_hex(16))
    mode = settings.llm.hosted_mode
    if not current:
        await consent.turn_on(session, utcnow_iso(), mode.disclosure_terms())
    elif not enabled and "enable" in form:
        receipt = mode.current_receipt()
        if receipt is None:
            return False, _CHATGPT_CHANGED
        await consent.turn_on(session, *receipt, resume=True)

    account = ctx["cg_account"]
    await _store_plan_assignments(session, settings, chatgpt_plan.backend_name(account),
                                  chatgpt_plan.backend(account), model, step=step)
    active, pending, generation = _chatgpt_state()
    if not active or pending or (active.id, generation) != (account, ctx["cg_generation"]):
        await session.rollback()
        return False, _CHATGPT_CHANGED
    await session.commit()
    return True, "Model saved." if step else "Model saved for all online steps."


async def _chatgpt_account_action(op: str, ctx: dict) -> tuple[bool, str]:
    from kestrel.llm import chatgpt_auth, chatgpt_plan

    global _chatgpt_catalog, _chatgpt_start_epoch
    account, pending = ctx["cg_account"], ctx["cg_pending"]
    if op in ("start", "different") and not account and not pending:
        if op == "different":
            if not ctx["cg_previous_account"]:
                return False, _CHATGPT_CHANGED
            _chatgpt_start_epoch = secrets.token_hex(16)
            revision = await chatgpt_auth.start(new_account=True)
        else:
            _chatgpt_start_epoch = secrets.token_hex(16)
            revision = await chatgpt_auth.start()
        if revision:
            ctx["cg_finish"] = _chatgpt_form_stamp("finish", revision, ctx["cg_intent"])
        return True, ""
    if op == "cancel" and pending:
        await chatgpt_auth.cancel()
        return True, "Sign-in canceled."
    if op == "disconnect" and account:
        await chatgpt_auth.sign_out()
        _chatgpt_catalog = None
        return True, "Signed out of ChatGPT."
    if op == "load" and account and not pending:
        # Invalidate old forms before the first network wait. Serialize the reservation
        # with Save through its commit, but allow sign-out during discovery.
        async with _chatgpt_lock:
            current_revision = _chatgpt_catalog.revision if _chatgpt_catalog else ""
            if ctx["cg_revision"] != current_revision:
                return False, _CHATGPT_CHANGED
            pending_list = _ChatGPTCatalog(account, ctx["cg_generation"], secrets.token_hex(16), {})
            _chatgpt_catalog = pending_list
        try:
            models = await chatgpt_plan.list_models(account)
        except chatgpt_auth.CatalogUnavailable:
            # Only a transient failure can retain the previously confirmed list.
            if _chatgpt_catalog is pending_list:
                _chatgpt_catalog = replace(pending_list, models=ctx["cg_models"])
            raise
        active, pending, generation = _chatgpt_state()
        if not active or pending or (active.id, generation) != (account, ctx["cg_generation"]):
            return False, _CHATGPT_CHANGED
        if not models:
            return False, "No ChatGPT models were available. Try loading the list again."
        _chatgpt_catalog = replace(pending_list, models=models)
        return True, ""
    return False, _CHATGPT_CHANGED


async def _finish_plan_login(request: Request, stamp: str, *, check_only: bool):
    """Continue only the explicit start POST, never a page view or a status read."""
    from kestrel.llm import chatgpt_auth

    # A previous account's discovery may still be winding down after sign-out.
    # Reading this login's status needs no network lock. Discovery rechecks the stamp.
    async with nullcontext() if check_only else _chatgpt_catalog_lock:
        async with sessionmaker()() as session:
            ctx = _chatgpt_context(await load_settings_with_db(session))
        if ctx["cg_pending"]:
            return HTMLResponse(status_code=204)
        if not ctx["cg_account"]:
            return _chatgpt_fragment(request, ctx)
        expected = _chatgpt_form_stamp("finish", ctx["cg_generation"], ctx["cg_intent"])
        if not ctx["cg_finish_allowed"] or not hmac.compare_digest(stamp, expected):
            return _chatgpt_fragment(request, ctx, _CHATGPT_CHANGED, ok=False)
        if check_only:
            # Show the verified account before discovery can block on the network.
            # Only the still-active panel continues with this same bound intent.
            ctx["cg_discover"] = expected
            return _chatgpt_fragment(request, ctx)
        # Consume the attempt before awaiting the provider. Never hold a database
        # writer across the request. Sign-out remains available during discovery.
        try:
            ok, message = await _chatgpt_account_action("load", ctx)
        except chatgpt_auth.PlanError as exc:
            ok, message = False, str(exc)  # Authored PlanError from sign-in catalog discovery.
        async with sessionmaker()() as session:
            fresh = _chatgpt_context(await load_settings_with_db(session))
        if not ok:
            return _chatgpt_fragment(request, fresh, message, ok=False)
        if any(fresh[k] != ctx[k] for k in ("cg_intent", "cg_account", "cg_generation")):
            return _chatgpt_fragment(request, fresh, _CHATGPT_CHANGED, ok=False)
        # Catalog discovery can outlive the initiating panel. Only the still
        # active form may carry this continuation back to the local save route.
        if _can_apply_plan(fresh):
            fresh["cg_apply"] = _apply_stamp(fresh)
        return _chatgpt_fragment(request, fresh)


def _can_apply_plan(ctx: dict) -> bool:
    return bool(ctx["cg_account"] and not ctx["cg_pending"] and ctx["cg_preferred"]
                and ctx["cg_current"] and ctx["cg_enabled"] and not ctx["cg_usage_held"])


def _apply_stamp(ctx: dict) -> str:
    return _chatgpt_form_stamp("apply", ctx["cg_save_stamp"], ctx["cg_intent"])


@router.post("/models/online/chatgpt", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def chatgpt_action(request: Request):
    from kestrel.llm import chatgpt_auth

    try:
        form = await action_form(request)
    except ValueError:
        return HTMLResponse("Invalid ChatGPT action.", status_code=400,
                            headers=code_headers("ONL-010"))
    op = form["op"]
    if op in ("check", "finish"):
        return await _finish_plan_login(request, form["stamp"], check_only=op == "check")
    # Sign-out must stay available during a catalog read. The catalog compares the account
    # generation again after the provider answers, even if the same identity reconnects.
    lock = _chatgpt_catalog_lock if op == "load" else _chatgpt_lock
    async with lock, sessionmaker()() as session:
        if op in ("save", "apply"):
            async with hm.STATE_LOCK:
                try:
                    # Consent controls elsewhere can write concurrently. Read the settings only
                    # after obtaining SQLite's writer lock, and hold it through the commit.
                    conn = await session.connection()
                    await conn.exec_driver_sql("BEGIN IMMEDIATE")
                    settings = await load_settings_with_db(session)
                    ctx = _chatgpt_context(settings)
                    if op == "apply":
                        if not _can_apply_plan(ctx) or not hmac.compare_digest(
                            form["stamp"], _apply_stamp(ctx),
                        ):
                            return _chatgpt_fragment(request, ctx, _CHATGPT_CHANGED, ok=False)
                        form = {"model": ctx["cg_preferred"]}
                    elif not hmac.compare_digest(form["stamp"], ctx["cg_save_stamp"]):
                        return _chatgpt_fragment(request, ctx, _CHATGPT_CHANGED, ok=False)
                    ok, message = await _save_chatgpt_model(session, settings, ctx, form)
                except SQLAlchemyError:
                    await session.rollback()
                    ok, message = False, "Could not save the ChatGPT model. Try again."
        else:
            settings = await load_settings_with_db(session)
            ctx = _chatgpt_context(settings)
            key = "cg_catalog_stamp" if op == "load" else "cg_account_stamp"
            if not hmac.compare_digest(form["stamp"], ctx[key]):
                return _chatgpt_fragment(request, ctx, _CHATGPT_CHANGED, ok=False)
            try:
                ok, message = await _chatgpt_account_action(op, ctx)
            except chatgpt_auth.PlanError as exc:
                ok, message = False, str(exc)  # Authored PlanError from Models account actions.
        finish = ctx.get("cg_finish") if ok and op in ("start", "different") else None
        ctx = _chatgpt_context(await load_settings_with_db(session))
        ctx["cg_finish"] = finish
        response = _chatgpt_fragment(
            request, ctx, message, ok=ok, step=form.get("tier", "") if op == "save" else None,
        )
        if ok and op in ("save", "apply", "disconnect"):
            response.headers["HX-Trigger-After-Swap"] = "chatgpt-models-saved"
        return response


# ======================================================================= servers on your network
async def network_ctx(
    settings: Settings, message: str = "", ok: bool = True, *, found: dict | None = None,
    form: dict | None = None,
) -> dict[str, Any]:
    from kestrel.services import lan_servers as lan

    return {
        "nw_servers": lan.list_servers(settings), "nw_message": message, "nw_ok": ok,
        "nw_found": found, "nw_form": form or {}, "nw_kinds": [
            (k, lan.KINDS[k]["label"]) for k in lan.KIND_ORDER],
        "nw_tiers": lan.ASSIGNABLE, "nw_ollama_note": lan.only_non_ollama(settings),
    }


def _net(request: Request, ctx: dict, *, oob: bool = False) -> HTMLResponse:
    ctx["oob"] = oob
    return _frag(request, "models_network.html", ctx)


@router.get("/models/network", response_class=HTMLResponse)
async def network(request: Request):
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
    return _net(request, await network_ctx(settings))


@router.post("/models/network/test", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def network_test(request: Request):
    """Test connection: one GET of the server's model list. Sends nothing about the person. A
    blank key with a saved server's name uses that server's saved key."""
    from kestrel.private_logging import private_values
    from kestrel.services import lan_servers as lan

    form = await request.form()
    kind = str(form.get("kind") or "ollama")
    key = str(form.get("api_key") or "").strip()
    name = str(form.get("server") or "")
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
    # Any server the list shows (one added here, or one settings.yml defines at a local-network
    # address) is looked up by name, so its own Choose models button works (fable review).
    listed = {sv.name for sv in lan.list_servers(settings)}
    saved = settings.llm.backends.get(name) if name in listed else None
    typed = str(form.get("address") or (saved.base_url if saved else ""))
    address, problem = lan.normalize_url(typed)
    values = {"address": address or typed, "kind": kind}
    problem = problem or lan.problem_for_location(address) or ""
    if problem:
        return _net(request, await network_ctx(settings, problem, False, form=values))
    # A saved key goes only to that server's own saved address, never to a newly typed one.
    if not key and saved is not None and address.rstrip("/") == saved.base_url.rstrip("/"):
        own = (saved.api_key or "").strip()
        key = prov.secret_value(saved.api_key_env) or (own if own != "ollama" else "")
    with private_values(key):
        result = await lan.test_connection(address, key)
    found = None
    if result["ok"]:
        found = {"name": name or lan.backend_name(address), "host": lan.netloc.host_of(address),
                 "models": result["models"], "address": address, "saved": saved is not None,
                 "kind": (saved.server_kind if saved else kind) or kind}
    log.info("models_network_test", ok=result["ok"], models=len(result["models"]))
    return _net(request, await network_ctx(settings, result["text"], result["ok"], found=found,
                                           form=values))


@router.post("/models/network/save", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def network_save(request: Request):
    """Save the server: its address, kind and (if given) key. The key goes to the private key
    store, never the settings table. An internet address is refused here."""
    from kestrel.private_logging import private_values
    from kestrel.services import lan_servers as lan

    form = await request.form()
    kind = str(form.get("kind") or "ollama")
    key = str(form.get("api_key") or "").strip()
    typed = str(form.get("address") or "")
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        address, problem = lan.normalize_url(typed)
        values = {"address": address or typed, "kind": kind}
        problem = problem or lan.problem_for_location(address) or ""
        if problem:
            return _net(request, await network_ctx(settings, problem, False, form=values))
        name, message, ok = await lan.save_server(s, base_url=address, kind=kind, api_key=key)
        if not ok:
            return _net(request, await network_ctx(settings, message, False, form=values))
        await s.commit()
        settings = await load_settings_with_db(s)
    with private_values(key):
        result = await lan.test_connection(
            address, key or prov.secret_value(lan.key_env(name)))
    found = {"name": name, "host": lan.netloc.host_of(address), "models": result["models"],
             "address": address, "saved": True, "kind": kind} if result["ok"] else None
    text = message + (" " + result["text"] if result["ok"] else
                      " It could not be reached yet: " + result["text"])
    return _net(request, await network_ctx(settings, text, True, found=found), oob=True)


@router.post("/models/network/assign", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def network_assign(request: Request):
    from kestrel.services import lan_servers as lan

    form = await request.form()
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        ok, message = await lan.assign_tier(
            s, settings, str(form.get("tier") or ""), str(form.get("server") or ""),
            str(form.get("model") or ""))
        if ok:
            await s.commit()
        settings = await load_settings_with_db(s)
    return _net(request, await network_ctx(settings, message, ok), oob=ok)


@router.post("/models/network/reset", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def network_reset(request: Request):
    from kestrel.services import lan_servers as lan

    form = await request.form()
    tier = str(form.get("tier") or "")
    async with sessionmaker()() as s:
        if tier in dict(lan.ASSIGNABLE):
            await lan.reset_tier(s, tier)
            await s.commit()
        settings = await load_settings_with_db(s)
    return _net(request, await network_ctx(
        settings, "That step uses its default model on this computer again."), oob=True)


@router.post("/models/network/remove", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def network_remove(request: Request):
    from kestrel.services import lan_servers as lan

    form = await request.form()
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        ok, message = await lan.remove_server(s, settings, str(form.get("server") or ""))
        if ok:
            await s.commit()
        else:
            # A key that could not be cleared: undo the row's DELETE and the step resets before
            # the drawer is drawn again, so it still lists the server and its Remove button.
            await s.rollback()
        settings = await load_settings_with_db(s)
    return _net(request, await network_ctx(settings, message, ok), oob=ok)


# ============================================================================= change a model
def connected_backend(settings: Settings) -> tuple[str, Any] | None:
    """The provider an online pick goes to: the one the hosted tiers already use, else the first
    with a saved key. Only a provider whose key is saved counts as connected: the shipped
    deeper-read tier names a provider before any key exists. None means no provider is
    connected (the pick is refused in plain words)."""

    def has_key(backend: Any) -> bool:
        return bool(backend.api_key) or prov.secret_present(backend.api_key_env)

    found = hm.catalog_backend(settings)
    if found is not None and found[0].startswith("chatgpt_"):
        # A plan has its own picker. Never offer another saved key as its model list.
        return None
    if found is not None and has_key(found[1]):
        return found
    for name, backend in prov.external_backends(settings).items():
        if has_key(backend):
            return name, backend
    return None


async def _local_state(settings: Settings) -> tuple[list[str], profiles.Hardware]:
    version, tags = await asyncio.to_thread(ss.probe_ollama, settings)
    return (tags if version else []), await asyncio.to_thread(ss.detected_hardware)


async def change_ctx(
    tier: str,
    *,
    where: str = "local",
    free: bool = False,
    message: str = "",
    ok: bool = True,
    undo: bool = False,
    refresh: bool = False,
    undo_token: str | None = None,
) -> dict[str, Any]:
    step = mv.STEP_BY_KEY[tier]
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        rows = {r.tier: r for r in await hm.tier_rows(s, settings)}
        undo_row = await s.get(Setting, UNDO_PREFIX + tier)
        local_override = await s.get(Setting, f"llm.tiers.{tier}.model")
        customs = await custom_bases(s)
    cat = profiles.load_catalog()
    active = profiles.load_active_profile()
    prof_name = active.profile if active and active.profile in cat.profiles else None
    base = cat.profile(prof_name).models.for_tier(tier) if prof_name else None
    tags, hw = await _local_state(settings)
    default_tag = base
    candidates = []
    for pname in cat.profiles:
        for t in {cat.profile(pname).models.for_tier(tier)} - {None}:
            if t not in candidates:
                candidates.append(t)
    local_models = []
    for tag in candidates:
        label, tone = mv.fit_tag(cat.model_sizes_gb.get(tag), hw)
        local_models.append(
            {
                "id": tag,
                "name": tag,
                "size": f"{cat.model_sizes_gb[tag]:g} GB" if tag in cat.model_sizes_gb else "",
                "fit": label,
                "tone": tone,
                "downloaded": any(profiles_tag_match(tag, t) for t in tags),
                "current": tag
                == (
                    customs.get(str(local_override.value), local_override.value)
                    if local_override
                    else default_tag
                ),
                "default": tag == default_tag,
            }
        )
    ctx: dict[str, Any] = {
        "ch_tier": tier,
        "ch_step": step,
        "ch_where": where,
        "ch_free": free,
        "ch_local": local_models,
        "ch_message": message,
        "ch_ok": ok,
        "ch_override": local_override is not None or bool(rows.get(tier) and rows[tier].override),
        "ch_undo": undo or undo_row is not None,
        "ch_undo_token": undo_token or (undo_row.value.get("token", "") if undo_row else ""),
        "ch_budget": mv.pages(consent.context_budget(tier)),
        "ch_models": [],
        "ch_reasons": {},
        "ch_error": "",
        "ch_provider": "",
        "ch_connected": False,
        "ch_sends": dict(settings.llm.hosted_mode.disclosure_terms()["sends"]).get(tier, ""),
        "ch_online_ok": tier in hm.ASSIGNABLE_TIERS,
    }
    if where != "online":
        return ctx
    found = connected_backend(settings)
    if found is None:
        ctx["ch_error"] = "No online provider is connected. Set one up under Online model first."
        return ctx
    name, backend = found
    ctx.update(
        ch_connected=True,
        ch_provider=next(
            (p["label"] for p in prov.presets(settings).values() if p["backend"] == name), name
        ),
    )
    try:
        models = hm.picker_models(await hm.fetch_models(name, backend, refresh=refresh))
    except hm.ModelListError as exc:
        ctx["ch_error"] = plain_error(exc)
        return ctx
    ctx["ch_models"] = [m for m in models if m.free] if free else models
    ctx["ch_n_free"] = sum(1 for m in models if m.free)
    ctx["ch_reasons"] = {m.id: why for m in models if (why := hm.block_reason(m, tier, backend))}
    return ctx


def profiles_tag_match(want: str, have: str) -> bool:
    from kestrel import setup as setup_cli

    return bool(setup_cli._tag_present(want, [have]))


@router.get("/models/change/{tier}", response_class=HTMLResponse)
async def change_form(request: Request, tier: str):
    if _tier_key(tier) is None:
        return HTMLResponse("unknown step", status_code=404)
    q = request.query_params
    # The online list is fetched from the provider with the saved key, so only this computer
    # may ask for it; a key holder sees the local choices (#155).
    local = request_is_local(request)
    ctx = await change_ctx(
        tier, where="online" if local and q.get("where") == "online" else "local",
        free=q.get("free") == "1", refresh=local and q.get("refresh") == "1")
    return _frag(request, "models_change.html", ctx)


def _same(tier: str, where: str, message: str, ok: bool, **kw) -> Any:
    return change_ctx(tier, where=where, message=message, ok=ok, **kw)


@router.post("/models/change/{tier}", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def change_save(request: Request, tier: str):
    """Save the pick. A local pick is a setting-table override of that step's model (stored apart
    from defaults, D-UI-42); a model not downloaded yet starts its download. An online pick is
    refused with no connected provider, and needs the operator's confirmation, then is saved
    through the same validated override as Models always used."""
    if _tier_key(tier) is None:
        return HTMLResponse("unknown step", status_code=404)
    form = await request.form()
    where = "online" if form.get("where") == "online" else "local"
    model = str(form.get("model") or "").strip()[:200]
    if not model:
        return _frag(request, "models_change.html", await _same(
            tier, where, "Pick a model first.", False))
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        if where == "online":
            return await _save_online(request, s, settings, tier, model, form)
        return await _save_local(request, s, settings, tier, model)


BASE_PREFIX = "models.base."


async def custom_bases(s: AsyncSession) -> dict[str, str]:
    """derived model name -> the model it was built from, for the models Kestrel tuned on request
    (a pick that is not the profile's own model), so a name never shows as a raw id."""
    rows = (await s.execute(
        select(Setting.key, Setting.value).where(Setting.key.like(BASE_PREFIX + "%"))
    )).all()
    return {k.removeprefix(BASE_PREFIX): str(v) for k, v in rows}


def derived_name(tier: str, base: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    return f"kestrel-{tier}-{slug}"


async def _tier_state(s: AsyncSession, tier: str) -> dict[str, Any]:
    state = {}
    for key in (
        f"llm.tiers.{tier}.model",
        f"llm.tiers.{tier}.backend",
        f"llm.hosted_tiers.{tier}.model",
        f"llm.hosted_tiers.{tier}.backend",
        hm.OVERRIDES_KEY,
        hm.DEFAULTS_KEY,
    ):
        row = await s.get(Setting, key)
        value = row.value if row else None
        state[key] = (
            value.get(tier)
            if key in (hm.OVERRIDES_KEY, hm.DEFAULTS_KEY) and isinstance(value, dict)
            else value
        )
    return state


async def snapshot(
    s: AsyncSession, tier: str, settings: Settings, *, online: bool = False
) -> dict[str, Any]:
    return {"before": await _tier_state(s, tier)}


async def store_snapshot(s: AsyncSession, tier: str, value: dict[str, Any]) -> str:
    await s.flush()
    after = await _tier_state(s, tier)
    before = value["before"]
    changed = {k: v for k, v in after.items() if v != before[k]}
    token = secrets.token_urlsafe(12)
    data = {"token": token, "before": {k: before[k] for k in changed}, "after": changed}
    row = await s.get(Setting, UNDO_PREFIX + tier)
    if row is None:
        s.add(Setting(key=UNDO_PREFIX + tier, value=data))
    else:
        row.value = data
    s.info.setdefault("model_undo_tokens", {})[tier] = token
    return token


def online_problem(settings: Settings) -> str | None:
    """An online model is only used once the operator accepted the current disclosure (Settings);
    the client refuses a send without it, so Models and Model check say so up front."""
    if not consent.tick_current(settings):
        from kestrel.config import ONLINE_APPROVE_FIRST

        return ONLINE_APPROVE_FIRST
    return None


async def _profile_name(cat: profiles.ModelCatalog) -> str:
    active = profiles.load_active_profile()
    if active is not None and active.profile in cat.profiles:
        return active.profile
    hw = await asyncio.to_thread(ss.detected_hardware)
    return profiles.recommend_profile(hw)[0]


async def _create_derived(
    settings: Settings, tier: str, base: str, name: str, profile: str, default_base: str
) -> str | None:
    """Tune `base` for this step: Ollama's /v1 endpoint cannot set num_ctx per request, so a raw
    tag would silently read a fraction of a long posting. The derived model bakes in the step's
    own room to read. Built from a model already on this computer, so it takes seconds. None on
    success, else a plain sentence."""
    import httpx

    try:
        text = profiles.render_modelfile(tier, profile).replace(
            f"FROM {default_base}", f"FROM {base}", 1)
        body = mt.create_body(name, text)
    except (KeyError, ValueError) as exc:
        log.warning("model_tune_modelfile_failed", tier=tier, error_type=type(exc).__name__,
                    error=str(exc))
        return f"Kestrel cannot tune a model for this step on this computer: {fixed_reason(exc)}"
    body["stream"] = False
    url = settings.llm.ollama_native_url.rstrip("/") + "/api/create"
    try:
        async with httpx.AsyncClient(timeout=180.0, trust_env=False) as client:
            (await egress.send(client, url, purpose="local", json=body)).raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("model_tune_failed", tier=tier, base=base, error_type=type(exc).__name__)
        return f"Kestrel could not tune {base} for this step: {fixed_reason(exc)}"
    await asyncio.to_thread(ss.forget_ollama_probe)
    return None


async def switch_local(
    s: AsyncSession, settings: Settings, tier: str, model: str
) -> tuple[bool, str]:
    """Switch a step to a model on this computer, safely. The profile's own model is the default
    (the override is cleared); another model is tuned for the step first (never a raw tag, which
    would read too little of a long posting) and the step switches only once that exists; a model
    that is not downloaded starts downloading and the step is left alone. Commits on success."""
    name = mv.STEP_BY_KEY[tier]["name"]
    cfg = settings.llm.tiers.get(tier)
    backend = settings.llm.backends.get(cfg.backend) if cfg else None
    if backend is not None and backend.external:
        return False, (
            "This step runs online right now. Reset it to the default first, then "
            "pick a model on this computer."
        )
    cat = profiles.load_catalog()
    profile = await _profile_name(cat)
    default_base = cat.profile(profile).models.for_tier(tier)
    version, tags = await asyncio.to_thread(ss.probe_ollama, settings)
    tags = tags if version else []

    def present(tag: str) -> bool:
        return any(profiles_tag_match(tag, t) for t in tags)

    known = {t for p in cat.profiles for t in [cat.profile(p).models.for_tier(tier)] if t}
    if model not in known and not present(model):
        return False, "Kestrel does not know that model. Pick one from the list."
    target: str | None
    custom: str | None = None
    if model.startswith("kestrel-"):
        target = model
    elif model == default_base:
        target = None
    elif default_base is None:
        return False, "This computer is set up to use an online model, so there is nothing to tune."
    else:
        if not present(model):
            await mt.queue_pulls(s, [model])
            await asyncio.to_thread(ss.forget_ollama_probe)
            return False, (
                f"{model} is not downloaded yet. The download has started. Pick it "
                "again when it is ready; Kestrel will not switch to a model that "
                "cannot run yet."
            )
        target = derived_name(tier, model)
        if not present(target):
            err = await _create_derived(settings, tier, model, target, profile, default_base)
            if err:
                return False, err
        custom = model
    before = await snapshot(s, tier, settings)
    # The one writer of the step rows is kestrel.llm.consent (#230 step 8b).
    await consent.set_local_model(s, tier, target)
    if custom is not None and target is not None:
        base_row = await s.get(Setting, BASE_PREFIX + target)
        if base_row is None:
            s.add(Setting(key=BASE_PREFIX + target, value=custom))
        else:
            base_row.value = custom
    await store_snapshot(s, tier, before)
    await s.commit()
    shown = mv.friendly_model(target, base=custom or default_base) if target else default_base
    return True, f"{name} now uses {shown}."


async def _save_local(request, s: AsyncSession, settings: Settings, tier: str, model: str):
    ok, msg = await switch_local(s, settings, tier, model)
    return _frag(
        request,
        "models_change.html",
        await _same(
            tier,
            "local",
            msg,
            ok,
            undo=ok,
            undo_token=s.info.get("model_undo_tokens", {}).get(tier),
        ),
    )


async def _save_online(request, s, settings, tier: str, model: str, form):
    found = connected_backend(settings)
    if found is None:
        return _frag(
            request,
            "models_change.html",
            await _same(
                tier,
                "online",
                "No online provider is connected. Set one up under Online model first.",
                False,
            ),
        )
    problem = online_problem(settings)
    if problem:
        return _frag(request, "models_change.html", await _same(tier, "online", problem, False))
    if form.get("confirm") != "on":
        return _frag(
            request,
            "models_change.html",
            await _same(
                tier, "online", "Tick the box to confirm what will be sent, then Save.", False
            ),
        )
    name, backend = found
    try:
        models = await hm.fetch_models(name, backend)
    except hm.ModelListError as exc:
        return _frag(
            request,
            "models_change.html",
            await _same(tier, "online", f"Nothing saved. {plain_error(exc)}", False),
        )
    before = await snapshot(s, tier, settings, online=True)
    result = await hm.save_overrides(s, settings, name, backend, {tier: model}, models)
    if not result.refused:  # a refused pick changes nothing, so it leaves no Undo behind
        await store_snapshot(s, tier, before)
        await s.commit()
    return _frag(
        request,
        "models_change.html",
        await _same(
            tier,
            "online",
            result.message,
            not result.refused,
            undo=not result.refused,
            undo_token=s.info.get("model_undo_tokens", {}).get(tier),
        ),
    )


@router.post("/models/change/{tier}/reset", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def change_reset(request: Request, tier: str):
    if _tier_key(tier) is None:
        return HTMLResponse("unknown step", status_code=404)
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        before = await snapshot(s, tier, settings)
        msg, ok = "Back to the default.", True
        await consent.set_local_model(s, tier, None, at_once=True)
        await s.commit()
        if tier in hm.ASSIGNABLE_TIERS:
            ok_h, msg_h = await hm.reset_override(s, tier)
            if not ok_h and "no override" not in msg_h.lower():
                msg = msg_h
        token = await store_snapshot(s, tier, before)
        await s.commit()
    return _frag(
        request,
        "models_change.html",
        await _same(tier, "local", msg, ok, undo=True, undo_token=token),
    )


async def undo_tier(
    s: AsyncSession,
    tier: str,
    token: str = "",
    *,
    commit: bool = True,
) -> bool:
    """Restore only this action's settings after checking every value it wrote."""
    row = await s.get(Setting, UNDO_PREFIX + tier)
    if row is None or not isinstance(row.value, dict) or not token:
        return False
    prev = row.value
    if token != prev.get("token"):
        return False
    current = await _tier_state(s, tier)
    if any(current[k] != v for k, v in prev["after"].items()):
        return False
    for key, value in prev["before"].items():
        setting = await s.get(Setting, key)
        if key in (hm.OVERRIDES_KEY, hm.DEFAULTS_KEY):
            values = dict(setting.value or {}) if setting else {}
            if value is None:
                values.pop(tier, None)
            else:
                values[tier] = value
            value = values
        if value is None:
            if setting is not None:
                await s.delete(setting)
        elif setting is None:
            s.add(Setting(key=key, value=value))
        else:
            setting.value = value
    await s.delete(row)
    if commit:
        await s.commit()
    else:
        await s.flush()
    return True


@router.post("/models/change/{tier}/undo", response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def change_undo(request: Request, tier: str):
    if _tier_key(tier) is None:
        return HTMLResponse("unknown step", status_code=404)
    async with sessionmaker()() as s:
        done = await undo_tier(s, tier, request.query_params.get("token", ""))
    msg, ok = ("Put back as it was.", True) if done else ("This can no longer be undone.", False)
    return _frag(request, "models_change.html", await _same(tier, "local", msg, ok))


# ====================================================================================== speed
def speed_view(settings: Settings) -> dict[str, Any]:
    from kestrel.config import runs_on_this_computer
    from kestrel.services.ollama_env import parallel_need

    need, fits = parallel_need(settings)  # the numbers Settings > This computer reads
    # A count the person chose for a step that runs elsewhere also applies to a local model picked
    # by Score again, or for one run, which moves Rating only (D-LLM-38207, D-UI-72). The step's
    # own place does not show it.
    counts, llm = settings.concurrency, settings.llm
    picks = [] if fits is None else [
        f"{label} is set to {getattr(counts, tier)}. A local model you pick for {when} "
        f"uses that too, and this computer's models fit {fits} at once."
        for tier, label, when in (("tier1", "Quick screen", "Score again"),
                                  ("tier2", "Rating", "one run or for Score again"))
        if tier in counts._chosen and getattr(counts, tier) > fits
        and not runs_on_this_computer(llm.backends, llm.tiers[tier])]
    return {
        "sp_t1": settings.concurrency.tier1,
        "sp_t2": settings.concurrency.tier2,
        "sp_parallel": need if fits is None else min(need, fits),
        "sp_known": fits is not None,
        # The count is the person's own, which Kestrel does not change: no offer to set it.
        "sp_over": (f"{need} is more than this computer's models fit at once; the most is {fits}."
                    if fits is not None and need > fits else ""),
        "sp_picks": picks,
    }


@router.post("/models/speed", response_class=HTMLResponse)
async def speed(request: Request):
    from kestrel.web.pages.settings import _set

    form = await request.form()
    try:
        values = Concurrency.model_validate_strings({
            key: str(form.get(key) or "").strip() for key in ("tier1", "tier2")
        }, strict=True)
    except ValidationError:
        values = None
    async with sessionmaker()() as s:
        if values is not None:
            before = await load_settings_with_db(s)
            for key in ("tier1", "tier2"):
                # The count shown is the automatic one (4 while Tier 2 is online, the hardware
                # profile's on a local model, the shipped default otherwise) until the person
                # sets it. Saving the form unchanged keeps it automatic, so a later switch back
                # to local models or to another profile runs that count, not the one shown here
                # (#92, fable review; D-VRAM-1).
                automatic = key not in before.concurrency._chosen
                if automatic and getattr(values, key) == getattr(before.concurrency, key):
                    continue
                await _set(s, f"concurrency.{key}", getattr(values, key))
            await s.commit()
        settings = await load_settings_with_db(s)
    msg = "Saved. It applies on the next scoring pass." if values is not None else \
        "Enter a whole number from 1 to 16. Neither setting was changed."
    return templates().TemplateResponse(request, "partials/models_speed.html", {
        **speed_view(settings), "sp_message": msg, "sp_ok": values is not None})


# ============================================================================== page context
async def last_run_minutes(s: AsyncSession) -> int | None:
    from datetime import datetime

    run = (await s.execute(
        select(Run).where(Run.finished_at.is_not(None)).order_by(Run.id.desc()).limit(1)
    )).scalar_one_or_none()
    if run is None:
        return None
    try:
        a = datetime.fromisoformat(run.started_at)
        b = datetime.fromisoformat(run.finished_at or "")
    except ValueError:
        return None
    return max(1, round((b - a).total_seconds() / 60))


def parse_capacity(report: dict | None) -> dict[str, int]:
    """tier -> the context the model really took (from the preflight's num_ctx rows)."""
    out: dict[str, int] = {}
    for r in (report or {}).get("results", []):
        name = str(r.get("name", "")) if isinstance(r, dict) else ""
        m = re.search(r"(tier\d|docsel)", name)
        d = re.search(r"num_ctx (\d+)", str(r.get("detail", ""))) if m else None
        if name.startswith("num_ctx ") and m and d:
            out[m.group(1)] = int(d.group(1))
    return out


async def page_ctx(rows: list, settings: Settings, track: str) -> dict[str, Any]:
    """Everything the Models page needs beyond the stored-evaluation history: the data note, This
    computer, Online, the Scoring steps table, and the five section contexts."""
    from kestrel.analytics.metrics import quality_metrics
    from kestrel.bench import check
    from kestrel.learning import reranker as reranker_mod
    from kestrel.llm.embeddings import current_model
    from kestrel.services import hosted_balance

    state, _snap = await _state()
    report = ss.load_report()
    cat = profiles.load_catalog()
    prof = cat.profile(state.profile)
    too_small = mv.too_small_tiers(report)
    capacity = parse_capacity(report)
    async with sessionmaker()() as s:
        tier_rows = {r.tier: r for r in await hm.tier_rows(s, settings)}
        customs = await custom_bases(s)
        locals_ = set((await s.execute(
            select(Setting.key).where(Setting.key.like("llm.tiers.%.model")))).scalars())
        history = await check.list_checks(s)
        quality = await quality_metrics(s, track or "employment")
        spend = await hosted_balance.local_spend(s)
        run_min = await last_run_minutes(s)
        undo_tiers = set((await s.execute(
            select(Setting.key).where(Setting.key.like(UNDO_PREFIX + "%")))).scalars())
        reranker = await reranker_mod.load_active_reranker(
            s, track or "employment", embed_model=current_model(settings))
    better = {
        v["step"] for v in ((history[0].get("steps") if history else None) or []) if v.get("change")
    }
    step_name = {"tier1": "quick_screen", "tier2": "rating", "tier3": "deeper_read"}
    plan_ui = {"chatgpt": ("ChatGPT plan", "/models/chatgpt"),
               "claude-code": ("Claude plan", "/models/claude")}
    steps = []
    for st in mv.STEPS:
        key = st["key"]
        row: dict[str, Any] = {**st}
        if key == "rules":
            row.update(model="No AI model", online=False, override=False, can_read=None,
                       fit=mv.Fit("Not needed", "muted"), changeable=False, base=None)
            steps.append(row)
            continue
        cfg = settings.llm.tiers.get(key)
        backend = settings.llm.backends.get(cfg.backend) if cfg else None
        online = mv.run_where(state.choice, key, bool(backend and backend.external))
        shown = cfg
        row["plan_step"] = key
        if key == "tier3" and online and prov.FRONTIER_TIER in settings.llm.tiers:
            shown = settings.llm.tiers[prov.FRONTIER_TIER]
            backend = settings.llm.backends.get(shown.backend)
            row["plan_step"] = prov.FRONTIER_TIER
        base = prof.models.for_tier(key)
        loc = backend.location if backend is not None else netloc.THIS_COMPUTER
        row["where"] = ("Online" if online else "This computer" if loc != netloc.LOCAL_NETWORK
                        else "On another computer on your network")
        if online and backend and (plan := plan_ui.get(backend.provider)):
            row["where"], row["plan"] = plan
        row["where_host"] = (netloc.host_of(backend.base_url) or "") if (
            backend is not None and loc == netloc.LOCAL_NETWORK and not online) else ""
        tr = tier_rows.get(key)
        need = consent.context_budget(key)
        small = (not online) and key in too_small
        row.update(
            model=mv.friendly_model(
                shown.model if shown else "",
                base=None if online else customs.get(shown.model if shown else "", base)),
            online=online,
            override=bool((tr and tr.override) or f"llm.tiers.{key}.model" in locals_),
            changeable=True, base=base,
            can_read=(
                {"label": mv.ONLINE_READS, "tone": "muted", "tip": mv.ONLINE_READS_TIP}
                if online else {
                    "label": "Too small: cuts long postings short" if small else mv.READS[key],
                    "tone": "bad" if small else "good",
                    "tip": f"Needs about {mv.pages(need)} pages ({need:,} words-worth of room). "
                    + (f"This model took in about {mv.pages(capacity[key])} pages."
                       if key in capacity else "Run the health check to test it."),
                }),
            fit=mv.fit_with_you(rows, st["tier"], shown.model if shown else "",
                                step_name.get(key) in better),
            can_undo=(UNDO_PREFIX + key) in undo_tiers,
        )
        if key == "docsel":
            row["fit"] = mv.Fit("Not measured", "muted")
        steps.append(row)
    t2 = next(s for s in steps if s["key"] == "tier2")
    base2 = prof.models.for_tier("tier2")
    size2 = cat.model_sizes_gb.get("" if base2 is None else base2)
    engine = "down" if (state.ollama_version is None and not prof.hosted) else "up"
    if state.choice == "hosted":
        local_pill = ("Not used right now", "")
    elif engine == "down":
        local_pill = ("AI engine not running", "warn")
    elif state.missing_tags or state.missing_derived:
        local_pill = ("Needs downloads", "warn")
    else:
        local_pill = ("Ready", "good")
    cpu_only = bool(cat.profile(state.recommended).hosted) or (
        state.hardware.gpu_vendor is None and not state.hardware.apple_silicon)
    ctx = {
        "choice": state.choice,
        "choice_label": {"local": "On this computer", "hosted": "Online model",
                         "both": "Both"}.get(state.choice, "On this computer"),
        "steps": steps, "hw_chips": mv.hardware_chips(state.hardware),
        "local_pill": local_pill, "cpu_only": cpu_only,
        "local_model": mv.friendly_model(t2["model"] if t2["online"] else base2 or ""),
        "local_billions": mv.model_billions(base2),
        "local_pages": mv.pages(consent.context_budget("tier2")),
        "local_size": f"About {size2:g} GB" if size2 else "",
        "recommendation": state.recommended_reason,
        "uses_line": ", ".join(f"{s['name']} on {s['model']}" for s in steps
                               if s["key"] in ("tier1", "tier2") and not s["online"]),
        "better_steps": better, "last_check": history[0] if history else None,
        "last_check_when": bench_view.date_words(history[0].get("at")) if history else "",
        **speed_view(settings),
        "sp_message": "", "sp_ok": True,
        "quality": quality, "spend": spend, "run_minutes": run_min,
        "reranker_active": reranker is not None,
        "mean_latency": _mean_latency(rows),
        "profile_name": state.profile,
        **await health_ctx(), **await downloads_ctx(),
        **online_view(settings), "on_selected": "",
        **_chatgpt_context(settings),
        "both_subscriptions": _both_subscriptions_signed_in(),
        **await network_ctx(settings),
    }
    return ctx


def _mean_latency(rows: list) -> dict[int, int]:
    out: dict[int, list[tuple[float, int]]] = {}
    for r in rows:
        if r.mean_latency_ms is not None:
            out.setdefault(r.tier, []).append((r.mean_latency_ms, r.n))
    return {t: round(sum(a * n for a, n in v) / max(1, sum(n for _, n in v)) / 1000.0, 1)
            for t, v in out.items()}
