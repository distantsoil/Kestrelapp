"""How a stored PDF is made, for a resume, a capability statement, a letter and a prep pack alike
(D-DOC-39787). The rule: a PDF that leaves Kestrel says what the page says now, and a print that
fails, is overtaken by a change or is cut short leaves the earlier file and its record whole. The
PDF maker is a stand-in that keeps the page's HTML."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from kestrel import paths
from kestrel.db.models import DocMaster, DocRender, DocVariant, Opportunity, PrepPack, Setting
from kestrel.docs import render as docrender
from kestrel.docs import service as docservice
from tests import prep_seed
from tests.symlink_probe import link_folder
from tests.test_pdf_is_the_page import _letter, _tailored
from tests.test_tailor_screen import _all, _client, _get, _sm

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

KINDS = ["resume", "statement", "letter", "pack"]
DOCUMENTS = KINDS[:3]
EMPLOYER = b"Meadowbrook Foods"
ORIGIN = {"Origin": "http://127.0.0.1:8765"}


@dataclass
class Stored:
    """One stored PDF of a kind: its download, its row, its folder and a word on its page that a
    test can change."""

    kind: str
    row_type: type
    row_id: int
    url: str
    word_id: int

    @property
    def folder(self) -> Path:
        return paths.prep_packs_dir() if self.kind == "pack" else paths.documents_dir()

    async def say(self, word: str) -> None:
        """Put `word` on the page: a pack's role title, or the email in a document's header."""
        async with _sm()() as s:
            if self.kind == "pack":
                (await s.get(Opportunity, self.word_id)).title = f"Invented {word}"
            else:
                m = await s.get(DocMaster, self.word_id)
                m.header = {**m.header, "email": f"{word}@example.com"}
            await s.commit()

    def get(self, client):
        """The person's download: a pack that has no file yet is made by its button first."""
        got = client.get(self.url)
        if self.kind == "pack" and got.status_code == 404:
            client.post(f"/prep/{self.row_id}/pdf")
            got = client.get(self.url)
        return got

    async def row(self):
        return await _get(self.row_type, self.row_id)

    async def path(self) -> Path:
        return Path((await self.row()).pdf_path)

    def files(self) -> dict[str, bytes]:
        if not self.folder.is_dir():
            return {}
        return {n: (self.folder / n).read_bytes() for n in sorted(os.listdir(self.folder))}


async def _stored(kind: str) -> Stored:
    if kind == "pack":
        await prep_seed.seed_async(with_pack=True)
        pack = (await _all(PrepPack))[0]
        return Stored(kind, PrepPack, pack.id, f"/prep/{pack.id}/download", pack.opportunity_id)
    if kind == "letter":
        ids, url = await _letter()
        return Stored(kind, DocRender, int(url.split("/")[-2]), url, ids["master"])
    ids = await _tailored()
    if kind == "statement":
        async with _sm()() as s:
            (await s.get(DocMaster, ids["master"])).doc_kind = "capability_statement"
            await s.commit()
    return Stored(kind, DocRender, ids["render"], f"/renders/{ids['render']}/download",
                  ids["master"])


def _maker(monkeypatch, make) -> None:
    """Use `make` wherever the code looks the PDF maker up."""
    monkeypatch.setattr(docrender, "render_pdf", make)
    monkeypatch.setattr(docservice, "render_pdf", make)


def _no_room(monkeypatch) -> None:
    """The disk is full: a PDF being written gets its first bytes down and no more."""
    def short(self, data):
        with open(self, "wb") as f:
            f.write(data[:20])
        raise OSError(errno.ENOSPC, "No space left on device")

    def flushed(fd):
        os.ftruncate(fd, 20)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", short)
    monkeypatch.setattr(os, "fsync", flushed)


