"""Lints on the tests themselves. A test of a file the repository tracks (or of a private-only
script) fails when that file is missing; it never skips, because a skip reads as a pass and nobody
notices the test stopped running. A test also names no archive or download tool as a command,
because a clean machine may not have it. Each lint scans `tests/**/*.py`, prints every hit as
`path:line`, and is proven on an invented snippet (one that must hit, one that must not).
This file is left out of its own scan, because it holds the samples."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
_PRESENCE = {"exists", "is_file", "is_dir", "isfile", "isdir"}


def _reads_presence(node: ast.AST) -> bool:
    """True when the expression calls `.exists()`, `.is_file()`, `.is_dir()` or an os.path form."""
    return any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr in _PRESENCE
        for n in ast.walk(node)
    )


def _is_skip_call(node: ast.Call) -> bool:
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "skip"
        and isinstance(func.value, ast.Name)
        and func.value.id == "pytest"
    )


def _is_skipif_call(node: ast.Call) -> bool:
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    return name == "skipif"


def skips_on_file_presence(source: str) -> list[int]:
    """Line numbers of a `pytest.skip(...)` made under an `if` that reads whether a path exists, and
    of a `skipif(...)` whose condition reads it."""
    tree = ast.parse(source)
    hits: list[int] = []

    def visit(node: ast.AST, tests_above: list[ast.AST]) -> None:
        if isinstance(node, ast.Call):
            if _is_skip_call(node) and any(_reads_presence(t) for t in tests_above):
                hits.append(node.lineno)
            elif _is_skipif_call(node):
                condition = list(node.args[:1])
                condition += [k.value for k in node.keywords if k.arg == "condition"]
                if any(_reads_presence(c) for c in condition):
                    hits.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child, tests_above + [node.test] if isinstance(node, ast.If) else tests_above)

    visit(tree, [])
    return sorted(set(hits))


def _test_files() -> list[Path]:
    return [
        p
        for p in sorted(TESTS.rglob("*.py"))
        if "__pycache__" not in p.parts and p.resolve() != Path(__file__).resolve()
    ]


def test_no_skip_on_a_file_presence():
    hits = []
    for path in _test_files():
        for line in skips_on_file_presence(path.read_text(encoding="utf-8")):
            hits.append(f"{path.relative_to(ROOT).as_posix()}:{line}")
    assert not hits, (
        "RULE: a test of a tracked or private-only file fails when the file is missing, it never "
        "skips. FIX: assert the file exists, naming it. WHERE:\n" + "\n".join(hits)
    )


def test_the_presence_lint_flags_each_skip_form_and_nothing_else():
    flagged = (
        "import pytest\n"
        "from pathlib import Path\n"
        "SCRIPT = Path('x')\n"
        "pytestmark = pytest.mark.skipif(not SCRIPT.is_file(), reason='r')\n"  # 4
        "@pytest.mark.skipif(not SCRIPT.exists(), reason='r')\n"  # 5
        "def test_a():\n"
        "    if not SCRIPT.exists():\n"
        "        pytest.skip('r')\n"  # 8
        "def test_b():\n"
        "    import os\n"
        "    if os.path.isfile('x') or True:\n"
        "        pytest.skip('r')\n"  # 12
    )
    assert skips_on_file_presence(flagged) == [4, 5, 8, 12]
    clean = (
        "import pytest\n"
        "import sys\n"
        "pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='r')\n"
        "def test_a(tmp_path):\n"
        "    assert (tmp_path / 'f').exists() or True\n"
        "    if sys.platform == 'win32':\n"
        "        pytest.skip('r')\n"
        "def test_b(tmp_path):\n"
        "    if (tmp_path / 'f').exists():\n"
        "        return\n"
        "    assert True\n"
        "def test_c():\n"
        "    text = \"if not p.exists():\\n    pytest.skip('x')\"\n"
        "    assert text\n"
    )
    assert skips_on_file_presence(clean) == []


# A list literal whose first element is a double-quoted archive/download tool name.
# The lookbehind keeps a dict subscript (r["zip"]) from counting; single-quoted
# samples in test input data (['curl']) do not count, matching the rule's
# double-quoted first-argv-element form.
_ARGV0 = re.compile(r'(?<![A-Za-z0-9_.])\[\s*"(tar|unzip|zip|curl|wget)"')


def _hits_in(text: str) -> list[int]:
    """Line numbers (1-based) of `text` that name one of the tools as a command."""
    return [n for n, line in enumerate(text.splitlines(), start=1) if _ARGV0.search(line)]


def _archive_tool_hits() -> list[str]:
    """Every hit in the test tree as `path:line`, relative to the repository root."""
    return [f"{path.relative_to(ROOT).as_posix()}:{lineno}" for path in _test_files()
            for lineno in _hits_in(path.read_text(encoding="utf-8"))]


def test_no_test_runs_an_archive_tool() -> None:
    """L3: no test names an archive or download tool as a command."""
    hits = _archive_tool_hits()
    if hits:
        print("\n".join(hits))
    assert not hits, "a test named an archive tool as a command:\n" + "\n".join(hits)


def test_scan_flags_the_shell_out_and_passes_the_tarfile_call() -> None:
    """Self-test: the shell-out line is a hit, the tarfile call is not."""
    red = 'subprocess.run(["tar", "-x", "-C", out], input=tar, check=True)'
    green = 'tarfile.open(fileobj=io.BytesIO(tar)).extractall(out, filter="data")'
    assert _hits_in(red) == [1]
    assert _hits_in(green) == []
