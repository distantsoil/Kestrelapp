"""Map any RawPosting to a canonical opportunity and do the shared work three later phases depend
on (SPEC.md 5.4): resolve/create the org and persist size_band/sector/ownership; parse location and
compensation; classify remote; compute content_hash and assign the dedup group with canonical-source
selection; count description tokens; compute ghost_score; write a comp_observation; and signal that
an `embed` task must be enqueued. All arithmetic and field extraction, no model involved."""

from __future__ import annotations

import functools
import html
import itertools
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlparse

from markdownify import markdownify as _md
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.base import utcnow_iso
from kestrel.db.enums import APPLIED_OR_LATER
from kestrel.db.models import (
    CompObservation,
    Opportunity,
    Org,
    Pursuit,
    ScrapeRun,
    Source,
    Task,
)
from kestrel.ingest.base import RawPosting
from kestrel.ingest.comp import Comp, parse_comp, to_annual
from kestrel.ingest.dedup import (
    content_hash,
    jaccard,
    normalize_desc,
    source_rank,
    title_tokens,
)
from kestrel.ingest.ghost import compute_ghost_score
from kestrel.ingest.location import classify_remote, parse_location
from kestrel.ingest.orgs import infer_org_attrs, resolve_org
from kestrel.ingest.places import is_known_place
from kestrel.ingest.tokens import count_tokens
from kestrel.rules.helpers import seniority_rank

# \d{1,4}, not \d+: a run of digits made a search on pasted text polynomial (CodeQL
# py/polynomial-redos); a search still finds the last four digits of a longer number.
_TEAM_RE = re.compile(
    r"team of|direct reports|manage a team|\d{1,4}[- ]person team|lead a team", re.I
)


@dataclass
class NormalizeResult:
    opportunity: Opportunity
    action: str  # new | reseen_unchanged | reseen_minor | reseen_changed
    enqueue_embed: bool
    requeue_t2: bool
    # True when a new row was hidden on arrival as a re-post of an applied pursuit (SPEC.md 5.6).
    suppressed: bool = False


def _description(raw: RawPosting) -> str | None:
    if raw.description_md:
        return raw.description_md.strip() or None
    if raw.description_html:
        # Greenhouse content is HTML-ESCAPED HTML: unescape, then convert to markdown. Disable
        # markdownify's char escaping so "$210,000 - $245,000" is not mangled to "\-" etc.
        md = _md(
            html.unescape(raw.description_html),
            escape_asterisks=False,
            escape_underscores=False,
            escape_misc=False,
        )
        return md.strip() or None
    return None


def _domain(raw: RawPosting) -> str | None:
    for candidate in (raw.org_url, raw.url):
        if candidate:
            host = urlparse(candidate).netloc.lower()
            if host:
                return host.removeprefix("www.")
    return None


def _date_only(value: str | None) -> str | None:
    return value[:10] if value else None


def _mentions_team(desc: str | None) -> bool:
    return bool(desc and _TEAM_RE.search(desc))


# Public alias: the intelligence ghost layer reuses this "has team detail" check, so it has a stable
# name to import rather than reaching for a private one.
mentions_team = _mentions_team


def _opp_type(track: str) -> str:
    return "job_posting" if track == "employment" else "contract_posting"


_KNOWN_INTERVALS = frozenset({"year", "month", "week", "day", "hour"})


def _resolve_comp(raw: RawPosting, description: str | None, track: str,
                  country: str | None = None) -> tuple[Comp | None, str]:
    if raw.comp_min is not None or raw.comp_max is not None:
        comp = Comp(
            raw.comp_min, raw.comp_max, raw.comp_currency or "USD", raw.comp_interval or "year",
            currency_known=bool(raw.comp_currency) and not raw.comp_currency_assumed,
            interval_known=raw.comp_interval in _KNOWN_INTERVALS and not raw.comp_interval_assumed,
        )
        source = "inferred" if raw.comp_is_estimate else "structured"
    else:
        parsed = parse_comp(description)
        if parsed is None:
            return None, "none"
        comp, source = parsed, "parsed"
        if comp.bare_dollar and country != "US":
            # A bare "$" outside the US (or with no country) is not proof of USD (round 4).
            comp = Comp(comp.min, comp.max, comp.currency, comp.interval, currency_known=False,
                        interval_known=comp.interval_known)
    # Employment comp is annual (SPEC.md 4.3); annualize sub-annual intervals.
    if track == "employment" and comp.interval != "year":
        comp = Comp(
            to_annual(comp.min, comp.interval),
            to_annual(comp.max, comp.interval),
            comp.currency,
            "year",
            currency_known=comp.currency_known,
            interval_known=comp.interval_known,
        )
    return comp, source


