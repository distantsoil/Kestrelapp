"""Details for support on a role (#214 slice 1, D-PRIV-953).

A read-only fold on a role's Evaluation tab that lists the role's IDs and states: the role and
its stage, each scoring pass, the blocker checks, the role's tasks and quarantine rows, and the
settings in effect now. It is off by default (Settings > Your data > Diagnostics, the
`ui.support_details` switch), shown only to a request from this computer, and sends nothing
anywhere. Copy puts the same lines on the clipboard; the fold shows exactly those lines.

The rows come from the diagnostics zip's own row builders (`diagnostics.role_rows`, `task_rows`
and `quarantine_rows`), run unchanged on a private connection whose TEMP views
(`queries.support_narrow`) narrow the `opportunity`, `evaluation`, `task` and `quarantine` tables
to this one role. SQLite resolves an
unqualified table name in the temp schema first, so the builders read only this role's rows, and
the temp views vanish with the connection (nothing is written to the database). So a line here
and the same row in the zip come from one builder and cannot drift apart.

What leaves the builders is then rebuilt through FIELDS, an explicit allowlist (D-SEC-20): a
field the builders add later is not shown until it is named here. Free text never reaches the
fold: a task's or quarantine row's stored error is reduced to its registered error code and its
typed kind (never the message), a set-aside reason to the shipped rule's name, and a blocker to
its kind and check state from fixed lists. Every value is then checked by its own field
(VALIDATORS: a closed list, a whole number or a strict shape) and anything else prints "hidden".
Every remaining string (model names) has already been through the zip's scrubber, which masks
keys and, in confidential mode, the current employer.

While the builders run, a read guard (SQLite's authorizer, GLOBAL_TABLES) refuses any read that
does not go through a narrowing view, so a later builder that spells `main.task` or reads a new
table stops the view instead of showing another role's rows (D-PRIV-954). The switch is a
local-only setting that no backup carries and the diagnostics file leaves out."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import Mapping
from typing import Any

import structlog
from fastapi import Request

import kestrel
from kestrel.config import Settings
from kestrel.errors import shown_code
from kestrel.llm.failure_kind import split_stored
from kestrel.services import diagnostics
from kestrel.web import queries
from kestrel.web.auth import request_is_local

log = structlog.get_logger()

SETTING_KEY = "ui.support_details"
AWAY = "Shown on this computer only."

# The allowlist: every field a section may show, in the order a line prints it. Nothing else
# from a row is read. A test pins this table, so widening it is a reviewed change.
FIELDS: dict[str, tuple[str, ...]] = {
    "header": ("version", "role"),
    "role": ("id", "stage", "set_aside_by"),
    "evaluation": (
        "tier", "model", "prompt", "verdict", "score", "weighted_score", "needs_review",
        "created_at",
    ),
    "blocker": ("kind", "check", "reason"),
    "task": ("id", "type", "status", "attempts", "flags", "updated_at", "code"),
    "quarantine": ("id", "tier", "model", "attempts", "created_at", "kind", "code"),
    "settings": (
        "run_mode", "confidential_mode", "scoring_prompt", "tier1_model", "tier2_model",
        "tier3_model",
    ),
}

# The words a line uses for each field.
LABELS: dict[str, str] = {
    "stage": "stage", "set_aside_by": "set aside by", "tier": "tier", "model": "model",
    "prompt": "prompt", "verdict": "verdict", "score": "score", "weighted_score": "weighted",
    "needs_review": "needs review", "created_at": "at", "kind": "kind", "check": "check",
    "reason": "reason", "type": "type", "status": "status", "attempts": "attempts",
    "flags": "flags", "updated_at": "updated", "code": "code", "run_mode": "run mode",
    "confidential_mode": "confidential mode", "scoring_prompt": "scoring prompt",
    "tier1_model": "tier 1 model", "tier2_model": "tier 2 model", "tier3_model": "tier 3 model",
}

# Fixed vocabularies and shapes, one per field (VALIDATORS below). A value of the wrong type, or
# one outside its field's list or shape, prints as HIDDEN, never as itself and never as an error.
HIDDEN = "hidden"
CHECK_STATES = frozenset({"upheld", "contradicted", "needs_confirming"})
TASK_FLAGS = frozenset(diagnostics._TASK_FLAGS)
TEXT_LIMIT = 80  # no shown string is longer than this
# The release version Kestrel writes (0.7.7, 0.7.8.dev1, 1.0.0rc2).
VERSION = re.compile(r"\d{1,3}(?:\.\d{1,4}){1,3}(?:[.+-]?[a-z]{1,8}\d{0,4})?")
# A stored ISO time (kestrel.db.base.utcnow_iso and the dates the importers write).
STAMP = re.compile(r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?(?:Z|[+-]\d\d:\d\d)?)?")
# A task type: a short lower-case identifier (t1, t2, embed, ollama_pull).
TASK_TYPE = re.compile(r"[a-z][a-z0-9_]{0,31}")
# A registered error code's shape (STA-001); the code must also be in the registry.
CODE = re.compile(r"[A-Z]{3}-\d{3}")
# A model name (D-PRIV-955). A name with a slash (an online model, hf.co/org/model:tag) shows
# only when this computer's settings name it (configured_models): no shape tells
# "vendor/model" from "folder/notes". A name without one is a local model tag: one token of
# letters, digits and . _ : -, never ending in a file extension (qwen3:14b, kestrel-tier2,
# qwen2.5:7b), so "notes.txt" is hidden too.
LOCAL_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
FILE_LIKE = re.compile(r"\.[A-Za-z]{2,5}$")


def _is_model(value: object, models: frozenset[str] = frozenset()) -> bool:
    if not isinstance(value, str) or len(value) > TEXT_LIMIT:
        return False
    if diagnostics.looks_like_secret(value):
        return False
    if value in models:
        return True
    return (LOCAL_TAG.fullmatch(value) is not None and FILE_LIKE.search(value) is None)


def configured_models(settings: Settings, scrub: diagnostics.Scrubber) -> frozenset[str]:
    """Every model name this computer's settings name: each tier, local and online, and each
    online model with saved capabilities; as written and as the scrubber shows it."""
    names = {cfg.model for cfg in settings.llm.tiers.values() if cfg.model}
    names |= {cfg.model for cfg in settings.llm.hosted_tiers.values() if cfg.model}
    names |= {str(name) for name in settings.llm.hosted_model_caps}
    return frozenset(names | {scrub(n) for n in names})


def _is_int(value: object, top: int = 10**12) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= top


def _is_number(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value == value and -100 <= value <= 100)  # noqa: PLR0124  NaN is not a score


def _is_text(pattern: re.Pattern[str]):
    def check(value: object) -> bool:
        return (isinstance(value, str) and len(value) <= TEXT_LIMIT
                and pattern.fullmatch(value) is not None
                and not diagnostics.looks_like_secret(value))
    return check


def _one_of(vocab) -> Any:
    def check(value: object) -> bool:
        return isinstance(value, str) and value in vocab()
    return check


def _stages() -> frozenset[str]:
    from kestrel.db.enums import STAGES

    return frozenset(STAGES)


def _verdicts() -> frozenset[str]:
    from kestrel.db.enums import VERDICTS

    return frozenset(VERDICTS)


def _task_statuses() -> frozenset[str]:
    from kestrel.db.enums import TASK_STATUS

    return frozenset(TASK_STATUS)


def _rule_names() -> frozenset[str]:
    return diagnostics.shipped_rule_ids() | {diagnostics.CUSTOM_RULE}


def _kinds() -> frozenset[str]:
    from kestrel.llm.failure_kind import KINDS

    return KINDS


def _is_code(value: object) -> bool:
    from kestrel.error_codes import lookup

    return isinstance(value, str) and _is_text(CODE)(value) and lookup(value) is not None


def _blocker_kinds() -> frozenset[str]:
    return _blocker_words()[0]


def _check_reasons() -> frozenset[str]:
    return _blocker_words()[1]


def _prompt_versions() -> frozenset[str]:
    """The prompt registry's versions (kestrel/llm/prompts/*.md)."""
    from kestrel.llm.prompts import all_versions

    return frozenset(all_versions())


