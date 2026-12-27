"""Score again (D-UI-50): any role, or any Pipeline selection, scored again with the same model
or a different one for this run only. Settings never change.

  GET  /rescore/choose?opp_ids=1,2   the themed dialog (partials/score_again_dialog.html)
  POST /rescore                      queue it: `opp_ids` (comma list, at most 200) and `model`
                                     ("same", a local `kestrel-` model, or "hosted:<id>")
  GET  /rescore/history/{opp_id}     every Tier 2+ evaluation, newest first, with its model

The one-off model is the Documents Assess popup's mechanism (kestrel/web/pages/documents.py):
Kestrel's derived local models from Ollama's own list, and the hosted provider's list only while
Hosted mode is on and acknowledged, so the disclosure already covers what a Tier 2 call sends.
Here the list is narrowed to models that return structured output or JSON mode, and to those
whose context meets the Tier 2 budget. The pick rides on each task row as `model_override`
(kestrel.queue.rescore); the worker applies it to that task alone.

A role a Tier 0 rule set aside (D-UI-73, D-UI-74): the dialog says which rule and links to where
it is changed, and offers "Score this role anyway" (`tier0_anyway`), which skips Tier 0 for that
role only, runs Tier 1 then Tier 2 on the picked model, and records the choice. Without it the
submit is refused with the same sentence and link."""

from __future__ import annotations

import asyncio
import html
import json
from typing import Any
from urllib.parse import urlencode

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from kestrel.analytics.progress import model_label, tier2_label, tier2_pace_seconds
from kestrel.config import ONLINE_CONSENT_HOW
from kestrel.date_display import format_display
from kestrel.db.models import Evaluation, Opportunity, Org, Quarantine
from kestrel.learning.correction_lines import confirm_corrections
from kestrel.llm.consent import derived_num_ctx, read_approval, switched_on, tick_current
from kestrel.pipeline.profile import load_profile
from kestrel.queue import row_retry
from kestrel.queue.rescore import MAX_ROLES, enqueue_rescore, parse_ids
from kestrel.services.online_consent import HOSTED_OFF, SCORING_TIERS
from kestrel.services.other_service import backend_label
from kestrel.services.setting_overrides import load_settings_with_db
from kestrel.web import models_view as mv
from kestrel.web.auth import refuse_unless_local, release_credit_hold
from kestrel.web.deps import sessionmaker, templates
from kestrel.web.errors import fixed_reason
from kestrel.web.fit import RuleWhy, explain_rule, fit_for

router = APIRouter()
log = structlog.get_logger()

HOSTED_PREFIX = "hosted:"
_TIER = "tier2"
_JSON_MODES = ("schema", "json_object")  # structured, or JSON mode (D-UI-48)


def _local_models(settings) -> tuple[list[str], str | None]:
    """Kestrel's derived local models Ollama has now (the Assess popup's own lister), narrowed
    to those whose context window meets the Tier 2 budget: a one-off pick always runs the full
    review, and a smaller window truncates the description silently (CLAUDE.md traps). So
    kestrel-tier1 and kestrel-docsel are never offered; kestrel-tier2 and kestrel-tier3 are.
    Shared by Score again, Run now and Scan now. Sync; run it in a thread."""
    from kestrel.llm.consent import context_budget
    from kestrel.web.pages.documents import _local_assess_models

    found, note = _local_assess_models(settings)
    budget = context_budget(_TIER)
    ok = [m for m in found if (derived_num_ctx(m) or 0) >= budget]
    left = [m.split(":", 1)[0] for m in found if m not in ok]
    if left and not note:
        names = " and ".join(sorted(dict.fromkeys(left)))
        note = (f"Not offered: {names}, whose context window is below the full review's "
                f"{budget:,} tokens.")
    return ok, note


