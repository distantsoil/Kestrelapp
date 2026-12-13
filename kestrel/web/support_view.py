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
from datetime import UTC, datetime, timedelta, timezone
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
VERSION = re.compile(r"\d{1,3}(?:\.\d{1,4}){1,3}(?:[.+-]?[a-z]{1,8}\d{0,4})?", re.ASCII)
# A stored ISO time (kestrel.db.base.utcnow_iso and the dates the importers write). Every pattern
# here matches ASCII only: \d would also take other scripts' digits (D-PRIV-959).
STAMP = re.compile(
    r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?(?:Z|[+-]\d\d:\d\d)?)?", re.ASCII)
# A registered error code's shape (STA-001); the code must also be in the registry.
CODE = re.compile(r"[A-Z]{3}-\d{3}", re.ASCII)
# A model name (D-PRIV-955, closed by D-PRIV-959). It shows only when it is on a closed list:
# a model this computer's settings name (configured_models) or one the app writes itself
# (app_models). No shape decides it: "vendor/model" and "folder/notes", or a local tag and an
# employer's name, look alike.
def app_models() -> frozenset[str]:
    """The model names the app itself writes: its derived tier models (kestrel-tier1 to 3), every
    base tag the shipped catalog names (resources/config/models.yml) and the bundled in-process
    embed model."""
    from kestrel.llm.inprocess_embed import BUNDLED
    from kestrel.llm.profiles import DERIVED_TIERS, derived_name, load_catalog

    catalog = load_catalog()
    names = {derived_name(tier) for tier in DERIVED_TIERS} | {BUNDLED.model_id}
    names |= set(catalog.model_sizes_gb)
    for profile in catalog.profiles.values():
        names |= set(profile.models.base_tags())
    return frozenset(names)


def _is_model(value: object, models: frozenset[str] = frozenset()) -> bool:
    if not isinstance(value, str) or len(value) > TEXT_LIMIT:
        return False
    if diagnostics.looks_like_secret(value):
        return False
    return value in models or value in app_models()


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


def _task_types() -> frozenset[str]:
    """Every task type the app writes (D-PRIV-958): the closed list the online-consent module
    keeps, which tests/test_online_task_types.py holds complete."""
    from kestrel.services.online_consent import LOCAL_TASK_TYPES, ONLINE_TASK_TYPES

    return frozenset(ONLINE_TASK_TYPES | LOCAL_TASK_TYPES)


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


# The strict pieces of a stored time (D-PRIV-959): date, then optionally a clock with seconds
# and a fraction of one to six digits, and an offset that is Z or +HH:MM / -HH:MM. The pieces
# are range-checked here and the instant is built with the datetime constructor: Python's own
# fromisoformat is not the judge (3.12 reads "+00:60" as +01:00, "+05:30:15" with seconds, and
# drops a seventh fraction digit).
_TIME = re.compile(
    r"(\d{4})-(\d\d)-(\d\d)"
    r"(?:[T ](\d\d):(\d\d)(?::(\d\d)(?:\.(\d{1,6}))?)?(?:(Z)|([+-])(\d\d):(\d\d))?)?",
    re.ASCII)


def instant(value: object) -> datetime | None:
    """A stored time as an instant: an aware UTC datetime with microseconds, or None when it is
    not a time (D-PRIV-959). The one parser for every run start, finish, read time, row stamp
    and shown time. A time with no offset is UTC, as the app reads its own stamps
    (runs_page._parse); the app writes them with kestrel.db.base.utcnow_iso, aware UTC with six
    fraction digits. An offset must be Z or +HH:MM / -HH:MM with HH 00 to 23 and MM 00 to 59; a
    fraction one to six digits; the date and clock real ones. Never compared as text."""
    if not _is_text(STAMP)(value):
        return None
    m = _TIME.fullmatch(str(value))
    if m is None:
        return None
    year, month, day, hour, minute, second, fraction, zulu, sign, off_h, off_m = m.groups()
    zone = UTC
    if sign is not None:
        if int(off_h) > 23 or int(off_m) > 59:
            return None
        shift = timedelta(hours=int(off_h), minutes=int(off_m))
        zone = timezone(shift if sign == "+" else -shift)
    try:
        return datetime(
            int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0),
            int((fraction or "").ljust(6, "0")), tzinfo=zone).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _is_stamp(value: object) -> bool:
    """A stored time the strict parser reads (instant)."""
    return instant(value) is not None


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def instant_us(value: object) -> int | None:
    """A stored time as whole microseconds since 1970 UTC, or None (the narrowing views' time
    filter, registered on the support connection as support_instant_us)."""
    at = instant(value)
    return None if at is None else (at - _EPOCH) // timedelta(microseconds=1)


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
        "id": _is_int, "type": _one_of(_task_types), "status": _one_of(_task_statuses),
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
        "scoring_prompt": _one_of(lambda: frozenset({"v3", "v4", "v5"})),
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


