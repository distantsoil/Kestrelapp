"""#302 review round 1 (D-UI-988): the menu's save request goes straight to Kestrel's own
address even with a proxy set; Finder is shown the file the route actually wrote, not an older
file of the same name; the save logs carry codes and numbers only, never a path or error text.
No network: the only server is a stub on 127.0.0.1 started by the test itself."""

from __future__ import annotations

import http.server
import os
import socket
import threading
import zipfile
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from kestrel import paths
from kestrel.desktop import mac_menu
from kestrel.services import diagnostics

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

NAME = "kestrel-diagnostics-0.0.0-20261205-1200.zip"
NAME_HEADER = "X-Kestrel-Saved-Name"
DIR_HEADER = "X-Kestrel-Saved-Dir"


def _zip(folder: Path, body: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / NAME
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("README.txt", body)
    return archive


@pytest.fixture
def downloads(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "Downloads"
    folder.mkdir()
    monkeypatch.setattr(paths, "downloads_dir", lambda: folder)
    return folder


@pytest.fixture
def no_slow_request(monkeypatch):
    """A loaded machine can push a request past the slow-request threshold, which logs the
    request's URL path: an event these tests are not about, and one their path check flags."""
    from kestrel.web import app as web_app

    monkeypatch.setattr(web_app, "_SLOW_REQUEST_MS", float("inf"))


def _client():
    from fastapi.testclient import TestClient

    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False))


# --------------------------------------------------------------- 1 and 4: the real request
class _Recorder(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, str, str]] = []

    def do_POST(self):  # noqa: N802  (the stdlib handler's name)
        type(self).seen.append((self.command, self.path, self.headers.get("Host", "")))
        self.send_response(200)
        self.send_header(NAME_HEADER, NAME)
        self.send_header(DIR_HEADER, "downloads")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("variable", ["HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"])
def test_the_save_request_goes_to_kestrels_own_route_never_through_a_proxy(monkeypatch, variable):
    """A proxy set in the environment (pointing at a closed port, so using it fails) must not
    be used: the request reaches the app's own route on 127.0.0.1, once, as a POST."""
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(variable, f"http://127.0.0.1:{_closed_port()}")
    _Recorder.seen = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _Recorder)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        response = mac_menu._post_save(port)
    finally:
        server.shutdown()
        server.server_close()
    assert response.status_code == 200
    assert _Recorder.seen == [("POST", "/about/diagnostics/save", f"127.0.0.1:{port}")]


# ------------------------------------------------- 2: the file the route wrote, not a namesake
def test_finder_is_shown_the_file_the_route_wrote_not_an_older_one_of_the_same_name(
    downloads, monkeypatch
):
    """Downloads cannot be written, so the route saves to Kestrel's exports folder; an older
    file of the same name already sits in Downloads and must not be the one shown."""
    _zip(downloads, "older")

    def build(settings, *, out_dir, **_):
        if Path(out_dir) == downloads:
            raise PermissionError(13, "Permission denied", str(downloads))
        return _zip(Path(out_dir), "new")

    monkeypatch.setattr(diagnostics, "build_bundle", build)
    client = _client()
    revealed: list[Path] = []
    outcome = mac_menu.save_diagnostics(
        0,
        reveal=lambda p: revealed.append(p) or True,
        open_page=lambda p: None,
        post=lambda port: client.post("/about/diagnostics/save"),
    )
    assert outcome == "revealed"
    assert revealed == [paths.exports_dir() / NAME]


def test_the_route_names_the_folder_it_wrote_to(downloads, monkeypatch):
    monkeypatch.setattr(
        diagnostics, "build_bundle", lambda settings, *, out_dir, **_: _zip(Path(out_dir), "new")
    )
    r = _client().post("/about/diagnostics/save")
    assert (r.headers[NAME_HEADER], r.headers[DIR_HEADER]) == (NAME, "downloads")


class _Response:
    def __init__(self, folder):
        self.status_code = 200
        self.headers = (
            {NAME_HEADER: NAME} if folder is None else {NAME_HEADER: NAME, DIR_HEADER: folder}
        )


@pytest.mark.parametrize(
    "folder", [None, "", "Downloads", "exports/..", "../downloads", "documents", "downloads\n"]
)
def test_a_missing_or_unknown_folder_code_reveals_nothing(downloads, folder):
    _zip(downloads, "file")
    _zip(paths.exports_dir(), "file")
    revealed: list[Path] = []
    opened: list[str] = []
    outcome = mac_menu.save_diagnostics(
        0,
        reveal=lambda p: revealed.append(p) or True,
        open_page=opened.append,
        post=lambda port: _Response(folder),
    )
    assert (outcome, revealed, opened) == ("about", [], ["/about"])


