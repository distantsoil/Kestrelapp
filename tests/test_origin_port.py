"""Only Kestrel's own page can make Kestrel change or hand out data (D-SEC-39631).

The origin check compared host names only, so a page served by any other program on this
computer (another port) passed. It now compares the Origin's scheme, host and port with the
request's own. The GET routes that act or return a file refuse another site's page too.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from tests.test_contracts import _walk

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


def _client(base_url: str = "http://127.0.0.1:8765", **kwargs) -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False), base_url=base_url,
                      raise_server_exceptions=False, **kwargs)


# ------------------------------------------------------------------------- unsafe methods
@pytest.mark.parametrize("origin", [
    "http://localhost:3000",       # another program's page on this computer
    "http://127.0.0.1:9999",       # the same address, another port
    "http://localhost:8765",       # the same port under another name is another origin
    "https://127.0.0.1:8765",      # another scheme
    "http://127.0.0.1",            # no port means port 80, not ours
])
def test_a_page_on_another_local_port_cannot_post(origin):
    with _client() as c:
        r = c.post("/api/scan/now", headers={"Origin": origin})
    assert r.status_code == 403
    assert "cross-origin" in r.json()["detail"]


@pytest.mark.parametrize("host", [
    "127.0.0.1:8765",
    "localhost:8771",              # any rung of the port ladder, by either name
    "127.0.0.1",                   # port 80: neither side names a port
])
def test_kestrels_own_page_can_post_at_every_local_name_and_port(host):
    with _client() as c:
        r = c.post("/api/scan/now", headers={"Host": host, "Origin": f"http://{host}"})
    assert r.status_code != 403


def test_the_ipv6_loopback_name_is_refused_as_a_host_before_any_origin_check():
    """What happens today (addendum to D-SEC-39631): the host check answers 400 for [::1], on
    the base too, so Kestrel is not reachable under that name at all. Nothing is served."""
    with _client() as c:
        r = c.post("/api/scan/now", headers={"Host": "[::1]:8765",
                                             "Origin": "http://[::1]:8765"})
        page = c.get("/health", headers={"Host": "[::1]:8765"})
    assert (r.status_code, page.status_code) == (400, 400)


def test_the_own_origin_is_compared_without_regard_to_case():
    with _client("http://localhost:8765") as c:
        r = c.post("/api/scan/now", headers={"Origin": "HTTP://LocalHost:8765"})
    assert r.status_code != 403


def test_a_request_with_no_origin_is_not_a_browser_and_still_works():
    """The second start's focus call, the menu bar and the MCP server send no Origin."""
    with _client() as c:
        assert c.post("/api/scan/now").status_code != 403
        assert c.post("/api/focus").status_code != 403


@pytest.fixture
def lan(monkeypatch):
    """Access from other devices is on and this computer answers on 192.168.7.20."""
    from kestrel.config import get_settings
    from kestrel.web import auth

    monkeypatch.setenv("KESTREL_SERVER__BIND_ALL", "true")
    if hasattr(get_settings, "cache_clear"):
        get_settings.cache_clear()
    addresses = lambda: ["127.0.0.1", "localhost", "192.168.7.20"]  # noqa: E731
    monkeypatch.setattr(auth, "local_addresses", addresses)
    auth.set_cached_key("invented-lan-key")
    yield "http://192.168.7.20:8765"
    auth.set_cached_key(None)


def test_a_phone_on_the_home_network_can_still_post(lan):
    with _client(lan, client=("192.168.7.31", 5000)) as c:
        r = c.post("/api/scan/now", headers={"Origin": lan, "X-Kestrel-Key": "invented-lan-key"})
    assert r.status_code not in (400, 401, 403)


def test_another_port_on_the_lan_address_cannot_post(lan):
    with _client(lan, client=("192.168.7.31", 5000)) as c:
        r = c.post("/api/scan/now", headers={"Origin": "http://192.168.7.20:3000",
                                             "X-Kestrel-Key": "invented-lan-key"})
    assert r.status_code == 403


def test_the_browser_extension_with_its_key_can_still_post():
    from kestrel.web import auth

    auth.set_cached_key("invented-ext-key")
    try:
        with _client() as c:
            r = c.post("/api/scan/now", headers={"Origin": "chrome-extension://abcdef",
                                                 "X-Kestrel-Key": "invented-ext-key"})
    finally:
        auth.set_cached_key(None)
    assert r.status_code != 403


# ------------------------------------------------------------- GET routes that act or serve
# The GETs first reported: each returns a file or changes something.
GUARDED_GETS = {
    "/renders/new",  # makes a PDF
    "/renders/{render_id}/download",
    "/prep/{prep_pack_id}/download",
    "/opportunities/{opp_id}/role/cover-letter/{render_id}/download",
    "/settings/data/backup",
    "/settings/data/applied/sample",
    "/settings/data/applied/copy/{token}",
    "/settings/data/contacts/sample",
    "/settings/learning/export",
    "/settings/scoring/export",
    "/backup/download",
    "/backup/export-profile",
    "/analytics/export/applications.csv",
    "/analytics/export/numbers.csv",
    "/analytics/export/work-search-log.csv",
    "/analytics/export/summary.pdf",
    "/about/diagnostics",
    "/profile/photo",
}