async def _find_same_posting(session: AsyncSession, source, raw: RawPosting) -> Opportunity | None:
    if raw.external_id:
        stmt = select(Opportunity).where(
            Opportunity.source_id == source.id, Opportunity.external_id == raw.external_id
        )
    elif raw.url:
        stmt = select(Opportunity).where(
            Opportunity.source_id == source.id, Opportunity.url == raw.url
        )
    else:
        return None
    return (await session.execute(stmt.limit(1))).scalar_one_or_none()


async def _recompute_canonical(session: AsyncSession, group_id: str) -> None:
    members = (
        (await session.execute(select(Opportunity).where(Opportunity.dedup_group_id == group_id)))
        .scalars()
        .all()
    )
    if not members:
        return
    source_ids = {m.source_id for m in members if m.source_id}
    kinds: dict[int, str] = {}
    if source_ids:
        rows = (
            await session.execute(select(Source.id, Source.kind).where(Source.id.in_(source_ids)))
        ).all()
        kinds = {sid: kind for sid, kind in rows}
    canonical = min(members, key=lambda m: (source_rank(kinds.get(m.source_id, "")), m.id))
    for m in members:
        m.is_canonical = m.id == canonical.id


# A place text that names several places, or none in particular, is not a known place. "or" and
# "and" count in lower case only: "Portland, OR" is Oregon.
_SEVERAL_PLACES = re.compile(
    r"[;|/&+]|\b(?-i:or|and)\b"
    r"|\b(?:multiple|various|several|locations|nationwide|anywhere|remote)\b",
    re.I,
)
_CITY_NOISE = re.compile(r"\b(?:greater|metropolitan|metro|area|region|city|of)\b|[^a-z0-9]+")
_PLACE_COLUMNS = (
    Opportunity.country, Opportunity.state, Opportunity.city, Opportunity.location_raw,
    Opportunity.remote_type,
)
_REPOST_PREFIX = "Re-post of "  # how every stage reason suppress_if_applied writes starts


@functools.lru_cache(maxsize=4096)
def _place(country, state, city, location_raw, remote_type) -> tuple | None:
    """(country, state, city), each as far as it is known, or None when the posting has no one
    known place: a remote job, several places, no place (SPEC.md 5.5, D-SRC-39692). There is no
    geocoder: a US city is known only when the bundled table holds it in that state, so another
    spelling of a town is unknown and groups as before; elsewhere a city is compared by name."""
    if remote_type == "remote" or not location_raw:
        return None
    if location_raw.islower():
        # The shared parser reads a lower-case "ma" or "me" as a country code (Morocco,
        # Montenegro). Here it is the state when the table holds that town in it (D-SRC-39701).
        us_country, us_state, us_city = parse_location(location_raw.upper())
        if us_country == "US" and us_state and us_city and is_known_place(us_city, us_state):
            return ("US", us_state, us_city.strip().lower())
    if _SEVERAL_PLACES.search(location_raw):
        return None
    known_city = None
    if city and country == "US":
        if state and is_known_place(city, state):
            known_city = city.strip().lower()
    elif city and country:
        folded = unicodedata.normalize("NFKD", city).encode("ascii", "ignore").decode().lower()
        known_city = " ".join(_CITY_NOISE.sub(" ", folded).split()) or None
    return (country, state, known_city)


def _place_of(opp: Opportunity) -> tuple | None:
    return _place(opp.country, opp.state, opp.city, opp.location_raw, opp.remote_type)


