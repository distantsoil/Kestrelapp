"""#163 S0 probes: what a quit and a client disconnect do to a restore or a reset in flight.

P3 (design 1 item 6a, F13 T-quit-mid-unit): a quit must let a restore or reset unit finish before
the server stops, and hand leases back only after it. On the base the open request is cancelled
when uvicorn's graceful window (`serve.GRACEFUL_REQUEST_S`) ends, so this fails until A4.
P4 (design 1 item 5): a pin of what a client disconnect does to the same handlers today.

Each runs the real server (`serve._make_server(build_app(worker=False))`) on a thread with a free
loopback port, as `serve.running_server` does. The unit's slow step is faked; nothing else is.
Waits are bound to the code's own constants (D-PROC-22). Loopback only; invented text only.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import threading
import time

import pytest


@pytest.fixture
def app_state():
    """Every module global these tests set, put back in teardown (KF-006)."""
    from kestrel.web import app as app_mod

    paused = app_mod._paused.is_set()
    idle = app_mod._cycle_idle.is_set()
    loops = dict(app_mod._work_loops)
    app_mod._paused.clear()
    app_mod._cycle_idle.set()  # no worker cycle runs, so today's idle wait returns at once
    app_mod._work_loops.update(stop=None, worker=None, lane=None, app_stop=None)
    try:
        yield app_mod
    finally:
        (app_mod._paused.set if paused else app_mod._paused.clear)()
        (app_mod._cycle_idle.set if idle else app_mod._cycle_idle.clear)()
        app_mod._work_loops.clear()
        app_mod._work_loops.update(loops)


@contextlib.contextmanager
def _real_server():
    """`serve.running_server`, but yielding the server, its thread and port so the test can set
    `should_exit` itself. Always stopped and joined on the way out, even on a failure."""
    from kestrel.db.engine import forget_engine
    from kestrel.desktop import shell
    from kestrel.web import serve
    from kestrel.web.app import build_app

    sock, port = serve.bind_free_port(ladder=False, host="127.0.0.1")
    server = serve._make_server(build_app(worker=False), log_level="warning")
    startup_error: list[BaseException] = []

    def _run() -> None:
        try:
            server.run(sockets=[sock])
        except BaseException as exc:  # noqa: BLE001 - reported by _await_server_ready
            startup_error.append(exc)

    thread = threading.Thread(target=_run, name="probe-quit-server", daemon=True)
    thread.start()
    try:
        serve._await_server_ready(server, thread, port, startup_error)
        yield server, thread, port
    finally:
        server.should_exit = True
        thread.join(timeout=shell.QUIT_JOIN_S)
        if thread.is_alive():
            server.force_exit = True
            thread.join(timeout=shell.QUIT_JOIN_S)
        sock.close()
        forget_engine()


def _slow_unit(events: list[str], started: threading.Event, ended: threading.Event, until):
    """The unit's slow step: records `started`, awaits `until()`, records `finished`.
    It then raises an OSError the route already handles, so nothing after the unit touches data."""

    async def unit(*_args, **_kwargs):
        events.append("started")
        started.set()
        try:
            await until()
            events.append("finished")
        except asyncio.CancelledError:
            events.append("cancelled")
            raise
        finally:
            ended.set()
        raise OSError("invented: the probe ends the route here")

    return unit


def _install_fakes(route: str, monkeypatch, tmp_path, unit) -> tuple[str, dict, dict | None]:
    """Fake the route's unit (and the reset's backup); return its path, form fields and files."""
    from kestrel.db import migrate
    from kestrel.services import backup as backup_mod

    migrate.run_migrations()
    if route == "restore":
        archive = backup_mod.create_backup(tmp_path)  # a valid upload, as test_restore_while_open
        monkeypatch.setattr(backup_mod, "restore_while_running", unit)
        files = {"backup_file": ("backup.zip", archive.read_bytes(), "application/zip")}
        return "/settings/restore", {}, files
    from kestrel.services import reset as reset_mod

    monkeypatch.setattr(backup_mod, "create_backup", lambda out: out / "invented-backup.zip")
    monkeypatch.setattr(reset_mod, "_empty_tables", unit)
    return "/onboarding/restart", {"choice": "clear", "confirm": "RESET", "keep_keys": "on"}, None


def _record_release(monkeypatch, events: list[str]) -> None:
    """Wrap the `release_all_leased` `_graceful_worker_shutdown` calls in a recorder."""
    from kestrel.queue.queue import TaskQueue

    real = TaskQueue.release_all_leased

    async def recorded(self, *args, **kwargs):
        events.append("released")
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(TaskQueue, "release_all_leased", recorded)


def _send(port: int, path: str, data: dict, files: dict | None) -> socket.socket:
    """POST over a raw loopback socket (so the test controls when it closes); returns it open."""
    import httpx

    request = httpx.Request("POST", f"http://127.0.0.1:{port}{path}", data=data, files=files)
    body = request.read()
    head = f"POST {path} HTTP/1.1\r\n" + "".join(
        f"{name}: {value}\r\n" for name, value in request.headers.items()
    ) + "Connection: close\r\n\r\n"
    conn = socket.create_connection(("127.0.0.1", port))
    conn.sendall(head.encode("latin-1") + body)
    return conn


@pytest.mark.parametrize("route", ["restore", "reset"])
def test_a_quit_lets_the_restore_or_reset_unit_finish(route, app_state, monkeypatch, tmp_path):
    """A4 (#163): a quit that lands while a restore or reset unit runs lets the unit finish, and
    hands leases back only after it. On the base the request is cancelled when the graceful
    window (`serve.GRACEFUL_REQUEST_S`, 1 s) ends, so `finished` is never recorded."""
    from kestrel.desktop import shell
    from kestrel.web import serve

    events: list[str] = []
    started, ended, exit_set = threading.Event(), threading.Event(), threading.Event()
    exit_at: list[float] = []
    window = serve.GRACEFUL_REQUEST_S + 1

    async def until_window_after_exit() -> None:
        await asyncio.to_thread(exit_set.wait)  # the test sets it right after `started`
        await asyncio.sleep(max(0.0, exit_at[0] + window - time.monotonic()))

    path, data, files = _install_fakes(
        route, monkeypatch, tmp_path, _slow_unit(events, started, ended, until_window_after_exit)
    )
    _record_release(monkeypatch, events)
    with _real_server() as (server, thread, port):
        conn = _send(port, path, data, files)
        try:
            assert started.wait(timeout=shell.QUIT_JOIN_S), f"the {route} unit never started"
            exit_at.append(time.monotonic())
            exit_set.set()
            server.should_exit = True
            thread.join(timeout=shell.QUIT_JOIN_S)
        finally:
            conn.close()
    assert "finished" in events, f"the quit cut the {route} unit short: {events}"
    # release_all_leased, if the quit runs it, runs only after the unit finished
    assert "released" not in events or events.index("released") > events.index("finished"), events


@pytest.mark.parametrize("route", ["restore", "reset"])
def test_a_client_disconnect_does_not_cancel_the_restore_or_reset(
    route, app_state, monkeypatch, tmp_path
):
    """Pin (design 1 item 5), observed on 533a3f83 (uvicorn 0.52.0, Starlette 1.3.1, the four
    `@app.middleware("http")` layers): closing the client socket while the unit runs does NOT
    cancel the handler, for the restore and the reset alike. The unit gets no CancelledError and
    is still running `serve.GRACEFUL_REQUEST_S + 1` s after the close."""
    from kestrel.desktop import shell
    from kestrel.web import serve

    events: list[str] = []
    started, ended, release = threading.Event(), threading.Event(), threading.Event()
    path, data, files = _install_fakes(
        route, monkeypatch, tmp_path,
        _slow_unit(events, started, ended, lambda: asyncio.to_thread(release.wait)),
    )
    with _real_server() as (_server, _thread, port):
        conn = _send(port, path, data, files)
        try:
            assert started.wait(timeout=shell.QUIT_JOIN_S), f"the {route} unit never started"
            conn.shutdown(socket.SHUT_RDWR)
            conn.close()
            ended.wait(timeout=serve.GRACEFUL_REQUEST_S + 1)
            observed = list(events)
        finally:
            release.set()  # let a unit still running end before the server stops
            conn.close()
    assert observed == ["started"], f"a client disconnect changed the {route} unit: {observed}"
