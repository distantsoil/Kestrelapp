"""Which stored role each job read from a careers page is (D-SRC-39724 and its addendum, which has
an example for every row).

An identifier can hold the company or a department instead of a job number, and one link can serve
every job or be handed to the next one, so neither is taken at its word.

Terms. An identifier is *a job's own* when one job on the page has it and the stored roles that
have it are one job. A *link* is compared without its tracking parameters, the careers page itself
is no link, and it is own when one job on the page has it. Places *agree* when they are the same
or one is missing. Titles are *kin* when one has every word of the other apart from level words.
Texts are *alike* at 80 percent of shared words, or when one has 90 percent of the other's. A role
is *touched* when a person did anything with it, and *gone* when it was not on the page at the last
check that stored anything: an edit shows between two checks, a new opening after a gap.

| Row | Same job when                                                                           |
|-----|-----------------------------------------------------------------------------------------|
| 1   | identifier, link, title, place and text are all the same                                |
| 2   | the same identifier, a job's own, places that agree, and one of: the same title and     |
|     | links that do not differ; kin titles and texts alike; kin titles alone when neither     |
|     | touched nor gone                                                                        |
| 3   | the same identifier or none; the same title, place and text; links that do not differ   |
| 4   | the same own link; the same identifier or none; the same title, places that agree;      |
|     | gone, or touched with two long texts: texts alike too                                   |
| 5   | the same link, own here and in the store; the same identifier or none; places agree;     |
|     | kin titles and texts alike (touched: the same text), or the same long text              |
| 6   | an identifier on one side only: the same link, title, place and text                    |
| 7   | no identifier or link of its own, the same title and place, one job and one role left;  |
|     | gone, or touched with two long texts: texts alike too                                   |
| 8   | anything less is a new role                                                             |

Two different identifiers are never the same job. Evidence that fits two jobs, or two stored roles
that differ, is no evidence. Each row is tried for the whole page before the next, so the order of
the jobs does not matter, and row 1 alone settles a page that did not change."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from typing import NamedTuple

from sqlalchemy import func, select, union, update
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.base import Base
from kestrel.db.models import Opportunity, ScrapeRun
from kestrel.ingest.base import RawPosting
from kestrel.ingest.dedup import title_tokens
from kestrel.ingest.jobposting import job_text, link_ids, plain_link, words_of
from kestrel.rules.titles import _LEVEL_TOKENS

_SEEN = "seen"  # the key in a role's `raw` that keeps the facts it was last matched on
_LONG = 30  # words that make a text long enough to tell one job from another
# What Kestrel writes about a role by itself. A row in any other table is a person's.
_OWN_WORK = {"evaluation", "opportunity_embedding", "quarantine", "comp_observation",
             "notification", "task"}


class _Facts(NamedTuple):
    ident: str | None
    link: str | None  # None: no link, or one that cannot be trusted
    title: str
    place: str
    text: str  # a digest (jobposting.words_of)

    @property
    def words(self) -> tuple[str, str, str]:
        return self.title, self.place, self.text


class _Job(NamedTuple):
    facts: _Facts
    text: str


class _Role(NamedTuple):
    id: int
    external_id: str
    facts: _Facts
    text: str
    old: bool  # stored before the facts were kept
    first: str | None  # the link it was first stored with, trusted only when all else agrees
    touched: bool
    gone: bool  # not on the page at the last check that stored anything


async def keep_stored_ids(
    session: AsyncSession, source_id: int, postings: list[RawPosting], page_url: str
) -> None:
    """Give each posting the external_id of the stored role it is, or one no other role has, and
    keep the facts it was matched on with the role."""
    here = plain_link(page_url)
    jobs: list[_Job] = []
    for p in postings:
        link, text = plain_link(p.url or ""), job_text(p) or ""
        facts = _Facts((p.raw or {}).get("identifier"), link if link != here else None,
                       *words_of(p.title, p.location_raw, text))
        jobs.append(_Job(facts, text))
        p.raw = {**(p.raw or {}), _SEEN: list(facts)}
    roles, raws = await _stored(session, source_id, here)
    found = _match(jobs, roles)
    for n, role in found.items():
        postings[n].external_id = role.external_id
        facts = jobs[n].facts
        if facts.ident is None and role.facts.ident:
            facts = facts._replace(ident=role.facts.ident)  # once shown, it is remembered
        if role.old or facts != role.facts:
            raw = {**raws[role.id], "identifier": facts.ident, _SEEN: list(facts)}
            await session.execute(
                update(Opportunity).where(Opportunity.id == role.id).values(raw=raw))
    taken = {role.external_id for role in roles}
    for n, p in enumerate(postings):  # a new role never takes the id of another
        if n not in found:
            ids = link_ids(p)
            while p.external_id is None or p.external_id in taken:
                p.external_id = next(ids)
            taken.add(p.external_id)


async def _stored(
    session: AsyncSession, source_id: int, here: str
) -> tuple[list[_Role], dict[int, dict]]:
    """The source's roles, oldest first, and each one's `raw`."""
    touched = await _touched(session, source_id)
    latest = select(func.max(Opportunity.last_seen_at)).where(Opportunity.source_id == source_id)
    last_check = (await session.execute(
        select(func.max(ScrapeRun.started_at)).where(
            ScrapeRun.source_id == source_id, ScrapeRun.started_at <= latest.scalar_subquery())
    )).scalar() or ""
    rows = await session.execute(
        select(Opportunity.id, Opportunity.external_id, Opportunity.url, Opportunity.title,
               Opportunity.location_raw, Opportunity.description_md, Opportunity.raw,
               Opportunity.archived_at, Opportunity.last_seen_at)
        .where(Opportunity.source_id == source_id, Opportunity.external_id.is_not(None))
        .order_by(Opportunity.id)
    )
    roles: dict[str, _Role] = {}
    raws: dict[int, dict] = {}
    for row in rows:
        raw = raws[row.id] = row.raw if isinstance(row.raw, dict) else {}
        seen = raw.get(_SEEN)
        old = True
        if isinstance(seen, list) and len(seen) == len(_Facts._fields):
            facts, first, old = _Facts(*seen), seen[1], False
        else:
            by_link = "://" in row.external_id
            ident = raw.get("identifier") or (None if by_link else row.external_id)
            # Under an identifier the link is from the first check, and the words may since be
            # another job's (every job of a page could share the identifier): not to be trusted.
            first = plain_link(row.url or "")
            first = first if first != here else None
            facts = _Facts(ident, first if by_link else None,
                           *words_of(row.title, row.location_raw, row.description_md))
        roles.setdefault(row.external_id, _Role(
            row.id, row.external_id, facts, row.description_md or "", old, first,
            row.id in touched or row.archived_at is not None, row.last_seen_at < last_check))
    return list(roles.values()), raws


async def _touched(session: AsyncSession, source_id: int) -> set[int]:
    """The source's roles a person applied to, rated, corrected or wrote something for."""
    mine = select(Opportunity.id).where(Opportunity.source_id == source_id)
    columns = [fk.parent for table in Base.metadata.tables.values() if table.name not in _OWN_WORK
               for fk in table.foreign_keys if fk.column.table is Opportunity.__table__]
    return set((await session.execute(
        union(*(select(column).where(column.in_(mine)) for column in columns)))).scalars())


