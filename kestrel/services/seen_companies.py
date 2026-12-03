"""Companies you keep seeing (D-SRC-653, #219): employers behind several roles Kestrel already
found on the track, that no source covers, offered one at a time with a Follow button.

Building the list reads the local database only. It never queues a check and never sends a
request: a row's board state comes only from answers already remembered (the suggestion board
cache). Pressing Follow runs the existing board lookup for that one company
(`source_suggestions.check_company`); a found board is then followed only when the person
confirms it, and that confirmation reads the remembered answer without any request.

A company already on the Suggested companies list (one with a pursuit on the track) is left to
that list, as is a hidden, dismissed or covered company. With Confidential mode on, the current
employer is never listed, and when Kestrel cannot tell who the employer is the list is empty
(the same fail-closed rule as the online sends)."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.base import iso
from kestrel.db.models import Opportunity, Org, Pursuit
from kestrel.ingest.orgs import normalized_name
from kestrel.services import source_suggestions as ss

MIN_ROLES = 3  # roles seen before a company is suggested (the proposal's "3 or more roles seen")
MAX_SHOWN = 6
TRACKS = ("employment",)  # consulting watches filings, not boards: not in this slice

TITLE = "Companies you keep seeing"
NOTE = (
    "From roles Kestrel already found. Follow sends the company name to Greenhouse, Lever, "
    "Ashby and SmartRecruiters to find its job board. Nothing is followed until you say yes."
)


def seen_words(n: int) -> str:
    return f"Seen in {n} role{'' if n == 1 else 's'}"


async def _employer_test(session: AsyncSession):
    """None when Confidential mode is off; otherwise a function that says whether a name is the
    current employer, or False when Kestrel cannot tell (no employer known: list nothing)."""
    from kestrel.services.setting_overrides import load_settings_with_db

    settings = await load_settings_with_db(session)
    if not settings.confidential_mode:
        return None
    from kestrel.docs.current_employer import load_employer_map

    mapping = await load_employer_map(session)
    if not mapping:
        return False
    return lambda name: mapping.redact_name(name) != name


def _state(norm: str, entry: dict | None, errors: dict[str, str]) -> str:
    """found or none from a remembered answer, error after a recent failed Follow, else new.
    Never "checking": nothing here is queued."""
    if ss.fresh(entry):
        return "found" if entry and entry.get("found") else "none"
    failed = errors.get(norm)
    if failed and failed > iso(ss._now() - timedelta(hours=ss.ERROR_RETRY_HOURS)):
        return "error"
    return "new"


async def seen_companies(session: AsyncSession, track: str, source_names: list[str]) -> list[dict]:
    """[{"name", "roles", "note", "state", "board"}], at most MAX_SHOWN, most roles first."""
    if track not in TRACKS:
        return []
    employer = await _employer_test(session)
    if employer is False:
        return []
    covered = [ss.coverage_key(n) for n in source_names]
    gone = set((await ss._dismissed(session)).get(track, []))
    pursued = {
        normalized_name(n)
        for (n,) in (
            await session.execute(
                select(Org.name)
                .join(Opportunity, Opportunity.org_id == Org.id)
                .join(Pursuit, Pursuit.opportunity_id == Opportunity.id)
                .where(Pursuit.track == track)
            )
        ).all()
    }
    roles = func.count(Opportunity.id)
    rows = (
        await session.execute(
            select(Org.name, roles)
            .join(Opportunity, Opportunity.org_id == Org.id)
            .where(
                Opportunity.track == track,
                Opportunity.is_canonical.is_(True),
                Org.hidden_at.is_(None),
            )
            .group_by(Org.id, Org.name)
            .having(roles >= MIN_ROLES)
            .order_by(roles.desc(), Org.name)
        )
    ).all()
    boards = await ss.board_cache(session)
    errors = await ss.check_errors(session)
    out: list[dict] = []
    seen: set[str] = set()
    for name, n in rows:
        norm = normalized_name(name)
        if (
            not norm
            or norm in seen
            or norm in gone
            or norm in pursued
            or ss._covered(ss.coverage_key(name), covered)
            or (employer is not None and employer(name))
        ):
            continue
        seen.add(norm)
        entry = boards.get(norm)
        state = _state(norm, entry, errors)
        out.append(
            {
                "name": name,
                "roles": int(n),
                "note": seen_words(int(n)),
                "state": state,
                "board": entry if state in ("found", "none") else None,
            }
        )
        if len(out) >= MAX_SHOWN:
            break
    return out


def pick(rows: list[dict], name: str) -> dict | None:
    """The row the server listed for this name, or None: Follow and Yes act only on a company
    the server's own list offers now, never on a name the page sent."""
    norm = normalized_name(name)
    return next((r for r in rows if norm and normalized_name(r["name"]) == norm), None)