def _guard(refused: list[str], narrowed_tables: tuple[tuple[str, str], ...] | None = None,
           global_tables: Mapping[str, str] | None = None):
    narrowed = {table for table, _column in (narrowed_tables or queries.SUPPORT_NARROWED)}
    allowed = GLOBAL_TABLES if global_tables is None else global_tables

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
        if through_view or the_view_itself or table in allowed:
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
    *, table: str = "role",
) -> dict[str, Any]:
    """Only FIELDS[section] (RUN_FIELDS for the run view), each checked by its own VALIDATORS
    entry: None stays None (shown as "none"), a value its field accepts is kept, anything else is
    HIDDEN. Task flags keep only the fixed flag words. `models` is the closed list a model name
    with a slash must be on."""
    out: dict[str, Any] = {}
    fields, validators = (RUN_FIELDS, RUN_VALIDATORS) if table == "run" else (FIELDS, VALIDATORS)
    checks = validators[section]
    for name in fields[section]:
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


# ================================================================ the run drawer (#214 slice 2)
# Details for support on a run (D-PRIV-957): the same view in the run drawer. The run row comes
# from the zip's `recent_runs`, and the run's tasks and quarantine rows from `task_rows` and
# `quarantine_rows`, on a private connection whose TEMP views (queries.support_narrow_run) narrow
# `run` to this run and `task` and `quarantine` to the run's time window, under the same read
# guard. Nothing stores which run a task belongs to, so tasks are matched by time and the lines
# say so in NOTE.
NOTE = "Tasks are matched to this run by time, not by a stored link."

RUN_FIELDS: dict[str, tuple[str, ...]] = {
    "header": ("version", "run"),
    "run": ("id", "name", "status", "mode", "started_at", "finished_at"),
    "counts": ("embed_completed", "embed_errors", "tier1_completed", "tier1_errors",
               "tier2_completed", "tier2_errors"),
    "task_count": ("type", "status", "count"),
    "task": ("id", "role", "type", "status", "attempts", "flags", "updated_at", "code"),
    "quarantine": ("id", "role", "tier", "model", "attempts", "created_at", "kind", "code"),
    "settings": FIELDS["settings"],
}

RUN_LABELS: dict[str, str] = {
    **LABELS, "name": "name", "mode": "mode", "started_at": "started",
    "finished_at": "finished", "role": "role", "count": "count",
    "embed_completed": "embed completed", "embed_errors": "embed errors",
    "tier1_completed": "tier 1 completed", "tier1_errors": "tier 1 errors",
    "tier2_completed": "tier 2 completed", "tier2_errors": "tier 2 errors",
}


def _run_names() -> frozenset[str]:
    """The names the app records its runs under: the desktop loop's and the command line's."""
    from kestrel.pipeline.runlog import APP_RUN_NAME

    return frozenset({APP_RUN_NAME, "pipeline"})


def _run_statuses() -> frozenset[str]:
    from kestrel.db.enums import RUN_STATUS

    return frozenset(RUN_STATUS)


_RUN_MODES = frozenset({"local", "hosted", "both"})


def _is_count(value: object) -> bool:
    return _is_int(value, 10**9)


