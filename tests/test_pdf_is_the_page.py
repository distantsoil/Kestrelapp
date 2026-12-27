"""A PDF that leaves Kestrel says what the page says now (D-DOC-39781). The file is made again
whenever the page it was made from would print differently, whatever changed: a wording edited in
Documents, the header, the summary, the skills, a role, the look or confidential mode. A file with
no record of what it was made from is made again too, and when no PDF can be made the person is
told: the old file is never handed over. The PDF maker is a stand-in that keeps the page's HTML."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlalchemy import select

from kestrel import paths
from kestrel.db.models import (
    DocMaster,
    DocRender,
    DocSection,
    DocVariant,
    Letter,
    Opportunity,
    PrepPack,
    Setting,
)
from kestrel.docs import render as docrender
from kestrel.docs import service as docservice
from tests import prep_seed, role_seed, tailor_seed
from tests.test_tailor_screen import _all, _client, _config, _get, _sm

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

OLD_LINE = b"raising throughput 22%"


async def _wording(s, ids):
    v = (await s.execute(select(DocVariant).where(DocVariant.key == "t1"))).scalar_one()
    v.text = v.text.replace("22%", "12%")


async def _header(s, ids):
    m = await s.get(DocMaster, ids["master"])
    m.header = {**m.header, "email": "new.address@example.com"}


async def _summary(s, ids):
    m = await s.get(DocMaster, ids["master"])
    m.summary_variants = [{**v, "text": "A corrected summary."} for v in m.summary_variants]


async def _skills(s, ids):
    m = await s.get(DocMaster, ids["master"])
    m.skill_groups = [{**g, "items": ["Corrected skill"]} for g in m.skill_groups]


async def _role(s, ids):
    sec = (await s.execute(select(DocSection).order_by(DocSection.id))).scalars().first()
    sec.title = "Senior Corrected Analyst"


async def _links(s, ids):
    m = await s.get(DocMaster, ids["master"])
    m.header = {**m.header, "links": ["https://example.com/jordan"]}


async def _look(s, ids):
    (await s.get(DocMaster, ids["master"])).look = {"margins": "narrow"}


async def _confidential(s, ids):
    s.add(Setting(key="confidential_mode", value=True))


EDITS = {
    "wording": (_wording, b"raising throughput 12%", OLD_LINE),
    "header": (_header, b"new.address@example.com", b"jordan.rivera@example.com"),
    "summary": (_summary, b"A corrected summary.", b"turns messy spreadsheets"),
    "skills": (_skills, b"Corrected skill", b"Forecasting, Excel"),
    "role": (_role, b"Senior Corrected Analyst", None),
    "links": (_links, b"example.com/jordan", None),
    "look": (_look, b"margin: 0.35in", None),
    "confidential": (_confidential, b"A regional food distributor", b"Meadowbrook Foods"),
}


async def _edit(change, ids) -> None:
    async with _sm()() as s:
        await change(s, ids)
        await s.commit()


async def _tailored() -> dict[str, int]:
    return await tailor_seed.seed_async(config={"summary": "sum_a"})


@pytest.mark.parametrize("what", list(EDITS))
async def test_download_follows_every_kind_of_edit(what, fake_pdf_maker):
    change, new, old = EDITS[what]
    ids = await _tailored()
    url = f"/renders/{ids['render']}/download"
    with _client() as c:
        before = c.get(url)
        assert before.status_code == 200 and new not in before.content
        assert old is None or old in before.content
        await _edit(change, ids)
        after = c.get(url)
    assert after.status_code == 200 and new in after.content
    assert old is None or old not in after.content


async def test_the_documents_page_edit_reaches_the_download(fake_pdf_maker):
    """The reported case, through the page's own save."""
    ids = await _tailored()
    line = next(v for v in await _all(DocVariant) if v.key == "t1")
    with _client() as c:
        c.get(f"/renders/{ids['render']}/download")
        saved = c.post(f"/documents/variant/{line.id}",
                       data={"text": line.text.replace("22%", "12%")})
        assert saved.status_code == 200
        page = c.get(f"/renders/{ids['render']}").text
        got = c.get(f"/renders/{ids['render']}/download")
    assert "raising throughput 12%" in page and 'data-stale="1"' in page
    assert b"raising throughput 12%" in got.content and OLD_LINE not in got.content


