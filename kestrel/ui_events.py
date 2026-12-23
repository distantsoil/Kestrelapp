"""Local diagnostics events: short codes and numbers only (D-DIAG-701, D-DIAG-702).

INVARIANT: a diagnostics event cannot carry text from a person, a posting, a resume or a key.
Every string field is one of a CLOSED SET written in this file or read from the app's own files
(dialog test ids, error types, setup steps, route templates, static script names, catalog model
tags, schema field names); a value outside its set is replaced by the word `other`, never trimmed
or kept. Numbers are clamped integers. Nothing is sent anywhere: the lines go to the local log,
which the diagnostics bundle copies only when the person saves it.

The page posts to POST /api/ui-event: this computer only, the app's own exact origin (scheme, host
and port), a per-launch token from the page, a streamed 2 KB cap, one shared rate limit. Server
code calls `record()`, which passes the same table and the same limit."""

from __future__ import annotations

import hmac
import secrets
import time
from contextvars import ContextVar
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

log = structlog.get_logger()
router = APIRouter()

BODY_MAX = 2048
RATE_EVENTS = 120
RATE_WINDOW_S = 60.0
OTHER = "other"
TOKEN = secrets.token_urlsafe(24)  # per launch; the page gets it in base.html
TOKEN_HEADER = "x-kestrel-diag"  # noqa: S105 (a header name, not a secret)

# --- closed sets -----------------------------------------------------------------------------
DIALOGS = frozenset({
    "update-dialog", "whats-new-card", "assess-model", "quit-confirm", "score-again-dialog",
    "run-now-dialog", "first-run-break",
})
REASONS = frozenset({"escape", "closed", "cancel", "confirm", "ok", "backdrop"})
FALLBACK_WHY = frozenset({"showmodal_unavailable", "showmodal_threw"})
HTMX_KINDS = frozenset({"response", "send", "swap"})
ERROR_CODES = frozenset(
    {"TypeError", "ReferenceError", "SyntaxError", "RangeError", "NetworkError", OTHER}
)
RUN_ROUTES = frozenset({"scan_start", "run_now"})
RUN_MODES = frozenset({"form", "local", "hosted", "both"})
RUN_CHOICES = frozenset({"usual", "other"})
RUN_REFUSALS = frozenset({
    "no_pick", "signal", "bad_model", "not_confirmed", "changed", "held", "hosted_off", "refused",
    "local_only", "none", "bad_mode", "stale",
})
RUN_WAITS = frozenset({"already_scanning", "worker"})
IMPORT_STAGES = frozenset({"read", "propose"})
IMPORT_OUTCOMES = frozenset({"ok", "refused", "error", "cancelled"})
IMPORT_REASONS = frozenset({
    "empty_text", "timeout", "reference_failed", "schema_failed", "model_error",
    "needs_confirmation", "unexpected", "bad_form", "client_gone", "unredacted_not_confirmed",
})
TIERS = frozenset({"tier1", "tier2", "tier3", "docsel", "trigger"})
SETUP_STEPS = frozenset(
    {"mode", "hardware", "ollama", "profile", "pull", "build", "verify", "hosted", "done"}
)
SETUP_STATES = frozenset({"ok", "now", "todo", "warn", "skip"})
SCHEMA_NAMES = frozenset({
    "roles", "bullets", "proof_points", "lines", "key", "metric", "summary", "skills", "company",
    "title", "start", "end", "dates", "context", "variants", "slots", "text", "items", "name",
})

