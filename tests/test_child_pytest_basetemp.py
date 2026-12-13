"""A child pytest with xdist workers keeps its temp folders in its own test folder (D-TEST-3324).

pytest-xdist makes a numbered temp folder even when no test asks for one, and as the child
session ends pytest prunes the older numbered folders in the shared default root
(pytest-of-<user>). Under a full gate those are the gate's own large folders: the delete ran past
the suite's 60 s limit and failed batch 1's stress run twice. Every test that starts a child
pytest with `-n` therefore passes `--basetemp`. KF-093.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# A child command that collects only, with xdist switched off later, makes no temp folder.
COLLECTS_ONLY = {"tests/test_failfast_invariant.py": "OLD_SUITE is collected with -p no:xdist"}


def _strings(node: ast.AST) -> list[str]:
    return [n.value for n in ast.walk(node)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _unbounded_children(source: str) -> list[int]:
    """Lines of list literals that start `-m pytest` with `-n` and no `--basetemp`."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.List):
            continue
        words = _strings(node)
        pairs = list(zip(words, words[1:], strict=False))
        workers = ("-n", "0") not in pairs and "-n" in words  # -n 0 starts no workers
        if ("-m", "pytest") in pairs and workers and "--basetemp" not in words:
            found.append(node.lineno)
    return found


def test_the_check_finds_a_child_without_its_own_temp_folder():
    bare = 'cmd = [sys.executable, "-m", "pytest", "-n", "2", "tests/test_x.py"]\n'
    bounded = ('cmd = [sys.executable, "-m", "pytest", "--basetemp", str(tmp / "t"),\n'
               '       "-n", "2", "tests/test_x.py"]\n')
    serial = 'cmd = [sys.executable, "-m", "pytest", "-q", "tests/test_x.py"]\n'
    no_workers = 'cmd = [sys.executable, "-m", "pytest", "-n", "0", "tests/test_x.py"]\n'
    assert _unbounded_children(bare) == [1]
    assert _unbounded_children(bounded) == []
    assert _unbounded_children(serial) == []
    assert _unbounded_children(no_workers) == []


def test_every_child_pytest_with_workers_has_its_own_temp_folder():
    offenders = []
    for path in sorted((ROOT / "tests").glob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel in COLLECTS_ONLY or path.name == Path(__file__).name:
            continue
        offenders += [f"{rel}:{line}"
                      for line in _unbounded_children(path.read_text(encoding="utf-8"))]
    assert offenders == [], (
        "a child pytest with -n needs --basetemp inside its own tmp_path (D-TEST-3324): "
        + ", ".join(offenders))


def test_the_collect_only_exception_still_collects_without_xdist():
    text = (ROOT / "tests" / "test_failfast_invariant.py").read_text(encoding="utf-8")
    assert '"--collect-only", "-p", "no:xdist"' in text