async def test_an_unchanged_page_is_printed_once(fake_pdf_maker):
    ids = await _tailored()
    with _client() as c:
        first = c.get(f"/renders/{ids['render']}/download").content
        assert c.get(f"/renders/{ids['render']}/download").content == first
        assert 'data-stale="0"' in c.get(f"/renders/{ids['render']}").text
    assert len(fake_pdf_maker) == 1


async def _old_file(render_id: int) -> Path:
    folder = paths.documents_dir()
    folder.mkdir(parents=True, exist_ok=True)
    old = folder / "from_an_earlier_version.pdf"
    old.write_bytes(b"%PDF-1.4 an old file")
    async with _sm()() as s:
        (await s.get(DocRender, render_id)).pdf_path = str(old)
        await s.commit()
    return old


async def test_a_file_with_no_record_is_made_again(fake_pdf_maker):
    ids = await _tailored()
    await _old_file(ids["render"])
    with _client() as c:
        got = c.get(f"/renders/{ids['render']}/download")
    assert got.status_code == 200 and b"an old file" not in got.content and OLD_LINE in got.content


async def _no_browser(html):
    raise RuntimeError("no browser here")


async def test_when_no_pdf_can_be_made_the_old_one_is_not_handed_over(fake_pdf_maker, monkeypatch):
    ids = await _tailored()
    with _client() as c:
        c.get(f"/renders/{ids['render']}/download")
        await _edit(_wording, ids)
        monkeypatch.setattr(docservice, "render_pdf", _no_browser)
        got = c.get(f"/renders/{ids['render']}/download")
    assert got.status_code == 503 and "Could not make the PDF" in got.text
    assert OLD_LINE not in got.content


async def test_a_document_made_by_the_app_is_recorded_when_it_is_made(fake_pdf_maker):
    """/renders/new and `kestrel render` both go through render_document."""
    ids = await _tailored()
    with _client() as c:
        made = c.get(f"/renders/new?master_id={ids['master']}&opportunity_id={ids['opp']}",
                     follow_redirects=False)
        url = f"{made.headers['location'].split('?')[0]}/download"
        assert c.get(url).status_code == 200 and len(fake_pdf_maker) == 1
        await _edit(_wording, ids)
        assert OLD_LINE not in c.get(url).content


async def test_a_choice_made_while_the_pdf_is_printed_is_kept(monkeypatch):
    ids = await _tailored()
    rid = ids["render"]

    async def slow(html):
        if (await _config(rid)).get("margins") != "narrow":
            async with _sm()() as s:
                r = await s.get(DocRender, rid)
                r.config = {**r.config, "margins": "narrow"}
                await s.commit()
        return docrender.RenderedPdf(pdf=b"%PDF-1.4\n" + html.encode(), page_count=1)

    monkeypatch.setattr(docservice, "render_pdf", slow)
    with _client() as c:
        c.get(f"/renders/{rid}/download")
        assert (await _config(rid))["margins"] == "narrow"
        assert b"margin: 0.35in" in c.get(f"/renders/{rid}/download").content


# ------------------------------------------------------------------------------- the letter
async def _letter() -> tuple[dict[str, int], str]:
    ids = await role_seed.seed_async()
    async with _sm()() as s:
        r = DocRender(opportunity_id=ids["strong"], doc_master_id=ids["master"],
                      template="cover_letter", config={"kind": "cover_letter"})
        s.add(r)
        await s.flush()
        s.add(Letter(render_id=r.id, opportunity_id=ids["strong"], kind="cover_letter",
                     body_md="Invented letter text.", generated_md="Invented letter text."))
        await s.commit()
        return ids, f"/opportunities/{ids['strong']}/role/cover-letter/{r.id}/download"