async def _hosted_models(settings) -> tuple[str, str | None, list, list, dict, str | None]:
    """(provider label, backend name, raw models, picker rows, block reasons, note) for Tier 2,
    narrowed to structured and JSON-mode models. Empty unless Hosted mode is on and a key is
    saved."""
    from kestrel.llm import providers as prov
    from kestrel.services import hosted_models as hm

    found = hm.catalog_backend(settings)
    if found is None:
        return "", None, [], [], {}, None
    name, backend = found
    # Shown in the words that ask before sending: a service of the person's own is named
    # with its address there (issue 321).
    label = backend_label(name, address=True)
    if not (switched_on(settings) and tick_current(settings)):
        return label, name, [], [], {}, (
            f"{label} models are offered here once online models are on: {ONLINE_CONSENT_HOW}."
        )
    if not (backend.api_key or prov.secret_present(backend.api_key_env)):
        return label, name, [], [], {}, None
    try:
        raw = await hm.fetch_models(name, backend)
    except hm.ModelListError as exc:
        # Built from the provider's name, not the failure's text (D-SEC-4); fetch_models logged why.
        log.info("rescore_model_list_failed", provider=name, error=str(exc))
        return label, name, [], [], {}, (
            f"The model list from {label} could not be fetched. Check the key and your "
            "connection under Settings > This computer."
        )
    raw = [m for m in raw if (m.json_mode or "schema") in _JSON_MODES]
    picker = hm.picker_models(raw)
    reasons = {m.id: why for m in picker if (why := hm.block_reason(m, _TIER, backend))}
    return label, name, raw, picker, reasons, None


async def _override_for(settings, pick: str) -> tuple[dict | None, str, str | None]:
    """The task payload's `model_override` for `pick`, its label, or an error to show."""
    if pick.startswith(HOSTED_PREFIX):
        model_id = pick.removeprefix(HOSTED_PREFIX)
        _label, name, raw, _picker, reasons, note = await _hosted_models(settings)
        info = next((m for m in raw if m.id == model_id), None)
        if info is None or name is None:
            return None, "", note or f"{model_id!r} is not in the online model list."
        if reasons.get(model_id):
            return None, "", f"{model_id} cannot score roles: {reasons[model_id]}."
        override = {
            "backend": name, "model": model_id, "json_mode": info.json_mode or "schema",
            "context_length": info.context_length,
        }
        return override, model_label(settings, name, model_id) or model_id, None
    local, note = await asyncio.to_thread(_local_models, settings)
    if pick not in local:
        from kestrel.llm.consent import context_budget

        ctx, budget = derived_num_ctx(pick), context_budget(_TIER)
        if ctx is not None and ctx < budget:
            return None, "", (f"{pick} cannot run the full review: its context window "
                              f"{ctx:,} is below {budget:,} tokens.")
        if note and not note.startswith("Not offered:"):
            return None, "", note  # Ollama is not reachable, or the like
        return None, "", f"{pick!r} is not one of the local Kestrel models Ollama has."
    return {"backend": "local", "model": pick, "json_mode": "schema"}, f"{pick} (local)", None


async def _bases() -> dict[str, str | None]:
    """tier -> the model Kestrel's own model for it is built from (bench's lookup), so a
    `kestrel-tier2` tag can be shown as the model the operator knows. Empty when unknown."""
    try:
        from kestrel.web.pages.bench import _bases as bench_bases

        return await bench_bases()
    except Exception as exc:  # a label is never worth a failed dialog
        log.info("rescore_bases_unavailable", error_type=type(exc).__name__)
        return {}


def friendly_name(model: str | None, bases: dict[str, str | None]) -> str:
    """A model as the operator reads it, never a raw Kestrel tag: `kestrel-tier2:latest` is the
    model it is built from, a hosted id drops its vendor prefix."""
    name = (model or "").strip().removesuffix(":latest")
    base = bases.get(name) or bases.get(name.removeprefix("kestrel-"))
    return mv.friendly_model(name, base=base)


def tier2_where(settings) -> tuple[str, bool]:
    """(provider label or "this computer", online?) for the configured full-review model."""
    tcfg = settings.llm.tiers.get(_TIER)
    backend = settings.llm.backends.get(tcfg.backend) if tcfg is not None else None
    if backend is not None and backend.external:
        return "online", True
    return "on this computer", False


def usual_model_ctx(settings, bases: dict[str, str | None]) -> dict:
    """The configured full-review model as the dialogs say it (friendly name, where it runs)."""
    from kestrel.llm import providers as prov

    tcfg = settings.llm.tiers.get(_TIER)
    where, online = tier2_where(settings)
    return {
        "current_name": friendly_name(tcfg.model if tcfg else None, bases),
        "current_where": where,
        # Only OpenRouter's ":free" variants may train on what they receive.
        "current_free": bool(online and tcfg and prov.is_free_variant(str(tcfg.model))),
    }


