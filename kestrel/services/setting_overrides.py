"""The setting-table layer of the config precedence chain (SPEC.md 4.6, highest priority). Reads
the `setting` rows into a nested override dict and hands it to config.load_settings, so a UI change
takes effect on the next request/task lease with no restart.

Bootstrap ordering: path and logging keys must resolve BEFORE the database exists, so those keys
never live in the setting table (config.load_settings' db_overrides is for non-bootstrap keys)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from functools import cache
from typing import Any

import structlog
from pydantic import TypeAdapter, ValidationError
from pydantic_settings import InitSettingsSource
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel import config as config_mod
from kestrel import paths
from kestrel.db.models import Setting
from kestrel.services.install_id import KEY as INSTALL_ID_KEY
from kestrel.services.updater import STATE_KEY as UPDATE_STATE_KEY

log = structlog.get_logger()

# Keys that must never be overridden from the DB (chicken-and-egg with paths/logging).
BOOTSTRAP_KEYS = frozenset({"log_level"})

# A one-shot request from "Run now" (POST /api/run/now, the Runs page form): the serve loop reads
# it at the start of its next cycle, deletes it, and runs that cycle in the named mode. It is a
# row, not an in-memory flag, so it survives a restart between the click and the cycle (hard
# rule 5) and so the CLI and the app see the same queue. Never part of the config layer.
PENDING_RUN_MODE_KEY = "pending_run_mode"
# The embed model the corpus was last swept for (pipeline/embed.py enqueue_stale_embeddings): the
# sweep runs once per model change, not once per worker cycle. State, not configuration.
EMBED_SWEPT_MODEL_KEY = "embed_swept_model"
# Which hosted model each tier got from Connect, and which the operator overrode on the Models
# page (services/hosted_models.py). State about the llm.hosted_tiers rows, not configuration.
HOSTED_MODEL_DEFAULTS_KEY = "hosted_model_defaults"
HOSTED_MODEL_OVERRIDES_KEY = "hosted_model_overrides"
# The update checker's state (etag, last answer, skipped version; services/updater.py STATE_KEY).
# State, not configuration: it must never be read back as a Settings override.
# Why MCP was switched off after a start that failed (#130, D-MCP-4); shown on the Settings card.
MCP_TURNED_OFF_KEY = "mcp_turned_off_notice"
TRANSIENT_KEYS = frozenset({
    MCP_TURNED_OFF_KEY, PENDING_RUN_MODE_KEY, EMBED_SWEPT_MODEL_KEY, HOSTED_MODEL_DEFAULTS_KEY,
    HOSTED_MODEL_OVERRIDES_KEY, UPDATE_STATE_KEY,
})


# Setting rows that hold content or UI state, not configuration: interview prep notes (up to 20k
# characters each, one row per role), the last story build, dismissed asks.
# Kept out of the config layer so a polled page (the status rail, Today's progress panel) does
# not read every note on every poll. Excluded in SQL, so the values are never even fetched.
# `tier0_override.` is Score this role anyway (kestrel.services.tier0_override, D-UI-74),
# `run_model.pending.` a run's one-run model waiting for Tier 0 (kestrel.services.run_model,
# D-UI-72), `retry_removed.` a role taken off Needs another try (kestrel.services.retry_removal,
# D-UI-104), `retry_group_dismissed.` a Needs another try group banner closed (D-UI-550),
# `saved_role.` a role kept with Save for later (kestrel.services.saved_roles, D-UI-96),
# `liveness_wait.` a check of whether a job is still open that failed
# (kestrel.intelligence.liveness, D-INTEL-39871),
# `undo.pursuit.` an Applications Undo snapshot (kestrel.services.pursuit_undo),
# `undo.correction.` a role page correction's Undo (kestrel.web.pages.role_corrections), and
# `sources.title_variants_removed` the search variants taken out (D-TTL-2).
NON_CONFIG_PREFIXES: tuple[str, ...] = (
    "prep_notes.", "tier0_override.", "run_model.pending.", "tier0_recheck.", "retry_removed.",
    "retry_group_dismissed.",
    "saved_role.",
    "liveness_wait.",
    "undo.pursuit.", "undo.applied.", "undo.correction.",
    "applied.copy.",  # the import's copy with Kestrel IDs: the person's whole file, kept a day
    "tier0_pay_share.",  # one row mapping every kept role to its stored pre_score (D-SCORE-920)
)
STATE_KEYS = frozenset({
    "stories.last_build", "ui.asks_dismissed",
    # Retired (D-UI-146): the page guide strips are gone, but old installs may still hold this row.
    # It stays listed so it is tolerated as state and never read as configuration.
    "ui.guides_dismissed",
    # What the user last chose on the page itself (the announcement they closed, the board's
    # date range and column cap), never configuration.
    "ui.announcements_dismissed", "ui.board_range", "ui.board_cap", "ui.show_balance",
    "titles.last_run",
    # Stamps and choices the app keeps for itself, never configuration (review finding 15):
    # run_schedule.LAST_AT_KEY, run_summary.RESUMED_KEY, generated.SEC_TITLES_KEY.
    "scheduler.last_scheduled_at", "worker.resumed_at", "worker.stop_request",
    "sources.sec_use_titles", "sources.title_variants_removed",
    # The install ID (D-INST-1): never fetched into the config layer. Spelled only by its module.
    INSTALL_ID_KEY,
})
# Sections where configuration and state rows share a prefix: only the section's own fields are
# configuration (`ui.scheme`, `stories.merge_threshold`); anything else under them is state.
_MIXED_SECTIONS = ("ui", "stories")


def config_rows_select():
    """SELECT key, value over the setting rows that can be configuration. Shared by
    db_override_dict and the doctor's sync copy (kestrel.doctor._db_overrides_sync), so both
    read exactly the same rows."""
    stmt = select(Setting.key, Setting.value).where(
        Setting.key.not_in(sorted(STATE_KEYS | TRANSIENT_KEYS))
    )
    for prefix in NON_CONFIG_PREFIXES:
        stmt = stmt.where(Setting.key.not_like(prefix + "%"))
    return stmt


def is_config_key(key: str) -> bool:
    """Whether a setting row is part of the config layer: not a bootstrap key, not transient or
    state, and naming a Settings field (a row for anything else would be ignored by Settings
    anyway, so dropping it here changes nothing but the read)."""
    if key in TRANSIENT_KEYS or key in STATE_KEYS:
        return False
    if any(key.startswith(p) for p in NON_CONFIG_PREFIXES):
        return False
    parts = key.split(".")
    top = parts[0]
    if top in BOOTSTRAP_KEYS:
        return False
    fields = config_mod.Settings.model_fields
    if top not in fields:
        return False
    if top in _MIXED_SECTIONS and len(parts) > 1:
        section = fields[top].annotation
        sub = getattr(section, "model_fields", None)
        if sub is not None and parts[1] not in sub:
            return False
    return True


def overrides_from_rows(rows) -> dict[str, Any]:
    """The nested override dict from (key, value) rows, config keys only, plus the run card's
    own rows under config.RUN_CARD_OVERRIDE (always present, empty when neither row exists), so
    every Settings built from the setting table knows what the card says (D-PRIV-798)."""
    rows = list(rows)
    nested = nest_overrides({k: v for k, v in rows if is_config_key(k)})
    nested[config_mod.RUN_CARD_OVERRIDE] = {
        k: v for k, v in rows if k in config_mod.RUN_CARD_KEYS
    }
    return nested


def nest_overrides(flat: dict[str, Any]) -> dict[str, Any]:
    """Turn {"thresholds.apply": 4.5, "mcp.port": 9000} into a nested dict for Settings(**...)."""
    nested: dict[str, Any] = {}
    for key, value in flat.items():
        parts = key.split(".")
        cursor = nested
        for part in parts[:-1]:
            # A copy, so nesting never writes into a row's own value; and a value standing where a
            # section belongs gives way to the row inside that section.
            inside = cursor.get(part)
            cursor[part] = dict(inside) if isinstance(inside, dict) else {}
            cursor = cursor[part]
        cursor[parts[-1]] = value
    return nested


# ------------------------------------------------------------------ settings from outside
# What a restore keeps is rebuilt from the settings schema value by value (D-SEC-20, D-DATA-37401):
# each value is judged on its own, so a bad one costs only itself.
# Far past anything Kestrel writes: a value deeper or larger than this is refused, not walked.
MAX_DEPTH = 40
MAX_VALUES = 200_000

# A place in a settings tree: the keys that lead to it.
SettingPath = tuple[Any, ...]


def plain_copy(value: Any) -> Any:
    """VALUE rebuilt from new mappings and lists, sharing nothing with it (a YAML file can name one
    mapping twice). ValueError when it is nested too deep or holds too much."""
    left = MAX_VALUES

    def copy(node: Any, depth: int) -> Any:
        nonlocal left
        left -= 1
        if depth > MAX_DEPTH or left < 0:
            raise ValueError("nested too deep or too large for a setting")
        if isinstance(node, dict):
            return {k: copy(v, depth + 1) for k, v in node.items()}
        if isinstance(node, list):
            return [copy(v, depth + 1) for v in node]
        return node

    return copy(value, 0)


def text_keys(value: Any, path: str = "") -> tuple[Any, list[str]]:
    """VALUE without the mapping entries whose key is not text (YAML reads `7:`, `on:` and a date as
    other things, and no setting has such a name), at any depth, and where each one was."""
    dropped: list[str] = []
    if isinstance(value, list):
        inside = [text_keys(v, path) for v in value]
        return [v for v, _ in inside], [d for _, found in inside for d in found]
    if not isinstance(value, dict):
        return value, dropped
    out: dict[str, Any] = {}
    for k, v in value.items():
        at = f"{path}.{k}" if path else str(k)
        if isinstance(k, str):
            out[k], found = text_keys(v, at)
            dropped += found
        else:
            dropped.append(at)
    return out, dropped


def _within(tree: Any, loc: SettingPath) -> tuple[SettingPath, bool]:
    """The part of a validation error's LOC that leads to a value in TREE (a list is one value),
    and whether it does: False when LOC names a key TREE does not have."""
    path: list[Any] = []
    for part in loc:
        if part == "[key]" or not isinstance(tree, dict):
            break
        if part not in tree:
            return tuple(path), False
        path.append(part)
        tree = tree[part]
    return tuple(path), True


def without(tree: dict, path: SettingPath) -> dict:
    """TREE as a new mapping with no value at PATH; a section that leaves empty goes with it."""
    first, *rest = path
    out = dict(tree)
    if rest:
        inside = without(out[first], tuple(rest))
        if inside:
            out[first] = inside
            return out
    del out[first]
    return out


@cache
def _schema(section: str) -> TypeAdapter:
    return TypeAdapter(config_mod.Settings.model_fields[section].annotation)


def _errors(section: str, value: Any) -> list[tuple[str, SettingPath]]:
    """What the settings schema says is wrong with VALUE as SECTION: (kind, place in VALUE)."""
    try:
        _schema(section).validate_python(value)
    except ValidationError as exc:
        return [(e["type"], e["loc"]) for e in exc.errors(
            include_url=False, include_context=False, include_input=False)]
    except Exception as exc:  # noqa: BLE001 - outside text: what the schema chokes on is refused
        log.warning("setting_not_judged", section=section, error_type=type(exc).__name__)
        return [("unusable", ())]
    return []


def _outermost(paths: Iterable[SettingPath]) -> set[SettingPath]:
    found = set(paths)
    return {p for p in found if not any(p[:i] in found for i in range(len(p)))}


def sound_values(
    values: dict[str, Any], *, skip: Callable[[str], bool] = lambda key: False,
    is_setting: Callable[[str], bool] = is_config_key,
) -> tuple[dict[str, Any], list[str]]:
    """VALUES (setting rows, or the sections of a settings file) without what the settings schema
    does not accept, and the dotted name of each value left out. Each key is judged alone, and
    inside a section only the bad values go. A field an entry needs and lacks is not judged here
    (another row or the file may hold it: `complete_rows`, `complete_file`). Keys that are not
    settings, and those SKIP names, are returned as they are."""
    kept: dict[str, Any] = {}
    refused: list[str] = []
    for key, value in values.items():
        if skip(key) or not is_setting(key):
            kept[key] = value
            continue
        section, *above = key.split(".")
        depth = len(above)
        tree = value
        for part in reversed(above):
            tree = {part: tree}
        try:
            tree = plain_copy(tree)
        except ValueError:
            refused.append(key)
            continue
        while bad := _outermost(
            _within(tree, loc)[0] for kind, loc in _errors(section, tree) if kind != "missing"
        ):
            if any(len(path) <= depth for path in bad):
                refused.append(key)
                break
            for path in bad:
                tree = without(tree, path)
                refused.append(".".join(map(str, (section, *path))))
            if not tree:  # nothing of the row is left
                break
        else:
            for part in above:
                tree = tree[part]
            kept[key] = tree
    return kept, refused


# A model step names its server and its model together: one of the two is no setting on its own.
STEP_SECTIONS = ("tiers", "hosted_tiers")
STEP_PAIR = ("backend", "model")


def _steps_in(name: str) -> str | None:
    """The model step a dotted NAME is or lies in (`llm.tiers.tier1`), if any."""
    parts = name.split(".")
    if len(parts) > 2 and parts[0] == "llm" and parts[1] in STEP_SECTIONS:
        return ".".join(parts[:3])
    return None


def broken_steps(refused: Iterable[str], rows: dict[str, Any], *, in_file: bool) -> set[str]:
    """The model steps whose server or model is among the REFUSED values and is not in ROWS either
    (the same side's setting rows). The other half would be paired with one from somewhere else, a
    local model with an online server, so such a step goes whole (D-DATA-37406). A refused section
    counts in the settings file, which is all there is under the rows; between rows it does not."""
    names = {n for n in refused if in_file or (
        _steps_in(n) and n.count(".") > 2 and n.split(".")[3] in STEP_PAIR)}
    layer = nest_overrides({k: v for k, v in rows.items() if is_config_key(k)})
    steps = {s for n in names if (s := _steps_in(n))}
    for section in STEP_SECTIONS:
        inside = _at(layer, ("llm", section))
        steps |= {f"llm.{section}.{name}" for name in inside} if isinstance(inside, dict) else set()
    return {
        step for step in steps for half in STEP_PAIR
        if any(f"{step}.{half}.".startswith(n + ".") or n.startswith(f"{step}.{half}.")
               for n in names)
        and _at(layer, (*step.split("."), half)) is None
    }


def drop_steps(values: dict[str, Any], steps: Iterable[str]) -> dict[str, Any]:
    """VALUES (setting rows, or the sections of a settings file) with nothing of STEPS."""
    out: dict[str, Any] = {}
    for key, value in values.items():
        given = value
        for step in steps:
            if f"{key}.".startswith(step + "."):
                break
            if step.startswith(key + ".") and isinstance(value, dict):
                inside = tuple(step[len(key) + 1:].split("."))
                if _at(value, inside) is not None:
                    value = without(value, inside)
        else:
            if value or not given:
                out[key] = value
    return out


def _count(value: Any) -> int:
    """How many values VALUE holds; an empty section counts as one."""
    if isinstance(value, dict) and value:
        return sum(_count(v) for v in value.values())
    return 1


def _load_errors(rows: dict[str, Any], tree: dict[str, Any]) -> list[tuple[str, SettingPath]]:
    """What stops the settings from loading with ROWS over the settings file TREE, through the
    same sources in the same order as `config.load_settings`, the environment included."""

    class Judged(config_mod.Settings):
        @classmethod
        def settings_customise_sources(
            cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings,
        ):
            return (init_settings, env_settings, dotenv_settings,
                    InitSettingsSource(settings_cls, with_shipped_backends(tree)),
                    file_secret_settings)

    layer = overrides_from_rows(rows.items())
    layer.pop(config_mod.RUN_CARD_OVERRIDE, None)
    try:
        Judged(**layer)
    except ValidationError as exc:
        return [(e["type"], e["loc"]) for e in exc.errors(
            include_url=False, include_context=False, include_input=False)]
    except ValueError:  # the environment itself cannot be read: no row is the cause
        return []
    return []


def complete_rows(
    rows: dict[str, Any], tree: dict[str, Any]
) -> tuple[dict[str, Any], int]:
    """ROWS without the ones the settings file TREE leaves incomplete (a model step with no model
    named in either), and how many values that left out. Only a row that is part of what fails is
    ever dropped; when the environment is the cause, none is."""
    left_out = 0
    while errors := _load_errors(rows, tree):
        layer = nest_overrides({k: v for k, v in rows.items() if is_config_key(k)})
        bad: set[SettingPath] = set()
        for kind, loc in errors:
            path, found = _within(layer, loc[:-1] if kind == "missing" else loc)
            if path and found:
                bad.add(path)
        kept: dict[str, Any] = {}
        before = left_out
        for key, value in rows.items():
            parts = tuple(key.split("."))
            if is_config_key(key):
                if any(parts[:i] in bad for i in range(1, len(parts) + 1)):
                    left_out += _count(value)
                    continue
                if isinstance(value, dict):
                    for path in _outermost(p for p in bad if p[:len(parts)] == parts):
                        inside, found = _within(value, path[len(parts):])
                        if inside and found:
                            left_out += _count(_at(value, inside))
                            value = without(value, inside)
                    if not value and rows[key]:
                        continue
            kept[key] = value
        if left_out == before:
            break
        rows = kept
    return rows, left_out


def _at(tree: Any, path: SettingPath) -> Any:
    """The value at PATH in TREE, or None."""
    for part in path:
        if not isinstance(tree, dict) or part not in tree:
            return None
        tree = tree[part]
    return tree


def _shipped() -> dict[str, Any]:
    import yaml

    text = (paths.packaged_config() / "settings.yml").read_text(encoding="utf-8")
    return yaml.safe_load(text)


def with_shipped_backends(tree: dict[str, Any]) -> dict[str, Any]:
    """TREE with the shipped model servers it does not name, as `config` adds them to a file."""
    llm = tree.get("llm") or {}
    if not isinstance(llm, dict) or not isinstance(llm.get("backends") or {}, dict):
        return tree
    backends = {**_shipped()["llm"]["backends"], **(llm.get("backends") or {})}
    return {**tree, "llm": {**llm, "backends": backends}}


def complete_file(
    tree: dict[str, Any], broken: Iterable[str] = ()
) -> tuple[dict[str, Any], int]:
    """The settings file TREE made to load on its own, so a row removed later never uncovers a
    broken one: a field an entry needs comes from the shipped file, and an entry the shipped file
    does not have goes. A BROKEN model step nobody else had is the shipped one. Returns it with how
    many values that left out."""
    left_out = 0
    for step in broken:
        path = tuple(step.split("."))
        shipped_step = _at(_shipped(), path)
        if shipped_step is not None and _at(tree, path) is None:
            tree = _with(tree, path, shipped_step)
    while missing := _outermost(
        loc for kind, loc in _errors("llm", with_shipped_backends(tree).get("llm", {}))
        if kind == "missing"
    ):
        shipped = _shipped()["llm"]
        for path in missing:
            llm = tree.get("llm") or {}
            found = _at(shipped, path)
            if found is not None:
                tree = {**tree, "llm": _with(llm, path, found)}
            else:
                left_out += _count(_at(llm, path[:-1]))
                tree = without(tree, ("llm", *path[:-1]))
    return tree, left_out


def _with(tree: dict[str, Any], path: SettingPath, value: Any) -> dict[str, Any]:
    """TREE as a new mapping with VALUE at PATH."""
    first, *rest = path
    if rest:
        value = _with(tree.get(first) or {}, tuple(rest), value)
    return {**tree, first: value}


async def db_override_dict(session: AsyncSession) -> dict[str, Any]:
    rows = (await session.execute(config_rows_select())).all()
    return overrides_from_rows(rows)


async def load_settings_with_db(
    session: AsyncSession, *, mode: str | None = None
) -> config_mod.Settings:
    """Full precedence: setting-table row > env > YAML > default. `mode` ("local" or "hosted")
    overrides the stored `llm.mode` for the returned object; an explicit "hosted" that cannot run
    raises config.HostedModeError with the reason."""
    settings = config_mod.load_settings(db_overrides=await db_override_dict(session), mode=mode)
    # The fit words' Your call lines follow the operator's thresholds (round 14 review).
    from kestrel.web.fit import set_lines

    set_lines(settings.thresholds.consider, settings.thresholds.apply)
    return settings


# Said when the settings changed between the check and the queueing (D-SEC-4): a fixed sentence,
# because an exception raised in that window is not shown.
HOSTED_CHANGED = (
    "online models can no longer run because the settings changed; check Settings > This "
    "computer and the Models page and try again"
)


async def hosted_run_problem(session: AsyncSession, mode: str) -> str | None:
    """Why a run in `mode` cannot go online, as a sentence for the operator, or None when it can
    (and for "local", which has nothing to check). It reads the settings and returns the same
    reason `HostedModeError` would carry, so a route can say it without catching an exception and
    printing its text (D-SEC-4)."""
    if mode not in ("hosted", "both"):
        return None
    return config_mod.hosted_mode_problem(await load_settings_with_db(session))


# On a queued run request: the person named no mode (Run now on the stored choice), so the run
# follows the stored choice and picks up online models turned on mid-run (#240). Absent means the
# mode was named (This run only) or the row predates the mark: the run stays as asked.
FOLLOWS_STORED_KEY = "follows_stored"


async def queue_run_mode(
    session: AsyncSession, mode: str, *, online_approval: object = None, explicit: bool = True,
) -> None:
    """Record that the next worker cycle must run in `mode`. Validates the name and, for
    "hosted", that hosted mode can actually run (HostedModeError otherwise); nothing is queued
    that the loop would have to refuse. The caller commits.

    `explicit` False: the person named no mode (Run now on the stored choice), recorded as
    FOLLOWS_STORED_KEY; the default is a named one-run choice, which never follows the stored
    choice mid-run (#240, Codex round 1).

    Written as one upsert, not load-then-set: the serve loop's take_run_mode can delete the row
    between a load here and the flush, and an UPDATE of a vanished row is a StaleDataError at
    commit (a 500 from the Run now routes). ON CONFLICT lands the new value either way."""
    if mode not in config_mod.RUN_CHOICES:
        known = ", ".join(config_mod.RUN_CHOICES)
        raise ValueError(f"unknown run mode {mode!r}; expected one of {known}")
    problem = await hosted_run_problem(session, mode)
    if problem is not None:
        raise config_mod.HostedModeError(problem)
    value: object = mode
    if online_approval is not None or not explicit:
        record: dict[str, object] = {"mode": mode}
        if online_approval is not None:
            from kestrel.llm.consent import read_approval

            record["online_approval"] = read_approval(online_approval)
        if not explicit:
            record[FOLLOWS_STORED_KEY] = True
        value = record
    stmt = insert(Setting).values(key=PENDING_RUN_MODE_KEY, value=value)
    stmt = stmt.on_conflict_do_update(index_elements=[Setting.key], set_={"value": value})
    await session.execute(stmt)
    # A copy already loaded in this session (a prior peek) would otherwise keep the old value,
    # or claim a row that the upsert just recreated under it.
    loaded = await session.get(Setting, PENDING_RUN_MODE_KEY)
    if loaded is not None:
        session.expire(loaded)


async def peek_run_mode(session: AsyncSession) -> str | None:
    """The queued one-shot mode, if any, without consuming it (for the status strip)."""
    row = await session.get(Setting, PENDING_RUN_MODE_KEY)
    if row is None:
        return None
    if isinstance(row.value, dict):
        return row.value.get("mode") if isinstance(row.value.get("mode"), str) else None
    return row.value if isinstance(row.value, str) else None


async def take_run_mode(session: AsyncSession) -> str | None:
    """Consume the queued one-shot mode: return it and delete the row (committed here), so a
    request is honored by exactly one cycle. None when nothing is queued."""
    row = await session.get(Setting, PENDING_RUN_MODE_KEY)
    if row is None:
        return None
    mode = row.value.get("mode") if isinstance(row.value, dict) else row.value
    await session.delete(row)
    await session.commit()
    return mode


async def take_run_request(session: AsyncSession) -> dict:
    """Consume the queued mode and its online approval snapshot."""
    row = await session.get(Setting, PENDING_RUN_MODE_KEY)
    if row is None:
        return {}
    value = row.value
    await session.delete(row)
    await session.commit()
    if isinstance(value, dict):
        return dict(value)
    return {"mode": value} if isinstance(value, str) else {}
