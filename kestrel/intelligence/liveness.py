"""Liveness checking (SPEC-MODULES 6.3). A cadence task re-fetches the URL of every shortlisted and
applied opportunity (default every 3 days). An HTTP 404/410 or a page whose text says the role is
no longer open is an "expired" read; a posting is marked closed only on the SECOND consecutive
expired read (D-INTEL-1), the first being a strike that is re-read after a short interval. A
shortlisted opportunity going closed raises a notification that says why, so the operator never
prepares for a role that no longer exists, and the close date feeds the ghost model.

Only public pages, politely (constraint 7): fetching goes through the shared HttpClient, which sends
a descriptive User-Agent, respects robots.txt, and rate-limits. This module never acts on the
operator's behalf; it reads a public page and records what it finds."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import Any

import httpx
import structlog
from sqlalchemy import String, and_, cast, delete, event, func, literal, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kestrel.db.base import iso, utcnow_iso
from kestrel.db.models import Notification, Opportunity, Pursuit, Setting
from kestrel.errors import RobotsDisallowed
from kestrel.ingest.http import NOT_FOUND_MSG, UNSAFE_MSG, UnsafeURLError
from kestrel.ingest.jobposting import job_postings
from kestrel.intelligence.ghost import recompute_ghost
from kestrel.netloc import log_host

log = structlog.get_logger()

_CLOSED_PHRASES = (
    "no longer accepting",
    "position filled",
    "this job is closed",
    "this position has been filled",
    "no longer available",
)
_CLOSED_STATUS = (404, 410)

# How a page is read for a closed notice without a browser (D-INTEL-39873, D-INTEL-39874). These
# are the signs that an element, or what is in it, may be hidden: its tag, an attribute, or a word
# of its class, id or tag name. Ordinary attributes and classes say nothing.
# shortcut: stylesheets are not read, so a notice hidden by any other class counts as shown; the
# apply check and the second read hold that back.
_HIDING_TAGS = frozenset({
    "dialog", "details", "iframe", "object", "audio", "video", "canvas", "svg", "math", "select",
    "datalist", "textarea",
})
_HIDING_ATTRS = frozenset({
    "hidden", "inert", "popover", "x-cloak", "v-cloak", "ng-cloak", "x-show", "v-show", "ng-hide",
    "ng-show",
})
_HIDING_ROLES = frozenset({"dialog", "alertdialog", "tabpanel", "tooltip"})
# Judged by the value, never by the property alone; a value that cannot be read counts as hiding.
_HIDING_STYLE = re.compile(
    r"visibility:(hidden|collapse|var\()|(^|;)display:(none|var\()"
    r"|(^|;)opacity:(-|0(?!\.[1-9])|\.0|\d%|var\()|(^|;)(max-)?(height|width):(0|1px|var\()"
    r"|(^|;)clip:(?!auto)|(^|;)(-webkit-)?clip-path:(?!none)|(^|;)z-index:-|scale[xy]?\(0(?!\.)"
    r"|[:(, ]-(\d{3}|\d\d(r?em|v[wh]))"  # far off the page
    r"|(^|;)(left|right|top|bottom|inset):[^;]*(\d{4}|\d{3}(%|v[wh]))"
    r"|/\*|\\"  # a comment or an escape inside the style
)
_HIDING_WORDS = re.compile(
    r"-(hidden|hide|invisible|d-none|sr-only|modal|dialog|pop-?up|overlay|drawer|collapsed?"
    r"|tab-pane|tab-?panel|accordion|dropdown|tooltip|toast|cloak)(?=-)"
)
_NOT_HIDING = re.compile(r"-overflow(-[xy])?-hidden(?=-)")  # clips what is too long, no more
_WORD_BREAK = re.compile(r"(?<=[a-z])(?=[A-Z])|[^A-Za-z0-9]+")
_OFFERS = re.compile(
    r"\W*((click here to )?((easy|quick) )?apply( online)?"
    r"( (now|here|online|today|directly)|( for| to)( this| the)? (job|role|position)"
    r"|( with| via| through| on| at) [^()]{1,50})?( online| now)?"
    r"|(submit|start)( your| an| my| the)? application)"
    r"( ?\([^()]*\)?|\W+opens in [^()]*)?\W*"
)
_NEVER_SHOWN = frozenset({"script", "style", "template", "noscript"})
_VOID = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track",
    "wbr",
})
_FEED = 65_536  # characters given to the parser at a time
_MAX_PENDING = 4 * _FEED  # one unfinished tag or comment longer than this is not a real page
_MAX_STEPS = 500_000  # tags and texts looked at; a real 2 MB page has fewer

# One setting row per role whose last check failed, `liveness_wait.<opportunity id>`, stamped with
# when it was tried (D-INTEL-39871). It is kept apart from `liveness_checked_at` because the pages
# print that one as "checked" and "still listed", and a failed check read nothing.
PREFIX = "liveness_wait."
_REFUSED = "refused"  # the site answered, without a page: waits like a finished check
_UNCLEAR = "unclear"  # the page may say it is closed, or may hide those words: waits as well
_FAILED = "failed"  # nothing that proves a network (robots.txt may be an earlier copy): waits
_UNREACHED = "unreached"  # maybe no network here: goes behind the others, and does not wait

# Why a posting closed, in the words the Posting tab and the notification use (no em dashes).
CLOSED_REASON_WORDS = {
    "http_404": "The posting page returned not found twice",
    "http_410": "The posting page reported it was removed twice",
    "page_text": "The posting page said the role is filled twice",
    "ats_missing": "The job board no longer lists the role",
}


def closed_reason_text(reason: str | None) -> str:
    """The plain-English reason a posting closed, or "" when none was recorded."""
    return CLOSED_REASON_WORDS.get(reason or "", "")


class _Undecided(ValueError):
    """The page is too odd or too big to read for certain."""


def _may_hide(tag: str, attrs: dict[str, str]) -> bool:
    """Whether the element, or its content, may be hidden from a visitor."""
    if tag in _HIDING_TAGS or tag in _NEVER_SHOWN:
        return not (tag == "details" and "open" in attrs)
    if not _HIDING_ATTRS.isdisjoint(attrs) or attrs.get("aria-hidden", "false") != "false":
        return True
    if attrs.get("aria-modal", "false") != "false" or attrs.get("role") in _HIDING_ROLES:
        return True
    style = " ".join(attrs.get("style", "").lower().split())
    for mark in ":;":
        style = style.replace(f" {mark}", mark).replace(f"{mark} ", mark)
    if _HIDING_STYLE.search(style):
        return True
    names = f" {tag} {attrs.get('class', '')} {attrs.get('id', '')} "
    words = _NOT_HIDING.sub("", _WORD_BREAK.sub("-", names).lower())
    return _HIDING_WORDS.search(words) is not None


class _NoticeScan(HTMLParser):
    """Whether a closed notice stands in the page, whether a visitor plainly sees it, and whether
    the page plainly offers to apply. Python's parser does not repair nesting as a browser does,
    so once an element that may hide ends out of order, nothing after it is plain (`_lost`)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.closed = self.unclear = self.offers = False
        self.data_blocks: list[str] = []  # the JSON-LD scripts, for the page's own JobPosting
        self._open: list[tuple[str, bool]] = []  # (tag, plain)
        self._count: Counter[str] = Counter()  # open elements by tag
        self._doubtful = 0  # open elements that are not plain
        self._lost = False
        self._ld = False
        self._text: list[str] = []
        self._control: str | None = None  # the words of the link or button being read
        self._steps = 0

    def _step(self) -> None:
        self._steps += 1
        if self._steps > _MAX_STEPS:
            raise _Undecided

    def flush_text(self) -> None:
        """Judge the text since the last tag; the parser may hand one text over in parts."""
        raw, self._text = "".join(self._text), []
        if self._ld:
            self.data_blocks.append(raw)
        text = " ".join(raw.split()).lower()
        if self._control is not None and not (self._doubtful or self._lost):
            self._control = f"{self._control} {text}"[:80]
        if any(self._count[tag] for tag in _NEVER_SHOWN) or not any(
            phrase in text for phrase in _CLOSED_PHRASES
        ):
            return
        if self._doubtful or self._lost:
            self.unclear = True
        else:
            self.closed = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._step()
        if self._count["noscript"]:  # a browser reads what is inside as text
            return
        self.flush_text()
        values = {name: value or "" for name, value in reversed(attrs)}  # the first one counts
        # The page as a whole is taken as shown: many hide it until their script has run.
        plain = tag in ("html", "body") or not _may_hide(tag, values)
        if tag == "input" and values.get("type", "").lower() in ("submit", "button"):
            if plain and not (self._doubtful or self._lost or "disabled" in values):
                self._offer(values.get("value", ""))
        if tag in _VOID:
            return
        if tag in ("a", "button"):
            self._control = None if "disabled" in values else ""
        self._open.append((tag, plain))
        self._count[tag] += 1
        self._doubtful += not plain
        self._ld = tag == "script" and "application/ld+json" in values.get("type", "")

    def _offer(self, words: str) -> None:
        self.offers = self.offers or _OFFERS.fullmatch(" ".join(words.lower().split())) is not None

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # Only a drawing's own tags end themselves; `<div/>` is an open div.
        hides = _may_hide(tag, {name: value or "" for name, value in attrs})
        if not hides and (self._count["svg"] or self._count["math"]):
            self._step()
            return
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        self._step()
        if self._count["noscript"] and tag != "noscript":
            return
        self.flush_text()
        self._ld = False
        if not self._count[tag]:
            return
        if tag in ("a", "button") and self._control is not None:
            self._offer(self._control)
            self._control = None
        in_order = self._open[-1][0] == tag
        while True:
            name, plain = self._open.pop()
            self._count[name] -= 1
            self._doubtful -= not plain
            if not plain and not in_order:
                self._lost = True
            if name == tag:
                return

    def handle_data(self, data: str) -> None:
        self._step()
        self._text.append(data)