def _match(jobs: list[_Job], roles: list[_Role]) -> dict[int, _Role]:
    """The stored role of each job that has one, by its place in `jobs`: the table above."""
    here = [job.facts for job in jobs]
    stored = [role.facts for role in roles]
    ids = Counter(f.ident for f in here)
    links = Counter(f.link for f in here)
    id_jobs: dict[str | None, set] = defaultdict(set)
    link_jobs: dict[str | None, set] = defaultdict(set)
    for f in stored:
        id_jobs[f.ident].add(f.words)
        link_jobs[f.link].add(f.words)

    def own_id(ident: str | None) -> bool:
        return bool(ident) and ids[ident] <= 1 and len(id_jobs[ident]) <= 1

    def own_link(link: str | None) -> bool:
        return link is not None and links[link] == 1

    def edited(job: _Job, role: _Role) -> bool:
        """The text may be this role's own, edited: only a touched role with two long texts, or one
        that is gone, needs them alike."""
        tell = role.gone or role.touched and _long(job.text) and _long(role.text)
        return not tell or _alike(job.text, role.text)

    def exact(job: _Job, role: _Role) -> bool:
        return job.facts == role.facts._replace(link=role.first)

    def identifier(job: _Job, role: _Role) -> bool:
        a, b = job.facts, role.facts
        if a.ident != b.ident or not own_id(a.ident):
            return False
        if a.title == b.title and _agree(a.place, b.place) and _agree(a.link, b.link):
            return True
        return _kin(a.title, b.title) and _agree(a.place, b.place) and (
            not (role.touched or role.gone) or _alike(job.text, role.text))

    def words(job: _Job, role: _Role) -> bool:
        a, b = job.facts, role.facts
        return a.ident == b.ident and a.words == b.words and _agree(a.link, b.link)

    def link_and_title(job: _Job, role: _Role) -> bool:
        a, b = job.facts, role.facts
        return (a.link == b.link and own_link(a.link) and a.ident == b.ident
                and a.title == b.title and _agree(a.place, b.place) and edited(job, role))

    def link_and_text(job: _Job, role: _Role) -> bool:
        a, b = job.facts, role.facts
        if not (a.link == b.link and own_link(a.link) and len(link_jobs[a.link]) == 1
                and a.ident == b.ident and _agree(a.place, b.place)):
            return False
        if a.text == b.text and _long(job.text):
            return True
        return _kin(a.title, b.title) and (
            a.text == b.text or not role.touched and _alike(job.text, role.text))

    def one_sided(job: _Job, role: _Role) -> bool:
        a, b = job.facts, role.facts
        return (a.ident is None) != (b.ident is None) and a[1:] == b[1:]

    def left_over(job: _Job, role: _Role) -> bool:
        a, b = job.facts, role.facts
        return (a.ident == b.ident and not own_id(a.ident) and not own_link(a.link)
                and a[2:4] == b[2:4] and _agree(a.link, b.link) and edited(job, role))

    # Every row needs the same identifier, link or title, so only those pairs are looked at.
    by_mark: dict[tuple[int, str | None], set[int]] = defaultdict(set)
    for m, role in enumerate(roles):
        for mark in (*enumerate(role.facts[:3]), (1, role.first)):
            by_mark[mark].add(m)
    near = {n: sorted(set().union(*(by_mark.get(mark, ()) for mark in enumerate(f[:3]) if mark[1])))
            for n, f in enumerate(here)}
    found: dict[int, _Role] = {}
    used: set[int] = set()
    rules: list[Callable[[_Job, _Role], bool]] = [
        exact, identifier, words, link_and_title, link_and_text, one_sided, left_over]
    for rule in rules:
        fits = {n: [m for m in ms if m not in used and rule(jobs[n], roles[m])]
                for n, ms in near.items() if n not in found}
        claims = Counter(m for ms in fits.values() for m in ms)
        for n, ms in fits.items():
            same = len({roles[m].facts for m in ms}) == 1 and all(claims[m] == 1 for m in ms)
            if same and (rule is not left_over or len(ms) == 1):
                found[n] = roles[ms[0]]
                used.add(ms[0])
    return found


def _agree(a: str | None, b: str | None) -> bool:
    return not a or not b or a == b


def _kin(a: str, b: str) -> bool:
    x, y = title_tokens(a), title_tokens(b)
    core_x, core_y = x - _LEVEL_TOKENS, y - _LEVEL_TOKENS
    return a == b or bool(core_x and core_y) and (core_x <= y or core_y <= x)


def _long(text: str) -> bool:
    return len(text.split()) >= _LONG


def _alike(a: str, b: str) -> bool:
    x, y = set(a.lower().split()), set(b.lower().split())
    both = len(x & y)
    if not x or not y:
        return x == y
    return both >= 0.8 * len(x | y) or both >= 0.9 * min(len(x), len(y))
