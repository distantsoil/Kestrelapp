"""Run the API + worker (SPEC-INTERFACES 1.1). Bind the port ourselves so we know it before serving,
write it and the pid to runtime.json (so a second launch, the MCP server, and the extension can find
the running instance), then run uvicorn. The port comes from a small deterministic ladder starting
at 8765, falling back to an OS-assigned one only if every rung is busy, because the browser
extension can only discover the app by probing (see bind_free_port). The desktop shell (Phase 14)
reuses build_app + this port-binding; `kestrel serve` is the headless path with no window."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from datetime import UTC
from pathlib import Path

import httpx
import structlog
import uvicorn

from kestrel import paths
from kestrel.web.app import build_app

log = structlog.get_logger()


# The browser extension cannot read runtime.json: an MV3 service worker has no filesystem access.
# Its only way to find a running Kestrel is to probe. A purely OS-assigned port makes that
# impossible (65k candidates), which is why the extension shipped unable to reach the app out of
# the box (AFTERACTION 3.9). So the app claims a deterministic, documented ladder first and only
# falls back to an ephemeral port if every rung is taken. runtime.json still records the truth.
PORT_LADDER = tuple(range(8765, 8775))


def bind_host() -> str:
    """0.0.0.0 when the operator has opted into LAN access, else loopback only.

    Read from `get_settings()`, which is the file plus environment layer and does NOT consult the
    `setting` table. That is deliberate and it matters: the bind is chosen once, before the app (and
    therefore before any database session) exists, so a DB-backed toggle could not take effect
    without a restart anyway. It also keeps this in step with app.py, which reads bind_all the same
    way for the Host and Origin allowlists. The consequence, stated because the UI has to say it
    too: a change takes effect after a restart. The Settings switch (#27, kestrel.services.
    lan_access) therefore writes the user's settings.yml, the one place every reader already
    looks, and says so; KESTREL_SERVER__BIND_ALL still overrides the file. A toggle that wrote
    only the table would leave LAN mode half-applied.

    Binding beyond loopback is safe only because kestrel/web/auth.py requires the shared key on
    every non-loopback request; do not widen this without that middleware in place.
    """
    try:
        from kestrel.config import get_settings

        return "0.0.0.0" if get_settings().server.bind_all else "127.0.0.1"  # noqa: S104  all-interfaces bind is an explicit setting
    except Exception as exc:  # a settings failure must not make the app unservable
        log.warning("bind_host_settings_failed", error=str(exc))
        return "127.0.0.1"


def _try_bind(port: int, host: str = "127.0.0.1") -> socket.socket | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # Deliberately NOT SO_REUSEADDR on a ladder rung. Setting it on Windows would let this bind
    # succeed onto a port another Kestrel is already serving, so a failed bind is the signal we
    # want: it means "taken, try the next rung". This is a collision check, NOT a defense against a
    # hostile process, which would need SO_EXCLUSIVEADDRUSE and is anyway covered by the
    # single-instance mutex. The tradeoff is that lingering TIME_WAIT connections on a rung can push
    # a quick restart onto the next one; that is harmless here because the extension discovers the
    # app by probing rather than by assuming a fixed port.
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        return None
    return sock


# Chromium and Edge refuse to open this port (net::ERR_UNSAFE_PORT). It is the only one of their
# refused ports above 10000, where a PC with a custom dynamic range can hand it out (D-TEST-3331).
_BROWSER_REFUSED_PORTS = frozenset({10080})


def bind_free_port(*, ladder: bool = True, host: str | None = None) -> tuple[socket.socket, int]:
    """Bind and return a listening socket plus its port.

    ladder=True (the app's real serve paths) prefers PORT_LADDER so the extension can find it.
    ladder=False (tests, and any caller that just needs some port) goes straight to ephemeral, so
    concurrent test servers never contend for a fixed rung.

    host defaults to bind_host(), i.e. 0.0.0.0 only when the operator turned on bind_all. Tests pass
    it explicitly so they never open a LAN-visible socket on the operator's machine.
    """
    target = host if host is not None else bind_host()
    if ladder:
        for port in PORT_LADDER:
            sock = _try_bind(port, target)
            if sock is not None:
                return sock, port
    while True:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((target, 0))
        port = sock.getsockname()[1]
        if port not in _BROWSER_REFUSED_PORTS:
            return sock, port
        sock.close()


def write_runtime(port: int, pid: int, **extra: str) -> None:
    paths.ensure_dirs()
    paths.replace_text(paths.runtime_json(), json.dumps({"port": port, "pid": pid, **extra}))


GRACEFUL_REQUEST_S = 1  # open web requests get this long at quit, then they are cancelled (D-UI-90)


def _make_server(app, *, log_level: str) -> uvicorn.Server:
    config = uvicorn.Config(
        app,
        log_level=log_level,
        lifespan="on",
        # proxy_headers=False is a SECURITY setting here, not a preference. uvicorn defaults it to
        # True and trusts FORWARDED_ALLOW_IPS (default "127.0.0.1") to rewrite request.client from
        # X-Forwarded-For. The LAN auth middleware exempts loopback based on request.client, so with
        # that env var set to "*" by anything on the machine, a LAN device could set
        # X-Forwarded-For: 127.0.0.1 and skip authentication entirely. Kestrel binds its own socket
        # and is never behind a proxy, so there is nothing to lose by turning it off.
        proxy_headers=False,
        # access_log=False keeps the shared secret out of the log files. The QR join is
        # GET /auth?key=<secret>, and uvicorn's access logger writes the full path and query
        # verbatim to stderr, which the packaged --windowed build has already redirected to
        # logs/stderr.log. That would put the operator's key on disk in cleartext on every join,
        # against the standing rule that no secret goes in logs. Kestrel's own structlog output is
        # unaffected.
        access_log=False,
        # Quit must finish (D-UI-17). Without a cap uvicorn waits for every open request to end
        # before it runs the lifespan drain, and a hosted model call may stay open for minutes: on
        # 0.2.0 a Quit during an import left the process running with no window and no tray.
        # An abandoned page request is safe to cut; background work lives in task rows.
        timeout_graceful_shutdown=GRACEFUL_REQUEST_S,
    )
    server = uvicorn.Server(config)
    # Off-main-thread signal handling (SPEC-INTERFACES 1.1 trap 6): a no-op callable is the
    # version-robust fix for older uvicorn. Current uvicorn (capture_signals) checks the thread
    # itself: handlers are installed only when run() is on the main thread, which is exactly the
    # `kestrel serve` case, so Ctrl+C there triggers the graceful lifespan shutdown (worker drain,
    # lease release) rather than a bare KeyboardInterrupt mid-task.
    server.install_signal_handlers = lambda: None
    return server


def should_open_browser() -> bool:
    """The default for `kestrel serve --open`: open the UI in the default browser on macOS and
    Linux when a display is likely. Never on Windows (the desktop shell is the window there), never
    under KESTREL_HEADLESS=1, and not on a Linux session with no DISPLAY or WAYLAND_DISPLAY."""
    if os.environ.get("KESTREL_HEADLESS") == "1":
        return False
    if sys.platform == "win32":
        return False
    if sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def open_browser_when_healthy(port: int, url: str, timeout: float = 30.0) -> threading.Thread:
    """Open `url` in the default browser from a daemon thread once /health answers, so the first
    page load never races the lifespan startup. Daemon: it must never hold the process open."""

    def _go() -> None:
        if wait_for_health(port, timeout=timeout):
            try:
                webbrowser.open(url)
            except Exception as exc:  # no registered browser: the URL was printed anyway
                log.warning("browser_open_failed", error=str(exc))
        else:
            log.warning("browser_not_opened_health_never_up", port=port)

    thread = threading.Thread(target=_go, name="open-browser", daemon=True)
    thread.start()
    return thread


def _configure_serve_logging(log_level: str) -> None:
    """Configure file logging for `kestrel serve` (same as desktop) plus a single console handler.

    The console handler is marked so we can detect and avoid adding duplicates on repeated calls.
    """
    import logging

    from kestrel.logging_setup import configure_logging

    configure_logging(log_level)
    root = logging.getLogger()
    # Check if our marked console handler is already attached
    for h in root.handlers:
        if getattr(h, "_kestrel_serve_console", False):
            return
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(message)s"))
    console._kestrel_serve_console = True
    root.addHandler(console)


def serve(
    *,
    worker: bool = True,
    log_level: str = "info",
    open_browser: bool | None = None,
    announce: Callable[[str], None] | None = None,
) -> None:
    """Blocking headless serve for `kestrel serve`. Writes runtime.json, serves until interrupted,
    and removes runtime.json on exit. `announce` (the CLI passes typer.echo) always receives the
    bound URL; `open_browser` None means should_open_browser()."""
    from kestrel.services import unfinished

    _configure_serve_logging(log_level)
    unfinished.open_database()
    sock, port = bind_free_port()
    write_runtime(port, os.getpid(), command="serve")  # no window here: the app opens this address
    server = _make_server(build_app(worker=worker), log_level=log_level)
    url = f"http://127.0.0.1:{port}/"
    log.info("kestrel serve", port=port, pid=os.getpid(), worker=worker)
    if announce is not None:
        announce(f"Kestrel is serving at {url}  (Ctrl+C to stop)")
    if open_browser if open_browser is not None else should_open_browser():
        open_browser_when_healthy(port, url)
    try:
        server.run(sockets=[sock])
    except KeyboardInterrupt:
        # uvicorn re-raises the captured SIGINT after its graceful shutdown has completed, so by
        # the time we see this the worker has drained and the leases are released. A clean stop.
        log.info("kestrel serve stopped")
        if announce is not None:
            announce("Kestrel stopped.")
    finally:
        paths.remove_own_runtime_json()


def wait_for_health(port: int, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout  # a clock change cannot cut the wait short
    while time.monotonic() < deadline:
        if _health_ok(port):
            return True
        time.sleep(0.2)
    return False


def record_stuck_startup(port: int, waited_s: float) -> Path | None:
    """What a start that never answered is doing (#148, acceptance 2): every thread's stack,
    the task queue by type and status, and the last errors on the unfinished rows (a database
    lock error, when there is one), written to a file the operator can send back. Returns the
    file, or None when it cannot be written (the start still fails, with the log pointer)."""
    import io
    import sys
    import threading
    import traceback
    from datetime import datetime

    from kestrel import __version__

    buf = io.StringIO()
    buf.write(f"Kestrel {__version__} stuck-start dump\n")
    buf.write(f"time: {datetime.now(UTC).isoformat()}\n")
    buf.write(f"pid: {os.getpid()}  port: {port}  waited: {waited_s:.1f} s\n")
    buf.write("threads:\n")
    # faulthandler.dump_traceback needs a real file (it calls fileno); a StringIO raises
    # io.UnsupportedOperation. Every thread's stack is captured portably instead.
    frames = sys._current_frames()
    for ident, frame in frames.items():
        name = next((th.name for th in threading.enumerate() if th.ident == ident),
                    f"thread {ident}")
        buf.write(f"--- {name} ---\n")
        buf.writelines(traceback.format_stack(frame))
    buf.write("tasks by type and status:\n")
    try:
        from sqlalchemy import func, select

        from kestrel.db.engine import make_sync_engine
        from kestrel.db.models import Task

        engine = make_sync_engine(paths.db_path())
        try:
            with engine.connect() as conn:
                rows = conn.execute(
                    select(Task.type, Task.status, func.count(Task.id))
                    .group_by(Task.type, Task.status)
                    .order_by(Task.type, Task.status)
                ).all()
                for t, s, n in rows:
                    buf.write(f"  {t}\t{s}\t{n}\n")
                if not rows:
                    buf.write("  (no tasks)\n")
                errs = conn.execute(
                    select(Task.type, Task.status, Task.last_error)
                    .where(Task.last_error.is_not(None), Task.status.in_(("pending", "leased")))
                    .limit(5)
                ).all()
        finally:
            engine.dispose()
        buf.write("last errors on unfinished tasks:\n")
        for t, s, stored in errs:
            buf.write(f"  {t}\t{s}\t{str(stored)[:200]}\n")
        if not errs:
            buf.write("  (none recorded)\n")
    except Exception as exc:  # noqa: BLE001 - the dump is best effort; the start fails either way
        log.warning("startup_stuck_task_counts_failed",
                    error_type=type(exc).__name__, error=str(exc))
        buf.write("  task counts unavailable (the cause is in kestrel.log, in the logs folder)\n")
    try:
        paths.ensure_dirs()
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        target = paths.logs_dir() / f"startup-stuck-{stamp}.txt"
        target.write_text(buf.getvalue(), encoding="utf-8")
        log.info("startup_stuck_dump", path=str(target))
        return target
    except OSError as exc:
        log.warning("startup_stuck_dump_failed", error=str(exc))
        return None


# D-TEST-1022: the longest a test server may take to finish starting (migrations and lifespan on a
# loaded machine have taken tens of seconds). A ceiling for a start that never happens, not a claim
# about speed: the wait ends the moment the server reports it is up, or its thread is dead.
SERVER_START_CEILING_S = 120.0


def _health_ok(port: int) -> bool:
    """One /health probe, no waiting of its own."""
    try:
        return httpx.get(f"http://127.0.0.1:{port}/health", timeout=2.0).status_code == 200
    except httpx.HTTPError:
        return False


def _server_poll_sleep(seconds: float) -> None:
    time.sleep(seconds)


def _await_server_ready(
    server: uvicorn.Server,
    thread: threading.Thread,
    port: int,
    startup_error: list[BaseException],
    *,
    ceiling: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] | None = None,
    probe: Callable[[int], bool] | None = None,
) -> None:
    """Wait on conditions, polling: the thread is alive (checked on every poll, before and after the
    server reports started), the server reports started (lifespan done, socket listening), then one
    /health probe answers 200. Every failure names what was waited for; a recorded exception is
    chained so its traceback stays visible. The clock, sleep and probe are injectable so the
    waiter is proven without real time."""
    limit = SERVER_START_CEILING_S if ceiling is None else ceiling
    nap = _server_poll_sleep if sleep is None else sleep
    check = _health_ok if probe is None else probe
    deadline = clock() + limit
    while True:
        started = getattr(server, "started", False)
        if not thread.is_alive():
            phase = "answered /health" if started else "finished starting"
            if startup_error:
                raise RuntimeError(
                    f"the test server on port {port} exited before it {phase} "
                    f"({startup_error[0]!r})"
                ) from startup_error[0]
            raise RuntimeError(
                f"the test server on port {port} exited before it {phase}: server.run "
                "returned without an exception (a lifespan failure is logged by uvicorn, "
                "see the captured log)"
            )
        if started and check(port):
            return
        if clock() >= deadline:
            if not started:
                raise RuntimeError(
                    f"the test server on port {port} did not finish starting within {limit} s "
                    "(waited for the server to report started: lifespan startup and listening)"
                )
            raise RuntimeError(
                f"the test server on port {port} reported started but /health did not answer "
                f"200 within {limit} s"
            )
        nap(0.05)


@contextlib.contextmanager
def running_server(*, worker: bool = False, log_level: str = "warning"):
    """Start the server on a background thread, yield its base URL, and stop it on exit. Used by the
    gate test and by any caller that needs a live server without blocking the main thread."""
    # ladder=False: this helper is used by tests and by callers that only need *a* server. Taking a
    # ladder rung here would collide with a real running Kestrel on the operator's machine.
    # Loopback pinned: this helper backs tests and short-lived in-process servers, which must never
    # open a LAN-visible socket just because the operator has bind_all on.
    sock, port = bind_free_port(ladder=False, host="127.0.0.1")
    server = _make_server(build_app(worker=worker), log_level=log_level)
    startup_error: list[BaseException] = []

    def _run() -> None:
        try:
            server.run(sockets=[sock])
        except BaseException as exc:  # noqa: BLE001 - reported to the waiter, which names it
            startup_error.append(exc)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    try:
        _await_server_ready(server, thread, port, startup_error)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)
        # The app engine was created lazily on the server thread's (now dead) loop; drop the cached
        # refs so a later caller in this process builds a fresh one on its own loop.
        from kestrel.db.engine import forget_engine

        forget_engine()
