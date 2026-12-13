"""The in-app Help table of error codes (#174 task G, public mirror #149).

The Help page carries an "Error codes" reference article built from `kestrel.error_codes`, never
typed by hand. These tests prove it three ways: every registered code is on the page with its
registry text, a code added to or taken out of the registry changes the page with no other edit,
and no shipped Help source holds a literal code. Cloud-safe: no network, no model."""

from __future__ import annotations

import html
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kestrel import error_codes
from kestrel.error_codes import AREAS, CODES, RETIRED, ErrorCode, RetiredCode

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


@pytest.fixture
def keep_codes_order(monkeypatch):
    """Put CODES back in its own order after a test deletes an entry. monkeypatch restores a
    deleted key at the end of the dict, and tests/test_check_runner.py compares the registry's
    order, so a random order failed (#322, D-TEST-3310). Depends on monkeypatch so this runs
    first at teardown, and monkeypatch's re-insert then keeps the restored position."""
    order = dict(CODES)
    yield
    CODES.clear()
    CODES.update(order)

ROOT = Path(__file__).resolve().parents[1]
_CODE_SHAPE = re.compile(r"\b[A-Z]{3}-\d{3}\b")


def _body() -> str:
    from kestrel.web.app import build_app

    with TestClient(build_app(worker=False)) as c:
        return c.get("/help").text


def _article(body: str) -> str:
    """The hidden store's copy of the error codes article."""
    start = body.index('<article id="hp-a-fix-codes"')
    return body[start : body.index("</article>", start)]


def _fake(code: str = "APP-998") -> ErrorCode:
    return ErrorCode(code=code, area=code[:3], title="Invented table row",
                     meaning="Kestrel made up this row for a test.",
                     fix="Nothing, it is not real.", since="0.7.7")


def test_the_article_is_listed_in_troubleshooting_and_opens_in_the_reader():
    body = _body()
    assert 'data-help-article="fix:codes"' in body
    assert 'data-title="What an error code means"' in _article(body)


def test_every_registered_code_is_on_the_page_with_its_registry_text():
    article = _article(_body())
    text_only = html.unescape(article)
    assert CODES
    for code, entry in CODES.items():
        assert f'data-hp-anchor="{error_codes.anchor(code)}"' in article, code
        for text in (code, entry.title, entry.meaning, entry.fix):
            assert text in text_only, (code, text)


def test_the_table_is_grouped_by_area_in_registry_order():
    article = _article(_body())
    found = [a for a in AREAS if f'data-hp-area="{a}"' in article]
    assert found == [a for a in AREAS if any(e.area == a for e in CODES.values())]
    first, last = (article.index(f'data-hp-area="{a}"') for a in (found[0], found[-1]))
    assert first < last
    for area in found:
        assert AREAS[area] in html.unescape(article)


def test_a_code_added_to_the_registry_shows_with_no_other_edit(monkeypatch):
    entry = _fake()
    assert entry.code not in CODES
    monkeypatch.setitem(CODES, entry.code, entry)
    article = _article(_body())
    assert entry.code in article and entry.title in article
    assert entry.meaning in article and entry.fix in article
    assert 'data-hp-anchor="app-998"' in article


def test_a_code_taken_out_of_the_registry_leaves_the_page(monkeypatch, keep_codes_order):
    victim = sorted(CODES)[0]
    monkeypatch.delitem(CODES, victim)
    article = _article(_body())
    assert f'data-hp-anchor="{error_codes.anchor(victim)}"' not in article


def test_a_retired_code_is_listed_with_its_date(monkeypatch):
    entry = _fake("APP-997")
    monkeypatch.setitem(RETIRED, entry.code, RetiredCode(entry=entry, retired="2026-12-01"))
    article = _article(_body())
    assert 'data-hp-anchor="app-997"' in article and "2026-12-01" in article
    assert "Retired codes" in article


def test_the_article_links_nowhere_outside_the_app_and_does_not_claim_a_web_table():
    """The web table does not exist yet, so Help neither links to it nor says it is there."""
    article = _article(_body())
    assert not re.findall(r'href="https?://', article)
    assert "kestrelapp" not in article.lower()
    assert "Select a code to come to its entry here" in article


def test_the_troubleshooting_card_points_at_the_table():
    body = _body()
    card = body.split("hp-fly-wrong")[-1].split("hp-fly-promises")[0]
    assert 'data-help-article="fix:codes"' in card


def test_no_help_source_holds_a_literal_code():
    """The table is generated. A code typed into a template, the article list or the page module
    is a hand-written copy that would drift from the registry."""
    sources = [
        ROOT / "kestrel/web/templates/help.html",
        ROOT / "kestrel/web/templates/partials/help_ref_codes.html",
        ROOT / "kestrel/web/help_articles.py",
        ROOT / "kestrel/web/pages/help.py",
        ROOT / "kestrel/web/static/js/help.js",
    ]
    for path in sources:
        assert path.exists(), path
        assert not _CODE_SHAPE.findall(path.read_text(encoding="utf-8")), path


def test_the_article_text_is_plain_and_has_no_em_dash(monkeypatch):
    article = _article(_body())
    assert "—" not in article
    assert not re.search(r"<(script|style)\b|\sstyle=|\son[a-z]+=", article)
