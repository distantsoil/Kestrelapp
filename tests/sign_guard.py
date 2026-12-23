"""Stops the signing rehearsal tests from building or downloading, whatever the script under
test does (D-TEST-20201). Every child process inherits these from the test's environment."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

# The discard port: nothing listens, so a download fails at once without leaving the machine.
DEAD_PROXY = "http://127.0.0.1:9"
REFUSAL = "refused: a test never builds or syncs"


def block_builds_and_downloads(monkeypatch: pytest.MonkeyPatch, stubs: Path) -> None:
    """Refuse `python -m PyInstaller` and `uv`, and send every download to a dead proxy.

    shortcut: .NET under Windows PowerShell 5.1 ignores the proxy variables; only the signing
    wrapper runs there and it downloads nothing.
    """
    (stubs / "PyInstaller").mkdir(parents=True, exist_ok=True)
    (stubs / "PyInstaller" / "__init__.py").write_text(
        f"raise SystemExit({REFUSAL!r})\n", encoding="utf-8"
    )
    if os.name == "nt":
        (stubs / "uv.cmd").write_text(
            f"@echo off\r\necho {REFUSAL} 1>&2\r\nexit /b 1\r\n", encoding="utf-8"
        )
    else:
        (stubs / "uv").write_text(f"#!/bin/sh\necho '{REFUSAL}' >&2\nexit 1\n", encoding="utf-8")
        (stubs / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", str(stubs), prepend=os.pathsep)
    monkeypatch.setenv("PYTHONPATH", str(stubs), prepend=os.pathsep)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, DEAD_PROXY)
        monkeypatch.setenv(name.lower(), DEAD_PROXY)
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