def _places_differ(a: tuple | None, b: tuple | None) -> bool:
    """Both known and different: a country, a state or a city that both state and disagree on."""
    if a is None or b is None:
        return False
    return any(x and y and x != y for x, y in zip(a, b, strict=True))


def _candidates(exact: list, tset: set[str] | None, titled) -> list:
    """The groups a posting could join, best first: those holding its exact copy, in the order
    given, then (tset is None for a posting with no employer name) those holding a same-org
    title above 0.85, closest first. `titled` is (title, group) pairs."""
    best: dict = {}
    if tset is not None:
        tokens: dict = {}  # an employer's titles repeat: tokenize each once
        for cand_title, cand_group in titled:
            if cand_title not in tokens:
                tokens[cand_title] = title_tokens(cand_title)
            j = jaccard(tset, tokens[cand_title])
            if j > 0.85 and j > best.get(cand_group, 0.0):
                best[cand_group] = j
    return list(dict.fromkeys([*exact, *sorted(best, key=lambda g: -best[g])]))


def _first_open(place: tuple | None, candidates: list, places_of) -> object | None:
    """The first candidate group with no member in a known, different place (D-SRC-39693)."""
    for group in candidates:
        if not any(_places_differ(place, other) for other in places_of(group)):
            return group
    return None


async def _assign_dedup_group(
    session: AsyncSession, opp: Opportunity, org, title, hash_: str
) -> None:
    """SPEC.md 5.5. Never across tracks (D0021), and never into a group that holds a posting in
    a known, different place (D-SRC-39691). A posting with no employer name is grouped only with
    one of the same title and text, and not at all when it has no text (D-SRC-39694)."""
    near_org = org if opp.org_name else None  # no employer name: no title matching
    exact: list = []
    if near_org is not None or normalize_desc(opp.description_md):
        # The track is compared here, not in the query: with "track = ?" beside the hash,
        # SQLite walked the track index, every posting of the track (D-SRC-39702).
        exact = [
            group
            for group, track in (
                await session.execute(
                    select(Opportunity.dedup_group_id, Opportunity.track)
                    .where(Opportunity.content_hash == hash_, Opportunity.id != opp.id)
                    .order_by(Opportunity.id)
                )
            ).all()
            if track == opp.track
        ]
    place = _place_of(opp)

    async def first_open(candidates: list) -> str | None:
        """Places are read only for the members of the few groups it could join."""
        if not candidates:
            return None
        members: dict[str, list] = {}
        for group, *columns in (
            await session.execute(
                select(Opportunity.dedup_group_id, *_PLACE_COLUMNS).where(
                    Opportunity.dedup_group_id.in_(candidates), Opportunity.id != opp.id
                )
            )
        ).all():
            members.setdefault(group, []).append(_place(*columns))
        found = _first_open(place, candidates, lambda g: members.get(g, ()))
        return found if isinstance(found, str) else None

    exact = list(dict.fromkeys(g for g in exact if g is not None))
    group_id = await first_open(exact)
    if group_id is None and near_org is not None:
        # Only when no exact copy took it, as before the place rule. Title and group only,
        # never every same-org row's description and raw payload; the track is compared here
        # for the same reason as above.
        titled = [
            (cand_title, group)
            for cand_title, group, track in (
                await session.execute(
                    select(Opportunity.title, Opportunity.dedup_group_id, Opportunity.track)
                    .where(Opportunity.org_id == near_org.id, Opportunity.id != opp.id)
                )
            ).all()
            if track == opp.track and group is not None and group not in exact
        ]
        group_id = await first_open(_candidates([], title_tokens(title), titled))
    if group_id is None:
        group_id = await _own_group_id(session, opp, hash_)
    opp.dedup_group_id = group_id
    await _recompute_canonical(session, group_id)


def _hash_of(opp: Opportunity) -> str:
    return opp.content_hash or content_hash(opp.org_name, opp.title, opp.description_md)


async def _own_group_id(session: AsyncSession, opp: Opportunity, hash_: str) -> str:
    """The id of a group of its own: the hash, unless a group it may not join already has it."""
    n = 0
    while True:
        group_id = hash_[:16] if n == 0 else f"{hash_[:16]}-{opp.id}-{n}"
        in_use = await session.execute(
            select(Opportunity.id)
            .where(Opportunity.dedup_group_id == group_id, Opportunity.id != opp.id)
            .limit(1)
        )
        if in_use.first() is None:
            return group_id
        n += 1