def _scan(html: str) -> _NoticeScan:
    """Read the page in parts, so an unfinished tag is looked at again a counted number of times."""
    scan = _NoticeScan()
    try:
        for start in range(0, len(html), _FEED):
            scan.feed(html[start:start + _FEED])
            if scan.cdata_elem is None and len(scan.rawdata) > _MAX_PENDING:
                raise _Undecided
        if scan.cdata_elem is None:  # else the page ends inside a script, which nobody sees
            if "<" in scan.rawdata:  # it ends inside a tag or a comment
                raise _Undecided
            scan.close()
            scan.flush_text()
    except (AssertionError, ValueError):  # markup the parser gives up on
        scan.unclear = True
    return scan


def page_verdict(body: str) -> str:
    """"closed" when the page says so with no sign that the words are hidden, or in the words of
    its own JobPosting data; "unclear" when they may be hidden, or the page still plainly offers
    to apply; else "live". A past closing date alone does not count: employers leave old dates."""
    page = _scan(body or "")
    shut = "unclear" if page.offers else "closed"
    if page.closed:
        return shut
    data = "".join(
        f'<script type="application/ld+json">{block}</script>' for block in page.data_blocks
    )
    jobs = [
        _scan(f"<p>{job.get('title') or job.get('name')}</p>{job.get('description')}")
        for job in job_postings(data, "")
    ]
    if jobs and all(job.closed for job in jobs):
        return shut
    if page.unclear or (jobs and all(job.closed or job.unclear for job in jobs)):
        return "unclear"
    return "live"


