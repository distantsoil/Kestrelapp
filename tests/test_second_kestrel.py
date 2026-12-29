"""One Kestrel per data folder (D-QUEUE-39901): `serve`, `worker` and `run` refuse beside the open
app, start when nothing is open, and hold the app's own lock while they run."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import psutil
import pytest
from typer.testing import CliRunner

from kestrel import cli, paths
from kestrel.desktop import shell
from kestrel.web import serve

COMMANDS = ("serve", "worker", "run")

_HOLD = (
    "import sys\n"
    "from kestrel.desktop import shell\n"
    "print('held' if shell.acquire_single_instance() else 'refused', flush=True)\n"
    "sys.stdin.read()\n"
)


@contextmanager
def _another_process():
    """Another process that takes the desktop app's lock on this test's data folder, the way the
    app does at launch. Yields what it said: 'held' or 'refused'."""
    child = subprocess.Popen(
        [sys.executable, "-c", _HOLD, "--tray"],  # --tray: a refused start asks nobody for focus
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8", env=dict(os.environ),
    )
    try:
        # structlog's lines, if any, go before the answer
        yield next(line.strip() for line in child.stdout if line.strip() in ("held", "refused"))
    finally:
        child.communicate("")


@pytest.fixture
def bodies(monkeypatch):
    """What each command would do, replaced by a record of having started."""
    started: list[str] = []

    async def _run(*_a, **_k):
        started.append("run")

    async def _worker():
        started.append("worker")

    monkeypatch.setattr(serve, "serve", lambda **_k: started.append("serve"))
    monkeypatch.setattr(cli, "_run", _run)
    monkeypatch.setattr(cli, "_worker", _worker)
    return started


@pytest.mark.parametrize("command", COMMANDS)
def test_a_command_with_a_worker_is_refused_beside_the_open_app(command, bodies):
    marker = '{"port": 1, "pid": 1}'
    with _another_process() as app:
        assert app == "held"
        paths.runtime_json().write_text(marker, encoding="utf-8")
        result = CliRunner().invoke(cli.app, [command])
    assert result.exit_code == 2, result.output
    assert "Kestrel is running" in result.output and f"run {command} again" in result.output
    assert bodies == [], "nothing may start on the app's database"
    assert paths.runtime_json().read_text(encoding="utf-8") == marker  # the app is still found


@pytest.mark.parametrize("command", COMMANDS)
def test_a_command_starts_when_no_app_is_open_and_can_be_run_again(command, bodies):
    for _ in range(2):
        result = CliRunner().invoke(cli.app, [command])
        assert result.exit_code == 0, result.output
    assert bodies == [command, command]


def test_the_app_does_not_start_beside_a_running_command_and_does_after_it(monkeypatch):
    seen: list[str] = []

    def _serving(**_k):
        with _another_process() as app:
            seen.append(app)

    monkeypatch.setattr(serve, "serve", _serving)
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 0, result.output
    with _another_process() as app:
        seen.append(app)
    assert seen == ["refused", "held"]


def test_a_command_that_fails_gives_the_lock_back(monkeypatch):
    def _breaks(**_k):
        raise RuntimeError("invented failure")

    monkeypatch.setattr(serve, "serve", _breaks)
    assert isinstance(CliRunner().invoke(cli.app, ["serve"]).exception, RuntimeError)
    with _another_process() as app:
        assert app == "held"


# ---- the app opened beside a command (D-UI-39906)
_COMMAND = (
    "import sys\n"
    "from kestrel import cli\n"
    "with cli._only_kestrel(sys.argv[1]):\n"
    "    print('running', flush=True)\n"
    "    sys.stdin.read()\n"
)


@contextmanager
def _a_command(name):
    """Another process inside `kestrel <name>`, holding what the command holds."""
    child = subprocess.Popen(
        [sys.executable, "-c", _COMMAND, name],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8", env=dict(os.environ),
    )
    try:
        assert any(line.strip() == "running" for line in child.stdout)
        yield child
    finally:
        child.communicate("")


def _kill(child) -> None:
    """End the process we started as a crash would. Windows' venv python is a launcher with the
    real process under it, which ends a moment later: wait for both."""
    procs = [psutil.Process(child.pid), *psutil.Process(child.pid).children(recursive=True)]
    child.kill()
    child.wait()
    _gone, left = psutil.wait_procs(procs, timeout=30)
    assert not left


class _Clock:
    """The shell's own clock: sleeping moves it and does not wait."""

    now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Launch:
    """One opening of the app, with the window replaced by a record of what it said."""

    def __init__(self) -> None:
        self.windows: list[bool] = []  # busy, for each window opened
        self.cards: list[tuple[str, str]] = []  # (sentence, code)
        self.said: list[str] = []
        self.browser: list[str] = []
        self.clock = _Clock()

    def say(self, text, *_a):
        self.said.append(text)

    def fail(self, reason, _details, _code, shown):
        self.cards.append((reason, shown))