def _divide(members: list[Opportunity]) -> list[list[Opportunity]]:
    """The members of one group (in id order) divided as a fresh ingest in that order would
    group them, by the rule _assign_dedup_group applies to a new posting. Pure: it reads the
    rows and writes nothing, so the answer is the same whichever member was seen."""
    parts: list[list[Opportunity]] = []
    part_of: dict[int, int] = {}
    for opp in members:
        hash_ = _hash_of(opp)
        named = bool(opp.org_name) and opp.org_id is not None
        earlier = [m for m in members if m.id in part_of and m.track == opp.track]
        exact = (
            [part_of[m.id] for m in earlier if _hash_of(m) == hash_]
            if named or normalize_desc(opp.description_md) else []
        )
        titled = [(m.title, part_of[m.id]) for m in earlier if m.org_id == opp.org_id]
        candidates = _candidates(exact, title_tokens(opp.title) if named else None,
                                 titled if named else [])
        found = _first_open(_place_of(opp), candidates,
                            lambda i: [_place_of(m) for m in parts[i]])
        if isinstance(found, int):
            parts[found].append(opp)
            part_of[opp.id] = found
        else:
            part_of[opp.id] = len(parts)
            parts.append([opp])
    return parts


async def _hidden_by_kestrel(session: AsyncSession, opp: Opportunity) -> bool:
    """Whether this posting's hide is plainly the one suppress_if_applied made on arrival, by
    what a person's action cannot leave behind (D-SRC-39700): hidden no later than its first
    embed task was made, and that task made within the scan that first stored the posting. The
    scan writes the hide, then the task, then commits; a person can act only after that
    commit, so a hide of theirs is always later than that task. A posting with no scan, no
    embed task or an unfinished scan (pasted by hand, a restored database) is not plain, and
    its hide is never undone."""
    if (
        opp.archive_reason != "applied"
        or not opp.archived_at
        or not (opp.stage_reason or "").startswith(_REPOST_PREFIX)
        or opp.scrape_run_id is None
    ):
        return False
    task_at = (
        await session.execute(
            select(func.min(Task.created_at)).where(
                Task.type == "embed", Task.opportunity_id == opp.id
            )
        )
    ).scalar()
    scan_end = (
        await session.execute(
            select(ScrapeRun.finished_at).where(ScrapeRun.id == opp.scrape_run_id)
        )
    ).scalar()
    return bool(task_at and scan_end and opp.archived_at <= task_at <= scan_end)


async def _repair_group(session: AsyncSession, opp: Opportunity) -> None:
    """SPEC.md 5.5 "Old groups" (D-SRC-39698): when a re-seen posting sits in a group that
    breaks the grouping rule (two tracks, two known places, postings with no employer name and
    other text), the whole group is divided in this one step, so the result does not depend on
    which posting was seen first. The part with the oldest posting keeps the group id; each
    part gets its listed copy by the usual rule. Rows keep their ids and every other field, so
    what a person did stays where it is. Only a hide that is plainly Kestrel's own re-post hide
    is undone, and only when its part holds no application (D-SRC-39699)."""
    old = opp.dedup_group_id
    if not old:
        return
    rows = (
        await session.execute(
            select(Opportunity.track, Opportunity.org_name, *_PLACE_COLUMNS)
            .where(Opportunity.dedup_group_id == old)
            .distinct()  # a sound group is one row or a few, however many copies it holds
        )
    ).all()
    places = {_place(*place) for _track, _name, *place in rows}
    if not (
        len({track for track, *_rest in rows}) > 1
        or any(not name for _track, name, *_place_columns in rows)
        or any(_places_differ(a, b) for a, b in itertools.combinations(places, 2))
    ):
        return
    members = list(
        (
            await session.execute(
                select(Opportunity).where(Opportunity.dedup_group_id == old)
                .order_by(Opportunity.id)
            )
        ).scalars()
    )
    parts = _divide(members)
    if len(parts) < 2:
        return
    own_hides = {m.id for m in members if await _hidden_by_kestrel(session, m)}
    applied = set(
        (
            await session.execute(
                select(Pursuit.opportunity_id).where(
                    Pursuit.opportunity_id.in_([m.id for m in members]),
                    Pursuit.status.in_(APPLIED_OR_LATER),
                )
            )
        ).scalars()
    )
    for part in parts[1:]:
        for member in part:
            member.dedup_group_id = None
    await session.flush()
    await _recompute_canonical(session, old)
    for part in parts[1:]:
        group_id = await _own_group_id(session, part[0], _hash_of(part[0]))
        for member in part:
            member.dedup_group_id = group_id
        await session.flush()
        await _recompute_canonical(session, group_id)
    for part in parts:
        # An application in the part, or a posting someone hid as applied, keeps its re-posts
        # hidden, as suppress_if_applied would on arrival.
        if any(
            m.id in applied or (m.archive_reason == "applied" and m.id not in own_hides)
            for m in part
        ):
            continue
        for member in part:
            if member.id in own_hides:
                member.archived_at = member.archive_reason = member.stage_reason = None


