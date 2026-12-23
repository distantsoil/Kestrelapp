"""The guard under the signing rehearsal tests (tests/sign_guard.py, D-TEST-20201). Each test
checks the guard is in place before it tries the thing refused, so a broken guard fails here
without building, syncing or downloading."""

from __future__ import annotations

import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from tests.sign_guard import DEAD_PROXY, REFUSAL, block_builds_and_downloads


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    block_builds_and_downloads(monkeypatch, tmp_path)
    return tmp_path


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        args, capture_output=True, text=True, encoding="utf-8", timeout=45, check=False
    )


def test_a_pyinstaller_build_is_refused(stubs: Path):
    # --version builds nothing even where the guard is missing.
    done = _run([sys.executable, "-m", "PyInstaller", "--version"])
    assert done.returncode != 0
    assert REFUSAL in done.stderr


def test_uv_sync_is_refused(stubs: Path):
    uv = shutil.which("uv")
    assert uv and Path(uv).parent == stubs, uv  # never run the real uv sync
    done = _run([uv, "sync"])
    assert done.returncode != 0
    assert REFUSAL in done.stderr


def test_a_python_download_fails_at_the_dead_proxy(stubs: Path):
    assert urllib.request.getproxies().get("https") == DEAD_PROXY  # before any request
    with pytest.raises(urllib.error.URLError):
        # Its own opener: urlopen keeps the first proxy it sees for the rest of the worker.
        urllib.request.build_opener().open("https://example.invalid/model", timeout=30)


def test_a_powershell_download_fails_at_the_dead_proxy(stubs: Path):
    pwsh = shutil.which("pwsh")
    assert pwsh, "pwsh is required to execute the rehearsal script"
    shell = [pwsh, "-NoProfile", "-NonInteractive", "-Command"]
    proxy = _run(
        [*shell, "[System.Net.Http.HttpClient]::DefaultProxy.GetProxy('https://api.nuget.org/')"
         ".Authority"]
    )
    assert proxy.stdout.strip() == "127.0.0.1:9", proxy.stdout + proxy.stderr  # before any request
    target = stubs / "download.bin"
    done = _run(
        [*shell, "$ErrorActionPreference = 'Stop'; "
         f"Invoke-WebRequest -Uri https://api.nuget.org/v3/index.json -OutFile '{target}'"]
    )
    assert done.returncode != 0
    assert not target.exists()