@pytest.fixture(scope="module")
def get_routes(tmp_path_factory) -> list[tuple[str, object]]:
    import os

    from tests import throwaway

    before = os.environ.get("KESTREL_DATA_HOME")
    home = tmp_path_factory.mktemp("kestrel_home_origin")
    throwaway.mark(home)
    os.environ["KESTREL_DATA_HOME"] = str(home)
    try:
        from kestrel.web.app import build_app

        return [(p, r) for p, r in _walk(build_app(worker=False).routes)
                if "GET" in getattr(r, "methods", ())]
    finally:
        if before is None:
            os.environ.pop("KESTREL_DATA_HOME", None)
        else:
            os.environ["KESTREL_DATA_HOME"] = before


# The only GETs another site's page may make: they hand out nothing of the person's, or check
# the extension's key themselves (D-EXT-741). Every other GET is refused, whatever it does.
OPEN = re.compile(r"/health|/api/extension/.*")
FOREIGN = [
    {"Sec-Fetch-Site": "cross-site"},              # an image tag or a link on another site
    {"Sec-Fetch-Site": "same-site"},               # another local program's page
    {"Origin": "http://localhost:3000"},           # a script on another local port
    {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
]


def test_every_get_route_refuses_another_sites_page(get_routes):
    """Walks the route table, so a new GET is guarded without anyone remembering to list it
    (D-SEC-39636). The reported case, the letter's one-page check that makes a PDF, is one."""
    paths_ = sorted({p for p, _r in get_routes if not OPEN.fullmatch(p)})
    assert "/opportunities/{opp_id}/role/cover-letter/{render_id}/fit" in paths_
    assert len(paths_) > 150
    served = []
    with _client() as c:
        for path in paths_:
            for headers in FOREIGN:
                for method in ("GET", "HEAD"):
                    r = c.request(method, _concrete(path), headers=headers)
                    if r.status_code != 403:
                        served.append((method, path, headers, r.status_code))
    assert served == []


def test_a_link_on_another_site_opens_kestrels_start_page_not_the_page_it_names():
    """The page asked for is not run; the answer sends the browser to Kestrel's own start."""
    with _client() as c:
        r = c.get("/opportunities/1/role/cover-letter/1/fit", headers=FOREIGN[3])
    assert r.status_code == 403
    assert r.headers["content-type"].startswith("text/html")
    assert 'http-equiv="refresh" content="0;url=/"' in r.text


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


@pytest.mark.parametrize("path", sorted(GUARDED_GETS))
@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site"},              # an image tag or a link on another site
    {"Sec-Fetch-Site": "same-site"},               # another local program's page
    {"Origin": "http://localhost:3000"},           # a script on another local port
])
def test_another_sites_page_cannot_fetch_a_guarded_get(path, headers):
    with _client() as c:
        r = c.get(_concrete(path), headers=headers)
    assert r.status_code == 403


@pytest.mark.parametrize("path", sorted(GUARDED_GETS))
@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "same-origin"},             # a link on Kestrel's own page
    {"Sec-Fetch-Site": "none"},                    # typed address or bookmark
    {},                                            # not a browser
    {"Origin": "http://127.0.0.1:8765"},
])
def test_kestrels_own_page_can_still_fetch_a_guarded_get(path, headers):
    with _client() as c:
        r = c.get(_concrete(path), headers=headers)
    assert r.status_code != 403


def test_a_foreign_page_cannot_make_a_backup():
    """The reported case: the copy was made and "last backup" was written for an image tag."""
    with _client() as c:
        refused = c.get("/settings/data/backup", headers={"Sec-Fetch-Site": "cross-site",
                                                          "Sec-Fetch-Dest": "image"})
        own = c.get("/settings/data/backup", headers={"Sec-Fetch-Site": "same-origin"})
    assert refused.status_code == 403
    assert own.status_code == 200
    assert own.headers["content-type"] == "application/zip"


def test_the_extensions_search_for_kestrel_is_still_answered():
    """The extension finds Kestrel by /health before it has a key; it tells nothing personal."""
    with _client() as c:
        assert c.get("/health", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200
        assert c.get("/health", headers={"Origin": "https://elsewhere.example"}).status_code == 200


# What a browser sends as Sec-Fetch-Site for an extension's own request was not verified, so the
# extension is known by the key it always sends, never by that header (D-SEC-39635).
@pytest.mark.parametrize("site", ["cross-site", "same-site", "none"])
def test_the_extension_with_its_key_can_fetch_a_download_whatever_the_browser_says(site):
    from kestrel.web import auth

    auth.set_cached_key("invented-ext-key")
    try:
        with _client() as c:
            r = c.get("/renders/1/download", headers={"Sec-Fetch-Site": site,
                                                      "X-Kestrel-Key": "invented-ext-key"})
    finally:
        auth.set_cached_key(None)
    assert r.status_code != 403


@pytest.mark.parametrize("key", ["wrong", ""])
def test_a_foreign_page_with_a_wrong_key_still_cannot_fetch_a_download(key):
    from kestrel.web import auth

    auth.set_cached_key("invented-ext-key")
    try:
        with _client() as c:
            r = c.get("/renders/1/download", headers={"Sec-Fetch-Site": "cross-site",
                                                      "X-Kestrel-Key": key})
    finally:
        auth.set_cached_key(None)
    assert r.status_code == 403