async def _pursuit_for(session: AsyncSession, opp_id: int) -> Pursuit | None:
    return (
        await session.execute(select(Pursuit).where(Pursuit.opportunity_id == opp_id))
    ).scalar_one_or_none()


async def _wait(session: AsyncSession, opp_id: int, why: str) -> None:
    """Record a failed check in the caller's session; the caller commits."""
    row = await session.get(Setting, f"{PREFIX}{opp_id}")
    if row is None:
        row = Setting(key=f"{PREFIX}{opp_id}")
        session.add(row)
    row.value = why
    row.updated_at = utcnow_iso()


@event.listens_for(Opportunity, "after_delete")
def _forget_wait(_mapper, connection, opp: Opportunity) -> None:
    """SQLite gives a deleted role's id to a new one, which must not inherit the wait."""
    connection.execute(delete(Setting).where(Setting.key == f"{PREFIX}{opp.id}"))


async def check_liveness(
    session: AsyncSession, http: Any, opp: Opportunity, *, notify: bool = True
) -> str:
    """Re-fetch the opportunity URL and update its liveness. Returns the new liveness.

    An "expired" read (404/410 or a page saying the role is closed) is a strike on the first
    occurrence and closes the posting on the second consecutive one, recording the reason; a live
    read resets the count. A failed fetch that is not a definitive 404/410 (a 5xx, 429, 403 or a
    network error) leaves liveness AND the strike count unchanged (a transient error is not a
    closed role, and it does not forgive an earlier expired read either); it is recorded so the
    role waits its turn (`_wait`). A page that may or may not show a closed notice is treated the
    same: neither closed nor live. A close on a shortlisted/pursued opportunity writes a
    notification that says why."""
    now = utcnow_iso()
    previous = opp.liveness

    if not opp.url:
        opp.liveness = "unknown"
        opp.liveness_checked_at = now
        return "unknown"

    expired: str | None = None  # the closed_reason this read would give, when it is expired
    try:
        body = await http.get_text(opp.url, check_robots=True, public_only=True)
        verdict = await asyncio.to_thread(page_verdict, body)  # a 2 MB page takes a while
        if verdict == "unclear":
            log.debug("liveness_unclear", host=log_host(opp.url))
            await _wait(session, opp.id, _UNCLEAR)
            return previous
        if verdict == "closed":
            expired = "page_text"
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status in _CLOSED_STATUS:
            expired = f"http_{status}"
        else:
            # A 5xx/429/403 is a transient failure, not a closed role: leave liveness unchanged.
            log.debug("liveness_transient", host=log_host(opp.url), status=status)
            await _wait(session, opp.id, _REFUSED)
            return previous
    except (httpx.HTTPError, httpx.InvalidURL, UnsafeURLError, RobotsDisallowed) as exc:
        log.debug(
            "liveness_fetch_failed", host=log_host(opp.url), error_type=type(exc).__name__
        )
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)) or (
            # A name that does not resolve, or (a network with a sign-in page) one that resolves
            # to a private address.
            isinstance(exc, UnsafeURLError) and str(exc) in (NOT_FOUND_MSG, UNSAFE_MSG)
        ):
            why = _UNREACHED
        else:
            why = _FAILED
        await _wait(session, opp.id, why)
        return previous

    opp.liveness_checked_at = now
    waited = await session.get(Setting, f"{PREFIX}{opp.id}")
    if waited is not None:
        await session.delete(waited)
        await session.flush()  # so the pass, which looks for the row next, does not find it
    if expired is None:  # live: forgive any earlier strike and any earlier close
        opp.liveness = "live"
        opp.liveness_strikes = 0
        opp.closed_reason = None
        return "live"

    if previous == "closed":  # already closed: stays closed, no second notification
        opp.closed_reason = opp.closed_reason or expired
        return "closed"

    if (opp.liveness_strikes or 0) < 1:  # the first expired read is a strike, not a close
        opp.liveness_strikes = 1
        log.info("liveness_strike", opportunity_id=opp.id, reason=expired)
        return previous

    opp.liveness = "closed"
    opp.liveness_strikes = 2
    opp.closed_reason = expired
    if notify:
        pursuit = await _pursuit_for(session, opp.id)
        if pursuit is not None:  # only a shortlisted/pursued opportunity is worth interrupting for
            session.add(
                Notification(
                    kind="liveness_closed",
                    severity="warning",
                    title=f"Closed: {opp.title or opp.url}",
                    body=(
                        f"{opp.org_name or 'This opportunity'} appears to have closed. "
                        f"{closed_reason_text(expired)}. Stop preparing for it."
                    ),
                    opportunity_id=opp.id,
                    pursuit_id=pursuit.id,
                    delivered_channels=[],
                )
            )
    return "closed"


