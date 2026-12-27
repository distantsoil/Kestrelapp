"""Manual Windows probe: does a running Kestrel answer the end of a Windows session (D-UI-39603)?

It never shuts the PC down, signs out or restarts. It sends the two messages Windows itself
sends, WM_QUERYENDSESSION and then WM_ENDSESSION, to the windows of one running Kestrel and to
nothing else, and reports the answer and how long Kestrel took to exit.

Use a throwaway data folder, never your own. In PowerShell, from the repository:

    $env:KESTREL_DATA_HOME = "$env:TEMP\\kestrel-probe"
    uv run python -m kestrel.desktop          # start Kestrel; leave its window open
    uv run python scripts/diag/probe_windows_session_end.py          # in a second window

Run it three times, starting Kestrel again each time: with the window open, with the window
closed to the tray, and with Kestrel started by `python -m kestrel.desktop --tray`.
Expected each time: every window answers 1, and Kestrel exits within a few seconds. Add
`--ask-only` to send the question alone: Kestrel must answer 1 and stay open.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from pathlib import Path

WM_QUERYENDSESSION, WM_ENDSESSION = 0x0011, 0x0016
SMTO_ABORTIFHUNG = 0x0002
SYNCHRONIZE = 0x00100000
ANSWER_WAIT_MS = 10_000  # Windows itself gives a window about five seconds
EXIT_WAIT_MS = 60_000


def main() -> int:
    if sys.platform != "win32":
        print("This probe runs on Windows only.")
        return 2
    home = os.environ.get("KESTREL_DATA_HOME")
    if not home:
        print("Set KESTREL_DATA_HOME to a throwaway data folder first; see the top of this file.")
        return 2
    try:
        info = json.loads((Path(home) / "runtime.json").read_text(encoding="utf-8"))
        pid = int(info["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        print(f"No running Kestrel found for {home} (no readable runtime.json).")
        return 2

    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, wintypes.UINT,
        wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD

    windows: list[tuple[int, str]] = []

    def collect(hwnd: int, _lparam: int) -> bool:
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        title = ctypes.create_unicode_buffer(200)
        user32.GetWindowTextW(hwnd, title, 200)
        if owner.value == pid and title.value.startswith("Kestrel"):  # hidden ones included
            windows.append((hwnd, title.value))
        return True

    user32.EnumWindows(enum_proc(collect), 0)
    if not windows:
        print(f"Process {pid} has no window titled Kestrel.")
        return 2

    def send(hwnd: int, msg: int, wparam: int) -> tuple[int | None, float]:
        answer = ctypes.c_size_t()
        start = time.monotonic()
        ok = user32.SendMessageTimeoutW(hwnd, msg, wparam, 0, SMTO_ABORTIFHUNG, ANSWER_WAIT_MS,
                                        ctypes.byref(answer))
        return (answer.value if ok else None), time.monotonic() - start

    process = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    refused = False
    for hwnd, title in windows:
        answer, took = send(hwnd, WM_QUERYENDSESSION, 0)
        print(f"WM_QUERYENDSESSION to {title!r}: answer={answer} in {took:.2f} s "
              "(1 = yes; 0 = Kestrel refuses the shutdown; None = no answer in time)")
        refused = refused or answer != 1
    if refused or "--ask-only" in sys.argv[1:]:
        print("Not sending WM_ENDSESSION." + (" FAIL: a window did not answer 1." * refused))
        return 1 if refused else 0
    start = time.monotonic()
    for hwnd, title in windows:
        _answer, took = send(hwnd, WM_ENDSESSION, 1)
        print(f"WM_ENDSESSION to {title!r}: returned in {took:.2f} s")
    gone = bool(process) and kernel32.WaitForSingleObject(process, EXIT_WAIT_MS) == 0
    print(f"Kestrel exited: {gone}, {time.monotonic() - start:.1f} s after the session end.")
    print("Then check kestrel.log in that data folder for quit_requested and kestrel_exit_clean.")
    return 0 if gone else 1


if __name__ == "__main__":
    raise SystemExit(main())
