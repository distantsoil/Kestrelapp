"""The one way Kestrel prints and keeps a PDF: a resume, a capability statement, a letter or a
prep pack (D-DOC-39787). A PDF that leaves Kestrel says what the page says now.

A print is written beside the finished files under a name of its own, read back, and moved into
place under a name that carries the digest of the page it was printed from. The name is the only
record of what a file says, so no file can be vouched for by something saved apart from it, and a
finished file is never written over. The page is read again under the database's write lock, right
before the row is saved: when it changed, the print is dropped and made again.

A document keeps one file. Once a new one is recorded the older ones go, and a deleted document's
all go (`remove_left`)."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kestrel import paths
from kestrel.db.models import DocRender, PrepPack

log = structlog.get_logger()

TRIES = 3  # prints, when the page changes during each one
_PART = re.compile(r"\d+_[0-9a-f]{16}\.[0-9a-f]{8}\.part")
# The names only Kestrel gives: this version's, and the one earlier versions gave every prep pack.
_OURS = re.compile(r"([1-9]\d*)_(?:[0-9a-f]{16}_.+|prep_pack)\.pdf")
_PART_LEFT_S = 3600  # a print moves its file within moments: older than this, it was cut short
_NAME_KEPT = 60  # of the file name, on disk: with the id and digest it stays under any limit


class PageKeepsChanging(RuntimeError):
    """The page changed during every print, so there is no PDF of the page as it is now."""


@dataclass(frozen=True)
class Page:
    html: str
    name: str  # the file name the person is offered


@dataclass(frozen=True)
class StoredPdf:
    """The PDF of the page as it is now, as bytes to hand over. `data` is None when the stored
    file, or its folder, is a link or otherwise not Kestrel's to serve: `why` says so."""

    row_id: int
    path: Path
    name: str
    data: bytes | None
    page_count: int | None = None
    why: str = ""


def digest_of(html: str) -> str:
    """What a file name says about the page it was printed from. It shows nothing of the page."""
    return hashlib.sha256(html.encode("utf-8")).hexdigest()[:16]


def digest_in(stored: str | None) -> str | None:
    """The digest a stored file's name carries; None for a file an earlier version made."""
    found = re.match(r"\d+_([0-9a-f]{16})_", Path(stored).name) if stored else None
    return found[1] if found else None


async def current_pdf(
    session: AsyncSession, row_type: Any, row_id: int | None, *, folder: Path,
    page: Callable[[AsyncSession, Any], Awaitable[Page | None]],
    print_pdf: Callable[[str], Awaitable[Any]],
    new_row: Callable[[], Any] | None = None,
) -> StoredPdf | None:
    """The stored PDF when its name says it was printed from the page as it is now, else a new
    print of it. None when the row, or what it is made of, is gone. `page` reads the page from the
    database through the session it is given, never from anything read earlier. With `new_row`
    there is no row yet: it is added with its file. Whatever fails raises, and leaves the earlier
    file and row as they were. Commits `session` first, so its own writes cannot hold the lock."""
    await session.commit()
    fresh = async_sessionmaker(session.bind, expire_on_commit=False)
    async with fresh() as s:
        row = None if new_row else await s.get(row_type, row_id)
        if row is None and not new_row:
            return None
        now = await page(s, row)
        if now is None:
            return None
        held = _held(row, now, folder) if row is not None else None
    if held is not None:
        return held
    if not _ready(folder):  # a link in its place: nothing is written through it
        return StoredPdf(row_id or 0, folder, now.name, None, why=paths.LEFT_OUT_FOLDER)
    for _try in range(TRIES):
        made = await print_pdf(now.html)
        part = folder / f"{int(row_id or 0)}_{digest_of(now.html)}.{secrets.token_hex(4)}.part"
        try:
            _write(part, made.pdf, folder)
            async with fresh() as s:
                row = await _locked(s, row_type, row_id, new_row)
                seen = await page(s, row) if row is not None else None
                if row is None or seen is None:
                    return None
                if seen.html != now.html:
                    now = seen
                    continue
                older = row.pdf_path
                target = folder / f"{row.id}_{digest_of(seen.html)}_{seen.name[-_NAME_KEPT:]}"
                _place(part, target, folder)
                row.pdf_path = str(target)
                if isinstance(row, DocRender):
                    row.filename, row.page_count = seen.name, made.page_count
                    row.config = {k: v for k, v in (row.config or {}).items()
                                  if k not in ("stale", "pdf_digest")}
                await s.commit()
            await remove_left(session, folder, [
                (row.id, older), (row.id, str(folder / f"{row.id}_{seen.name}"))])
            return StoredPdf(row.id, target, seen.name, made.pdf, made.page_count)
        finally:
            _remove(part)
    raise PageKeepsChanging


async def _locked(s: AsyncSession, row_type: Any, row_id: int | None,
                  new_row: Callable[[], Any] | None) -> Any:
    """The row, with the database's write lock held: nothing can change the page from here until
    the commit. None when the row is gone."""
    if new_row:
        row = new_row()
        s.add(row)
        await s.flush()
        return row
    await s.execute(update(row_type).where(row_type.id == row_id)
                    .values(pdf_path=row_type.pdf_path))
    return await s.get(row_type, row_id)