# field kind -> how a value is cleaned. ("enum", set) | ("int", lo, hi) | "path" | "file"
# | "fpath" | "model"
_I = ("int", 0, 1_000_000_000)
EVENTS: dict[str, dict[str, Any]] = {
    "dialog_opened": {"dialog": ("enum", DIALOGS)},
    "dialog_closed": {"dialog": ("enum", DIALOGS), "reason": ("enum", REASONS)},
    "dialog_fallback": {"dialog": ("enum", DIALOGS), "why": ("enum", FALLBACK_WHY)},
    "htmx_error": {"kind": ("enum", HTMX_KINDS), "path": "path", "status": ("int", 0, 999)},
    "js_error": {"error": ("enum", ERROR_CODES), "file": "file", "line": _I},
    "viewport": {
        "width": ("int", 0, 20_000), "height": ("int", 0, 20_000),
        "dpr_pct": ("int", 0, 1000), "zoom_pct": ("int", 0, 1000),
    },
    "run_requested": {
        "route": ("enum", RUN_ROUTES), "mode": ("enum", RUN_MODES),
        "choice": ("enum", RUN_CHOICES),
    },
    "run_accepted": {
        "route": ("enum", RUN_ROUTES), "mode": ("enum", RUN_MODES), "queued": _I,
        "choice": ("enum", RUN_CHOICES), "waits_on": ("enum", RUN_WAITS),
    },
    "run_refused": {
        "route": ("enum", RUN_ROUTES), "mode": ("enum", RUN_MODES),
        "reason": ("enum", RUN_REFUSALS),
    },
    "import_stage": {
        "stage": ("enum", IMPORT_STAGES), "outcome": ("enum", IMPORT_OUTCOMES),
        "reason": ("enum", IMPORT_REASONS), "ms": _I, "model": "model",
        "tier": ("enum", TIERS), "field_path": "fpath", "prompt_tokens": _I,
        "completion_tokens": _I, "roles": _I,
    },
    "setup_step": {
        "step": ("enum", SETUP_STEPS), "state": ("enum", SETUP_STATES), "poll": _I,
    },
    "dropped": {"dropped": _I},
    "rejected": {"rejected": _I},
}
PAGE_EVENTS = frozenset(
    {"dialog_opened", "dialog_closed", "dialog_fallback", "htmx_error", "js_error", "viewport"}
)


# --- cleaning --------------------------------------------------------------------------------
_cache: dict[str, frozenset[str]] = {}


def _static_scripts() -> frozenset[str]:
    if "js" not in _cache:
        from pathlib import Path

        from kestrel import paths

        _cache["js"] = frozenset(p.name for p in Path(paths.web_static_dir()).rglob("*.js"))
    return _cache["js"]


def _catalog_models() -> frozenset[str]:
    if "models" not in _cache:
        try:
            from kestrel.llm import profiles

            tags: set[str] = set()
            for prof in profiles.load_catalog().profiles.values():
                tags.update(prof.models.base_tags())
            _cache["models"] = frozenset(tags)
        except Exception as exc:  # noqa: BLE001 (a missing catalog only makes models 'other')
            log.warning("diag_catalog_unavailable", error_type=type(exc).__name__)
            _cache["models"] = frozenset()
    return _cache["models"]


def _leaf_paths(routes: Any, prefix: str = "", depth: int = 0) -> list[str]:
    """Every route template under `routes`, with the prefixes of nested includes. Reads only
    public-looking attributes and gives up (an empty list, so every path is `other`) on a shape
    it does not know."""
    found: list[str] = []
    if depth > 4:
        return found
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            extra = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            found += _leaf_paths(getattr(inner, "routes", ()), prefix + extra, depth + 1)
            continue
        template = getattr(route, "path", None)
        if isinstance(template, str):
            found.append(prefix + template)
        nested = getattr(route, "routes", None)
        if nested and not isinstance(template, str):
            found += _leaf_paths(nested, prefix, depth + 1)
    return found


def _templates_for(app: Any) -> list[tuple[Any, str]]:
    from starlette.routing import compile_path

    key = f"routes:{id(app)}"
    if key not in _route_cache:
        compiled = []
        for template in _leaf_paths(getattr(app, "routes", ())):
            if len(template) <= 96:
                regex, _fmt, _conv = compile_path(template)
                compiled.append((regex, template))
        _route_cache[key] = compiled  # type: ignore[assignment]
    return _route_cache[key]  # type: ignore[return-value]