# ------------------------------------------------------------------ a print that does not finish
@pytest.mark.parametrize("what", ["full disk", "busy database"])
@pytest.mark.parametrize("kind", KINDS)
async def test_a_print_that_cannot_be_kept_leaves_the_earlier_one_whole(
        kind, what, fake_pdf_maker, monkeypatch):
    it = await _stored(kind)
    await it.say("amber")
    print_it = docrender.render_pdf
    busy = sqlite3.connect(paths.db_path(), check_same_thread=False, isolation_level=None)

    async def then_locked(html):
        busy.execute("BEGIN IMMEDIATE")
        return await print_it(html)

    with _client() as c:
        first = it.get(c)
        assert first.status_code == 200 and b"amber" in first.content
        files, stored = it.files(), await it.path()
        await it.say("basil")
        with monkeypatch.context() as m:
            if what == "full disk":
                _no_room(m)
            else:
                _maker(m, then_locked)
            refused = it.get(c)
        if busy.in_transaction:
            busy.execute("ROLLBACK")
        busy.close()
        assert refused.status_code == 503 and "Could not make the PDF" in refused.text
        assert await it.path() == stored
        assert it.files() == files, "the earlier file changed, or a piece of the new one stayed"
        await it.say("amber")
        assert it.get(c).content == first.content, "the earlier file is not the one it says"
        await it.say("basil")
        assert b"basil" in it.get(c).content


async def test_hiding_the_employer_holds_after_a_print_the_database_refused(
        fake_pdf_maker, monkeypatch):
    """Hide the employer and download; show it, and a download fails on a busy database; hide it
    again: the next download must not name the employer."""
    it = await _stored("resume")
    print_it = docservice.render_pdf
    privacy = f"/renders/{it.row_id}/privacy"
    busy = sqlite3.connect(paths.db_path(), check_same_thread=False, isolation_level=None)

    async def then_locked(html):
        busy.execute("BEGIN IMMEDIATE")
        return await print_it(html)

    with _client() as c:
        c.post(privacy, data={"on": "1"})
        assert EMPLOYER not in c.get(it.url).content
        c.post(privacy, data={"on": "0"})
        with monkeypatch.context() as m:
            _maker(m, then_locked)
            assert c.get(it.url).status_code == 503
        busy.execute("ROLLBACK")
        busy.close()
        c.post(privacy, data={"on": "1"})
        hidden = c.get(it.url)
    assert hidden.status_code == 200 and EMPLOYER not in hidden.content


_CUT_SHORT = """
import os, sys
from pathlib import Path
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.testclient import TestClient
from kestrel.docs import render as docrender, service as docservice
from kestrel.web.app import build_app

step, url = sys.argv[1:]
moved = []

async def fake(html):
    if step == "printing":
        os._exit(9)
    return docrender.RenderedPdf(pdf=b"%PDF-1.4\\n" + html.encode("utf-8"), page_count=1)

docrender.render_pdf = docservice.render_pdf = fake
move, commit, write = os.replace, AsyncSession.commit, Path.write_bytes

def writing(self, data):
    with open(self, "wb") as f:
        f.write(data[:20])
    os._exit(9)

def flushing(fd):
    os.ftruncate(fd, 20)
    os._exit(9)

def moving(src, dst, **kw):
    if step == "written":
        os._exit(9)
    move(src, dst, **kw)
    moved.append(dst)
    if step == "moved":
        os._exit(9)

async def saving(self):
    await commit(self)
    if moved and step == "saved":
        os._exit(9)

if step == "writing":
    Path.write_bytes, os.fsync = writing, flushing
os.replace, AsyncSession.commit = moving, saving
with TestClient(build_app(worker=False), base_url="http://127.0.0.1:8765",
                client=("127.0.0.1", 50000)) as c:
    got = c.get(url)
    print(got.status_code, got.text[:300], file=sys.stderr)
"""