def _held(row: Any, now: Page, folder: Path) -> StoredPdf | None:
    """The stored file when it is of this page, or when it is refused; None when a print is due:
    no file, a file of another page, or one an earlier version made. A file that goes between the
    row and its reading (another save has just replaced it) is no file, never a refused one."""
    path = paths.confined_file(row.pdf_path, folder)
    if path is None or not path.is_file():
        return None
    data, why = paths.read_servable_why(path, folder)
    if data is None and not os.path.lexists(path):
        return None
    if data is None:
        return StoredPdf(row.id, path, now.name, None, why=why)
    if not data.startswith(b"%PDF") or not path.name.startswith(
            f"{row.id}_{digest_of(now.html)}_"):
        return None
    return StoredPdf(row.id, path, now.name, data, getattr(row, "page_count", None))


def _ready(folder: Path) -> bool:
    folder.mkdir(parents=True, exist_ok=True)
    if paths.own_folder(folder) is None:
        return False
    _clear_unfinished(folder)
    return True


def _write(part: Path, pdf: bytes, folder: Path) -> None:
    with open(part, "xb") as f:
        f.write(pdf)
        f.flush()
        os.fsync(f.fileno())
    if not pdf.startswith(b"%PDF") or paths.read_servable_why(part, folder)[0] != pdf:
        raise OSError(errno.EIO, "the PDF was not written whole")


def _place(part: Path, target: Path, folder: Path) -> None:
    """Move a finished print to its name. A file that is there already is of the same page (two
    downloads at once, or a page put back as it was) and stays; a link or an empty file does not."""
    def there() -> bool:
        return (paths.read_servable_why(target, folder)[0] or b"").startswith(b"%PDF")

    if there():
        return
    try:
        os.replace(part, target)
    except OSError:  # Windows refuses the second of two moves onto one name
        if not there():
            raise


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("stored_pdf_not_removed", error_type=type(exc).__name__)


def _clear_unfinished(folder: Path) -> None:
    """Remove what a print that was cut short left behind."""
    try:
        found = [p for p in folder.iterdir() if _PART.fullmatch(p.name)
                 and p.lstat().st_mtime < time.time() - _PART_LEFT_S]
    except OSError:  # another print moved its file meanwhile: the next print clears the rest
        return
    for path in found:
        _remove(path)


async def remove_left(session: AsyncSession, folder: Path,
                      gone: Sequence[tuple[int, str | None]], *, every_row: bool = False) -> None:
    """Remove the PDFs in `folder` that these rows left: the older ones of a row that has a new
    one, or all of a deleted row's. Each is (row id, the file it had on record). Call it after the
    commit; a file that cannot go now goes at the row's next save or at the next start.

    The records are read and the files removed under the database's write lock. A print puts its
    file in place and records it under that same lock, so a file no record names there is not
    about to be recorded. A download reads the whole file before it answers, and prints again when
    the file went first."""
    if not (gone or every_row) or paths.own_folder(folder) is None:
        return
    try:
        async with async_sessionmaker(session.bind)() as s:
            await s.execute(update(DocRender).where(DocRender.id == 0)
                            .values(pdf_path=DocRender.pdf_path))  # changes nothing: takes the lock
            recorded = [*(await s.execute(select(DocRender.pdf_path))).scalars(),
                        *(await s.execute(select(PrepPack.pdf_path))).scalars()]
            _remove_names(folder, gone, {_name(p) for p in recorded if p}, every_row)
    except SQLAlchemyError as exc:  # a busy database: what is left goes later
        log.warning("stored_pdf_clear_failed", error_type=type(exc).__name__)


async def clear_at_start(session: AsyncSession) -> None:
    """Remove what could not go when its document was saved or deleted (open in another program, or
    the app stopped first). Of a row that is gone, only a file whose name only Kestrel gives: one
    an earlier version named `<id>_<file name>` could be the person's own, and stays."""
    try:
        named = (await session.execute(select(DocRender.id, DocRender.filename))).all()
    except SQLAlchemyError as exc:
        log.warning("stored_pdf_clear_failed", error_type=type(exc).__name__)
        return
    documents = paths.documents_dir()
    await remove_left(session, documents, [
        (row_id, str(documents / f"{row_id}_{name}")) for row_id, name in named if name],
        every_row=True)
    await remove_left(session, paths.prep_packs_dir(), [], every_row=True)


def _name(stored: str) -> str:
    """A stored path's file name, compared without case, as Windows and macOS do."""
    return re.split(r"[\\/]", stored)[-1].casefold()


def _remove_names(folder: Path, gone: Sequence[tuple[int, str | None]], recorded: set[str],
                  every_row: bool) -> None:
    ids = {str(row_id) for row_id, _stored in gone}
    had = set()  # files these rows had on record, under their own id
    for row_id, stored in gone:
        path = paths.confined_file(stored, folder)
        if path is not None and path.parent == folder.resolve() and path.name.startswith(
                f"{row_id}_"):
            had.add(path.name)
    try:
        found = [e.name for e in os.scandir(folder) if e.is_file(follow_symlinks=False)]
    except OSError as exc:
        log.warning("stored_pdf_not_removed", error_type=type(exc).__name__)
        return
    for name in found:
        ours = _OURS.fullmatch(name)
        own = name in had or (ours is not None and (every_row or ours[1] in ids))
        if own and name.casefold() not in recorded:
            _remove(folder / name)