_is_stamp = _is_text(STAMP)

# What each allowlisted field may hold. A test holds this table to FIELDS key for key.
VALIDATORS: dict[str, dict[str, Any]] = {
    "header": {"version": _is_text(VERSION), "role": _is_int},
    "role": {"id": _is_int, "stage": _one_of(_stages), "set_aside_by": _one_of(_rule_names)},
    "evaluation": {
        "tier": lambda v: _is_int(v, 3), "model": _is_model,
        "prompt": _one_of(_prompt_versions), "verdict": _one_of(_verdicts),
        "score": _is_number, "weighted_score": _is_number,
        "needs_review": lambda v: isinstance(v, bool), "created_at": _is_stamp,
    },
    "blocker": {"kind": _one_of(_blocker_kinds), "check": _one_of(lambda: CHECK_STATES),
                "reason": _one_of(_check_reasons)},
    "task": {
        "id": _is_int, "type": _is_text(TASK_TYPE), "status": _one_of(_task_statuses),
        "attempts": lambda v: _is_int(v, 1000), "flags": lambda v: isinstance(v, list) and all(
            isinstance(f, str) and f in TASK_FLAGS for f in v),
        "updated_at": _is_stamp, "code": _is_code,
    },
    "quarantine": {
        "id": _is_int, "tier": lambda v: _is_int(v, 3), "model": _is_model,
        "attempts": lambda v: _is_int(v, 1000), "created_at": _is_stamp,
        "kind": _one_of(_kinds), "code": _is_code,
    },
    "settings": {
        "run_mode": _one_of(lambda: frozenset({"local", "hosted", "both"})),
        "confidential_mode": lambda v: isinstance(v, bool),
        "scoring_prompt": _one_of(lambda: frozenset({"v3", "v4"})),
        "tier1_model": _is_model, "tier2_model": _is_model, "tier3_model": _is_model,
    },
}