RUN_VALIDATORS: dict[str, dict[str, Any]] = {
    "header": {"version": _is_text(VERSION), "run": _is_int},
    "run": {
        "id": _is_int, "name": _one_of(_run_names), "status": _one_of(_run_statuses),
        "mode": _one_of(lambda: _RUN_MODES), "started_at": _is_stamp, "finished_at": _is_stamp,
    },
    "counts": {name: _is_count for name in RUN_FIELDS["counts"]},
    "task_count": {"type": _one_of(_task_types), "status": _one_of(_task_statuses),
                   "count": _is_count},
    "task": {**VALIDATORS["task"], "role": _is_int},
    "quarantine": {**VALIDATORS["quarantine"], "role": _is_int},
    "settings": VALIDATORS["settings"],
}
# A run view reads no table whole: every table its builders read is narrowed.
RUN_GLOBAL_TABLES: dict[str, str] = {}


MAX_ID = 2**63 - 1  # SQLite's largest INTEGER
_ID = re.compile(r"[1-9][0-9]{0,18}", re.ASCII)


def parse_id(raw: object) -> int | None:
    """An id from the address: a whole number from 1 to MAX_ID written plainly, else None (the
    route then answers the plain not-found, before any query; D-PRIV-959)."""
    if not isinstance(raw, str) or _ID.fullmatch(raw) is None:
        return None
    value = int(raw)
    return value if value <= MAX_ID else None


def _now() -> str:
    """The time of the read (the clock this module reads; tests patch this alias)."""
    from kestrel.db.base import utcnow_iso

    return utcnow_iso()


Window = tuple[datetime, datetime, datetime | None]


def run_window(conn: sqlite3.Connection, run_id: int) -> Window | None:
    """The run's window (D-PRIV-959): (start, last, next), instants. A task or quarantine row
    belongs to the run when start <= its time < next (when there is a next run) and its time <=
    last, every time compared as an instant (`instant`).

    The one rule: a run's rows are shown only when this run and the runs next to it (the run
    before and the run after it by id) all have valid, past, strictly increasing starts that
    agree with their ids, and no other run's start goes against the ids. Otherwise which run a
    row belongs to cannot be told, and this returns None: no row is matched and the lines say
    "hidden". A start is valid when it is an instant no later than the read (`_now`).

    `last` is the earliest of the run's finish (when that is an instant at or after its start)
    and the read; `next` is the next run's start, which the rule makes a past instant. So no
    window is open-ended and none reaches past the read or into the next run."""
    now = instant(_now())
    if now is None:
        return None

    def start_of(value: object) -> datetime | None:
        at = instant(value)
        return at if at is not None and at <= now else None

    raw = queries.support_run_window(conn, run_id)
    if raw is None:
        return None
    stored_start, stored_finish, before, after = raw
    started = start_of(stored_start)
    if started is None:
        return None
    if before is not None:
        prev = start_of(before[0])
        if prev is None or not prev < started:
            return None  # the run before it: not a valid past start, or not strictly earlier
    nxt = None
    if after is not None:
        nxt = start_of(after[0])
        if nxt is None or not nxt > started:
            return None  # the run after it: not a valid past start, or not strictly later
    for other_id, other_start in queries.support_run_starts(conn):
        other = start_of(other_start)
        if other is None or other_id == run_id:
            continue
        if (other_id > run_id and other <= started) or (other_id < run_id and other >= started):
            return None  # another run's start goes against the ids (a clock set back)
    finished = instant(stored_finish)
    last = finished if finished is not None and finished >= started else now
    return started, min(last, now), nxt


def window_us(window: Window | None) -> tuple[int, int, int | None] | None:
    """The window in whole microseconds since 1970 UTC, as the narrowing views compare it."""
    if window is None:
        return None
    start, last, nxt = window

    def us(at: datetime) -> int:
        return (at - _EPOCH) // timedelta(microseconds=1)

    return us(start), us(last), (None if nxt is None else us(nxt))