# ------------------------------------------------- which steps a choice sends online (D-UI-40200)
def run_settings(settings, override: dict | None, replaces: tuple[str, ...] = (_TIER,)):
    """The settings a run on this choice uses: the usual ones, or the picked model on the steps
    it replaces (the full review; for Score again the quick screen too). The dialogs ask from
    this and the routes refuse from it, so the two cannot differ. Raises ValueError for a pick
    that cannot run."""
    from kestrel.llm.consent import settings_with_override

    for tier in replaces if override else ():
        settings = settings_with_override(settings, tier, override)
    return settings


def _effective(settings, override: dict | None, replaces: tuple[str, ...]):
    """(the settings, the pick) a run ends up on: the usual models for a pick that cannot run, as
    the worker does."""
    try:
        return run_settings(settings, override, replaces), override
    except ValueError:
        return settings, None


def _sent_steps(
    settings, tiers: tuple[str, ...], override: dict | None, replaces: tuple[str, ...]
) -> dict[str, list[str]]:
    """tier -> where it goes, for the steps this choice sends online. A step on the picked model
    reads "picked": which model that is, the approval says."""
    from kestrel.llm.consent import approval_for

    effective, override = _effective(settings, override, replaces)
    return {t: ["picked"] if override and t in replaces else d
            for t, d in approval_for(effective, tiers).items()}


def ask_ctx(
    settings, tiers: tuple[str, ...], *, local: list[str], backend: str | None, hosted: list,
    replaces: tuple[str, ...] = (_TIER,),
) -> dict[str, Any]:
    """What a run dialog asks. `asks`: choice ("usual", "local", "hosted") -> the steps it sends
    online, with only the choices that send any. `asked_json` is the record of what was shown for
    each choice, posted back and read by `not_shown`."""
    from kestrel.services.online_consent import step_disclosures

    picks: dict[str, dict | None] = {"usual": None}
    if local:
        picks["local"] = {"backend": "local", "model": local[0]}
    if hosted:
        picks["hosted"] = {"backend": backend, "model": hosted[0].id}
    asks: dict[str, dict[str, Any]] = {}
    asked: dict[str, dict[str, list[str]]] = {}
    for choice, override in picks.items():
        asked[choice] = _sent_steps(settings, tiers, override, replaces)
        effective, override = _effective(settings, override, replaces)
        steps = [{**st, "picked": bool(override) and st["tier"] in replaces}
                 for st in step_disclosures(effective, tiers)]
        if steps:
            asks[choice] = {
                "steps": steps,
                "to": " and ".join(dict.fromkeys(st["provider"] for st in steps)),
                "providers": len({st["provider"] for st in steps}),
            }
    usual = asks.get("usual", {}).get("steps", [])
    return {
        "asks": asks,
        "asked_json": json.dumps(asked, separators=(",", ":")),
        "current_online": any(st["tier"] == _TIER for st in usual),
    }


def not_shown(
    settings, tiers: tuple[str, ...], override: dict | None, form,
    replaces: tuple[str, ...] = (_TIER,),
) -> bool:
    """True when this run would send a step online that the dialog did not show for this choice:
    a setting changed while it was open. The approval alone does not tell, because it covers
    every online model the dialog offered. A caller that posts no record of what it showed is
    judged on its approval, as before."""
    from kestrel.llm.consent import approval_covers

    raw = form.get("asked")
    if raw is None:
        return False
    try:
        asked = json.loads(str(raw))
    except ValueError:
        asked = None
    choice = "usual" if override is None else (
        "local" if override.get("backend") == "local" else "hosted")
    shown = asked.get(choice) if isinstance(asked, dict) else None
    return not approval_covers(_sent_steps(settings, tiers, override, replaces), shown)


async def _last_fit(session, opp_id: int) -> str | None:
    rows = await history_rows(session, opp_id)
    return rows[0]["fit"] if rows else None