def test_a_folder_code_that_names_the_other_folder_reveals_nothing(downloads):
    """The route says it wrote to exports, but only Downloads has a file of that name."""
    _zip(downloads, "older")
    revealed: list[Path] = []
    outcome = mac_menu.save_diagnostics(
        0,
        reveal=lambda p: revealed.append(p) or True,
        open_page=lambda p: None,
        post=lambda port: _Response("exports"),
    )
    assert (outcome, revealed) == ("about", [])


# ------------------------------------------------------------- 3: no path in any save log
def _no_path_in(logs: list[dict], *private: str) -> list[str]:
    bad = []
    for entry in logs:
        for key, value in entry.items():
            text = str(value)
            if os.sep in text or any(p in text for p in private):
                bad.append(f"{entry.get('event')}.{key}")
    return bad


@pytest.mark.usefixtures("no_slow_request")
def test_a_save_logs_no_path(downloads, monkeypatch):
    monkeypatch.setattr(
        diagnostics, "build_bundle", lambda settings, *, out_dir, **_: _zip(Path(out_dir), "new")
    )
    client = _client()
    with capture_logs() as logs:
        mac_menu.save_diagnostics(
            0,
            reveal=lambda p: True,
            open_page=lambda p: None,
            post=lambda port: client.post("/about/diagnostics/save"),
        )
    events = [e["event"] for e in logs]
    assert "diagnostics_saved" in events and "mac_menu_save" in events
    assert _no_path_in(logs, str(downloads), downloads.name) == []


@pytest.mark.usefixtures("no_slow_request")
def test_a_failed_save_logs_no_path_and_no_error_text(downloads, monkeypatch):
    """Both folders fail with an error whose text names the folder: the logs keep the error's
    type and number, never its text or the folder."""

    def build(settings, *, out_dir, **_):
        raise PermissionError(13, "Permission denied", str(out_dir))

    monkeypatch.setattr(diagnostics, "build_bundle", build)
    client = _client()
    with capture_logs() as logs:
        mac_menu.save_diagnostics(
            0,
            reveal=lambda p: True,
            open_page=lambda p: None,
            post=lambda port: client.post("/about/diagnostics/save"),
        )
    failed = [e for e in logs if e["event"] == "diagnostics_save_failed"]
    assert len(failed) == 2
    assert [(e.get("error_type"), e.get("errno")) for e in failed] == [
        ("PermissionError", 13),
        ("PermissionError", 13),
    ]
    assert _no_path_in(logs, str(downloads), "Permission denied") == []


@pytest.mark.usefixtures("no_slow_request")
def test_a_build_failure_logs_no_path_and_no_error_text(downloads, monkeypatch):
    import sqlite3

    def build(settings, *, out_dir, **_):
        raise sqlite3.OperationalError(f"unable to open database file {out_dir}")

    monkeypatch.setattr(diagnostics, "build_bundle", build)
    with capture_logs() as logs:
        r = _client().post("/about/diagnostics/save")
    assert r.status_code == 200
    failed = [e for e in logs if e["event"] == "diagnostics_build_failed"]
    assert [e.get("error_type") for e in failed] == ["OperationalError"]
    assert _no_path_in(logs, str(downloads), "unable to open") == []


@pytest.mark.usefixtures("no_slow_request")
def test_unreadable_counts_log_no_path_and_no_error_text(downloads, monkeypatch):
    """The unscored counts are read before the save; when that read fails with a path in its
    text, the warning keeps only the error type."""
    from kestrel.web import unscored

    secret = str(downloads / "kestrel.db")

    async def broken(session):
        raise OSError(2, "No such file or directory", secret)

    monkeypatch.setattr(unscored, "reason_counts", broken)
    monkeypatch.setattr(
        diagnostics, "build_bundle", lambda settings, *, out_dir, **_: _zip(Path(out_dir), "new")
    )
    with capture_logs() as logs:
        r = _client().post("/about/diagnostics/save")
    assert r.status_code == 200
    warned = [e for e in logs if e["event"] == "diagnostics_unscored_counts_failed"]
    assert [e.get("error_type") for e in warned] == ["FileNotFoundError"]
    assert _no_path_in(logs, secret, "No such file") == []