_route_cache: dict[str, Any] = {}


def route_template(path: object, app: Any) -> str:
    """The app's own route template that `path` matches (query cut), else `other`. The path is
    never returned: `/roles/{role_id}` is logged, not `/roles/12`."""
    if not isinstance(path, str) or app is None:
        return OTHER
    bare = path.split("?", 1)[0].split("#", 1)[0]
    for regex, template in _templates_for(app):
        if regex.fullmatch(bare):
            return template
    return OTHER


def _field_path(value: object) -> str:
    """A schema path (roles.2.bullets): each part is an index or one of the schema's own names."""
    if not isinstance(value, str) or len(value) > 96:
        return OTHER
    parts = value.split(".")
    if all(p in SCHEMA_NAMES or (p.isdigit() and len(p) <= 4) for p in parts):
        return value
    return OTHER


def clean_value(kind: Any, value: object, app: Any = None) -> object | None:
    """The cleaned value, `other` for a string outside its set, or None for a wrong type."""
    if isinstance(kind, tuple) and kind[0] == "int":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return max(kind[1], min(int(value), kind[2]))
    if not isinstance(value, str):
        return None
    if isinstance(kind, tuple) and kind[0] == "enum":
        return value if value in kind[1] else OTHER
    if kind == "path":
        return route_template(value, app)
    if kind == "file":
        return value if value in _static_scripts() else OTHER
    if kind == "fpath":
        return _field_path(value)
    if kind == "model":
        return value if value in _catalog_models() else OTHER
    return None


def sanitize(name: str, fields: object, app: Any = None) -> dict[str, object] | None:
    """The cleaned fields of event `name` (unknown fields and wrong types dropped), or None for a
    name that is not on the list."""
    table = EVENTS.get(name)
    if table is None:
        return None
    src = fields if isinstance(fields, dict) else {}
    out: dict[str, object] = {}
    for key, kind in table.items():
        if key in src and src[key] is not None:
            cleaned = clean_value(kind, src[key], app)
            if cleaned is not None:
                out[key] = cleaned
    return out


def validate_page(name: object, fields: object) -> dict[str, Any]:
    """Strict check of a page post: a known page event, only its own fields, the right types.
    Raises ValueError otherwise (the route answers 400 with a fixed body)."""
    if not isinstance(name, str) or name not in PAGE_EVENTS or not isinstance(fields, dict):
        raise ValueError("event")
    table = EVENTS[name]
    for key, value in fields.items():
        if key not in table or clean_value(table[key], value, None) is None:
            raise ValueError("field")
    return fields


# --- one limiter, one dropped counter ---------------------------------------------------------
_window: dict[str, float] = {"start": 0.0, "count": 0.0, "dropped": 0.0, "rejected": 0.0}


def _roll(now: float) -> None:
    """Start a new minute when the last one is over, writing at most one `diag_dropped` and one
    `diag_rejected` line (a count each, never any request data)."""
    if now - _window["start"] < RATE_WINDOW_S:
        return
    dropped, rejected = int(_window["dropped"]), int(_window["rejected"])
    _window.update(start=now, count=0.0, dropped=0.0, rejected=0.0)
    if dropped:
        log.info("diag_dropped", **(sanitize("dropped", {"dropped": dropped}) or {}))
    if rejected:
        log.info("diag_rejected", **(sanitize("rejected", {"rejected": rejected}) or {}))


def _admit(now: float | None = None) -> bool:
    """True when this event fits the minute's budget. Server hooks and the page share it."""
    now = time.monotonic() if now is None else now
    _roll(now)
    if _window["count"] >= RATE_EVENTS:
        _window["dropped"] += 1
        return False
    _window["count"] += 1
    return True