async def _consent(session, settings) -> dict:
    """What the ask-first step states for an online pick: the Tier 2 line of the Hosted mode
    disclosure (the text the operator acknowledged), the employer rule and the credit left.
    Lazy imports: needs_try imports this module."""
    from kestrel.services import hosted_balance
    from kestrel.services.online_consent import merge_approvals
    from kestrel.web.pages.needs_try import _employer_state, _sentence

    sends = settings.llm.hosted_mode.disclosure_terms()["sends"]
    credit_row = await hosted_balance.rail_row(session, settings)
    approvals = [_approval_for_override(settings, None)]
    _label, hosted_backend, raw, _picker, _reasons, _note = await _hosted_models(settings)
    for model in raw:
        try:
            model_id = model.id if hasattr(model, "id") else model.get("id")
            json_mode = model.json_mode if hasattr(model, "json_mode") else model.get("json_mode")
            context_length = (
                model.context_length if hasattr(model, "context_length")
                else model.get("context_length")
            )
            approvals.append(_approval_for_override(settings, {
                "backend": hosted_backend or settings.llm.tiers["tier2"].backend,
                "model": model_id,
                "json_mode": json_mode or "schema",
                "context_length": context_length,
            }))
        except (KeyError, ValueError):
            continue
    return {
        "sends": _sentence(sends["tier2"]),
        "employer": await _employer_state(session, settings),
        "credit": credit_row["label"] if credit_row else None,
        "approval_json": json.dumps(merge_approvals(*approvals), separators=(",", ":")),
    }


def _approval_for_override(settings, override: dict | None) -> dict[str, list[str]]:
    """Destinations for both scoring tiers when a one-off model applies to either task type."""
    from kestrel.llm.consent import approval_for
    from kestrel.services.online_consent import merge_approvals

    approvals = [approval_for(settings, ("tier1", "tier2"))]
    if override:
        for tier in ("tier1", "tier2"):
            try:
                candidate = run_settings(settings, override, (tier,))
            except ValueError:
                continue
            approvals.append(approval_for(candidate, (tier,)))
    return merge_approvals(*approvals)


async def online_refusal(session, settings, form) -> str | None:
    """The code of why an online pick must not be queued, or None (hard rule: nothing goes online
    unasked). Not confirmed in the ask-first step, Hosted mode off, or confidential mode with no
    current employer chosen (the send would be held, so it is refused here too, not queued).
    Shared by Score again, Run now and Scan now."""
    from kestrel.services.online_consent import CHANGED, HELD, NOT_CONFIRMED, approval_problem

    effective = settings
    pick = str(form.get("model") or "")
    # The cheap refusals come first: an unconfirmed or Hosted-off pick is refused before the
    # model list is looked at (that lookup can reach the provider), and with its own code.
    if pick.startswith(HOSTED_PREFIX):
        if str(form.get("confirmed") or "") != "1":
            return "not_confirmed"
        from kestrel.llm.consent import ONLINE_OFF, online_send_held

        why_not = online_send_held(settings)
        if why_not == ONLINE_OFF:
            return "hosted_off"
        if why_not is not None:
            # On this computer is chosen: no online model is available to pick (D-PRIV-798).
            return "bad_model"
        override, _label, why = await _override_for(settings, pick)
        if override is None:
            return "bad_model"
        try:
            effective = run_settings(settings, override)
        except ValueError:
            effective = settings
    expected = _approval_for_override(
        settings, override if pick.startswith(HOSTED_PREFIX) else None
    )
    problem = await approval_problem(
        session, effective, ("tier1", "tier2"), form, expected=expected
    )
    if problem is None:
        return None
    if problem == NOT_CONFIRMED:
        return "not_confirmed"
    if problem == HOSTED_OFF:
        return "hosted_off"
    if problem == HELD:
        return "held"
    if problem == CHANGED:
        return "not_confirmed"
    return "not_confirmed"


CORRECTIONS_CHANGED = (
    "Not queued: nothing was sent. Your corrections changed since this dialog opened. Open "
    "Score again to see what would be sent."
)


def estimate_minutes(n: int, pace_s: float | None) -> int | None:
    if pace_s is None or n <= 0:
        return None
    return max(1, round(n * pace_s / 60.0))


# What a no-script Score again submit reports back (D-UI-71): a code in the URL, fixed copy here.
# `ok` False renders in the warning box.
OUTCOMES: dict[str, tuple[bool, str]] = {
    "queued": (True, "Queued {roles} for scoring."),
    "already": (False, "Nothing queued: that role is already waiting to be scored."),
    "no_pick": (False, "Not queued: pick a model, or choose Same model."),
    "no_roles": (False, "Not queued: pick at least one role to score again."),
    "not_queued": (False, "Not queued. Open the role to see why, or try again."),
    "not_confirmed": (False, "Not queued: nothing was sent. Confirm the online send first."),
    "bad_model": (False, "Not queued: that model is not available right now. Pick another."),
    "hosted_off": (False, "Not queued: " + HOSTED_OFF[0].lower() + HOSTED_OFF[1:]),
    "held": (False, "Not queued: nothing was sent. Confidential mode is on and no current "
                    "employer is chosen. Choose it in Settings, then try again."),
    "running": (False, "Nothing queued: that role is already running."),
    "rules": (False, "Not queued: your rules set this role aside. Open it to see which rule and "
                     "where to change it, or choose Score this role anyway."),
    "corrections_changed": (False, CORRECTIONS_CHANGED),
}