def _comp_observation(opp, org, comp: Comp, comp_source, country, state, city) -> CompObservation:
    return CompObservation(
        opportunity_id=opp.id,
        normalized_title=(opp.title or "").lower(),
        seniority_rank=seniority_rank(opp.title),
        geo_bucket=(state or country or city or "unknown"),
        org_size_band=org.size_band if org else None,
        org_ownership=org.ownership if org else None,
        sector=org.sector if org else None,
        min=comp.min,
        max=comp.max,
        currency=comp.currency,
        currency_known=comp.currency_known,
        interval=comp.interval,
        interval_known=comp.interval_known,
        source=comp_source,
    )


async def _handle_reseen(session, existing, raw, description, now, *, source) -> NormalizeResult:
    existing.last_seen_at = now
    title = raw.title or existing.title
    desc = description or existing.description_md
    new_hash = content_hash(existing.org_name, title, desc)
    existing.seen_count += 1
    # A re-listing with a newer post date advances date_posted even when content is unchanged, so
    # the ghost "republished with a fresh date_posted but identical content_hash" signal can fire
    # (kestrel.intelligence.ghost.reposted_identical). Never move it backward.
    if raw.date_posted and (existing.date_posted is None or raw.date_posted > existing.date_posted):
        existing.date_posted = raw.date_posted
    if new_hash == existing.content_hash:
        existing.ghost_score = compute_ghost_score(
            seen_count=existing.seen_count,
            first_seen_at=existing.first_seen_at,
            last_seen_at=now,
            version=existing.version,
            has_comp=existing.comp_min is not None or existing.comp_max is not None,
            has_location=bool(existing.location_raw),
            has_team=_mentions_team(existing.description_md),
        )
        return NormalizeResult(existing, "reseen_unchanged", False, False)

    material = (
        jaccard(
            set(normalize_desc(existing.description_md).split()), set(normalize_desc(desc).split())
        )
        < 0.9
    )
    prev_description = (
        existing.description_md
    )  # capture BEFORE overwrite (was stored as the new one)
    existing.content_hash = new_hash
    existing.description_md = description or existing.description_md
    existing.description_tokens = count_tokens(existing.description_md)
    if material:
        existing.version += 1
        existing.previous_description_md = prev_description
    # The content changed, so the derived fields must follow it: the title, the location, and the
    # compensation are re-read from the new posting (a source that omits one keeps the known
    # value), and a changed comp is a fresh observation for the comp corpus.
    if raw.title:
        existing.title = title
    if raw.location_raw:
        existing.location_raw = raw.location_raw
        existing.country, existing.state, existing.city = parse_location(raw.location_raw)
    comp, comp_source = _resolve_comp(raw, existing.description_md, source.track,
                                      existing.country)
    if comp is not None:
        comp_changed = (comp.min, comp.max, comp.currency, comp.interval) != (
            existing.comp_min,
            existing.comp_max,
            existing.comp_currency,
            existing.comp_interval,
        )
        records_changed = (comp.currency_known, comp.interval_known) != (
            existing.comp_currency_known,
            existing.comp_interval_known,
        )
        existing.comp_min, existing.comp_max = comp.min, comp.max
        existing.comp_currency, existing.comp_interval = comp.currency, comp.interval
        existing.comp_currency_known = comp.currency_known
        existing.comp_interval_known = comp.interval_known
        existing.comp_source = comp_source
        if not comp_changed and records_changed:
            # The same pay with a new record of what was stated: the posting's observations of
            # this pay take it too, so a pool never counts an assumed currency as stated
            # (D-SCORE-920; the migration copies the posting's record the same way).
            await session.execute(
                update(CompObservation)
                .where(
                    CompObservation.opportunity_id == existing.id,
                    CompObservation.min.is_not_distinct_from(comp.min),
                    CompObservation.max.is_not_distinct_from(comp.max),
                    CompObservation.currency.is_not_distinct_from(comp.currency),
                    CompObservation.interval.is_not_distinct_from(comp.interval),
                )
                .values(currency_known=comp.currency_known, interval_known=comp.interval_known)
            )
        if comp_changed:
            org = await session.get(Org, existing.org_id) if existing.org_id else None
            session.add(
                _comp_observation(
                    existing,
                    org,
                    comp,
                    comp_source,
                    existing.country,
                    existing.state,
                    existing.city,
                )
            )
    existing.ghost_score = compute_ghost_score(
        seen_count=existing.seen_count,
        first_seen_at=existing.first_seen_at,
        last_seen_at=now,
        version=existing.version,
        has_comp=existing.comp_min is not None or existing.comp_max is not None,
        has_location=bool(existing.location_raw),
        has_team=_mentions_team(existing.description_md),
    )
    return NormalizeResult(
        existing,
        "reseen_changed" if material else "reseen_minor",
        enqueue_embed=True,
        requeue_t2=material,
    )