def _blocker_words() -> tuple[frozenset[str], frozenset[str]]:
    from kestrel.web.fit import _BLOCKER_KIND_WORDS, _CHECK_REASONS

    return frozenset(_BLOCKER_KIND_WORDS), frozenset(_CHECK_REASONS)


# ------------------------------------------------------------------------------ the rows
def _blockers(conn: sqlite3.Connection, opp_id: int) -> list[list[dict[str, Any]]]:
    """Each scoring pass's blocker checks, in the order role_rows lists the passes (by id):
    kind, check state and reason only (each checked against its fixed list in _pick). Never the
    model's detail."""
    out: list[list[dict[str, Any]]] = []
    for raw in queries.support_blockers(conn, opp_id):
        try:
            loaded = diagnostics._loads(raw)
        except (RecursionError, MemoryError):
            # Nested past the parser's limit (D-PRIV-956): one check, every field hidden.
            out.append([{"kind": HIDDEN, "check": HIDDEN, "reason": HIDDEN}])
            continue
        checks = []
        for b in loaded if isinstance(loaded, list) else []:
            if not isinstance(b, dict):
                continue
            # Raw stored values: _pick checks each one's type and list before it is shown.
            checks.append({"kind": b.get("kind"), "check": b.get("check"),
                           "reason": b.get("check_reason")})
        out.append(checks)
    return out


