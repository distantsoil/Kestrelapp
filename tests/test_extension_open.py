"""Open in Kestrel opens the app's own window, never a browser tab (owner, item 74, D-EXT-996).

POST /api/extension/open asks the running desktop app to show its window on one of Kestrel's
own pages. It takes the same key as every other extension route, and only a path on Kestrel
itself ("/x", never "//host"). With no window to show (headless `kestrel serve`, the browser
fallback) it answers opened: false and the popup says so; nothing opens a tab.

Invented values only. No test touches the network.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import forget_engine, make_async_engine
from kestrel.db.models import Setting
from kestrel.web import auth, desktop_bridge

KEY = "invented-open-key-456"
EXT_ORIGIN = "chrome-extension://abcdefghijklmnop"
ROUTE = "/api/extension/open"

GOOD_PATHS = ["/", "/opportunities", "/opportunities/42", "/help", "/opportunities/42?tab=docs",
              "/help?q=café"]  # a letter outside ASCII is still a path on Kestrel
BAD_PATHS = [
    "//example.test/x",  # another host, protocol-relative
    "/\\example.test/x",  # a browser reads "/\" as "//"
    "http://example.test/",
    "example.test",
    "pipeline",
    "",
    "/a\nb",
    "/a\tb",
    "/a b",
    "/a\x00b",
    "/a\\b",
    "/" + "a" * 2048,
    # Unicode spaces, line breaks and invisible format characters (review round 1 follow-up)
    "/a b",  # no-break space
    "/a b",  # line separator
    "/a　b",  # ideographic space
    "/a\x85b",  # next line
    "/a​b",  # zero-width space
    "/a‮b",  # right-to-left override
    "/a﻿b",  # zero-width no-break space
]


@pytest.fixture(autouse=True)
def _fresh_db():
    auth.reset_cache()
    migrate.run_migrations()
    desktop_bridge.set_open_handler(None)
    yield
    desktop_bridge.set_open_handler(None)
    auth.reset_cache()
    forget_engine()


def _store_key(value: str = KEY) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    async def go():
        eng = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(eng)() as s:
                s.add(Setting(key=auth.SETTING_KEY, value=value))
                await s.commit()
        finally:
            await eng.dispose()

    asyncio.run(go())
    auth.reset_cache()


def _client() -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(
        build_app(worker=False),
        base_url="http://127.0.0.1",
        raise_server_exceptions=False,
        client=("127.0.0.1", 12345),
    )


def _headers(key: str | None = KEY, origin: str | None = EXT_ORIGIN) -> dict[str, str]:
    h: dict[str, str] = {}
    if key is not None:
        h["X-Kestrel-Key"] = key
    if origin is not None:
        h["Origin"] = origin
    return h


class _Recorder:
    def __init__(self, answer: bool | None = None) -> None:
        self.paths: list[str] = []
        self.on_loop: list[bool] = []
        self.answer = answer

    def __call__(self, path: str) -> bool | None:
        self.paths.append(path)
        try:
            asyncio.get_running_loop()
            self.on_loop.append(True)
        except RuntimeError:
            self.on_loop.append(False)
        return self.answer


@pytest.mark.parametrize("origin", [None, EXT_ORIGIN])
def test_open_needs_the_key_and_a_refused_call_opens_nothing(origin):
    _store_key()
    rec = _Recorder()
    desktop_bridge.set_open_handler(rec)
    with _client() as c:
        for bad in (None, "not-the-key"):
            r = c.post(ROUTE, json={"path": "/opportunities"}, headers=_headers(bad, origin))
            assert r.status_code == 403, (bad, origin, r.status_code)
    assert rec.paths == []


@pytest.mark.parametrize("origin", [None, EXT_ORIGIN])
def test_open_with_no_stored_key_is_refused(origin):
    rec = _Recorder()
    desktop_bridge.set_open_handler(rec)
    with _client() as c:
        r = c.post(ROUTE, json={"path": "/"}, headers=_headers("any-guess", origin))
    assert r.status_code == 403
    assert rec.paths == []


@pytest.mark.parametrize("path", BAD_PATHS)
def test_open_refuses_anything_but_a_path_on_kestrel(path):
    _store_key()
    rec = _Recorder()
    desktop_bridge.set_open_handler(rec)
    with _client() as c:
        r = c.post(ROUTE, json={"path": path}, headers=_headers())
    assert r.status_code == 400, (path, r.status_code, r.text)
    assert r.json().get("error") == "bad_request"
    assert rec.paths == []


@pytest.mark.parametrize("body", [{}, {"path": 5}, {"path": None}, {"path": ["/"]},
                                  {"path": "/", "url": "http://example.test/"}, ["/"]])
def test_open_takes_only_one_path_string(body):
    _store_key()
    rec = _Recorder()
    desktop_bridge.set_open_handler(rec)
    with _client() as c:
        r = c.post(ROUTE, json=body, headers=_headers())
    assert r.status_code == 400, (body, r.status_code)
    assert rec.paths == []


@pytest.mark.parametrize("path", GOOD_PATHS)
def test_a_good_path_reaches_the_window_once_off_the_event_loop(path):
    """pywebview's Window.load_url waits for the window's shown event and then dispatches to
    the GUI thread itself (pywebview 6.2.1 window.py _api_call; cocoa AppHelper.callAfter,
    winforms Invoke, gtk idle_add), so the route must call the shell from a worker thread,
    never on the server's event loop."""
    _store_key()
    rec = _Recorder()
    desktop_bridge.set_open_handler(rec)
    with _client() as c:
        r = c.post(ROUTE, json={"path": path}, headers=_headers())
    assert r.status_code == 200, r.text
    assert r.json() == {"opened": True}
    assert rec.paths == [path]
    assert rec.on_loop == [False]