@pytest.mark.parametrize("step", ["printing", "writing", "written", "moved", "saved"])
@pytest.mark.parametrize("kind", ["resume", "letter", "pack"])
async def test_a_crash_at_any_step_leaves_a_whole_file_on_record(kind, step, fake_pdf_maker):
    it = await _stored(kind)
    await it.say("amber")
    with _client() as c:
        first = it.get(c).content
        before = await it.path()
        await it.say("basil")
    done = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", _CUT_SHORT, step, it.url],
        cwd=Path(__file__).parents[1], capture_output=True, text=True, encoding="utf-8",
        timeout=120)
    assert done.returncode == 9, f"it never got to that step: {done.stderr[-2000:]}"
    on_record = await it.path()
    kept = on_record.read_bytes()
    assert (on_record, kept) == (before, first) or (step == "saved" and b"basil" in kept)
    with _client() as c:
        assert b"basil" in it.get(c).content
        await it.say("amber")
        assert it.get(c).content == first


# --------------------------------------------------------------------- a change during the print
async def _wording(it: Stored) -> None:
    async with _sm()() as s:
        v = (await s.execute(select(DocVariant).where(DocVariant.key == "t1"))).scalar_one()
        v.text = v.text.replace("22%", "12%")
        await s.commit()


async def _hide_employer(it: Stored) -> None:
    async with _sm()() as s:
        r = await s.get(DocRender, it.row_id)
        r.config = {**r.config, "redact_orgs": True}
        await s.commit()


async def _confidential(it: Stored) -> None:
    async with _sm()() as s:
        s.add(Setting(key="confidential_mode", value=True))
        await s.commit()


async def _word(it: Stored) -> None:
    await it.say("basil")


CHANGES = [("resume", _wording, b"throughput 22%"), ("resume", _hide_employer, EMPLOYER),
           ("resume", _confidential, EMPLOYER), *((k, _word, b"amber") for k in KINDS)]


@pytest.mark.parametrize(("kind", "change", "old"), CHANGES,
                         ids=[f"{k}-{f.__name__.strip('_')}" for k, f, _old in CHANGES])
async def test_a_change_during_the_print_is_in_the_file(kind, change, old, fake_pdf_maker,
                                                        monkeypatch):
    it = await _stored(kind)
    await it.say("slate")
    print_it, changed = docrender.render_pdf, []

    async def meanwhile(html):
        if not changed:
            changed.append(html)
            await change(it)
        return await print_it(html)

    with _client() as c:
        it.get(c)
        await it.say("amber")
        _maker(monkeypatch, meanwhile)
        got = it.get(c)
    assert got.status_code == 200 and old in changed[0].encode() and old not in got.content


@pytest.mark.parametrize("kind", KINDS)
async def test_a_page_that_never_holds_still_is_refused(kind, fake_pdf_maker, monkeypatch):
    it = await _stored(kind)
    await it.say("slate")
    print_it, prints = docrender.render_pdf, []

    async def always(html):
        prints.append(html)
        await it.say(f"change{len(prints)}")
        return await print_it(html)

    with _client() as c:
        first = it.get(c)
        files = it.files()
        await it.say("amber")
        with monkeypatch.context() as m:
            _maker(m, always)
            got = it.get(c)
        assert got.status_code == 503 and "Could not make the PDF" in got.text
        assert "try again in a moment" in got.text
        assert len(prints) == 3 and it.files() == files
        await it.say("slate")
        assert it.get(c).content == first.content