def run_builder_rows(
    conn: sqlite3.Connection, run_id: int, settings: Settings,
    redaction: Mapping[str, str] | None, conservative: bool,
) -> dict[str, Any]:
    """The zip's own rows for one run's window, as the zip builds them (see NOTE above)."""
    secrets = diagnostics.saved_secret_values()
    key_scrub = diagnostics.make_scrubber(redaction, secrets)
    scrub = diagnostics.make_scrubber(
        redaction, secrets, addresses=diagnostics._backend_addresses(settings),
    )
    window = run_window(conn, run_id)
    # The time filter runs inside the narrowing views (D-PRIV-959): they call the strict parser
    # on each row's stamp, so no query reads a task or quarantine row outside them.
    queries.support_register_instant(conn, instant_us)
    try:
        queries.support_narrow_run(conn, run_id, window_us(window))
    except ValueError:
        # A bound the view refuses (never expected): the run says hidden, never a not-found.
        window = None
        queries.support_narrow_run(conn, run_id, None)
    refused: list[str] = []
    conn.set_authorizer(_guard(refused, queries.SUPPORT_RUN_NARROWED, RUN_GLOBAL_TABLES))
    try:
        built = {
            "runs": diagnostics.recent_runs(conn),
            "tasks": diagnostics.task_rows(conn, scrub, conservative=conservative),
            "quarantine": diagnostics.quarantine_rows(conn, scrub, conservative=conservative),
        }
    finally:
        conn.set_authorizer(None)
    if refused:
        raise ReadRefused(", ".join(sorted(set(refused))))
    if any(_unavailable(value) for value in built.values()):
        raise ReadRefused("a builder's query could not run on the narrowed tables")
    out: dict[str, Any] = {
        name: diagnostics._scrub_values(value, scrub, key_scrub) for name, value in built.items()
    }
    out["scrub"] = scrub
    out["window_ok"] = window is not None
    return out


def _run_counts(stored: object) -> dict[str, Any]:
    counts = stored if isinstance(stored, dict) else {}
    out: dict[str, Any] = {}
    for tier in ("embed", "tier1", "tier2"):
        entry = counts.get(tier)
        entry = entry if isinstance(entry, dict) else {}
        out[f"{tier}_completed"] = entry.get("completed")
        out[f"{tier}_errors"] = entry.get("errors")
    return out


def _task_counts(member: object) -> list[dict[str, Any]]:
    """task_rows' counts by "type/status", one line each, every part checked by its field."""
    found = member.get("by_type_and_status") if isinstance(member, dict) else None
    merged: dict[tuple[str, str], int | str] = {}
    for key, n in (found.items() if isinstance(found, dict) else ()):
        kind, _sep, status = str(key).rpartition("/")
        shown = _pick("task_count", {"type": kind, "status": status, "count": n}, table="run")
        # A type or status not on its list is added under "hidden", never shown by its name.
        words = (str(shown["type"]), str(shown["status"]))
        before, count = merged.get(words, 0), shown["count"]
        merged[words] = (before + count if isinstance(before, int) and isinstance(count, int)
                         else HIDDEN)
    return [{"type": k, "status": st, "count": n} for (k, st), n in merged.items()]


def project_run(
    run_id: int, rows: Mapping[str, Any], settings: Settings, scrub: diagnostics.Scrubber,
) -> dict[str, Any]:
    """The run view: the builders' rows for `run_id`, rebuilt field by field through RUN_FIELDS."""
    models = configured_models(settings, scrub)
    run = next((r for r in _list(rows.get("runs"))
                if isinstance(r, dict) and r.get("id") == run_id), None)
    tasks = [
        _pick("task", {**t, "role": t.get("opportunity_id"),
                       "code": _error_code(t.get("last_error"))}, table="run")
        for t in _rows_of(rows.get("tasks"), "recent")
    ]
    quarantine = []
    for q in _rows_of(rows.get("quarantine"), "rows"):
        kind, rest = split_stored(q.get("error") if isinstance(q.get("error"), str) else None)
        quarantine.append(_pick("quarantine", {
            **q, "role": q.get("opportunity_id"), "kind": kind, "code": _error_code(rest),
        }, models, table="run"))
    tiers = settings.llm.tiers

    def model(tier: str) -> str | None:
        cfg = tiers.get(tier)
        return scrub(cfg.model) if cfg is not None and cfg.model else None

    return {
        "header": _pick("header", {"version": kestrel.__version__, "run": run_id}, table="run"),
        "run": _pick("run", {**(run or {}), "id": run_id}, table="run"),
        "counts": _pick("counts", _run_counts(run.get("counts") if run else None), table="run"),
        "window_ok": rows.get("window_ok") is True,
        "task_counts": _task_counts(rows.get("tasks")),
        "tasks": tasks,
        "quarantine": quarantine,
        "settings": _pick("settings", {
            "run_mode": settings.llm.mode,
            "confidential_mode": bool(settings.confidential_mode),
            "scoring_prompt": settings.scoring.evaluate_version,
            "tier1_model": model("tier1"), "tier2_model": model("tier2"),
            "tier3_model": model("tier3"),
        }, models, table="run"),
    }


