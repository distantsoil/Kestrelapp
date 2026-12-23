"""What the person is told the diagnostics bundle leaves out agrees with what it holds (D-UI-205:
roles.json carries each role's title, organization and site by the owner's choice). Every place
that lists what is never included is checked against a bundle built from invented data: the
About page and README.txt (diagnostics.EXCLUDED), the Settings > Your data > Diagnostics card and
the user guide. Invented text only; nothing reaches a network."""

from __future__ import annotations

import asyncio
import json
import re
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, make_async_engine
from kestrel.db.models import Opportunity
from kestrel.services import diagnostics

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

_TITLE = "Senior Teapot Cartographer"
_ORG = "Quillfeather Mapworks"
_SITE = "quillfeather.example.org"
_BODY = "Posting body that must stay out of every member."
# Words that, in a "never included" list, deny a field roles.json carries.
_DENIES_ROLES = re.compile(r"\b(titles?|organi[sz]ations?|org names?|roles)\b", re.I)
_REPO = Path(__file__).resolve().parents[1]


async def _seed() -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    migrate.run_migrations()
    engine = make_async_engine(paths.db_path())
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        s.add(
            Opportunity(
                track="employment",
                opp_type="job_posting",
                title=_TITLE,
                org_name=_ORG,
                description_md=_BODY,
                stage="t1_pass",
                url=f"https://{_SITE}/jobs/42?ref=abc",
            )
        )
        await s.commit()
    await engine.dispose()
    forget_engine()


def _bundle(tmp_path, monkeypatch) -> dict[str, bytes]:
    from kestrel import doctor as doctor_mod
    from kestrel.config import get_settings

    def _no_doctor(*, quick: bool = False):
        raise RuntimeError("doctor skipped in this test")

    monkeypatch.setattr(doctor_mod, "run_doctor", _no_doctor)
    asyncio.run(_seed())
    paths.ensure_dirs()
    archive = diagnostics.build_bundle(get_settings(), out_dir=tmp_path / "bundle")
    with zipfile.ZipFile(archive) as zf:
        return {n: zf.read(n) for n in zf.namelist()}


def test_no_never_included_list_denies_what_roles_json_holds(tmp_path, monkeypatch):
    members = _bundle(tmp_path, monkeypatch)
    rows = json.loads(members["roles.json"])["rows"]
    row = next(r for r in rows if r["title"] == _TITLE)
    # The bundle does hold these (the owner's choice, D-UI-205), and never the posting text or
    # the full link.
    assert row["org"] == _ORG and row["site"] == _SITE
    for data in members.values():
        assert _BODY.encode() not in data and b"/jobs/42" not in data

    # About page and README.txt.
    for item in diagnostics.EXCLUDED:
        assert not _DENIES_ROLES.search(item), item
    readme = members["README.txt"].decode()
    never = readme.split("Never included")[1].split("\n\n")[0]
    assert not _DENIES_ROLES.search(never), never
    assert "roles.json" in readme

    # Settings > Your data > Diagnostics.
    from kestrel.web.app import build_app

    with TestClient(build_app(worker=False)) as c:
        page = c.get("/settings").text
    card = page.split('data-testid="st-diag"')[1].split("</section>")[0]
    out_box = card.split("st-lbox--out")[1].split("</ul>")[0]
    out_items = re.findall(r"</svg>([^<]*)</li>", out_box) or re.findall(r">([^<>]+)</li>", out_box)
    assert out_items, out_box
    for item in out_items:
        assert not _DENIES_ROLES.search(item), item

    # The user guide: no sentence about the diagnostics file denies roles after its negation.
    for rel in (
        "docs/guide/settings.md",
        "docs/guide/settings-reference.md",
        "docs/guide/about.md",
    ):
        lines = (_REPO / rel).read_text(encoding="utf-8").splitlines()
        sentences = [
            s
            for ln in lines
            if re.search(r"diagnostics|bundle", ln, re.I)
            for s in re.split(r"(?<=[.|])\s+", ln)
        ]
        denials = [
            s.split(" not ", 1)[-1].split(" never ", 1)[-1]
            for s in sentences
            if re.search(r"\b(?:not|never)\b", s)
        ]
        assert denials, rel  # each page says what the file leaves out
        bad = [d for d in denials if _DENIES_ROLES.search(d)]
        assert bad == [], (rel, bad)