async def attach_description(session: AsyncSession, opp: Opportunity, text: str) -> None:
    """The operator pasted the posting text for a role that came with none (issue #90). The same
    changes a re-scrape that brings a body makes (_handle_reseen): the text, its token count, the
    content hash and a new version with the earlier text kept; pay read from the text only when
    the role has none, recorded as a comp observation; and the ghost score recomputed. The caller
    moves the stage back to `new` (Tier 0 sweeps it again), queues the embed and commits. Nothing
    is fetched and nothing leaves the machine."""
    body = text.strip()
    opp.previous_description_md = opp.description_md
    opp.description_md = body
    opp.description_tokens = count_tokens(body)
    opp.content_hash = content_hash(opp.org_name, opp.title, body)
    opp.version = (opp.version or 1) + 1
    if opp.comp_min is None and opp.comp_max is None:
        comp, comp_source = _resolve_comp(RawPosting(external_id="pasted"), body, opp.track,
                                          opp.country)
        if comp is not None:
            opp.comp_min, opp.comp_max = comp.min, comp.max
            opp.comp_currency, opp.comp_interval = comp.currency, comp.interval
            opp.comp_currency_known = comp.currency_known
            opp.comp_interval_known = comp.interval_known
            opp.comp_source = comp_source
            org = await session.get(Org, opp.org_id) if opp.org_id else None
            session.add(
                _comp_observation(opp, org, comp, comp_source, opp.country, opp.state, opp.city)
            )
    opp.ghost_score = compute_ghost_score(
        seen_count=opp.seen_count,
        first_seen_at=opp.first_seen_at,
        last_seen_at=opp.last_seen_at,
        version=opp.version,
        has_comp=opp.comp_min is not None or opp.comp_max is not None,
        has_location=bool(opp.location_raw),
        has_team=_mentions_team(opp.description_md),
    )