# The read guard (D-PRIV-954). While the builders run, SQLite's authorizer admits a table read
# only when it goes through one of the narrowing TEMP views (queries.SUPPORT_NARROWED) or names a
# table listed here, each with why it is safe to read whole. Anything else, a `main.task` spelled
# out or a table a later builder starts reading, is refused, the build stops and the fold shows
# nothing: it fails closed, never open.
GLOBAL_TABLES: dict[str, str] = {
    # role_rows leaves out roles from boards whose terms forbid export (D-SRC-19) by reading the
    # board kinds here. It holds the boards, not any role's rows.
    "source": "the boards list, read for the export terms; no role's rows",
}


class ReadRefused(sqlite3.DatabaseError):
    """A read the guard refused (see GLOBAL_TABLES)."""


def _guard(refused: list[str]):
    narrowed = {table for table, _column in queries.SUPPORT_NARROWED}

    def authorize(action: int, table: str | None, _column: str | None, db: str | None,
                  source: str | None) -> int:
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION):
            return sqlite3.SQLITE_OK
        if action != sqlite3.SQLITE_READ:
            # No write, no schema change, no ATTACH, no PRAGMA while the builders run.
            refused.append(f"action {action}")
            return sqlite3.SQLITE_DENY
        through_view = source in narrowed and table == source and db == "main"
        the_view_itself = db == "temp" and table in narrowed
        if through_view or the_view_itself or table in GLOBAL_TABLES:
            return sqlite3.SQLITE_OK
        refused.append(f"{db or '?'}.{table}")
        return sqlite3.SQLITE_DENY

    return authorize


def _unavailable(member: object) -> bool:
    """A builder's own "unavailable" answer: a string, or a note saying so."""
    if isinstance(member, str):
        return True
    note = member.get("note") if isinstance(member, dict) else None
    return isinstance(note, str) and note.startswith("unavailable")


def builder_rows(
    conn: sqlite3.Connection, opp_id: int, settings: Settings,
    redaction: Mapping[str, str] | None, conservative: bool,
) -> dict[str, Any]:
    """The zip's own rows for one role, as the zip builds them (see the module docstring)."""
    # The zip's two scrubbers, built as build_bundle builds them, and its last pass over each
    # member's whole tree (_scrub_values), so a string a builder leaves raw is masked here too.
    secrets = diagnostics.saved_secret_values()
    key_scrub = diagnostics.make_scrubber(redaction, secrets)
    scrub = diagnostics.make_scrubber(
        redaction, secrets, addresses=diagnostics._backend_addresses(settings),
    )
    queries.support_narrow(conn, opp_id)
    refused: list[str] = []
    conn.set_authorizer(_guard(refused))
    try:
        built = {
            "roles": diagnostics.role_rows(conn, scrub, conservative=conservative),
            "tasks": diagnostics.task_rows(conn, scrub, conservative=conservative),
            "quarantine": diagnostics.quarantine_rows(conn, scrub, conservative=conservative),
        }
        blockers = _blockers(conn, opp_id)
        review_ok = queries.support_review_ok(conn)
    finally:
        conn.set_authorizer(None)
    if refused:
        # A builder that catches the refusal itself (role_rows returns "unavailable") still
        # stops the whole view.
        raise ReadRefused(", ".join(sorted(set(refused))))
    if any(_unavailable(value) for value in built.values()):
        # A builder that met a query it could not run (a column the narrowing view does not
        # list, say) answers "unavailable" and the view shows nothing (D-PRIV-955).
        raise ReadRefused("a builder's query could not run on the narrowed tables")
    out: dict[str, Any] = {
        name: diagnostics._scrub_values(value, scrub, key_scrub) for name, value in built.items()
    }
    out["blockers"] = blockers
    out["review_ok"] = review_ok
    out["scrub"] = scrub
    return out