@pytest.mark.parametrize("first", [0, 20, 40])
@pytest.mark.parametrize("kind", KINDS)
async def test_two_downloads_with_a_change_between_both_give_the_new_page(
        kind, first, fake_pdf_maker, monkeypatch):
    """Sixty rounds: which of two prints finishes first is not in the test's hands. In three
    parts, because sixty in one test took 43 s of its 60 s on Windows (D-TEST-40271)."""
    from kestrel.web.app import build_app

    it = await _stored(kind)
    print_it = docrender.render_pdf
    with _client() as c:
        it.get(c)
    wrong: list[str] = []
    transport = httpx.ASGITransport(app=build_app(worker=False), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN["Origin"]) as c:
        for n in range(first, first + 20):
            await it.say(f"before{n}x")
            gate, waiting = asyncio.Event(), asyncio.Queue()

            async def held(html, gate=gate, waiting=waiting):
                waiting.put_nowait(html)
                await gate.wait()
                return await print_it(html)

            _maker(monkeypatch, held)
            one = asyncio.create_task(c.get(it.url))
            await waiting.get()  # its print has started
            await it.say(f"after{n}x")
            two = asyncio.create_task(c.get(it.url))
            await waiting.get()
            gate.set()
            replies = [*await asyncio.gather(one, two)]
            _maker(monkeypatch, print_it)
            replies.append(await c.get(it.url))
            wrong += [f"round {n}, reply {i}: {r.status_code}" for i, r in enumerate(replies)
                      if r.status_code != 200 or f"after{n}x".encode() not in r.content]
    assert not wrong, wrong


# -------------------------------------------------------------- what is stored, and what is not
async def test_a_pack_whose_file_is_gone_is_made_again(fake_pdf_maker):
    """Its page did not change, so the new file has the name of the missing one."""
    it = await _stored("pack")
    with _client() as c:
        it.get(c)
        (await it.path()).unlink()
        for _press in range(3):
            assert 'data-testid="pp-pdf-ok"' in c.post(f"/prep/{it.row_id}/pdf").text
            assert c.get(it.url).status_code == 200


@pytest.mark.parametrize("kind", KINDS)
async def test_a_file_an_earlier_version_made_is_never_taken_for_the_page(kind, fake_pdf_maker):
    """Earlier versions wrote `<id>_<name>.pdf` in place, some with a digest in the row beside
    it. It is printed again, and the older file goes."""
    it = await _stored(kind)
    with _client() as c:
        c.get(it.url)
        name = "prep_pack.pdf" if kind == "pack" else "Rivera_Larkspur_Role.pdf"
        it.folder.mkdir(parents=True, exist_ok=True)
        old = it.folder / f"{it.row_id}_{name}"
        old.write_bytes(b"%PDF-1.4 an old file")
        async with _sm()() as s:
            row = await s.get(it.row_type, it.row_id)
            row.pdf_path = str(old)
            if kind != "pack":
                row.config = {**row.config, "pdf_digest": "0" * 64}
            await s.commit()
        await it.say("current")
        got = c.get(it.url)
    assert got.status_code == 200 and b"current" in got.content
    assert await it.path() != old
    assert it.files().get(old.name) is None


# ------------------------------------------------ one file for a document, none after its delete
DIGEST = "0123456789abcdef"
RECORD = {DocRender: "UPDATE doc_render SET pdf_path = ? WHERE id = ?",
          PrepPack: "UPDATE prep_pack SET pdf_path = ? WHERE id = ?"}


async def _others(it: Stored, tmp_path: Path) -> set[str]:
    """Files in the folder that are not this row's to remove, or that a record names."""
    it.folder.mkdir(parents=True, exist_ok=True)
    named = f"{it.row_id}_{DIGEST}_named.pdf"
    stay = {f"{it.row_id}2_{DIGEST}_x.pdf", f"0{it.row_id}_{DIGEST}_x.pdf", "notes.pdf", named,
            f"{it.row_id}_my own notes.pdf"}
    for name in stay:
        (it.folder / name).write_bytes(b"%PDF-1.4 not to remove")
    async with _sm()() as s:
        for word in ("x.pdf", "named.pdf"):  # records of another kind of PDF count too
            row_id = f"{it.row_id}2" if word == "x.pdf" else it.row_id
            opp = Opportunity(track="employment", opp_type="job_posting", title="Invented role",
                              org_name="Larkspur", description_md="x")
            s.add(opp)
            await s.flush()
            s.add(PrepPack(opportunity_id=opp.id, content_md="Invented.",
                           pdf_path=str(it.folder / f"{row_id}_{DIGEST}_{word}")))
        await s.commit()
    theirs = tmp_path / "theirs.pdf"
    theirs.write_bytes(b"someone else's file")
    with contextlib.suppress(OSError):  # Windows may refuse to make a link
        os.symlink(theirs, it.folder / f"{it.row_id}_{DIGEST}_link.pdf")
        stay.add(f"{it.row_id}_{DIGEST}_link.pdf")
    return stay


