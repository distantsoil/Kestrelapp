"""Reading a company board so that every job on it is kept or counted (D-SRC-39722).

`BoardRead` is the one way the boards with a list and a page per job are read. It keeps what was
read when a later page fails, stops at Kestrel's own limit, skips a record it cannot read, and says
each of those in the batch's notices, so the run is recorded as partial and never as complete.
`read_records` does the same for a board that answers with every job in one reply."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from contextlib import aclosing
from typing import Any

import httpx
import structlog

from kestrel.ingest.base import (
    PAGE_UNREAD,
    AdapterError,
    Notice,
    NoticeKind,
    PostingBatch,
    RawPosting,
    Unread,
    board_capped,
    failure_kind,
    list_short,
    list_stopped,
    rate_limited,
    records_skipped,
    server_error,
)

log = structlog.get_logger(__name__)

# What turning one odd record into a posting can raise: a number no float holds, a list where a
# text belongs, a date outside the calendar.
UNREADABLE = (ValueError, TypeError, AttributeError, LookupError, ArithmeticError, OSError)
_GIVE_UP_AFTER = 3  # 429s in a row (each already retried by the client) before asking no more
_MAX_BARE_PAGES = 20  # list pages with no job on them, so a board that repeats one cannot loop

Page = tuple[list, object, bool]  # the records, the board's own total if it gives one, more to ask


def read_records(
    board: str, where: str | None, records: Iterable[Any],
    convert: Callable[[Any], RawPosting | None],
) -> PostingBatch:
    """Every record as a posting; one that is not a record, has no id or cannot be read is
    counted, and the rest are kept."""
    batch = PostingBatch()
    odd = 0
    for record in records:
        posting = converted(board, lambda r=record: convert(r))
        if posting is None:
            odd += 1
        else:
            batch.append(posting)
    if odd:
        batch.add(records_skipped(board, odd, where, kept=bool(batch)))
    return batch


def converted(board: str, convert: Callable[[], RawPosting | None]) -> RawPosting | None:
    """The posting, or None when the record cannot be read as one (the caller counts it)."""
    try:
        return convert()
    except UNREADABLE as exc:
        log.warning("board.record_unreadable", board=board, error_type=type(exc).__name__)
        return None


class BoardRead:
    """One reading of one board: `pages` (or `take`) for the list, then `details` for the jobs."""

    def __init__(self, board: str, where: str, limit: int) -> None:
        self.board, self.where, self.limit = board, where, limit
        self.rows: list[Any] = []
        self._seen = 0  # different records the board sent, usable or not
        self._known: set[str] = set()  # the records seen, by the board's own id of each
        self._odd = 0
        self._total: int | None = None  # the board's own count, when it gives one
        self._more = False  # the board had more to give when the reading ended
        self._failure: AdapterError | None = None  # what ended the list part way

    def take(self, records: list, keep: Callable[[Any], bool | None],
             key: Callable[[Any], object] = repr) -> bool:
        """Take one reply's records; False when an earlier reply had every one of them. `keep`
        says True for a job, None for one the board does not show to the public, and False for a
        record that is not a job Kestrel can read. `key` is the board's own id of a job."""
        page: set[str] = set()
        for record in records:
            wanted = keep(record)
            ident = key(record) if wanted else None
            mark = repr(record) if ident in (None, "") else f"id {ident}"
            if mark in self._known or (wanted and mark in page):
                continue
            page.add(mark)
            self._seen += 1
            if wanted:
                self.rows.append(record)
            elif wanted is False:
                self._odd += 1
        self._known |= page
        return bool(page)

    async def pages(
        self, pages: AsyncGenerator[Page, None], keep: Callable[[Any], bool | None],
        key: Callable[[Any], object], *, by_token: bool = False,
    ) -> None:
        """Take the list page by page. A first page that fails is a failed fetch; a later one ends
        the list and keeps what was read.

        `by_token`: `more` is the board's own next-page token, which beats its total. Without one a
        total ends the list only when exactly that many jobs came: a board that has sent more than
        its total has shown the total wrong, so it is read until a page brings nothing new."""
        answered, bare = False, 0
        async with aclosing(pages):
            try:
                async for records, total, more in pages:
                    answered, before = True, len(self.rows)
                    fresh = self.take(records, keep, key)
                    bare += len(self.rows) == before
                    # The latest count wins; a 0 is no count (Workday may send one later on).
                    if isinstance(total, int) and not isinstance(total, bool) and total > 0:
                        self._total = total
                    self._more = more and (by_token or self._seen != self._total)
                    if records and not fresh:  # a page sent again: asking on brings nothing
                        self._more = self._more and by_token
                        return
                    if (not self._more or len(self.rows) >= self.limit
                            or bare >= _MAX_BARE_PAGES):
                        return
            except AdapterError as exc:
                if not answered:
                    raise
                log.warning("board.list_stopped", board=self.board, read=self._seen)
                self._failure = exc

    async def details(
        self,
        get: Callable[[Any], Awaitable[dict]],
        convert: Callable[[Any, dict], RawPosting],
    ) -> PostingBatch:
        """Read each job's own page and make the postings. A page that fails loses only its job."""
        batch, unread, slowed = PostingBatch(), Unread(), 0
        rows = self.rows[: self.limit]
        for n, row in enumerate(rows):
            if slowed == _GIVE_UP_AFTER:
                unread.counts[NoticeKind.RATE_LIMITED] += len(rows) - n
                break
            try:
                detail = await get(row)
            except PAGE_UNREAD as exc:
                kind = failure_kind(exc)
                unread.add(kind)
                slowed = slowed + 1 if kind is NoticeKind.RATE_LIMITED else 0
                continue
            slowed = 0
            posting = converted(self.board, lambda r=row, d=detail: convert(r, d))
            if posting is None:
                self._odd += 1
            else:
                batch.append(posting)
        said = self._list_notices(unread, bool(batch))  # may add to `unread`, so it goes first
        for notice in [*said, *unread.notices(self.board, self.where)]:
            batch.add(notice)
        return batch

    def _list_notices(self, unread: Unread, kept: bool) -> list[Notice]:
        """What the list left out. A 429 on the list joins the count of the 429s on the jobs."""
        out: list[Notice] = []
        not_sent = max(0, self._total - self._seen) if self._total is not None else 0
        if self._failure is not None:
            cause = self._failure.__cause__
            status = cause.response.status_code if isinstance(cause, httpx.HTTPStatusError) else 0
            if status == 429 and not_sent:
                unread.counts[NoticeKind.RATE_LIMITED] += not_sent
            elif status == 429:
                out.append(rate_limited(self.board, self.where))
            elif status >= 500:
                out.append(server_error(self.board, self.where, not_sent))
            else:
                out.append(list_stopped(self.board, self.where, not_sent))
        elif len(self.rows) >= self.limit:
            left = not_sent + len(self.rows) - self.limit
            if left or self._more:
                out.append(board_capped(self.board, self.where, self.limit, left))
        elif not_sent or self._more:
            out.append(list_short(self.board, self.where, not_sent))
        if self._odd:
            out.append(records_skipped(self.board, self._odd, self.where, kept=kept))
        return out
