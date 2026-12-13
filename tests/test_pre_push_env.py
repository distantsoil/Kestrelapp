"""The pre-push hook clears git's variables before it starts the gate (#330, D-TEST-1033).

Git exports GIT_DIR (an absolute path from a linked worktree), GIT_PREFIX, GIT_EXEC_PATH and any
`git -c` setting to a hook. A test's git in a scratch folder then followed GIT_DIR into the clone:
it moved branches and wrote `core.bare`, `user.*` and `commit.gpgsign` into the shared config.
These tests run a real `git push` through the real hook file, from a linked worktree and from the
main checkout of a throwaway clone in `tmp_path`, with a fake `uv` standing in for the gate. Every
git call made here passes an environment with no inherited GIT_* name, so the tests are safe even
when the suite itself runs under a hook from a worktree.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / ".githooks" / "pre-push"

# Stands in for `uv run --extra dev python scripts/check.py`: records the GIT_* names it was
# given, then does what a test did on 2026-12-07: a scratch repository that commits and writes
# config. With an inherited GIT_DIR every one of those writes lands in the clone.
FAKE_UV = r"""#!/bin/sh
env | sed -n 's/^\(GIT_[A-Za-z0-9_]*\)=.*/\1/p' | sort > "$PROBE_OUT"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
scratch=$(mktemp -d)
cd "$scratch" || exit 3
git init -q . >/dev/null 2>&1
git config user.name Tester
git config user.email tester@example.invalid
git config commit.gpgsign false
git commit -q --allow-empty -m junk >/dev/null 2>&1
git config core.bare true
exit "${PROBE_EXIT:-0}"
"""


def _env(tmp: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    env["PATH"] = str(tmp / "bin") + os.pathsep + env["PATH"]
    env.update(extra)
    return env


def _git(cwd: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _setup_git(cwd: Path, env: dict[str, str], *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _state(clone: Path, wt: Path, env: dict[str, str]) -> dict[str, object]:
    common = clone / ".git"
    refs = _git(
        clone,
        env,
        f"--git-dir={common}",
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        "refs/heads",
        "refs/tags",
    ).stdout
    return {
        "refs": refs,
        "config": (common / "config").read_bytes(),
        "wt_head": (common / "worktrees" / wt.name / "HEAD").read_text(encoding="utf-8"),
        "worktrees": _git(clone, env, "worktree", "list", "--porcelain").stdout,
        "clone_status": _git(clone, env, "status", "--porcelain=v1", "-z").stdout,
        "wt_status": _git(wt, env, "status", "--porcelain=v1", "-z").stdout,
    }


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
    (tmp_path / "bin").mkdir()
    uv = tmp_path / "bin" / "uv"
    uv.write_text(FAKE_UV, encoding="utf-8", newline="\n")
    uv.chmod(0o755)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-push").write_bytes(HOOK.read_bytes())
    (hooks / "pre-push").chmod(0o755)
    env = _env(tmp_path, PROBE_OUT=str(tmp_path / "probe.txt"))
    remote, clone, wt = tmp_path / "remote.git", tmp_path / "clone", tmp_path / "wt"
    _setup_git(tmp_path, env, "init", "-q", "--bare", str(remote))
    _setup_git(tmp_path, env, "init", "-q", "-b", "main", str(clone))
    _setup_git(
        clone,
        env,
        "-c",
        "user.name=a",
        "-c",
        "user.email=a@example.invalid",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "seed",
    )
    _setup_git(clone, env, "remote", "add", "origin", str(remote))
    _setup_git(clone, env, "config", "core.hooksPath", str(hooks))
    _setup_git(clone, env, "worktree", "add", "-q", "-b", "topic", str(wt))
    return tmp_path, clone, wt, env


@pytest.mark.parametrize("where", ["worktree", "main checkout"])
def test_a_push_runs_the_gate_with_no_git_location_and_changes_nothing_local(setup, where):
    tmp, clone, wt, env = setup
    cwd, branch = (wt, "topic") if where == "worktree" else (clone, "main")
    before = _state(clone, wt, env)
    pushed = _git(cwd, env, "push", "-q", "origin", branch)
    assert pushed.returncode == 0, pushed.stderr
    assert _state(clone, wt, env) == before
    assert (tmp / "probe.txt").read_text(encoding="utf-8").split() == []
    remote_head = _git(tmp, env, f"--git-dir={tmp / 'remote.git'}", "rev-parse", branch)
    assert remote_head.stdout.strip() == _git(cwd, env, "rev-parse", "HEAD").stdout.strip()


def test_a_failing_gate_still_stops_the_push(setup):
    tmp, clone, wt, env = setup
    env = {**env, "PROBE_EXIT": "1"}
    before = _state(clone, wt, env)
    pushed = _git(wt, env, "push", "-q", "origin", "topic")
    assert pushed.returncode != 0
    assert _state(clone, wt, env) == before
    gone = _git(tmp, env, f"--git-dir={tmp / 'remote.git'}", "rev-parse", "--verify", "-q", "topic")
    assert gone.returncode != 0