# ------------------------------------------------------------------------ the allowlist
def _pick(
    section: str, values: Mapping[str, Any], models: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Only FIELDS[section], each checked by its own VALIDATORS entry: None stays None (shown as
    "none"), a value its field accepts is kept, anything else is HIDDEN. Task flags keep only
    the fixed flag words. `models` is the closed list a model name with a slash must be on."""
    out: dict[str, Any] = {}
    checks = VALIDATORS[section]
    for name in FIELDS[section]:
        value = values.get(name) if isinstance(values, Mapping) else None
        check = checks[name]
        if value is None:
            out[name] = None
        elif not (check(value, models) if check is _is_model else check(value)):
            out[name] = HIDDEN
        elif name == "flags":
            out[name] = [v for v in value if isinstance(v, str) and v in TASK_FLAGS]
        else:
            out[name] = value
    return out


def _set_aside_by(stage_reason: object) -> str | None:
    """The Tier 0 rule that set the role aside, by name only, as the zip counts it: a shipped
    rule's id, "custom" for the person's own rule (its id can name an employer), else None."""
    text = stage_reason if isinstance(stage_reason, str) else ""
    if not text.startswith("blocker:"):
        return None
    head = text[len("blocker:"):].split(":", 1)[0].strip()
    return head if head in diagnostics.shipped_rule_ids() else diagnostics.CUSTOM_RULE


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _rows_of(member: object, key: str) -> list[dict[str, Any]]:
    """The dict rows under `key` of a builder's output; anything of another shape is dropped."""
    found = member.get(key) if isinstance(member, dict) else None
    return [r for r in _list(found) if isinstance(r, dict)]


def _error_code(stored: object) -> str | None:
    return shown_code(stored if isinstance(stored, str) else None)


def project(
    opp_id: int, rows: Mapping[str, Any], settings: Settings, scrub: diagnostics.Scrubber,
) -> dict[str, Any]:
    """The view: the builders' rows for `opp_id`, rebuilt field by field through FIELDS."""
    models = configured_models(settings, scrub)
    role = next((r for r in _rows_of(rows.get("roles"), "rows") if r.get("id") == opp_id), None)
    evaluations: list[dict[str, Any]] = []
    if role is not None:
        blockers = _list(rows.get("blockers"))
        # Present on every live read (builder_rows); rows taken from a finished zip have none.
        review_ok = rows.get("review_ok")
        for i, ev in enumerate(_list(role.get("evaluations"))):
            line = _pick("evaluation", ev, models)
            # The builder reads needs_review as bool(value): one stored as anything but 0 or 1
            # (the narrowing view passes it as NULL, read as "no") is hidden instead.
            if review_ok is not None and not (
                    isinstance(review_ok, list) and i < len(review_ok) and review_ok[i] is True):
                line["needs_review"] = HIDDEN
            checks = _list(blockers[i]) if i < len(blockers) else []
            line["blockers"] = [_pick("blocker", b) for b in checks]
            evaluations.append(line)
    tasks = [
        _pick("task", {**t, "code": _error_code(t.get("last_error"))})
        for t in _rows_of(rows.get("tasks"), "recent") if t.get("opportunity_id") == opp_id
    ]
    quarantine = []
    for q in _rows_of(rows.get("quarantine"), "rows"):
        if q.get("opportunity_id") != opp_id:
            continue
        kind, rest = split_stored(q.get("error") if isinstance(q.get("error"), str) else None)
        quarantine.append(
            _pick("quarantine", {**q, "kind": kind, "code": _error_code(rest)}, models))
    tiers = settings.llm.tiers

    def model(tier: str) -> str | None:
        cfg = tiers.get(tier)
        return scrub(cfg.model) if cfg is not None and cfg.model else None

    return {
        "header": _pick("header", {"version": kestrel.__version__, "role": opp_id}),
        "role": _pick("role", {
            "id": opp_id,
            "stage": role.get("stage") if role else None,
            "set_aside_by": _set_aside_by(role.get("stage_reason")) if role else None,
        }),
        "in_zip": role is not None,
        "evaluations": evaluations,
        "tasks": tasks,
        "quarantine": quarantine,
        "settings": _pick("settings", {
            "run_mode": settings.llm.mode,
            "confidential_mode": bool(settings.confidential_mode),
            "scoring_prompt": settings.scoring.evaluate_version,
            "tier1_model": model("tier1"), "tier2_model": model("tier2"),
            "tier3_model": model("tier3"),
        }, models),
    }


# ------------------------------------------------------------------------------- the text
def _word(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, list):
        return " ".join(value) if value else "none"
    return str(value)


def _line(section: str, values: Mapping[str, Any], skip: tuple[str, ...] = ()) -> str:
    return ", ".join(
        f"{LABELS[name]} {_word(values.get(name))}" for name in FIELDS[section]
        if name not in skip
    )


def copy_text(view: Mapping[str, Any]) -> str:
    """The plain lines the fold shows and Copy puts on the clipboard."""
    head = view["header"]
    lines = [f"Kestrel {head['version']}, role {head['role']}"]
    role = view["role"]
    lines.append(f"Role {role['id']}: {_line('role', role, skip=('id',))}"
                 + ("" if view["in_zip"] else ", not in the diagnostics file"))
    for i, ev in enumerate(view["evaluations"], 1):
        lines.append(f"Scoring pass {i}: {_line('evaluation', ev)}")
        for b in ev["blockers"]:
            lines.append(f"  Blocker check: {_line('blocker', b)}")
    if not view["evaluations"]:
        lines.append("Scoring passes: none")
    for t in view["tasks"]:
        lines.append(f"Task {t['id']}: {_line('task', t, skip=('id',))}")
    if not view["tasks"]:
        lines.append("Tasks: none")
    for q in view["quarantine"]:
        lines.append(f"Quarantine {q['id']}: {_line('quarantine', q, skip=('id',))}")
    if not view["quarantine"]:
        lines.append("Quarantine: none")
    lines.append(f"Settings now: {_line('settings', view['settings'])}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------- the entry
def build(
    opp_id: int, settings: Settings, redaction: Mapping[str, str] | None, conservative: bool,
) -> str | None:
    """The fold's text for `opp_id`, or None when there is no database or no such role, or when
    the read could not be made safely (the guard refused a read, a builder could not run, or a
    stored value broke one): the route then answers the plain not-found. Runs in a thread:
    plain sqlite3, never the app's engine (as the zip does)."""
    conn = diagnostics._connect()
    if conn is None:
        return None
    try:
        if not queries.support_role_exists(conn, opp_id):
            return None
        rows = builder_rows(conn, opp_id, settings, redaction, conservative)
        return copy_text(project(opp_id, rows, settings, rows["scrub"]))
    except ReadRefused as exc:
        log.warning("support_view_read_refused", tables=str(exc))
        return None
    except sqlite3.Error as exc:
        log.warning("support_view_unavailable", error_type=type(exc).__name__)
        return None
    except (TypeError, ValueError, AttributeError, KeyError, IndexError) as exc:
        # The last line (D-PRIV-955): a stored value no check foresaw stops the view, which
        # then answers the plain not-found, never a server error. Only the type is logged.
        log.warning("support_view_builder_failed", error_type=type(exc).__name__)
        return None
    finally:
        conn.close()


async def is_on() -> bool:
    """The Settings switch, read from the effective settings (setting rows applied)."""
    from kestrel.web.pages.about import _effective

    settings, _mapping, _conservative = await _effective()
    return bool(settings.ui.support_details)


async def fold_state(request: Request) -> dict[str, Any] | None:
    """What the Evaluation tab draws: None when the switch is off (no fold, no query), AWAY for a
    request from another device (the note, no rows, no request for them), else a fold whose
    lines load from the local-only route."""
    if not await is_on():
        return None
    if not request_is_local(request):
        return {"away": AWAY}
    return {"away": None}


async def text_for(opp_id: int) -> str | None:
    """The fold's lines for the route: None when the switch is off or there is no such role."""
    from kestrel.web.pages.about import _effective

    settings, mapping, conservative = await _effective()
    if not settings.ui.support_details:
        return None
    return await asyncio.to_thread(build, opp_id, settings, mapping, conservative)