@pytest.fixture
def launch(monkeypatch):
    seen = _Launch()

    def _window(_webview, *, busy):
        seen.windows.append(busy)
        if busy:
            shell._boot_steps(busy)
        return 0

    monkeypatch.setattr(sys, "argv", ["kestrel"])
    monkeypatch.setattr(shell, "time", seen.clock)
    monkeypatch.setattr(shell, "_configure_logging", lambda: None)
    monkeypatch.setattr(shell, "set_app_identity", lambda: False)
    monkeypatch.setattr(shell, "_import_webview", lambda: object())
    monkeypatch.setattr(shell, "_run_window", _window)
    monkeypatch.setattr(shell, "_Splash", lambda *_a: seen)
    for name in ("_quitting", "_started", "_boot_failed", "_quiet", "_have_lock", "_focused"):
        monkeypatch.setattr(shell, name, False)
    monkeypatch.setattr(shell, "server", None)
    monkeypatch.setattr(shell, "server_thread", None)
    monkeypatch.setattr(shell.webbrowser, "open", lambda url: seen.browser.append(url) or True)
    yield seen
    shell.release_single_instance()


@pytest.mark.parametrize("command", ["run", "worker", "serve"])
def test_the_app_beside_a_command_says_so_at_once(command, launch):
    """`serve` here has not opened its port yet, so there is no address to open."""
    with _a_command(command):
        assert shell.run_desktop() == 0
        assert launch.windows == [True]
        [(sentence, code)] = launch.cards
        assert f"kestrel {command}" in sentence and "Ctrl+C" in sentence
        assert "Try again" in sentence and "closing" not in sentence
        assert ("finish" in sentence) is (command != "serve"), "serve never finishes by itself"
        assert code == "STA-009"
        assert shell.BUSY not in launch.said, "nothing is closing"
        assert launch.clock.now < 5
        shell._stop_server()  # the card's window is closed while the command goes on
        shell.release_single_instance()  # and its process ended
        assert shell.run_desktop() == 0
        assert launch.cards[1] == launch.cards[0]
    assert shell._wait_for_lock() is True  # Try again, once the command has ended
    assert not paths.runtime_json().exists()


def test_a_window_that_shows_the_card_does_not_hold_the_lock_itself(launch):
    """On Windows the lock lives while any process has it open, the refused one included."""
    with _a_command("run"):
        assert shell.run_desktop() == 0
        assert len(launch.cards) == 1
    with _another_process() as app:
        assert app == "held", "the command can be run again while the card is open"


def _served(monkeypatch, meanwhile):
    """serve() whose run is `meanwhile`."""
    from types import SimpleNamespace

    monkeypatch.setattr("kestrel.db.migrate.run_migrations", lambda *_a, **_k: None)
    monkeypatch.setattr(serve, "_configure_serve_logging", lambda _level: None)
    monkeypatch.setattr(serve, "build_app", lambda **_k: None)
    monkeypatch.setattr(serve, "_make_server",
                        lambda *_a, **_k: SimpleNamespace(run=lambda **_kw: meanwhile()))
    serve.serve(open_browser=False)


def _in_a_command(_monkeypatch, meanwhile):
    with cli._only_kestrel("run"):
        meanwhile()


ENDS = {
    "old card closed": lambda _m, meanwhile: (meanwhile(), shell._stop_server()),
    "start aborted": lambda _m, meanwhile: (meanwhile(), shell.abort_start("no_port")),
    "app quit": lambda _m, meanwhile: (meanwhile(), shell._finish_quit()),
    "command ended": _in_a_command,
    "serve ended": _served,
}


@pytest.mark.parametrize("content", ['{"port": 8765, "pid": 1}', '{"port": 87', "[]", None])
@pytest.mark.parametrize("end", sorted(ENDS))
def test_nothing_removes_a_runtime_json_that_is_not_its_own(end, content, launch, monkeypatch):
    """The open app's file went when a card left from earlier was closed; the icon then said the
    last session was still closing."""

    def _now_there():
        paths.ensure_dirs()
        if content is None:
            paths.runtime_json().unlink(missing_ok=True)
        else:
            paths.runtime_json().write_text(content, encoding="utf-8")

    ENDS[end](monkeypatch, _now_there)
    file = paths.runtime_json()
    assert (file.read_text(encoding="utf-8") if file.exists() else None) == content


@pytest.mark.parametrize("end", sorted(ENDS))
def test_each_end_removes_its_own_runtime_json(end, launch, monkeypatch):
    ENDS[end](monkeypatch, lambda: shell._write_marker(port=8765))
    assert not paths.runtime_json().exists()


def test_the_app_opens_after_a_command_was_killed(launch):
    with _a_command("run") as child:
        _kill(child)
        assert shell.run_desktop() == 0
    assert launch.windows == [False] and launch.cards == []