async def test_a_letter_follows_the_header_it_prints(fake_pdf_maker, monkeypatch):
    ids, url = await _letter()
    with _client() as c:
        first = c.get(url)
        assert first.status_code == 200 and b"new.address@example.com" not in first.content
        assert c.get(url).content == first.content and len(fake_pdf_maker) == 1
        await _edit(_header, ids)
        assert b"new.address@example.com" in c.get(url).content
        async with _sm()() as s:
            m = await s.get(DocMaster, ids["master"])
            m.header = {**m.header, "email": "third.address@example.com"}
            await s.commit()
        monkeypatch.setattr(docrender, "render_pdf", _no_browser)
        assert c.get(url).status_code == 503


async def test_making_a_pdf_again_never_writes_through_a_link(fake_pdf_maker, tmp_path):
    """The stored name can be a second name of someone else's file: refused, and left as it is.
    Each link has the name an earlier version wrote its file under, which it did in place."""
    ids, letter_url = await _letter()
    theirs = tmp_path / "theirs.pdf"
    theirs.write_bytes(b"%PDF-1.4 someone else's file")
    folder = paths.documents_dir()
    folder.mkdir(parents=True, exist_ok=True)
    async with _sm()() as s:
        for r in (await s.execute(select(DocRender))).scalars():
            r.filename = "Rivera_LarkspurLogistics_CoverLetter.pdf"
            link = folder / f"{r.id}_{r.filename}"
            os.link(theirs, link)
            r.pdf_path = str(link)
            r.config = {**(r.config or {}), "stale": True}
        await s.commit()
    with _client() as c:
        for url in (letter_url, f"/renders/{ids['render']}/download"):
            got = c.get(url)
            assert theirs.read_bytes() == b"%PDF-1.4 someone else's file", url
            assert got.status_code == 404 and "The PDF was not served" in got.text, url
    assert not fake_pdf_maker


# ---------------------------------------------------------------------------- the prep pack
async def test_the_prep_pack_follows_its_page(fake_pdf_maker, monkeypatch):
    await prep_seed.seed_async(with_pack=True)
    pack = (await _all(PrepPack))[0]
    url = f"/prep/{pack.id}/download"

    async def title(text):
        async with _sm()() as s:
            (await s.get(Opportunity, pack.opportunity_id)).title = text
            await s.commit()

    with _client() as c:
        assert 'data-testid="pp-pdf-ok"' in c.post(f"/prep/{pack.id}/pdf").text
        first = c.get(url)
        assert first.status_code == 200 and len(fake_pdf_maker) == 1
        old = Path((await _get(PrepPack, pack.id)).pdf_path)
        await title("Corrected Invented Title")
        again = c.get(url)
        assert b"Corrected Invented Title" in again.content and len(fake_pdf_maker) == 2
        kept = os.listdir(paths.prep_packs_dir())
        assert len(kept) == 1 and old.name not in kept
        await title("A Third Invented Title")
        monkeypatch.setattr(docrender, "render_pdf", _no_browser)
        refused = c.get(url)
    assert refused.status_code == 503 and "Could not make the PDF" in refused.text
    assert b"Corrected Invented Title" not in refused.content


async def test_a_prep_pack_with_no_record_is_made_again(fake_pdf_maker):
    await prep_seed.seed_async(with_pack=True)
    pack = (await _all(PrepPack))[0]
    folder = paths.prep_packs_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{pack.id}_prep_pack.pdf").write_bytes(b"%PDF-1.4 an old pack")
    async with _sm()() as s:
        (await s.get(PrepPack, pack.id)).pdf_path = str(folder / f"{pack.id}_prep_pack.pdf")
        await s.commit()
    with _client() as c:
        got = c.get(f"/prep/{pack.id}/download")
    assert got.status_code == 200 and b"an old pack" not in got.content
