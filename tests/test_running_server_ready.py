"""running_server waits on the server's own readiness, not on a fixed time budget (D-TEST-1022).

Invariant: a live test server that is slow to come up under load is waited for until it is up (or
dead, or a generous named ceiling passes); the fixture never errors just because startup took
longer than one fixed health budget, and a server that dies at any point is reported at once with
its original exception chained.

No test here waits on a real clock. The waiter takes a clock, a sleep and a health probe, so the
tests drive it with a fake clock that only sleep() advances, and with fakes whose state changes
at a counted poll (a handshake), never after a real delay.
"""

from __future__ import annotations

import threading

import pytest

from kestrel.web import serve


class _Clock:
    """A clock that moves only when the waiter sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps = 0
        self.hooks: dict[int, callable] = {}

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        assert self.sleeps < 5000, "the waiter never gave up"  # a missing ceiling fails, not hangs
        self.now += seconds
        hook = self.hooks.get(self.sleeps)
        if hook is not None:
            hook()


class _Server:
    started = False


class _Thread:
    def __init__(self) -> None:
        self.alive = True

    def is_alive(self) -> bool:
        return self.alive


def _wait(server, thread, errors, clock, probe=lambda port: True, ceiling=120.0):
    serve._await_server_ready(
        server, thread, 4321, errors, ceiling=ceiling, clock=clock, sleep=clock.sleep, probe=probe
    )


def test_slow_startup_is_waited_for_beyond_the_old_budget():
    clock, server, thread = _Clock(), _Server(), _Thread()

    def come_up() -> None:
        server.started = True

    clock.hooks[1000] = come_up  # 1000 polls of 0.05 s: 50 s of fake time, past the old 30 s
    _wait(server, thread, [], clock)
    assert server.started
    assert clock.now - 1000.0 > 30.0


def test_health_not_yet_answering_is_polled_not_failed():
    clock, server, thread = _Clock(), _Server(), _Thread()
    server.started = True
    answers = iter([False, False, False, True])
    _wait(server, thread, [], clock, probe=lambda port: next(answers))
    assert clock.sleeps == 3


def test_startup_exception_is_chained_with_its_traceback():
    clock, server, thread = _Clock(), _Server(), _Thread()
    original = RuntimeError("lifespan blew up")
    thread.alive = False
    with pytest.raises(RuntimeError) as exc:
        _wait(server, thread, [original], clock)
    assert "exited before it finished starting" in str(exc.value)
    assert exc.value.__cause__ is original
    assert clock.sleeps == 0  # reported at once, not after a wait


def test_death_without_a_recorded_exception_says_so():
    clock, server, thread = _Clock(), _Server(), _Thread()
    thread.alive = False
    with pytest.raises(RuntimeError) as exc:
        _wait(server, thread, [], clock)
    assert "returned without an exception" in str(exc.value)
    assert exc.value.__cause__ is None


def test_death_after_started_is_caught_on_the_next_poll():
    clock, server, thread = _Clock(), _Server(), _Thread()
    server.started = True
    original = OSError("socket gone")

    def die() -> None:
        thread.alive = False

    clock.hooks[2] = die
    errors = [original]
    with pytest.raises(RuntimeError) as exc:
        _wait(server, thread, errors, clock, probe=lambda port: False)
    assert "exited before it answered /health" in str(exc.value)
    assert exc.value.__cause__ is original
    assert clock.sleeps == 2  # not carried on to the ceiling
    assert clock.now - 1000.0 < 1.0


def test_ceiling_names_what_it_waited_for_when_not_started():
    clock, server, thread = _Clock(), _Server(), _Thread()
    with pytest.raises(RuntimeError) as exc:
        _wait(server, thread, [], clock, ceiling=10.0)
    text = str(exc.value)
    assert "did not finish starting within 10.0 s" in text
    assert "server to report started" in text


def test_ceiling_names_the_health_probe_when_started_but_silent():
    clock, server, thread = _Clock(), _Server(), _Thread()
    server.started = True
    with pytest.raises(RuntimeError) as exc:
        _wait(server, thread, [], clock, probe=lambda port: False, ceiling=10.0)
    text = str(exc.value)
    assert "reported started but /health did not answer 200 within 10.0 s" in text


class _FakeUvicorn:
    """Stands in for uvicorn.Server inside running_server: starts when told to, or dies."""

    def __init__(self, behavior: str) -> None:
        self.behavior = behavior
        self.started = False
        self.should_exit = False
        self.go = threading.Event()

    def run(self, sockets) -> None:
        while not self.go.wait(0.01):
            if self.should_exit:
                return
        if self.behavior == "die":
            raise RuntimeError("lifespan blew up")
        self.started = True
        while not self.should_exit:
            self.go.wait(0.01)


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(serve, "build_app", lambda **kw: object())
    monkeypatch.setattr("kestrel.db.engine.forget_engine", lambda: None)
    monkeypatch.setattr(serve, "_health_ok", lambda port: True)


def test_running_server_yields_once_started_after_a_counted_number_of_polls(
    patched, monkeypatch
):
    fake = _FakeUvicorn("serve")
    monkeypatch.setattr(serve, "_make_server", lambda app, log_level: fake)
    polls = []

    def sleep(seconds: float) -> None:  # the handshake: release the server at the 5th poll
        polls.append(seconds)
        if len(polls) == 5:
            fake.go.set()
        threading.Event().wait(0.005)

    monkeypatch.setattr(serve, "_server_poll_sleep", sleep)
    with serve.running_server(worker=False) as base:
        assert base.startswith("http://127.0.0.1:")
        assert fake.started
    assert len(polls) >= 5


def test_running_server_reports_a_start_that_died_with_the_original_chained(
    patched, monkeypatch
):
    fake = _FakeUvicorn("die")
    monkeypatch.setattr(serve, "_make_server", lambda app, log_level: fake)
    fake.go.set()
    with pytest.raises(RuntimeError) as exc:
        with serve.running_server(worker=False):
            pytest.fail("the body must not run when the server died during startup")
    assert "exited before it finished starting" in str(exc.value)
    assert isinstance(exc.value.__cause__, RuntimeError)
    assert "lifespan blew up" in str(exc.value.__cause__)