def test_with_no_window_the_app_beside_a_command_says_so_in_text(launch, monkeypatch, capsys):
    from kestrel.services import delivery

    told: list[str] = []
    monkeypatch.setattr(delivery, "_toast", lambda _title, body: told.append(body) or True)
    monkeypatch.setattr(shell, "_import_webview", lambda: None)
    monkeypatch.setattr(shell, "_start_backend", lambda *_a: pytest.fail("a second Kestrel"))
    with _a_command("worker"):
        assert shell.run_desktop() == 0
    assert "kestrel worker" in capsys.readouterr().out
    assert len(told) == 1 and "kestrel worker" in told[0]


@pytest.mark.timeout(240)
def test_the_app_beside_a_real_serve_opens_its_address(launch, monkeypatch):
    child = subprocess.Popen(
        [sys.executable, "-m", "kestrel.cli", "serve", "--no-open", "--no-worker"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={**os.environ, "KESTREL_HEADLESS": "1"},
    )
    try:
        end = time.monotonic() + 120
        while not shell._server_answers(shell._runtime_info().get("port")):
            assert child.poll() is None and time.monotonic() < end, "serve never came up"
            time.sleep(0.3)
        port = shell._runtime_info()["port"]
        assert shell.run_desktop() == 0
        assert launch.browser == [f"http://127.0.0.1:{port}/"]
        assert launch.windows == [] and launch.clock.now < 5
        # Try again on a card shown while serve was starting: the page opens, the window goes.
        quits: list[int] = []
        monkeypatch.setattr(shell, "do_quit", lambda: quits.append(1))
        shell._boot_steps(busy=True)
        assert len(launch.browser) == 2 and quits == [1] and launch.cards == []
        # No browser on this computer: the card, never silence.
        monkeypatch.setattr(shell.webbrowser, "open", lambda _url: False)
        assert shell.run_desktop() == 0
        assert "kestrel serve" in launch.cards[0][0]
    finally:
        _kill(child)


# ---- runtime.json left behind by a killed copy (D-QUEUE-39907)
@contextmanager
def _answering(body: dict):
    """A program that answers every request on a free port."""

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *_a):
            pass

    server = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()


KESTREL_HEALTH = {"status": "ok", "service": "kestrel"}


def _marker(pid: int, port: int, *, age_s: float = 0) -> None:
    paths.ensure_dirs()
    paths.runtime_json().write_text(json.dumps({"port": port, "pid": pid}), encoding="utf-8")
    then = time.time() - age_s
    os.utime(paths.runtime_json(), (then, then))


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    return child.pid


@pytest.fixture
def lock_given_back():
    yield
    shell.release_single_instance()


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("left", ["dead", "reused", "other program"])
def test_a_command_starts_when_the_old_port_is_not_this_folders_kestrel(command, left, bodies):
    """The copy that wrote runtime.json was killed and something else answers on its port."""
    with _answering({} if left == "other program" else KESTREL_HEALTH) as port:
        if left == "dead":
            _marker(_dead_pid(), port)
        elif left == "reused":  # this process has the number now, and started after the file
            _marker(os.getpid(), port, age_s=7 * 86400)
        else:
            _marker(os.getpid(), port)
        result = CliRunner().invoke(cli.app, [command])
    assert result.exit_code == 0, result.output
    assert bodies == [command]


@pytest.mark.parametrize("args", [["reset"], ["restore", "no-such-backup.zip"]])
def test_reset_and_restore_go_on_past_a_killed_copys_port(args, lock_given_back):
    with _answering(KESTREL_HEALTH) as port:
        _marker(_dead_pid(), port)
        result = CliRunner().invoke(cli.app, args, input="n\n")
    assert result.exit_code != 0  # the answer was no, and there is no such backup
    assert "Kestrel is running" not in result.output


@pytest.mark.parametrize("args", [["serve"], ["reset"], ["restore", "no-such-backup.zip"]])
def test_an_older_kestrel_that_took_no_lock_is_still_believed(args, bodies, lock_given_back):
    with _answering(KESTREL_HEALTH) as port:
        _marker(os.getpid(), port)
        result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 2 and "Kestrel is running" in result.output
    assert bodies == []


@pytest.mark.skipif(sys.platform == "win32", reason="Windows holds a mutex, not a file lock")
@pytest.mark.parametrize("args", [["serve"], ["worker"], ["run"], ["reset"], ["restore", "x.zip"]])
def test_a_disk_without_file_locks_is_named_not_a_running_kestrel(args, bodies, monkeypatch):
    import fcntl

    def _no(*_a):
        raise OSError(errno.ENOTSUP, "not supported")

    monkeypatch.setattr(fcntl, "flock", _no)
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 2, result.output
    assert "Kestrel is running" not in result.output
    assert "does not support file locks" in result.output
    assert bodies == []