def _delete(it: Stored, client) -> None:
    """The person deletes the document, and is told that it went."""
    if it.kind == "letter":
        done = client.post(it.url.replace("/download", "/discard"))
        assert "Draft discarded." in done.headers["hx-trigger"]
    else:
        done = client.post(f"/documents/{it.word_id}/delete")
        assert done.headers["hx-redirect"].startswith("/documents")


@contextlib.contextmanager
def _in_a_viewer(path: Path):
    """The file is open in a program that keeps others from removing it: for real on Windows, by
    a refusal elsewhere, where the system has no such thing."""
    if sys.platform == "win32":
        with open(path, "rb"):
            yield
        return
    unlink = Path.unlink

    def refused(self, *a, **kw):
        if self.name == path.name:
            raise PermissionError(errno.EACCES, "in use")
        return unlink(self, *a, **kw)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(Path, "unlink", refused)
        yield


@pytest.mark.parametrize("kind", KINDS)
async def test_twelve_edits_leave_one_file(kind, fake_pdf_maker, tmp_path):
    it = await _stored(kind)
    with _client() as c:
        stay = set(it.files()) | await _others(it, tmp_path)
        for n in range(12):
            await it.say(f"word{n}x")
            assert it.get(c).status_code == 200
    left = set(it.files()) - stay
    assert left == {(await it.path()).name} and stay <= set(it.files())
    assert b"word11x" in (await it.path()).read_bytes()
    assert (tmp_path / "theirs.pdf").read_bytes() == b"someone else's file"


@pytest.mark.parametrize("kind", DOCUMENTS)
async def test_a_deleted_document_leaves_no_file(kind, fake_pdf_maker, tmp_path):
    it = await _stored(kind)
    with _client() as c:
        stay = await _others(it, tmp_path)
        before = set(it.files())
        await it.say("amber")
        it.get(c)
        (it.folder / f"{it.row_id}_{DIGEST}_older.pdf").write_bytes(b"%PDF-1.4 an older one")
        _delete(it, c)
    assert await it.row() is None
    assert set(it.files()) == before >= stay


async def test_a_saved_letter_text_leaves_no_file_of_the_old_text(fake_pdf_maker):
    it = await _stored("letter")
    with _client() as c:
        it.get(c)
        (it.folder / f"{it.row_id}_{DIGEST}_older.pdf").write_bytes(b"%PDF-1.4 an older one")
        c.post(it.url.replace("/download", "/save"), data={"body_md": "My own invented words."})
    assert not [n for n in it.files() if n.startswith(f"{it.row_id}_")]


@pytest.mark.parametrize("then", ["save", "start"])
@pytest.mark.parametrize("kind", KINDS)
async def test_an_older_file_open_in_a_viewer_goes_later(kind, then, fake_pdf_maker):
    it = await _stored(kind)
    with _client() as c:
        await it.say("amber")
        it.get(c)
        older = await it.path()
        await it.say("basil")
        with _in_a_viewer(older):
            got = it.get(c)
            assert got.status_code == 200 and b"basil" in got.content and older.exists()
        if then == "save":
            await it.say("cedar")
        assert it.get(c).status_code == 200  # with no change this is the stored file
    if then == "start":
        with _client():
            pass
    assert not older.exists() and (await it.path()).is_file()


@pytest.mark.parametrize("kind", DOCUMENTS)
async def test_a_deleted_documents_file_open_in_a_viewer_goes_at_the_next_start(
        kind, fake_pdf_maker):
    it = await _stored(kind)
    with _client() as c:
        it.get(c)
        open_file = await it.path()
        with _in_a_viewer(open_file):
            _delete(it, c)
            assert open_file.exists()
    with _client():
        pass
    assert not open_file.exists()