def _run_line(section: str, values: Mapping[str, Any], skip: tuple[str, ...] = ()) -> str:
    return ", ".join(
        f"{RUN_LABELS[name]} {_word(values.get(name))}" for name in RUN_FIELDS[section]
        if name not in skip
    )


def run_copy_text(view: Mapping[str, Any]) -> str:
    """The plain lines the run's fold shows and Copy puts on the clipboard."""
    head = view["header"]
    lines = [f"Kestrel {head['version']}, run {head['run']}"]
    run = view["run"]
    lines.append(f"Run {run['id']}: {_run_line('run', run, skip=('id',))}")
    lines.append(f"Counts: {_run_line('counts', view['counts'])}")
    lines.append(NOTE)
    if not view["window_ok"]:
        # The run's own start is not a time: no window, so nothing is matched (D-PRIV-958).
        lines.append(f"Tasks: {HIDDEN}")
        lines.append(f"Quarantine: {HIDDEN}")
        lines.append(f"Settings now: {_run_line('settings', view['settings'])}")
        return "\n".join(lines)
    for c in view["task_counts"]:
        lines.append(f"Task count: {_run_line('task_count', c)}")
    for t in view["tasks"]:
        lines.append(f"Task {t['id']}: {_run_line('task', t, skip=('id',))}")
    if not view["tasks"]:
        lines.append("Tasks: none")
    for q in view["quarantine"]:
        lines.append(f"Quarantine {q['id']}: {_run_line('quarantine', q, skip=('id',))}")
    if not view["quarantine"]:
        lines.append("Quarantine: none")
    lines.append(f"Settings now: {_run_line('settings', view['settings'])}")
    return "\n".join(lines)


def build_run(
    run_id: int, settings: Settings, redaction: Mapping[str, str] | None, conservative: bool,
) -> str | None:
    """The run fold's text, or None when there is no database or no such run, or when the read
    could not be made safely (as build)."""
    conn = diagnostics._connect()
    if conn is None:
        return None
    try:
        # One read transaction: the window and the rows come from one snapshot, so a run or a
        # row another writer adds meanwhile cannot make them disagree (D-PRIV-959).
        queries.support_begin_read(conn)
        if not queries.support_run_exists(conn, run_id):
            return None
        rows = run_builder_rows(conn, run_id, settings, redaction, conservative)
        return run_copy_text(project_run(run_id, rows, settings, rows["scrub"]))
    except ReadRefused as exc:
        log.warning("support_view_read_refused", tables=str(exc))
        return None
    except sqlite3.Error as exc:
        log.warning("support_view_unavailable", error_type=type(exc).__name__)
        return None
    except (TypeError, ValueError, AttributeError, KeyError, IndexError) as exc:
        log.warning("support_view_builder_failed", error_type=type(exc).__name__)
        return None
    finally:
        conn.close()


async def run_text_for(run_id: int) -> str | None:
    """The run fold's lines for the route: None when the switch is off or there is no such run."""
    from kestrel.web.pages.about import _effective

    settings, mapping, conservative = await _effective()
    if not settings.ui.support_details:
        return None
    return await asyncio.to_thread(build_run, run_id, settings, mapping, conservative)