def outcome_for(params) -> dict | None:
    """The fixed sentence for `?outcome=` (and `n`), or None for no or an unknown code."""
    found = OUTCOMES.get(str(params.get("outcome") or ""))
    if found is None:
        return None
    ok, text = found
    raw = str(params.get("n") or "0")
    n = min(int(raw), MAX_ROLES) if raw.isdigit() else 0
    roles = "1 role" if n == 1 else f"{n} roles"
    return {"ok": ok, "text": text.format(roles=roles)}


# The per-role counts a no-script Score again hands back in the URL (issue #143): fixed numeric
# keys, never free text. Key -> (words after the number, singular override).
_COUNT_KEYS: tuple[tuple[str, str], ...] = (
    ("n", "queued"),
    ("a", "already waiting"),
    ("run", "already running"),
    ("rules", "set aside by your rules"),
    ("u", "not screened yet"),
    ("m", "no longer in Kestrel"),
)


def _count(params, key: str) -> int:
    raw = str(params.get(key) or "0")
    return min(int(raw), MAX_ROLES) if raw.isdigit() else 0


def outcome_summary(params) -> dict | None:
    """The Pipeline banner after a Score again: each kind of outcome with its count, short
    ("1 queued. 1 already waiting. 1 set aside by your rules."), or the fixed sentence for an
    error code. None for no or an unknown code. `links` are same-site (label, href) pairs."""
    code = str(params.get("outcome") or "")
    found = OUTCOMES.get(code)
    if found is None:
        return None
    if code not in ("queued", "already", "running", "rules", "not_queued") or not any(
        _count(params, k) for k, _ in _COUNT_KEYS
    ):
        return outcome_for(params)
    parts = [f"{_count(params, k)} {words}." for k, words in _COUNT_KEYS if _count(params, k)]
    links = [("Review your rules", "/profile")] if _count(params, "rules") else []
    return {"ok": bool(_count(params, "n")), "text": " ".join(parts), "links": links}


def picked_from(params) -> list[int]:
    """The roles a Score again was for (`sel`), so Pipeline keeps them ticked on return."""
    return parse_ids(str(params.get("sel") or ""))


def safe_next(raw: str | None, default: str = "/quarantine") -> str:
    """A same-site path to return to after a no-script submit; anything else is the default."""
    text = (raw or "").strip()
    if not text.startswith("/") or text.startswith("//") or any(c in text for c in "\\\r\n"):
        return default
    return text[:300]


def preselection(
    settings, model: str | None, local: list[str], hosted: list, reasons: dict
) -> tuple[str | None, str | None]:
    """(the picker's selected id, a note) for opening the dialog on `model` (D-UI-71: Retry opens
    on the model that failed). None when `model` is empty or is the configured full-review model
    ("Same model" covers it); a note, and "Same model", when that model is not offered now."""
    want = (model or "").strip()
    tcfg = settings.llm.tiers.get(_TIER)
    if not want or (tcfg is not None and want == tcfg.model):
        return None, None
    for tag in local:
        if want == tag or f"{want}:latest" == tag:
            return tag, None
    for m in hosted:
        if m.id == want and not reasons.get(m.id):
            return m.id, None
    return None, (
        f"The model that failed ({want}) is not offered right now, so the setting's model is "
        "selected. Pick another below if you like."
    )


def rule_explainer(session, settings):
    """An async `explain(opp)` for enqueue_rescore and the dialog: the RuleWhy for a role Tier 0
    set aside, against the operator's current profile (loaded once per track)."""
    profiles: dict[str, Any] = {}

    async def explain(opp: Opportunity) -> RuleWhy:
        track = opp.track or "employment"
        if track not in profiles:
            profiles[track] = await asyncio.to_thread(load_profile, track)
        org = await session.get(Org, opp.org_id) if opp.org_id else None
        return explain_rule(opp.stage_reason, opp=opp, profile=profiles[track],
                            settings=settings, org=org)

    return explain


