"""The bash that runs a GitHub `shell: bash` workflow step inside a test (D-TEST-3309).

The steps run on GitHub's Ubuntu runner; the tests run them locally. On Windows a test run from
PowerShell has no bash on PATH, so the bash is Git for Windows' own, found from git's install
folder by full path, never the WSL launcher in System32. Its bin\\bash.exe wrapper puts Git's
usr/bin first on PATH itself, so the step's date, sed and tr are Git's. Elsewhere, bash on PATH.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path


def git_bash() -> str | None:
    if sys.platform != "win32":
        return shutil.which("bash")
    git = shutil.which("git")
    if git is None:
        return None
    for root in Path(git).resolve().parents:
        candidate = root / "bin" / "bash.exe"
        # A Git for Windows root holds both bin\bash.exe and usr\bin (an MSYS2 usr folder,
        # whose bin\bash.exe has no usr\bin beside it, is not one).
        if candidate.is_file() and (root / "usr" / "bin").is_dir():
            return str(candidate)
    return None