@pytest.mark.parametrize("kind", KINDS)
async def test_a_start_removes_only_files_whose_name_proves_whose_they_were(
        kind, fake_pdf_maker, tmp_path):
    it = await _stored(kind)
    with _client() as c:
        it.get(c)
    stay = await _others(it, tmp_path) | {(await it.path()).name, "900_Rivera_Larkspur_Role.pdf"}
    (it.folder / "900_Rivera_Larkspur_Role.pdf").write_bytes(b"%PDF-1.4 from an earlier version")
    gone = {f"900_{DIGEST}_Rivera_Larkspur_Role.pdf", f"{it.row_id}_{DIGEST}_older.pdf"}
    for name in gone:
        (it.folder / name).write_bytes(b"%PDF-1.4 left behind")
    with _client():
        pass
    assert stay <= set(it.files()) and not gone & set(it.files())


async def test_a_start_removes_nothing_through_a_linked_folder(fake_pdf_maker, tmp_path):
    it = await _stored("resume")
    theirs = tmp_path / "their folder"
    theirs.mkdir()
    (theirs / f"900_{DIGEST}_x.pdf").write_bytes(b"%PDF-1.4 theirs")
    if it.folder.is_dir():
        it.folder.rename(tmp_path / "moved")
    link_folder(it.folder, theirs)
    with _client():
        pass
    assert (theirs / f"900_{DIGEST}_x.pdf").exists()


@pytest.mark.parametrize("kind", KINDS)
async def test_a_download_whose_file_is_replaced_as_it_reads_is_answered(
        kind, fake_pdf_maker, monkeypatch):
    """It has read the row; another save records a new file and removes the one it will open."""
    it = await _stored(kind)
    read, moved = paths.read_servable_why, []

    def replaced(path, root, *a):
        if not moved:
            moved.append(path)
            other = path.with_name(path.name.replace(".pdf", "2.pdf"))
            other.write_bytes(path.read_bytes())
            with contextlib.closing(sqlite3.connect(paths.db_path())) as con, con:
                con.execute(RECORD[it.row_type], (str(other), it.row_id))
            path.unlink()
        return read(path, root, *a)

    with _client() as c:
        first = it.get(c)
        monkeypatch.setattr(paths, "read_servable_why", replaced)
        got = c.get(it.url)
    assert moved and got.status_code == 200 and got.content == first.content