async def set_aside(session, settings, ids: list[int]) -> list[dict]:
    """The selected roles a Tier 0 rule set aside, each with its RuleWhy, for the dialog."""
    if not ids:
        return []
    rows = (
        await session.execute(
            select(Opportunity).where(Opportunity.id.in_(ids), Opportunity.stage == "t0_reject")
        )
    ).scalars().all()
    explain = rule_explainer(session, settings)
    return [{"id": o.id, "why": await explain(o)} for o in rows]


@router.get("/rescore/choose", response_class=HTMLResponse)
async def choose(request: Request):
    # A comma list on the button, plus any checked rows a Pipeline selection includes.
    qp = request.query_params
    ids = parse_ids(qp.getlist("opp_ids"))
    async with sessionmaker()() as s:
        settings = await load_settings_with_db(s)
        pace = await tier2_pace_seconds(s)
        aside = await set_aside(s, settings, ids)
        consent = await _consent(s, settings)
        role = await s.get(Opportunity, ids[0]) if len(ids) == 1 else None
        last_fit = await _last_fit(s, role.id) if role is not None else None
        from kestrel.learning.correction_lines import dialog_digest, lines_for

        # What you told Kestrel that a score would carry (issue 170): listed here so an online
        # send is never a surprise, and bound to it (D-SCORE-3).
        corr_lines = await lines_for(s, ids)
        corr_digest = await dialog_digest(s, ids)
    local, local_note = await asyncio.to_thread(_local_models, settings)
    label, backend, _raw, hosted, reasons, hosted_note = await _hosted_models(settings)
    bases = await _bases()
    preselect_id, preselect_note = preselection(
        settings, qp.get("model"), local, hosted, reasons
    )
    qid = str(qp.get("quarantine_id") or "")
    # Without script (no HX-Request) a Retry form asks for the dialog as a page (D-UI-71).
    page = qp.get("page") == "1" and not request.headers.get("HX-Request")
    ctx: dict[str, Any] = {
        "preselect": preselect_id is not None,
        "preselect_id": preselect_id,
        "preselect_note": preselect_note,
        "quarantine_id": int(qid) if qid.isdigit() else None,
        "page": page,
        "next": safe_next(qp.get("next")) if page else None,
        "opp_ids": ids,
        "n": len(ids),
        "current_label": tier2_label(settings),
        **usual_model_ctx(settings, bases),
        **ask_ctx(settings, SCORING_TIERS, local=local, backend=backend, hosted=hosted,
                  replaces=SCORING_TIERS),
        "last_fit": last_fit,
        "role_title": role.title if role is not None else None,
        "role_org": (role.org_name or None) if role is not None else None,
        "local_labels": {m: friendly_name(m, bases) for m in local},
        "consent": consent,
        "hosted_on": switched_on(settings) and tick_current(settings),
        "local_models": local,
        "local_note": local_note,
        "hosted_label": label,
        "hosted_models": hosted,
        "hosted_reasons": reasons,
        "hosted_note": hosted_note,
        "hosted_prefix": HOSTED_PREFIX,
        "hosted_while_local": settings.llm.mode != "hosted",
        "minutes": estimate_minutes(len(ids), pace),
        "max_roles": MAX_ROLES,
        "set_aside": aside,
        "correction_lines": corr_lines,
        "corrections_digest": corr_digest,
    }
    if page:
        ctx.update(title="Score again", query=dict(qp))
        return templates().TemplateResponse(request, "score_again_page.html", ctx)
    return templates().TemplateResponse(request, "partials/score_again_dialog.html", ctx)


def _note(text: str, *, ok: bool, links: list[tuple[str, str]] | None = None) -> str:
    """The status line; `links` are (label, same-site href) pairs, each escaped."""
    cls = "score-again-done" if ok else "score-again-error"
    extra = "".join(
        f' <a href="{html.escape(href)}">{html.escape(label)}</a>' for label, href in links or []
    )
    mark = "" if ok else " data-k-refused"  # told even when its dialog is closed (D-UI-20313)
    return f'<span class="{cls}" role="status"{mark}>{html.escape(text)}{extra}</span>'