def _note_rejected(now: float | None = None) -> None:
    """A refused post counts against the same budget and the same one-line-a-minute report."""
    now = time.monotonic() if now is None else now
    _roll(now)
    _window["rejected"] += 1
    _window["count"] = min(_window["count"] + 1, RATE_EVENTS)


def reset_limiter() -> None:
    _window.update(start=0.0, count=0.0, dropped=0.0, rejected=0.0)


def record(name: str, /, **fields: object) -> None:
    """Log one diagnostics event. Never raises; an unknown name is dropped."""
    try:
        clean = sanitize(name, fields)
        if clean is not None and _admit():
            log.info("diag_" + name, **clean)
    except Exception as exc:  # noqa: BLE001 (a diagnostic must never break a request)
        log.warning("diag_event_failed", error_type=type(exc).__name__)


# The import's own numbers (model, tier, schema field path, token counts), noted by the code that
# knows them with one `note_import(...)` call and read by the import log line. The dict is made
# per request and shared with any task the request starts, so a note from inside one still lands.
_import_notes: ContextVar[dict[str, object] | None] = ContextVar("import_notes", default=None)


def begin_import_notes() -> dict[str, object]:
    notes: dict[str, object] = {}
    _import_notes.set(notes)
    return notes


def note_import(**fields: object) -> None:
    """Add model, tier, field_path, prompt_tokens or completion_tokens to this request's import
    line; the table cleans them. A no-op outside an import."""
    notes = _import_notes.get()
    if notes is None:
        return
    table = EVENTS["import_stage"]
    for key, value in fields.items():
        cleaned = clean_value(table[key], value) if key in table else None
        if cleaned is not None:
            notes[key] = cleaned


# --- the route -------------------------------------------------------------------------------
_BAD = {"error": "bad_event"}


def _reject(code: int, body: dict[str, str] | None = None) -> Response:
    _note_rejected()
    return JSONResponse(body or _BAD, status_code=code)


def _own_origin(request: Request) -> bool:
    """The request's Origin is exactly this app's own: scheme, host and port."""
    origin = request.headers.get("origin", "")
    host = request.headers.get("host", "")
    return bool(origin) and bool(host) and origin == f"{request.url.scheme}://{host}"


def _token_ok(header: str) -> bool:
    """Compare as bytes: a header with characters outside ASCII must be a mismatch, not an
    error."""
    got = header.encode("latin-1", "replace")[:256]
    return hmac.compare_digest(got, TOKEN.encode("ascii"))


async def _read_capped(request: Request) -> bytes | None:
    declared = request.headers.get("content-length", "")
    if declared and (not declared.isdigit() or int(declared) > BODY_MAX):
        return None
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > BODY_MAX:
            return None
    return bytes(body)


@router.post("/api/ui-event")  # this computer only: routes_api includes it with LOCAL_ONLY
async def ui_event(request: Request) -> Response:
    """One page event: {"name": ..., "fields": {...}}. 204 when taken; a fixed JSON body and a
    status otherwise (403 origin or token, 400 shape, 413 size, 429 rate). Nothing from the
    request is ever printed: a failure logs its exception type and nothing else."""
    try:
        if not _own_origin(request) or not _token_ok(request.headers.get(TOKEN_HEADER, "")):
            return _reject(403, {"error": "refused"})
        raw = await _read_capped(request)
        if raw is None:
            return _reject(413, {"error": "too_large"})
        if not _admit():
            return JSONResponse({"error": "rate_limited"}, status_code=429)
        import json

        try:
            body = json.loads(raw)
        except ValueError:
            return _reject(400)
        if not isinstance(body, dict) or set(body) - {"name", "fields"}:
            return _reject(400)
        fields = validate_page(body.get("name"), body.get("fields", {}))
        clean = sanitize(body["name"], fields, request.app)
        if clean is not None:
            log.info("diag_" + body["name"], **clean)
        return Response(status_code=204)
    except ValueError:
        return _reject(400)
    except Exception:  # noqa: BLE001 (nothing of the request may reach a traceback or a line)
        return _reject(400)
