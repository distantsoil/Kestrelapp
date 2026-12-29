"""A Windows sign-out, restart or shutdown closes Kestrel the way Quit does and is never answered
with a refusal (D-UI-39603). Closing the window still hides it in the tray. The messages are
fakes: no window, no Windows call, no network. The real messages are sent by hand with
scripts/diag/probe_windows_session_end.py."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from kestrel.desktop import frame
from kestrel.desktop import shell as sh


class _Thread:
    """The server thread: records how long its stop was waited for."""

    def __init__(self) -> None:
        self.joined: list[float | None] = []

    def join(self, timeout: float | None = None) -> None:
        self.joined.append(timeout)

    def is_alive(self) -> bool:
        return False


class _Server:
    should_exit = False


@pytest.fixture
def app(monkeypatch):
    """A started app with its window on screen: a fake server, a fake window and a tray."""
    for attr in ("_quitting", "_boot_failed", "_cancelling", "_hidden"):
        monkeypatch.setattr(sh, attr, False)
    monkeypatch.setattr(sh, "_started", True)
    monkeypatch.setattr("kestrel.web.app._session_ending", False)  # put back after the test
    monkeypatch.setattr(sh, "_frame_api", None)
    monkeypatch.setattr(sh, "_app_channel", None)
    monkeypatch.setattr(sh, "server", _Server())
    monkeypatch.setattr(sh, "server_thread", _Thread())
    monkeypatch.setattr(sh, "window", object())
    monkeypatch.setattr(sh, "icon", None)
    monkeypatch.setattr(sh, "_mark_closing", lambda: None)
    monkeypatch.setattr(sh, "_save_geometry", lambda: None)
    closed = threading.Event()
    monkeypatch.setattr(sh, "_close_with_overlay", closed.set)
    return closed


def test_the_question_is_answered_yes_and_starts_nothing():
    ended: list[int] = []
    for lparam_case in range(2):  # the answer does not depend on why Windows asks
        assert frame.session_end_answer(frame.WM_QUERYENDSESSION, lparam_case,
                                        lambda: ended.append(1)) == 1
    assert ended == []  # asking is not ending: another app may still refuse the shutdown


def test_the_end_of_the_session_runs_the_quit_once_and_a_cancelled_one_does_not():
    ended: list[int] = []
    assert frame.session_end_answer(frame.WM_ENDSESSION, 1, lambda: ended.append(1)) == 0
    assert ended == [1]
    assert frame.session_end_answer(frame.WM_ENDSESSION, 0, lambda: ended.append(1)) == 0
    assert ended == [1]  # wparam 0: the shutdown was called off, Kestrel stays open


def test_every_other_message_is_left_to_the_window():
    """What must not change: sizing, hit tests and the close button go on as before."""
    for msg in (frame.WM_SIZE, frame.WM_NCHITTEST, frame.WM_SYSCOMMAND, 0x0010):  # 0x10: WM_CLOSE
        assert frame.session_end_answer(msg, 1, lambda: pytest.fail("not a session end")) is None


def test_the_window_procedure_asks_before_anything_else_and_the_shell_gives_it_the_quit():
    src = Path(frame.__file__).read_text(encoding="utf-8")
    start = src.index("def proc(")
    proc = src[start : src.index("def go()", start)]
    assert "session_end_answer(msg, wparam, on_session_end)" in proc
    assert proc.index("session_end_answer(") < proc.index("DefSubclassProc")
    shell_src = Path(sh.__file__).read_text(encoding="utf-8")
    assert "frame.install_resizable_frame(window, _on_session_end)" in shell_src


def test_the_session_end_begins_the_quit_and_waits_a_few_seconds_for_the_server(app):
    thread, server = sh.server_thread, sh.server

    sh._on_session_end()

    assert sh._quitting and server.should_exit  # the same stop as Quit: leases are handed back
    assert thread.joined == [sh.SESSION_END_WAIT_S]
    assert 0 < sh.SESSION_END_WAIT_S <= 5  # Windows waits about five seconds for the answer
    assert app.wait(5)  # and the window goes as it does after Quit, off the window's own thread


def test_a_session_end_during_a_quit_does_not_begin_a_second_one(app, monkeypatch):
    monkeypatch.setattr(sh, "_quitting", True)
    monkeypatch.setattr(sh, "_begin_quit", lambda: pytest.fail("the quit was begun twice"))
    thread = sh.server_thread

    sh._on_session_end()

    assert thread.joined == [sh.SESSION_END_WAIT_S]  # it still waits for the stop under way
    assert not app.is_set()  # the quit's owner closes the window


def test_closing_the_window_still_hides_it_in_the_tray(app, monkeypatch):
    """What must not change: the close button is not a quit while there is a tray."""
    hidden: list[int] = []
    monkeypatch.setattr(sh, "icon", object())
    monkeypatch.setattr("kestrel.web.deps.close_to_tray", lambda: True)
    monkeypatch.setattr(sh, "_toast_shown", True)
    monkeypatch.setattr(sh, "hide_window", lambda: hidden.append(1))

    assert sh.on_closing() is False
    assert hidden == [1] and not sh._quitting and not sh.server.should_exit


class _Waits:
    """app.asyncio with a clock nobody waits on: every bound the stop asks for is recorded and
    then reads as used up at once."""

    def __init__(self, asked: list[tuple[str, float]]) -> None:
        self._asked = asked

    def __getattr__(self, name: str):
        return getattr(asyncio, name)

    def wait(self, fs, *, timeout=None, return_when=asyncio.ALL_COMPLETED):
        self._asked.append(("wait", timeout))
        return asyncio.wait(fs, timeout=0)

    def wait_for(self, fut, timeout=None):
        self._asked.append(("release", timeout))
        return asyncio.wait_for(fut, timeout=5)


async def _stop_with_a_call_that_never_returns(monkeypatch) -> tuple[list, list]:
    from kestrel.queue import TaskQueue
    from kestrel.web import app as app_mod

    asked: list[tuple[str, float]] = []
    released: list[int] = []

    async def release(self, *a, **kw):
        released.append(1)
        return 1

    async def no_runs(sm):
        return None

    monkeypatch.setattr(TaskQueue, "release_all_leased", release)
    monkeypatch.setattr(app_mod, "_close_cut_off_runs", no_runs)
    monkeypatch.setattr("kestrel.db.engine.get_sessionmaker", lambda: None)
    monkeypatch.setattr(app_mod, "asyncio", _Waits(asked))
    unstick = asyncio.Event()

    async def call() -> None:
        while not unstick.is_set():  # a model call that ignores its cancel
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                continue

    worker = asyncio.create_task(call())
    await asyncio.sleep(0)
    try:
        await app_mod._graceful_worker_shutdown(worker, asyncio.Event(), grace_s=5.0)
    finally:
        unstick.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    return asked, released


async def test_at_a_session_end_the_leases_are_handed_back_inside_the_wait(monkeypatch):
    from kestrel.web import app as app_mod
    from kestrel.web import serve

    monkeypatch.setattr(app_mod, "_session_ending", False)
    app_mod.end_session_soon()
    asked, released = await _stop_with_a_call_that_never_returns(monkeypatch)

    assert released == [1]
    assert asked == [("wait", 0.0), ("wait", app_mod.SESSION_END_CANCEL_WAIT_S),
                     ("release", app_mod.SESSION_END_RELEASE_WAIT_S)]
    # Open requests, the cancel and the hand-back all fit in what the Windows message waits.
    assert serve.GRACEFUL_REQUEST_S + sum(t for _what, t in asked) <= sh.SESSION_END_WAIT_S


async def test_a_normal_quit_keeps_its_times(monkeypatch):
    """What must not change: Quit gives a running call its grace and the usual bounds."""
    from kestrel.web import app as app_mod

    monkeypatch.setattr(app_mod, "_session_ending", False, raising=False)
    asked, released = await _stop_with_a_call_that_never_returns(monkeypatch)

    assert released == [1]
    assert asked == [("wait", 5.0), ("wait", app_mod.CANCEL_WAIT_S),
                     ("release", app_mod.RELEASE_WAIT_S)]


def test_the_session_end_tells_the_server_before_it_stops_it(app, monkeypatch):
    from kestrel.web import app as app_mod

    monkeypatch.setattr(app_mod, "_session_ending", False)
    seen: list[bool] = []
    monkeypatch.setattr(sh, "_begin_quit", lambda: seen.append(app_mod._session_ending))

    sh._on_session_end()

    assert seen == [True]
