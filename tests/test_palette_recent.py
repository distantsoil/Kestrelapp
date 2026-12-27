"""The palette's Recent list: the server gives the words, by id (D-SEC-39637).

The browser keeps only which roles and companies were opened. Their titles and names come from
the server each time, as the marks and Confidential mode show them now, and what no longer
exists is left out.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from tests import today_seed

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

TITLE = "Business Analyst II"
EMPLOYER = "Vantage Mutual"
SHOWN = "an invented insurer"


def setting(key: str, value) -> None:
    from kestrel import paths
    from kestrel.db.base import utcnow_iso

    conn = sqlite3.connect(str(paths.db_path()), timeout=10)
    try:
        conn.execute("INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, ?)",
                     (key, json.dumps(value), utcnow_iso()))
        conn.commit()
    finally:
        conn.close()


def mark_the_employer(monkeypatch) -> None:
    """Confidential mode on, with the seeded role's employer marked as the current one."""
    from kestrel.privacy import Employer, EmployerMap

    mapping = EmployerMap([Employer(EMPLOYER, SHOWN)])

    async def mapped(_session, **_kwargs):
        return mapping

    monkeypatch.setattr("kestrel.docs.current_employer.load_employer_map", mapped)
    setting("confidential_mode", True)


def org_id() -> int:
    from kestrel import paths

    conn = sqlite3.connect(str(paths.db_path()), timeout=10)
    try:
        return conn.execute("SELECT id FROM org WHERE name = ?", (EMPLOYER,)).fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def seeded(monkeypatch):
    from kestrel.web.app import build_app

    today_seed.pin_today(monkeypatch)
    ids = asyncio.run(today_seed.seed())
    with TestClient(build_app(worker=False)) as c:
        yield c, ids["quick"]


def _recent(c, roles=(), orgs=()):
    r = c.get("/palette/search", params={"roles": ",".join(map(str, roles)),
                                         "orgs": ",".join(map(str, orgs))})
    assert r.status_code == 200
    return r.json(), r.text


def test_the_server_gives_the_words_for_the_ids_and_leaves_out_what_is_gone(seeded):
    c, role = seeded
    body, _text = _recent(c, roles=[role, 987654], orgs=[org_id(), 987654])
    assert [(x["t"], x["href"]) for x in body["roles"]] == [(TITLE, f"/opportunities/{role}")]
    assert EMPLOYER in body["roles"][0]["s"]
    assert [(x["t"], x["href"]) for x in body["companies"]] == [(EMPLOYER, f"/orgs/{org_id()}")]


def test_the_words_are_the_ones_confidential_mode_shows_now(seeded, monkeypatch):
    """The reported case: the employer was marked after the role was opened."""
    c, role = seeded
    mark_the_employer(monkeypatch)
    body, text = _recent(c, roles=[role], orgs=[org_id()])
    assert EMPLOYER not in text
    assert [SHOWN in x["s"] for x in body["roles"]] == [True]
    assert [x["t"] for x in body["companies"]] == [SHOWN]


def test_ids_that_are_not_numbers_find_nothing(seeded):
    c, _role = seeded
    body, _text = _recent(c, roles=["x", "1 OR 1=1", ""], orgs=["-1"])
    assert body == {"roles": [], "companies": []}


def test_an_empty_search_says_nothing_about_the_mode(seeded, monkeypatch):
    c, _role = seeded
    mark_the_employer(monkeypatch)
    assert c.get("/palette/search", params={"q": ""}).json() == {"roles": [], "companies": []}