@pytest.mark.parametrize("kind", KINDS)
async def test_a_print_about_to_be_recorded_is_not_removed(kind, fake_pdf_maker):
    """Another print holds the lock: its file is in place and its row not saved yet."""
    from kestrel.docs.stored_pdf import clear_at_start

    it = await _stored(kind)
    with _client() as c:
        it.get(c)
    placed = it.folder / f"{it.row_id}_{DIGEST}_x.pdf"
    with contextlib.closing(sqlite3.connect(paths.db_path(), isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        placed.write_bytes(b"%PDF-1.4 a new print")
        async with _sm()() as s:
            start = asyncio.create_task(clear_at_start(s))
            await asyncio.sleep(0.5)
            assert placed.exists() and not start.done()
            other.execute(RECORD[it.row_type], (str(placed), it.row_id))
            other.execute("COMMIT")
            await start
    assert placed.exists() and await it.path() == placed


async def test_a_pack_never_removes_a_file_that_is_not_its_own(fake_pdf_maker):
    """A restored row can name another pack's file."""
    it = await _stored("pack")
    it.folder.mkdir(parents=True, exist_ok=True)
    other = it.folder / f"{it.row_id + 7}_0123456789abcdef_prep_pack.pdf"
    other.write_bytes(b"%PDF-1.4 another pack")
    async with _sm()() as s:
        (await s.get(PrepPack, it.row_id)).pdf_path = str(other)
        await s.commit()
    with _client() as c:
        got = c.get(it.url)
    assert got.status_code == 200 and b"another pack" not in got.content
    assert other.read_bytes() == b"%PDF-1.4 another pack"


@pytest.mark.parametrize("kind", KINDS)
async def test_only_kestrels_own_unfinished_prints_are_cleared_away(kind, fake_pdf_maker):
    it = await _stored(kind)
    it.folder.mkdir(parents=True, exist_ok=True)
    left = "9_0123456789abcdef.89abcdef.part"  # from a print that was cut short
    under_way = "9_0123456789abcdef.01234567.part"  # another print, at this moment
    theirs = ["notes.part", "9_Rivera_Larkspur_Role.pdf"]
    for name in (left, under_way, *theirs):
        (it.folder / name).write_bytes(b"%PDF-1.4 a piece")
    for name in (left, *theirs):
        os.utime(it.folder / name, (1, 1))
    with _client() as c:
        assert it.get(c).status_code == 200
    assert left not in it.files() and {under_way, *theirs} <= set(it.files())


@pytest.mark.parametrize("kind", KINDS)
async def test_a_link_in_the_place_of_the_new_file_is_replaced_not_written_through(
        kind, fake_pdf_maker, tmp_path):
    it = await _stored(kind)
    theirs = tmp_path / "theirs.pdf"
    theirs.write_bytes(b"someone else's file")
    await it.say("amber")
    with _client() as c:
        it.get(c)
        place = await it.path()
        await it.say("basil")
        it.get(c)
        place.unlink(missing_ok=True)
        os.link(theirs, place)
        await it.say("amber")
        got = it.get(c)
    assert got.status_code == 200 and b"amber" in got.content
    assert theirs.read_bytes() == b"someone else's file"


# ---------------------------------------------------------------------------------- the names
@pytest.mark.parametrize("kind", DOCUMENTS)
async def test_the_name_offered_is_the_current_one_after_a_name_correction(kind, fake_pdf_maker):
    it = await _stored(kind)
    with _client() as c:
        assert "Rivera_" in it.get(c).headers["content-disposition"]
        async with _sm()() as s:
            m = await s.get(DocMaster, it.word_id)
            m.header = {**m.header, "name": "Jordan Corrected"}
            await s.commit()
        for _again in range(2):  # printed again, then the stored file
            named = it.get(c).headers["content-disposition"]
            assert "Corrected_" in named and "Rivera" not in named


@pytest.mark.parametrize("kind", ["resume", "statement"])
async def test_the_tailor_page_offers_the_current_name(kind, fake_pdf_maker):
    """The desktop app's Save dialog takes the name from the page's button."""
    it = await _stored(kind)
    with _client() as c:
        assert 'data-name="Rivera_' in c.get(f"/renders/{it.row_id}").text
        async with _sm()() as s:
            m = await s.get(DocMaster, it.word_id)
            m.header = {**m.header, "name": "Jordan Corrected"}
            await s.commit()
        assert 'data-name="Corrected_' in c.get(f"/renders/{it.row_id}").text


async def test_a_role_name_corrected_later_is_in_the_name_with_no_new_print(fake_pdf_maker):
    """The role is in a resume's file name and not on its page."""
    it = await _stored("resume")
    with _client() as c:
        it.get(c)
        async with _sm()() as s:
            (await s.get(DocRender, it.row_id)).opportunity_id = None
            await s.commit()
        assert "Rivera_General_Resume.pdf" in it.get(c).headers["content-disposition"]
    assert len(fake_pdf_maker) == 1


@pytest.mark.parametrize("kind", KINDS)
async def test_a_stored_name_shows_an_id_a_digest_and_the_file_name_only(kind, fake_pdf_maker):
    it = await _stored(kind)
    if kind == "resume":
        await _hide_employer(it)
    with _client() as c:
        it.get(c)
    name = (await it.path()).name
    assert re.fullmatch(rf"{it.row_id}_[0-9a-f]{{16}}_[\w-]+\.pdf", name), name
    assert "Meadowbrook" not in name