async def _count_retry(session, quarantine_id: str, queued: list[int]) -> None:
    """A Retry from Failed scoring (D-UI-71) counts as an attempt on its quarantine row, as the
    old direct retry did; the row and its raw reply are otherwise untouched (hard rule 3)."""
    if not quarantine_id.isdigit():
        return
    q = await session.get(Quarantine, int(quarantine_id))
    if q is not None and q.opportunity_id in queued:
        q.attempts = (q.attempts or 0) + 1


@router.post("/rescore", response_class=HTMLResponse)
async def rescore(request: Request):
    release_credit_hold(request)  # Score again is what the out-of-credit message says to use
    form = await request.form()
    ids = parse_ids([str(v) for v in form.getlist("opp_ids")])
    pick = str(form.get("model") or "same").strip()[:240]
    choice = str(form.get("model_choice") or "")
    anyway = str(form.get("tier0_anyway") or "") == "1"
    if choice == "same":
        pick = "same"  # the radio wins over a model left picked in the select
    if pick != "same":
        refuse_unless_local(request)  # another model than the configured one: this computer only
    # Without script, a no-HX submit returns to the page it came from with the outcome.
    back = None
    if form.get("next") is not None and not request.headers.get("HX-Request"):
        back = safe_next(str(form.get("next")))

    def answer(text: str, *, ok: bool, headers: dict | None = None, code: str = "not_queued",
               n: int = 0, links: list[tuple[str, str]] | None = None,
               counts: dict[str, int] | None = None):
        if back is not None:  # a fixed outcome code, never free text in the URL (D-UI-71)
            sep = "&" if "?" in back else "?"
            fixed: dict[str, object] = {"outcome": code, "n": n}
            pipeline = back.split("?", 1)[0] == "/opportunities"  # the page that names roles
            if pipeline:
                fixed.update({k: v for k, v in (counts or {}).items() if v})
            if pipeline and counts is not None and ids:
                fixed["sel"] = ",".join(str(i) for i in ids)  # the roles asked about, ticked
            query = urlencode(fixed)
            return RedirectResponse(f"{back}{sep}{query}", status_code=303)
        return HTMLResponse(_note(text, ok=ok, links=links), headers=headers or {})

    if not ids:
        return answer("Pick at least one role to score again.", ok=False, code="no_roles")
    if choice == "other" and pick == "same":
        # "A different model" with nothing picked (the script stops this; a plain form cannot).
        return answer("Not queued: pick a model, or choose Same model.", ok=False,
                      code="no_pick")
    try:
        async with sessionmaker()() as s:
            # A form naming a failed row for exactly its role is a retry of that row: what runs
            # is the row's own step, or nothing (D-UI-790). Anything else is an ordinary Score
            # again, which spends no row's retry.
            row_id = str(form.get("quarantine_id") or "")
            row = await s.get(Quarantine, int(row_id)) if row_id.isdigit() else None
            row_task: str | None = None
            if row is not None and ids == [row.opportunity_id]:
                plan = row_retry.plan(row, await s.get(Opportunity, row.opportunity_id))
                if plan.task is None:
                    return answer(plan.why or "Not queued.", ok=False)
                row_task = plan.task
            else:
                row = None
            settings = await load_settings_with_db(s)
            override = None
            if pick == "same" or pick.startswith(HOSTED_PREFIX):
                # Hard rule: nothing goes to an online model unless the operator confirmed it in
                # the ask-first step, Hosted mode is on, and the model is one that step lists.
                code = await online_refusal(s, settings, form)
                if code:
                    return answer(OUTCOMES[code][1], ok=False, code=code)
            if pick and pick != "same":
                override, _label, why = await _override_for(settings, pick)
                if override is None:
                    return answer(f"Not queued: {why}", ok=False)
            if not_shown(settings, SCORING_TIERS, override, form, replaces=SCORING_TIERS):
                return answer(OUTCOMES["not_confirmed"][1], ok=False, code="not_confirmed")
            # An approval rides on the tasks only when something goes online, and then only with
            # the lines this dialog listed, read again here in the session that queues
            # (D-PRIV-674).
            approval = (read_approval(form.get("online_approval"))
                        if _approval_for_override(settings, override) else None)
            confirmed = None
            if approval:
                confirmed = await confirm_corrections(s, ids, form.get("corrections_digest"))
                if confirmed is None:
                    return answer(CORRECTIONS_CHANGED, ok=False, code="corrections_changed")
            result = await enqueue_rescore(
                s, ids, model_override=override, tier0_anyway=anyway, score_stubs=True,
                explain=rule_explainer(s, settings),
                online_approval=approval, corrections=confirmed, task_type=row_task,
            )
            if row is not None:
                await _count_retry(s, str(row.id), result.queued)
            await s.commit()
    except Exception as exc:  # a write path never turns into a 500 (CLAUDE.md)
        log.warning("rescore_failed", error_type=type(exc).__name__, error=str(exc))
        return answer(f"Not queued: {fixed_reason(exc)}", ok=False)
    n = len(result.queued)
    head = f"Queued {n} role{'s' if n != 1 else ''} for scoring." if n else "Nothing queued."
    body = " ".join([head, *result.messages()])
    headers = {"HX-Trigger": "pipelineRefresh"} if n else {}
    code = "queued" if n else (
        "already" if result.already else (
            "running" if result.running else ("rules" if result.rules else "not_queued")
        )
    )
    counts = {"a": len(result.already), "run": len(result.running), "rules": len(result.rules),
              "u": len(result.unscreened), "m": len(result.missing)}
    # Where each refused role's rule is changed, as links after the sentence (D-UI-73).
    links: list[tuple[str, str]] = []
    for why in result.rule_whys.values():
        if (f"Open {why.place}", why.href) not in links:
            links.append((f"Open {why.place}", why.href))
    return answer(body, ok=bool(n), headers=headers, code=code, n=n, links=links, counts=counts)