async def normalize_and_store(
    session: AsyncSession, raw: RawPosting, *, source, scrape_run=None
) -> NormalizeResult:
    now = utcnow_iso()
    description = _description(raw)
    title = (raw.title or "").strip() or None
    org_name = (raw.org_name or "").strip() or None

    existing = await _find_same_posting(session, source, raw)
    if existing is not None:
        res = await _handle_reseen(session, existing, raw, description, now, source=source)
        await _repair_group(session, existing)
        return res

    attrs = infer_org_attrs(raw, description)
    org = await resolve_org(session, name=org_name, domain=_domain(raw), attrs=attrs)
    hash_ = content_hash(org_name, title, description)
    country, state, city = parse_location(raw.location_raw)
    remote = classify_remote(
        title=title, description=description, hint=raw.remote_hint, is_remote=raw.is_remote
    )
    comp, comp_source = _resolve_comp(raw, description, source.track, country)

    opp = Opportunity(
        track=source.track,
        opp_type=_opp_type(source.track),
        org_id=org.id,
        source_id=source.id,
        scrape_run_id=getattr(scrape_run, "id", None),
        external_id=raw.external_id,
        url=raw.url,
        title=title,
        org_name=org_name,
        org_url=raw.org_url,
        location_raw=raw.location_raw,
        country=country,
        state=state,
        city=city,
        is_remote=raw.is_remote,
        remote_type=remote,
        employment_type=raw.employment_type,
        comp_min=comp.min if comp else None,
        comp_max=comp.max if comp else None,
        comp_currency=comp.currency if comp else None,
        comp_currency_known=comp.currency_known if comp else None,
        comp_interval_known=comp.interval_known if comp else None,
        comp_interval=comp.interval if comp else None,
        comp_source=comp_source,
        description_md=description,
        description_tokens=count_tokens(description),
        date_posted=_date_only(raw.date_posted),
        first_seen_at=now,
        last_seen_at=now,
        seen_count=1,
        version=1,
        content_hash=hash_,
        raw=raw.raw,
        stage="new",
    )
    session.add(opp)
    await session.flush()

    await _assign_dedup_group(session, opp, org, title, hash_)

    opp.ghost_score = compute_ghost_score(
        seen_count=1,
        first_seen_at=now,
        last_seen_at=now,
        version=1,
        has_comp=comp is not None,
        has_location=bool(country or state or city or raw.location_raw),
        has_team=_mentions_team(description),
    )
    if comp:
        session.add(_comp_observation(opp, org, comp, comp_source, country, state, city))

    suppressed = await suppress_if_applied(session, opp)
    return NormalizeResult(opp, "new", enqueue_embed=True, requeue_t2=False, suppressed=suppressed)


async def suppress_if_applied(session: AsyncSession, opp: Opportunity) -> bool:
    """SPEC.md 5.6: a NEW opportunity whose dedup group already holds a pursuit at `applied` or
    later (or a row the operator hid as applied) is hidden on arrival as a re-post, unless any
    such pursuit allows re-posts. Hidden means archived_at set: out of triage and the list, under
    the Hidden chip with its reason, and Unhide puts it back. Never deletes, never touches the
    row it matched."""
    if not opp.dedup_group_id or opp.archived_at:
        return False
    rows = (
        await session.execute(
            select(
                Opportunity.id,
                Opportunity.archive_reason,
                Pursuit.id,
                Pursuit.status,
                Pursuit.allow_reposts,
            )
            .outerjoin(Pursuit, Pursuit.opportunity_id == Opportunity.id)
            .where(Opportunity.dedup_group_id == opp.dedup_group_id, Opportunity.id != opp.id)
        )
    ).all()
    applied = [
        (opp_id, pursuit_id, bool(allow))
        for opp_id, reason, pursuit_id, status, allow in rows
        if (pursuit_id is not None and status in APPLIED_OR_LATER) or reason == "applied"
    ]
    if not applied:
        return False
    if any(allow for _, pursuit_id, allow in applied if pursuit_id is not None):
        return False  # a pursuit that asked for re-posts wins: never hide what was asked for
    # Name a pursuit when one matched; a row hidden as applied without one is named by id.
    opp_id, pursuit_id, _ = next((hit for hit in applied if hit[1] is not None), applied[0])
    opp.archived_at = utcnow_iso()
    opp.archive_reason = "applied"
    opp.stage_reason = (
        f"Re-post of pursuit #{pursuit_id}"
        if pursuit_id is not None
        else f"Re-post of hidden opportunity #{opp_id}"
    )
    return True