async def due_for_liveness(
    session: AsyncSession,
    *,
    cadence_days: int = 3,
    recheck_hours: int = 24,
    now: str | None = None,
    limit: int = 200,
) -> list[Opportunity]:
    """Shortlisted/pursued opportunities (those with a pursuit) that are not already closed and were
    last checked longer ago than the cadence (or never checked). A row with one strike (one expired
    read) is due again after the shorter `recheck_hours`, so a real close is confirmed in a day
    rather than three. A failed check waits the same time, and a role that could not be reached at
    all goes behind the others. These are what a liveness run re-fetches; every unit is an
    opportunity row, so a killed run simply re-selects what is due."""
    clock = datetime.fromisoformat((now or utcnow_iso()).replace("Z", "+00:00"))
    cutoff = clock - timedelta(days=cadence_days)
    strike_cutoff = clock - timedelta(hours=recheck_hours)
    # The due filter runs in SQL, BEFORE the limit, oldest check first (never checked ahead of
    # everything): limiting first and filtering in Python would leave every pursued opportunity
    # past the first `limit` rowids permanently unchecked. Stored timestamps are fixed-width ISO
    # UTC (db.base.iso), so the string comparison is a correct coarse filter; the exact parsed
    # comparison below still decides.
    cutoff_iso = iso(cutoff)
    strike_cutoff_iso = iso(strike_cutoff)
    striked = Opportunity.liveness_strikes >= 1
    tried = Setting.updated_at
    rows = (
        (
            await session.execute(
                select(Opportunity)
                .join(Pursuit, Pursuit.opportunity_id == Opportunity.id)
                .outerjoin(
                    Setting, Setting.key == literal(PREFIX).concat(cast(Opportunity.id, String))
                )
                .where(
                    Opportunity.liveness != "closed",
                    or_(
                        Opportunity.liveness_checked_at.is_(None),
                        and_(~striked, Opportunity.liveness_checked_at < cutoff_iso),
                        and_(striked, Opportunity.liveness_checked_at < strike_cutoff_iso),
                    ),
                    or_(
                        tried.is_(None),
                        func.json_extract(Setting.value, "$") == _UNREACHED,
                        tried > iso(clock),  # stamped by a clock that was ahead
                        and_(~striked, tried < cutoff_iso),
                        and_(striked, tried < strike_cutoff_iso),
                    ),
                )
                .order_by(
                    tried.asc().nulls_first(),
                    Opportunity.liveness_checked_at.asc().nulls_first(),
                    Opportunity.id,
                )
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )

    def _due(checked_at: str | None, strikes: int) -> bool:
        # Compare parsed datetimes, never raw ISO strings: a microsecond-bearing timestamp sorts
        # before a microsecond-free one lexically ('.' > '+'). A timestamp that will not parse is
        # treated as due (re-check rather than skip).
        if not checked_at:
            return True
        try:
            checked = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
            return checked < (strike_cutoff if strikes >= 1 else cutoff)
        except ValueError:
            return True

    return [o for o in rows if _due(o.liveness_checked_at, o.liveness_strikes or 0)]


async def run_liveness_cycle(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Any, http: Any, *,
    halted: Callable[[], bool] | None = None,
) -> dict:
    """One liveness pass for the serve loop: re-check everything due (per
    settings.liveness.cadence_days, or settings.liveness.recheck_hours for a row with one expired
    read) and fold the result into the ghost score. Each opportunity is
    its own transaction, so a kill mid-cycle loses nothing but the item in flight and the next pass
    re-selects what is still due (hard rule 5). One item failing is counted and logged; it never
    stops the cycle.

    A role that could not be reached waits only when another site answered after it in the same
    pass. Otherwise this computer may have lost its network, and it is asked again next pass."""
    cadence_days = int(settings.liveness.cadence_days)
    recheck_hours = int(settings.liveness.recheck_hours)
    counts = {"due": 0, "checked": 0, "closed": 0, "errors": 0}
    async with sessionmaker() as session:
        due_ids = [o.id for o in await due_for_liveness(
            session, cadence_days=cadence_days, recheck_hours=recheck_hours
        )]
    counts["due"] = len(due_ids)
    unreached: dict[int, str] = {}  # role id: its site, until another site answers
    for opp_id in due_ids:
        if halted is not None and halted():
            break  # stop, pause or a restore's hold: the rest stay due (#163 A3b)
        try:
            async with sessionmaker() as session:
                opp = await session.get(Opportunity, opp_id)
                if opp is None:
                    continue
                state = await check_liveness(session, http, opp)
                waits = await session.get(Setting, f"{PREFIX}{opp_id}")
                why = waits.value if waits is not None else None
                site = log_host(opp.url) if opp.url else None
                if site and why == _UNREACHED:
                    unreached[opp_id] = site
                elif site and why != _FAILED:  # an answer: the network was up
                    proven = [i for i, other in unreached.items() if other != site]
                    for i in proven:
                        await _wait(session, i, _FAILED)
                        del unreached[i]
                await recompute_ghost(session, opp)
                await session.commit()
            counts["checked"] += 1
            if state == "closed":
                counts["closed"] += 1
        except Exception as exc:  # one bad URL/row never stops the cadence pass
            counts["errors"] += 1
            log.warning(
                "liveness_item_error", opportunity_id=opp_id, error_type=type(exc).__name__
            )
            if isinstance(exc, SQLAlchemyError):
                continue  # our own database, not the site: the role stays due
            try:  # its own session: the failed one was rolled back
                async with sessionmaker() as session:
                    await _wait(session, opp_id, _FAILED)
                    await session.commit()
            except SQLAlchemyError as failed:  # it stays due; the others still get their turn
                log.warning(
                    "liveness_wait_error", opportunity_id=opp_id, error_type=type(failed).__name__
                )
    return counts
