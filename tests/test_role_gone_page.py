"""A page visit to a role Kestrel does not have (D-ERR-17403, issue 174).

The Role page, its tab addresses and Practice are opened by plain links (in the app, from a
notification, from the extension's "open in Kestrel"). For a role that is not there, a page visit
gets a page inside the app frame: it says so, offers the way back to Pipeline and shows code
APP-003 linked to Help, with status 404. An htmx request, or a caller that does not ask for HTML,
keeps the bare "Not found" it always had, so no whole page is swapped into a fragment.
Offline: no network, no browser."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kestrel.error_codes import CODES

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

ROOT = Path(__file__).resolve().parents[1]
MISSING = 987654
PAGE = {"Accept": "text/html,application/xhtml+xml"}
PATHS = [
    f"/opportunities/{MISSING}",
    f"/opportunities/{MISSING}/posting",
    f"/opportunities/{MISSING}/history",
    f"/mock/{MISSING}",
]


def _client() -> TestClient:
    from kestrel.db import migrate
    from kestrel.web.app import build_app

    migrate.run_migrations()
    return TestClient(build_app(worker=False))


@pytest.mark.parametrize("path", PATHS)
def test_a_page_visit_gets_a_page_in_the_app_that_says_so_with_its_code(path):
    with _client() as c:
        r = c.get(path, headers=PAGE)
    assert r.status_code == 404
    body = r.text
    assert '<main class="container" data-k-page="gone">' in body
    assert 'data-testid="gone-page"' in body
    assert "<h1 class=\"sf-err-title\">This role is not in Kestrel</h1>" in body
    assert 'data-testid="gone-code" href="/help#app-003">Code APP-003<' in body
    assert 'href="/opportunities" data-testid="gone-back">Back to Pipeline</a>' in body


@pytest.mark.parametrize("path", PATHS)
def test_an_htmx_request_keeps_the_bare_not_found(path):
    with _client() as c:
        r = c.get(path, headers={**PAGE, "HX-Request": "true"})
    assert (r.status_code, r.text) == (404, "Not found")


@pytest.mark.parametrize("path", PATHS)
def test_a_caller_that_does_not_ask_for_html_keeps_the_bare_not_found(path):
    with _client() as c:
        r = c.get(path, headers={"Accept": "application/json"})
    assert (r.status_code, r.text) == (404, "Not found")


def test_the_page_heading_is_the_codes_own_title_and_its_copy_has_no_em_dash():
    """The sentence and the code come from one decision: the heading is APP-003's title."""
    assert CODES["APP-003"].title == "This role is not in Kestrel"
    text = (ROOT / "kestrel/web/templates/gone.html").read_text(encoding="utf-8")
    assert "—" not in text and "–" not in text