def test_no_window_answers_opened_false():
    """Headless serve and the browser fallback register no handler: nothing to show, and the
    popup says so (it never opens a tab instead)."""
    _store_key()
    with _client() as c:
        r = c.post(ROUTE, json={"path": "/opportunities"}, headers=_headers())
    assert r.status_code == 200
    assert r.json() == {"opened": False}


def test_a_handler_that_reports_failure_or_raises_answers_opened_false():
    _store_key()
    desktop_bridge.set_open_handler(_Recorder(answer=False))
    with _client() as c:
        assert c.post(ROUTE, json={"path": "/"}, headers=_headers()).json() == {"opened": False}

    def boom(_path: str) -> None:
        raise RuntimeError("backend quirk")

    desktop_bridge.set_open_handler(boom)
    with _client() as c:
        r = c.post(ROUTE, json={"path": "/"}, headers=_headers())
    assert r.status_code == 200
    assert r.json() == {"opened": False}


def test_request_open_checks_the_path_itself():
    """The bridge refuses a bad path too, so a future caller cannot skip the route's check."""
    rec = _Recorder()
    desktop_bridge.set_open_handler(rec)
    for bad in BAD_PATHS:
        assert desktop_bridge.request_open(bad) is False, bad
    assert rec.paths == []
    assert desktop_bridge.request_open("/opportunities") is True
    assert rec.paths == ["/opportunities"]


# ------------------------------------------------------------------ every page the extension opens
_EXT_FILES = ("extension/popup.js", "extension/options.js")
# A call that opens a Kestrel page, with a literal path: openKestrel("/x"), openKestrel(`/x/${id}`),
# Api.openInApp("/x"). A call with a variable path (sum.open_path, state.summaryPath) takes the
# summary route's open_path, which the last test below checks.
_OPEN_CALL = re.compile(r"""(?:openKestrel|openInApp)\(\s*(["`])(/[^"`]*)\1""")


def _opened_paths() -> list[str]:
    found = []
    for name in _EXT_FILES:
        text = Path(name).read_text(encoding="utf-8")
        found += [m.group(2) for m in _OPEN_CALL.finditer(text)]
    return found


def test_the_scan_sees_the_extensions_open_calls():
    """The scan is only worth something if it finds the calls: the Pipeline, a role, Help."""
    got = _opened_paths()
    assert "/help" in got
    assert any(p.startswith("/opportunities/${") for p in got), got
    assert len(got) >= 5, got


def test_every_page_the_extension_opens_is_a_real_page():
    """Mac mini check (item 74): the popup sent "/pipeline", which is not a page, so the app
    window showed a bare Not Found. Every literal path the popup and the options page open must
    be a page Kestrel serves (GET, 200, HTML, no redirect)."""
    from tests.test_extension_api import _seed_role

    opp_id = _seed_role()
    with _client() as c:
        for raw in sorted(set(_opened_paths())):
            path = re.sub(r"\$\{[^}]*\}", str(opp_id), raw)
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 200, (raw, path, r.status_code)
            assert r.headers.get("content-type", "").startswith("text/html"), (raw, path)


def test_the_summary_open_path_is_a_real_page():
    from tests.test_extension_api import _seed_role

    _store_key()
    opp_id = _seed_role()
    with _client() as c:
        open_path = c.get(f"/api/extension/roles/{opp_id}/summary",
                          headers=_headers(origin=None)).json()["open_path"]
        assert desktop_bridge.is_app_path(open_path)
        r = c.get(open_path, follow_redirects=False)
    assert r.status_code == 200, (open_path, r.status_code)
