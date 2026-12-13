"""The setting-table layer of the config precedence chain (SPEC.md 4.6, highest priority). Reads
the `setting` rows into a nested override dict and hands it to config.load_settings, so a UI change
takes effect on the next request/task lease with no restart.

Bootstrap ordering: path and logging keys must resolve BEFORE the database exists, so those keys
never live in the setting table (config.load_settings' db_overrides is for non-bootstrap keys)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel import config as config_mod
from kestrel.db.models import Setting
from kestrel.services.install_id import KEY as INSTALL_ID_KEY
from kestrel.services.updater import STATE_KEY as UPDATE_STATE_KEY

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
# `undo.pursuit.` an Applications Undo snapshot (kestrel.services.pursuit_undo),
# `undo.correction.` a role page correction's Undo (kestrel.web.pages.role_corrections), and
# `sources.title_variants_removed` the search variants taken out (D-TTL-2).
NON_CONFIG_PREFIXES: tuple[str, ...] = (
    "prep_notes.", "tier0_override.", "run_model.pending.", "tier0_recheck.", "retry_removed.",
    "retry_group_dismissed.",
    "saved_role.",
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
            cursor = cursor.setdefault(part, {})
        cursor[parts[-1]] = value
    return nested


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
            from kestrel.services.online_consent import read_approval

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
