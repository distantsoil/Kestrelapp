"""Launch the installed Claude Code client's own browser login on an explicit local click.

Only an exit result is retained, in memory. This is never a model credential, a
claim about the current account or a reason to start or resume scoring.
"""

from __future__ import annotations

import contextlib
import hmac
import secrets
import subprocess
import tempfile
import threading
from pathlib import Path

from kestrel import paths
from kestrel.llm.claude_cli import _environment, _executable
from kestrel.llm.profiles import no_console_window

_TIMEOUT = 180


def _spawn(binary: Path, directory: Path) -> subprocess.Popen:
    return subprocess.Popen(  # noqa: S603 - fixed command, native binary, no shell
        [str(binary), "auth", "login"], cwd=directory, env=_environment(str(directory)),
        close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **no_console_window(),
    )


class Login:
    """One bounded attempt for the desktop. Status reads cannot start a process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stamp = secrets.token_hex(32)
        self._state = "idle"
        self._last_start = ""
        self._cancel_stamp = ""
        self._proc: subprocess.Popen | None = None
        self.finished = threading.Event()
        self.finished.set()

    def last_start(self) -> str:
        """Identify a newer explicit login, independent of its eventual result."""
        with self._lock:
            return self._last_start

    def completed(self, start: str) -> bool:
        """A reset or a newer login retires any unconsumed result."""
        with self._lock:
            return bool(start and self._state == "completed"
                        and hmac.compare_digest(start, self._last_start))

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return {"state": self._state, "stamp": self._stamp}

    def _change(self, state: str) -> None:
        self._state = state
        self._stamp = secrets.token_hex(32)

    def _stop(self, state: str) -> None:
        if self._proc is not None:
            with contextlib.suppress(OSError):
                self._proc.kill()
        self._change(state)

    def reset(self) -> None:
        """Forget this attempt on reset or shutdown. Never sign the person out of Claude."""
        with self._lock:
            self._stop("idle")

    def cancel(self, stamp: str) -> bool:
        """The waiting form can withdraw its own unconsumed success as well."""
        with self._lock:
            if (self._state not in ("waiting", "completed") or not self._cancel_stamp
                    or not hmac.compare_digest(self._cancel_stamp, stamp)):
                return False
            self._stop("canceled")
            return True

    def act(self, op: str, stamp: str) -> None:
        with self._lock:
            if not hmac.compare_digest(self._stamp, stamp):
                return
            if op != "start" or self._proc is not None:
                return
            self._last_start = stamp
            folder = None
            try:
                binary = _executable()
                if binary is None:
                    self._change("missing")
                    return
                folder = paths.claude_scratch()
                proc = _spawn(binary, Path(folder.name))
                self._proc = proc
                self._change("waiting")
                self._cancel_stamp = self._stamp
                self.finished.clear()
                threading.Thread(target=self._wait, args=(proc, folder),
                                 name="claude-login-wait", daemon=True).start()
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                self._stop("failed")
                if self._proc is not None:
                    with contextlib.suppress(OSError, subprocess.SubprocessError):
                        self._proc.wait(timeout=1)
                    self._proc = None
                if folder is not None:
                    with contextlib.suppress(OSError):
                        folder.cleanup()
                self.finished.set()

    def _wait(self, proc: subprocess.Popen, folder: tempfile.TemporaryDirectory) -> None:
        outcome = "failed"
        try:
            if proc.wait(timeout=_TIMEOUT) == 0:
                outcome = "completed"
        except (OSError, subprocess.SubprocessError) as exc:
            if isinstance(exc, subprocess.TimeoutExpired):
                outcome = "timeout"
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.kill()
                proc.wait(timeout=2)
        finally:
            with contextlib.suppress(OSError):
                folder.cleanup()
            with self._lock:
                self._proc = None
                if self._state == "waiting":
                    self._change(outcome)
                self.finished.set()


session = Login()