def short_model(model: str | None, bases: dict[str, str | None] | None = None) -> str:
    """"google/gemma-4-31b:free" reads "Gemma". A Kestrel local model reads as the model it is
    built from when `bases` knows it, else keeps its tag."""
    if not model:
        return "an unknown model"
    base = model.split("/")[-1].split(":")[0]
    if base.startswith("kestrel-"):
        return friendly_name(model, bases) if bases is not None else base
    head = base.split("-")[0]
    return head[:1].upper() + head[1:] if head else model


def comparison(rows: list[dict], bases: dict[str, str | None] | None = None) -> str | None:
    """One line comparing the newest score with the one before it."""
    scored = [r for r in rows if r["score"] is not None]
    if len(scored) < 2:
        return None
    new, old = scored[0], scored[1]
    a, b = short_model(new["model"], bases), short_model(old["model"], bases)
    if new["model"] != old["model"] and a == b:
        a, b = (friendly_name(new["model"], bases or {}),
                friendly_name(old["model"], bases or {}))
    diff = round(new["score"] - old["score"], 1)
    if new["model"] == old["model"]:
        if diff == 0:
            return f"{a} gave the same score both times."
        return f"{a} scored {abs(diff):.1f} {'higher' if diff > 0 else 'lower'} the second time."
    if diff == 0:
        return f"{a} and {b} gave the same score."
    if diff > 0:
        return f"{a} scored {diff:.1f} higher than {b}."
    return f"{b} scored {-diff:.1f} higher than {a}."


async def history_rows(session, opp_id: int) -> list[dict]:
    evs = (
        await session.execute(
            select(Evaluation)
            .where(Evaluation.opportunity_id == opp_id, Evaluation.tier >= 2)
            .order_by(Evaluation.created_at.desc(), Evaluation.id.desc())
        )
    ).scalars().all()
    rows = []
    for ev in evs:
        fit = fit_for(ev, None)
        score = ev.score if ev.score is not None else ev.weighted_score
        rows.append({
            "date": format_display(ev.created_at),
            "model": ev.model,
            "fit": fit.word,
            "tone": fit.tone,
            "score": round(score, 1) if score is not None else None,
        })
    return rows


@router.get("/rescore/history/{opp_id}", response_class=HTMLResponse)
async def history(request: Request, opp_id: int):
    async with sessionmaker()() as s:
        opp = await s.get(Opportunity, opp_id)
        rows = await history_rows(s, opp_id) if opp is not None else []
    bases = await _bases()
    for r in rows:
        r["name"] = friendly_name(r["model"], bases) if r["model"] else "Unknown model"
    ctx = {"opp_id": opp_id, "rows": rows, "compare": comparison(rows, bases)}
    return templates().TemplateResponse(request, "partials/score_history_list.html", ctx)
