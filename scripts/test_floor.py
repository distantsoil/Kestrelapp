"""Anti-gaming checks for the test suite (D-TEST-8), run by scripts/check.py.

Five checks, each failing with a plain message that names the rule, the file (and line) and the fix:

  floor      a test file may not lose asserts or tests, or gain skips, versus the merge base
  protected  the files that define the gates cannot change without a decision ID in a commit
  quality    lint for tests written to pass rather than to prove (changed lines only)
  red_first  every `fix:` commit's new tests must FAIL on the commit's parent (D-TEST-6)
  changelog  feat:/fix: commits touching kestrel/ need release notes in CHANGELOG.md

A "decision ID" is D-AREA-N (for example D-TEST-8). It justifies a change when a commit message on
the branch has a line that contains both the ID and the changed path. Everything here is pure or
takes its inputs as arguments, so tests/test_test_floor.py can feed it broken input. Only the git
helpers run git, locally.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
DECISION_ID = re.compile(r"\bD-[A-Z]+-[0-9]+\b")
REMOVALS_FILE = "tests/.removals.toml"
# Red-first budget (#280, D-GATE-961): never less than the old 600 s, and scaled with the work.
# Measured on wave 3 (2026-11-26): a commit without a browser test took 18 to 80 s (mean 41 s);
# two browser commits took at least 545 s together. The allowances are about 2 to 3 times that.
RED_FIRST_BUDGET_SECONDS = 600
RED_FIRST_SECONDS_PER_COMMIT = 120
RED_FIRST_SECONDS_PER_BROWSER_COMMIT = 420
RED_FIRST_MAX_WORKERS = 4
# The owner's switch for browser commits (about 50 minutes on a wave like 3). Off, each browser
# fix commit is listed as unchecked and needs a waiver, like a commit past the budget.
RED_FIRST_CHECK_BROWSER = True
# Recorded waivers for fix commits the stage did not check (D-GATE-962). Private file.
RED_FIRST_WAIVERS = "docs/handoff/red-first-waivers.toml"
# Every red-first run keeps its temporary worktrees under one folder with this prefix, with the
# owning process id in RED_FIRST_OWNER, so a later run can tell a dead run's leftovers from a live
# run's worktrees (D-GATE-960, amended 2026-11-29).
RED_FIRST_SCRATCH_PREFIX = "kestrel-redfirst-"
RED_FIRST_OWNER = "owner.pid"
FIX_SUBJECT = re.compile(r"^fix(\([^)]*\))?!?:")

# Paths whose change needs a decision ID (D-TEST-8). A trailing slash means "anything under it".
PROTECTED_PATHS = (
    "scripts/check.py",
    "scripts/diff_gate.py",
    "scripts/test_floor.py",
    "scripts/red_first_debt.py",  # the frozen inherited red-first debt (D-GATE-1001)
    "scripts/redfirst_sign.py",  # decides whether a stored red-first record stands (D-GATE-997)
    "scripts/static_checks.py",
    "scripts/error_code_base.py",  # error codes stay permanent (D-ERR-9)
    "scripts/pyright_baseline.json",
    "tests/conftest.py",
    "tests/browser_plugin.py",
    "tests/browser_map.toml",
    REMOVALS_FILE,
    RED_FIRST_WAIVERS,
    ".gitignore",
    "CLAUDE.md",
    "AGENTS.md",
    ".github/",
)
# Module-level names in tests/test_contracts.py whose value is an allowlist.
ALLOWLIST_NAME = re.compile(r"ALLOWED|^NOT_A_|^NOT_CONSENT|^DYNAMIC_URLS|EXEMPT")


def _norm(path: str) -> str:
    return PurePosixPath(path.replace("\\", "/")).as_posix().removeprefix("./")


# ---- the public export ------------------------------------------------------------------------


def public_export_note(root: Path | None = None) -> str | None:
    """A printable reason when this tree is the public export, else None.

    The public repository receives one sync commit per change and no decision IDs, so the history
    checks (assertion floor, protected paths, red-first) cannot be satisfied there; they are
    enforced on the private branch. INSTRUCTIONS.md marks that tree: it exists only there, and
    the export drops it. Every other check still runs on the public tree."""
    root = root or ROOT
    if (root / "INSTRUCTIONS.md").exists():
        return None
    return (
        "NOTE public export detected (no INSTRUCTIONS.md): the assertion "
        "floor, protected-path and red-first checks are skipped here because they read branch "
        "history and decision IDs, which the public repository does not carry; they ran on the "
        "private branch. All other checks still run."
    )


# ---- decision IDs ------------------------------------------------------------------------------


def justified_paths(messages: str, paths: list[str]) -> set[str]:
    """The paths from `paths` named, with a decision ID, on one line of the commit messages."""
    lines = [ln for ln in messages.splitlines() if DECISION_ID.search(ln)]
    return {p for p in paths if any(_norm(p) in ln.replace("\\", "/") for ln in lines)}


# Paths whose justification must name a decision that really exists (D-ERR-13),
# in the private decision log: the error code check guards its own reviewed form,
# so a made-up ID cannot excuse an edit to it.
REAL_DECISION_PATHS = ("scripts/error_code_base.py",)


def recorded_ids(decisions: str) -> set[str]:
    """Decision IDs that open an entry ("D-X-1 (", "D-X-1 ·", "### D-X-1 ") in
    the private decision log."""
    found = re.findall(r"^(?:### )?(D-[A-Z]+-[0-9]+)\b", decisions, flags=re.MULTILINE)
    return set(found)


def really_justified(messages: str, path: str, decisions: str) -> bool:
    """A line names `path` and a recorded decision ID (in the private decision log)."""
    known = recorded_ids(decisions)
    return any(
        _norm(path) in ln.replace("\\", "/") and set(DECISION_ID.findall(ln)) & known
        for ln in messages.splitlines()
    )


def read_removals(text: str) -> dict[str, str]:
    """{file: decision ID} from tests/.removals.toml entries that carry both an ID and a reason."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    out: dict[str, str] = {}
    for entry in data.get("removal", []):
        decision = str(entry.get("decision", ""))
        if DECISION_ID.fullmatch(decision) and str(entry.get("reason", "")).strip():
            out[_norm(str(entry.get("file", "")))] = decision
    return out


# ---- check 1: the assertion floor --------------------------------------------------------------


@dataclass(frozen=True)
class Stats:
    asserts: int  # assert statements plus pytest.raises / pytest.warns uses
    tests: int
    skips: int  # skip / skipif / xfail markers and pytest.skip / pytest.xfail calls

    def __str__(self) -> str:
        return f"{self.asserts} asserts, {self.tests} tests, {self.skips} skips"


def _is_pytest_attr(node: ast.AST, names: set[str]) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr in names
        and isinstance(node.value, ast.Name)
        and node.value.id == "pytest"
    )


def file_stats(source: str) -> Stats:
    """Count what a test file proves (AST, never regex). A syntax error counts as an empty file."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return Stats(0, 0, 0)
    asserts = tests = skips = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert) or (
            isinstance(node, ast.Call) and _is_pytest_attr(node.func, {"raises", "warns"})
        ):
            asserts += 1
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test"
        ):
            tests += 1
        elif isinstance(node, ast.Attribute):
            marker = (
                node.attr in {"skip", "skipif", "xfail"}
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "mark"
            )
            if marker or _is_pytest_attr(node, {"skip", "xfail"}):
                skips += 1
    return Stats(asserts, tests, skips)


def floor_problems(
    before: dict[str, str | None],
    after: dict[str, str | None],
    justified: set[str],
) -> list[str]:
    """before/after map a test file to its source (None: file absent). Files in `justified` (a
    decision ID names them) are allowed to drop."""
    problems: list[str] = []
    for path in sorted(before):
        old_src, new_src = before[path], after.get(path)
        if old_src is None or path in justified:
            continue
        old = file_stats(old_src)
        new = file_stats(new_src) if new_src is not None else Stats(0, 0, 0)
        if new.asserts < old.asserts or new.tests < old.tests or new.skips > old.skips:
            what = "was deleted or emptied" if new_src is None else "lost proof or gained skips"
            problems.append(
                f"RULE assertion floor: {path} {what}: before {old}, after {new}. "
                f"Fix: restore the lost asserts/tests and remove the new skips. If the loss is "
                f"deliberate, put a line in a branch commit message naming {path} and a decision "
                f"ID (for example 'D-TEST-9: {path} removed, covered by ...'), or list the file "
                f"with decision and reason in {REMOVALS_FILE}."
            )
    return problems


# ---- check 2: protected paths ------------------------------------------------------------------


def _toml_tables(text: str | None, prefixes: tuple[str, ...]) -> dict:
    if not text:
        return {}
    try:
        tool = tomllib.loads(text).get("tool", {})
    except tomllib.TOMLDecodeError:
        return {"unparseable": text}
    return {k: v for k, v in tool.items() if k.startswith(prefixes)}


def allowlist_dump(source: str | None) -> dict[str, str]:
    """{name: ast dump} of the allowlist assignments at the top of a module."""
    if not source:
        return {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {"syntax error": source}
    out: dict[str, str] = {}
    for node in tree.body:
        targets = [node.target] if isinstance(node, ast.AnnAssign) else getattr(node, "targets", [])
        value = getattr(node, "value", None)
        for target in targets:
            if isinstance(target, ast.Name) and ALLOWLIST_NAME.search(target.id) and value:
                out[target.id] = ast.dump(value)
    return out


def protected_problems(
    changed: list[str],
    base_text: dict[str, str | None],
    new_text: dict[str, str | None],
    messages: str,
    decisions: str | None = None,
) -> list[str]:
    """`changed` is the branch's changed paths. base_text/new_text hold the sources of
    pyproject.toml and tests/test_contracts.py, which are protected only in part."""
    touched: list[str] = []
    for raw in changed:
        path = _norm(raw)
        if any(path == p or (p.endswith("/") and path.startswith(p)) for p in PROTECTED_PATHS):
            touched.append(path)
    pyproject = "pyproject.toml"
    if pyproject in map(_norm, changed):
        prefixes = ("pytest", "ruff", "pyright")
        if _toml_tables(base_text.get(pyproject), prefixes) != _toml_tables(
            new_text.get(pyproject), prefixes
        ):
            touched.append(pyproject)
    contracts = "tests/test_contracts.py"
    if contracts in map(_norm, changed) and allowlist_dump(
        base_text.get(contracts)
    ) != allowlist_dump(new_text.get(contracts)):
        touched.append(contracts)
    okay = justified_paths(messages, touched)
    okay = {
        p
        for p in okay
        if p not in REAL_DECISION_PATHS or really_justified(messages, p, decisions or "")
    }
    bad = sorted(set(touched) - okay)
    return [
        f"RULE protected path: {p} defines or weakens a gate and changed without a decision ID. "
        f"Fix: if the change is intended, put a line in a branch commit message that names {p} "
        f"and a decision ID (for example 'D-TEST-9: {p} now ...') after recording the decision "
        f"in the private decision log; otherwise revert the change."
        for p in bad
    ]


# ---- check 3: test-quality lint ----------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    message: str
    warning: bool = False

    def __str__(self) -> str:
        tag = "WARNING" if self.warning else "RULE"
        return f"{tag} {self.rule}: {self.path}:{self.line}: {self.message}"


_ASSERTING_CALL = re.compile(r"assert|expect|raises|warns|fail|verify", re.IGNORECASE)
_GETSOURCE = {"getsource", "getsourcelines", "getsourcefile"}


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _has_getsource(node: ast.AST, tainted: set[str]) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and _call_name(sub) in _GETSOURCE:
            return True
        if isinstance(sub, ast.Name) and sub.id in tainted:
            return True
    return False


# ---- real-time limits (D-PROC-22) ---------------------------------------------------------------
# An assert that real elapsed time stayed under a small constant fails on a loaded machine: the
# stress run uses four workers and a 10x clock, and a database write there has taken 1.4 s.
REALTIME_LIMIT_S = 5.0
_CLOCKS = {"monotonic", "perf_counter", "monotonic_ns", "perf_counter_ns"}


def _is_clock_call(node: ast.AST) -> bool:
    """time.monotonic(), time.perf_counter(), time.time() or the bare imported names."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr in _CLOCKS:
            return True
        return func.attr == "time" and isinstance(func.value, ast.Name) and func.value.id == "time"
    return isinstance(func, ast.Name) and func.id in _CLOCKS


def _is_elapsed(node: ast.AST, elapsed_names: set[str]) -> bool:
    """`<clock call> - something`, or a name that was assigned one."""
    if isinstance(node, ast.Name):
        return node.id in elapsed_names
    return (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub)
            and _is_clock_call(node.left))


def _small_number(node: ast.AST) -> float | None:
    if (isinstance(node, ast.Constant) and isinstance(node.value, int | float)
            and not isinstance(node.value, bool) and 0 < node.value < REALTIME_LIMIT_S):
        return float(node.value)
    return None


def elapsed_names(func: ast.AST) -> set[str]:
    """Names in one test function assigned from `<clock call> - something`."""
    names: set[str] = set()
    for sub in ast.walk(func):
        if isinstance(sub, ast.Assign) and _is_elapsed(sub.value, set()):
            names.update(t.id for t in sub.targets if isinstance(t, ast.Name))
    return names


def realtime_limit(test: ast.AST, names: set[str]) -> float | None:
    """The constant, when `test` holds `elapsed < constant` (or `constant > elapsed`) with a
    constant under REALTIME_LIMIT_S; None otherwise. A bound built from the code's own setting
    (`took < grace + CANCEL_WAIT_S + 1.0`) is not a bare constant and is not matched."""
    for sub in ast.walk(test):
        if not isinstance(sub, ast.Compare):
            continue
        sides = [sub.left, *sub.comparators]
        for op, left, right in zip(sub.ops, sides, sides[1:], strict=False):
            if isinstance(op, ast.Lt | ast.LtE) and _is_elapsed(left, names):
                limit = _small_number(right)
            elif isinstance(op, ast.Gt | ast.GtE) and _is_elapsed(right, names):
                limit = _small_number(left)
            else:
                continue
            if limit is not None:
                return limit
    return None


def _asserts_with_parents(func: ast.AST):
    """Yield (assert node, whether it sits inside an `if`) for one test function."""

    def visit(node: ast.AST, in_if: bool):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Assert):
                yield child, in_if
            yield from visit(child, in_if or isinstance(child, ast.If))

    yield from visit(func, False)


def _function_tests(tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test"
        ):
            yield node


def quality_findings(path: str, source: str, changed: set[int] | None) -> list[Finding]:
    """Lint one test file. `changed` is the set of changed line numbers: a finding counts only when
    its lines overlap them (None: the whole file, used for a new file)."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [Finding(path, exc.lineno or 1, "test syntax", f"cannot parse: {exc.msg}")]

    def hit(first: int, last: int) -> bool:
        return changed is None or any(first <= n <= last for n in changed)

    out: list[Finding] = []
    for func in _function_tests(tree):
        last = func.end_lineno or func.lineno
        tainted: set[str] = set()
        for sub in ast.walk(func):
            if isinstance(sub, ast.Assign) and _has_getsource(sub.value, set()):
                tainted.update(t.id for t in sub.targets if isinstance(t, ast.Name))
        proves = False
        for sub in ast.walk(func):
            if isinstance(sub, ast.Assert):
                proves = True
            elif isinstance(sub, ast.Call) and _ASSERTING_CALL.search(_call_name(sub)):
                proves = True
        timed = elapsed_names(func)
        for node, in_if in _asserts_with_parents(func):
            limit = realtime_limit(node.test, timed)
            if limit is not None:
                # Unlike the other rules this one is reported on every line of the file: a
                # warning where the line is old, a failure where the branch changed it.
                out.append(
                    Finding(
                        path,
                        node.lineno,
                        "real-time limit",
                        f"this asserts that real elapsed time stayed under {limit:g} s, which "
                        "fails on a loaded machine (the stress run has four workers and a 10x "
                        "clock). Fix: bound it relative to the code's own setting (for example "
                        "`took < grace + CANCEL_WAIT_S + 1.0`), or drive a fake clock and assert "
                        f"on that; a plain ceiling needs at least {REALTIME_LIMIT_S:g} s",
                        warning=not hit(node.lineno, node.end_lineno or node.lineno),
                    )
                )
            if not hit(node.lineno, node.end_lineno or node.lineno):
                continue
            if in_if:
                out.append(
                    Finding(
                        path,
                        node.lineno,
                        "conditional assert",
                        "an assert inside `if` passes silently when the condition is false. "
                        "Fix: assert the condition itself, or split into one test per branch",
                    )
                )
            if _has_getsource(node.test, tainted):
                out.append(
                    Finding(
                        path,
                        node.lineno,
                        "source-text assert",
                        "asserting on inspect.getsource output checks how the code is written, not "
                        "what it does (D-TEST-6). Fix: call the code and assert on its result",
                    )
                )
            test = node.test
            if isinstance(test, ast.Constant) and test.value:
                out.append(
                    Finding(
                        path,
                        node.lineno,
                        "assert True",
                        "this assert can never fail. Fix: assert the real expectation",
                    )
                )
            if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
                out.append(
                    Finding(
                        path,
                        node.lineno,
                        "assert with or",
                        "`assert a or b` passes when either holds, which often hides a weak check. "
                        "Fix: assert the exact expected value, or confirm both alternatives are "
                        "intended",
                        warning=True,
                    )
                )
        if not proves and hit(func.lineno, last):
            out.append(
                Finding(
                    path,
                    func.lineno,
                    "test without assertion",
                    f"{func.name} has no assert, pytest.raises/warns or expect call, so it cannot "
                    "fail on a wrong result. Fix: assert what the person would see",
                )
            )
    return out


# ---- check 4: red-first proof for fix commits --------------------------------------------------


def is_fix_subject(subject: str) -> bool:
    return bool(FIX_SUBJECT.match(subject.strip()))


def failed_test_ids(pytest_output: str) -> list[str]:
    """Node ids from `-rfE` summary lines of a pytest run."""
    return [
        m.group(1)
        for m in re.finditer(r"^(?:FAILED|ERROR) (\S+?)(?: - .*)?$", pytest_output, re.MULTILINE)
    ]


class NotProven(str):
    """A red-first reason that means "not shown either way", never "passes" (D-GATE-963): the
    tests skipped or were not collected, so the run says nothing about the fix. The gate treats
    the commit as not checked: a problem unless a waiver names it (D-GATE-960, D-GATE-962)."""


class Conviction(str):
    """A red-first reason that convicts the commit and may be a flake, so it is retried once
    before it stands (D-GATE-998, the D-REL-64 follow-up). `kind` names which of the two it is;
    two attempts agree only when their kinds are equal, never by comparing the text."""

    kind = ""


class PassesOnParent(Conviction):
    kind = "passes_on_parent"


class FailsOnFix(Conviction):
    kind = "fails_on_fix"


@dataclass(frozen=True)
class RunOutcome:
    """Each test's outcome in one red-first pytest run, read from the record the run itself
    writes (_REPORT_PLUGIN), never from pytest's printed summary, which a -q in PYTEST_ADDOPTS
    or a plugin can change (D-GATE-963). tests: node id -> (outcome, skip reason); outcome is
    "passed", "failed", "error" (collection) or "skipped"."""

    tests: dict[str, tuple[str, str]]

    def ids(self, *outcomes: str) -> list[str]:
        return [nodeid for nodeid, (kind, _r) in self.tests.items() if kind in outcomes]

    def count(self, outcome: str) -> int:
        return len(self.ids(outcome))

    def why_skipped(self) -> str:
        reasons = list(
            dict.fromkeys(r for kind, r in self.tests.values() if kind == "skipped" and r)
        )
        return "; ".join(reasons[:3]) if reasons else "no skip reason recorded"


# Loaded into each red-first pytest run with -p; writes every test's outcome to outcome.json
# beside itself as each test starts and ends, so a run its timeout ends still leaves a record
# (D-GATE-1013). The path is not passed in the environment: the run's
# environment carries nothing the signed record's digest leaves out (Grok round 2, D-GATE-997).
RED_FIRST_REPORT_ENV = "KESTREL_RED_FIRST_REPORT"
RED_FIRST_REPORT_PLUGIN = "kestrel_red_first_report"
_REPORT_PLUGIN = """\
import json
import os

_TESTS = {}
_EVENTS = []


def _event(nodeid):
    # One line per start and per report, appended and flushed, never a rewrite: a test whose
    # timeout ends the whole process leaves its last line at "running", and that line is the
    # evidence (D-GATE-1013 and amendment 1).
    if not _EVENTS:
        path = os.path.join(os.path.dirname(__file__), "events.jsonl")
        _EVENTS.append(open(path, "a", encoding="utf-8"))
    _EVENTS[0].write(json.dumps([nodeid, *_TESTS[nodeid]]) + "\\n")
    _EVENTS[0].flush()


def pytest_runtest_logstart(nodeid, location):
    if nodeid not in _TESTS:
        _TESTS[nodeid] = ["running", ""]
        _event(nodeid)


def _skip_reason(report):
    longrepr = report.longrepr
    text = longrepr[2] if isinstance(longrepr, tuple) and len(longrepr) == 3 else str(longrepr)
    return text[len("Skipped: "):] if text.startswith("Skipped: ") else text


def pytest_collectreport(report):
    if report.failed:
        _TESTS[report.nodeid] = ["error", ""]


def pytest_runtest_logreport(report):
    seen = _TESTS.get(report.nodeid)
    if seen is not None and seen[0] == "running":
        seen = None
    if report.failed:
        _TESTS[report.nodeid] = ["failed", ""]
    elif report.skipped and (seen is None or seen[0] != "failed"):
        _TESTS[report.nodeid] = ["skipped", _skip_reason(report)]
    elif report.when == "call" and report.passed and seen is None:
        _TESTS[report.nodeid] = ["passed", ""]
    if report.nodeid in _TESTS:
        _event(report.nodeid)


def pytest_sessionfinish(session, exitstatus):
    # The session ended in order, so a test still "running" was interrupted (Ctrl+C), which
    # is neither a pass nor a failure (D-GATE-1013 amendment 1).
    for row in _TESTS.values():
        if row[0] == "running":
            row[:] = ["interrupted", ""]
    with open(os.path.join(os.path.dirname(__file__), "outcome.json"), "w", encoding="utf-8") as f:
        json.dump(_TESTS, f)
"""


def read_outcome(path: Path) -> RunOutcome | None:
    """The run's record, or None when it is missing or not the shape the plugin writes."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    tests: dict[str, tuple[str, str]] = {}
    for nodeid, row in data.items():
        if not (isinstance(row, list) and len(row) == 2 and all(isinstance(x, str) for x in row)):
            return None
        if row[0] == "running":
            # Written only at session end, without times: nothing shows a timeout, so this
            # reads as an interruption, never a failure (D-GATE-1013 amendment 2).
            row = ["interrupted", ""]
        tests[str(nodeid)] = (row[0], row[1])
    return RunOutcome(tests)


ENDED_INSIDE = "the run ended while this test was running: its timeout ended it"

# pytest-timeout's banner, which its thread method writes before and after the stacks it dumps,
# then exits (D-GATE-1013 amendment 2, round 2).
_TIMEOUT_BANNER = re.compile(r"^\+{3,} Timeout \+{3,}$")


def ended_by_timeout(stdout: str) -> bool:
    """True when the run's last line is pytest-timeout's closing banner: a timeout ended the run.
    A kill or a crash writes no banner, and a test that prints one is followed by more output
    (its captured output and the stacks come after the first banner)."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    return bool(lines) and bool(_TIMEOUT_BANNER.match(lines[-1]))


def read_events(path: Path, *, timed_out: bool) -> RunOutcome | None:
    """The run's record rebuilt from its event lines, for a run that ended before writing
    outcome.json (D-GATE-1013): each test's last line wins. A last line of "running" means the
    run ended inside that test: a failure when pytest-timeout ended the run (timed_out, from
    ended_by_timeout), otherwise an interruption, since a kill or a crash exits with the same
    status on Windows (amendment 2). None when there is no usable line."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    tests: dict[str, tuple[str, str]] = {}
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a line cut short by the process ending
        if not (isinstance(row, list) and len(row) == 3 and all(isinstance(x, str) for x in row)):
            return None
        tests[row[0]] = (row[1], row[2])
    if not tests:
        return None
    out: dict[str, tuple[str, str]] = {}
    for nodeid, (kind, reason) in tests.items():
        if kind == "running":
            kind, reason = ("failed", ENDED_INSIDE) if timed_out else ("interrupted", "")
        out[nodeid] = (kind, reason)
    return RunOutcome(out)


def red_first_verdict(
    parent_exit: int,
    fix_exit: int | None,
    parent: RunOutcome | None = None,
    fix: RunOutcome | None = None,
) -> str | None:
    """None when the tests prove the fix; otherwise the reason they do not. A NotProven reason
    means a run skipped, ran nothing or left no record, which is neither a pass nor a failure
    (D-GATE-963). parent_exit: pytest exit code on the commit's parent (1 failed, 2 collection
    error, 0 passed, 5 nothing collected); fix_exit: exit code of the failing tests re-run on
    the fix commit (None when not re-run); parent, fix: those runs' per-test records."""
    if parent_exit == 0:
        if parent is None:
            return NotProven("not proven: the parent run left no per-test record")
        skipped, passed = parent.count("skipped"), parent.count("passed")
        if skipped or not passed:
            return NotProven(
                f"not proven: on the parent {skipped} new test(s) were skipped, {passed} passed "
                f"and none failed, so the run shows nothing (skipped because: "
                f"{parent.why_skipped()})"
            )
        return PassesOnParent(
            "every new test PASSES on the parent commit, so none of them proves the fix"
        )
    if parent_exit == 5:
        return NotProven("not proven: pytest collected no tests from the commit's test files")
    if parent_exit not in (1, 2):
        return f"pytest on the parent commit ended with status {parent_exit}, not a test failure"
    # Fail closed (Codex round 2): the proof needs the parent's record of what failed, and a
    # recorded pass on the fix commit for every one of those tests.
    if parent is None:
        return NotProven(
            f"not proven: the parent run ended with status {parent_exit} but left no per-test "
            "record, so nothing shows which tests failed"
        )
    if parent.ids("interrupted"):
        return NotProven("not proven: the parent run was interrupted inside a test")
    ended = [n for n, (_k, reason) in parent.tests.items() if reason == ENDED_INSIDE]
    if ended and parent_exit != 1:
        # A timeout ends the run with status 1; any other ending inside a test shows nothing
        # (D-GATE-1013 amendment 1).
        return NotProven(
            f"not proven: the parent run ended inside {ended[0]} with status {parent_exit}, "
            "not as a timeout ends it"
        )
    failing = parent.ids("failed", "error")
    if not failing:
        return NotProven(
            f"not proven: the parent run ended with status {parent_exit} but recorded no failing "
            "test"
        )
    if fix_exit is None:
        return NotProven("not proven: the tests that fail on the parent were not re-run on the fix")
    if fix_exit in (4, 5):
        return NotProven(
            f"not proven: re-run on the fix commit, the tests that fail on the parent ran "
            f"nothing (pytest status {fix_exit})"
        )
    if fix_exit != 0:
        return FailsOnFix(
            "the tests that fail on the parent also fail on the fix commit"
            + _failing_on_fix(fix)
            + ", so the failure is not evidence the fix works (environment, order, or a broken "
            "test)"
        )
    if fix is None:
        return NotProven("not proven: the re-run on the fix commit left no per-test record")
    unproved = [nodeid for nodeid in failing if not _passes_on_fix(nodeid, fix)]
    if unproved:
        skipped = f" (skipped because: {fix.why_skipped()})" if fix.count("skipped") else ""
        return NotProven(
            "not proven: on the fix commit no recorded pass for "
            + ", ".join(unproved[:5])
            + (f" and {len(unproved) - 5} more" if len(unproved) > 5 else "")
            + f", which fail on the parent (skipped, deselected or not run){skipped}"
        )
    return None


def _failing_on_fix(fix: RunOutcome | None) -> str:
    """Which tests failed on the fix commit (D-REL-64), for the problem text."""
    if fix is None:
        return " (the run on the fix commit left no per-test record)"
    ids = fix.ids("failed", "error")
    if not ids:
        return " (the run on the fix commit recorded no failing test)"
    more = f" and {len(ids) - 5} more" if len(ids) > 5 else ""
    return f" (failing on the fix commit: {', '.join(ids[:5])}{more})"


def _passes_on_fix(nodeid: str, fix: RunOutcome) -> bool:
    """A test that failed on the parent is proved fixed only by a recorded pass for it. A
    collection error names a module: every test recorded under it passed, and at least one."""
    if nodeid in fix.tests:
        return fix.tests[nodeid][0] == "passed"
    under = [kind for test, (kind, _r) in fix.tests.items() if test.startswith(nodeid + "::")]
    return bool(under) and all(kind == "passed" for kind in under)


# `git worktree remove` deletes .git/worktrees when it empties it, and `add` reads every other
# entry there, so the pool's threads take turns (a concurrent add failed: WinError 267 later).
# shortcut: one process only; lock a file if two gates ever share these commands' repository.
_WORKTREE_LOCK = threading.Lock()


def _git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    with _WORKTREE_LOCK if args[0] == "worktree" else contextlib.nullcontext():
        return subprocess.run(
            ["git", *args],
            cwd=cwd or ROOT,
            capture_output=True,
            text=True,
            check=False,
            encoding="utf-8",
            errors="replace",
        )


# The per-test timeout of every red-first run, in seconds (D-GATE-1013 amendment 2).
RED_FIRST_TIMEOUT_S = 120

# The arguments of every red-first pytest run (one source: the run and the signed record).
RED_FIRST_PYTEST_ARGS = (
    "-m",
    "pytest",
    "-q",
    "-p",
    "no:cacheprovider",
    "-p",
    RED_FIRST_REPORT_PLUGIN,
    "-rfEs",
    "--tb=no",
    "-n",
    "0",
    "--timeout",
    str(RED_FIRST_TIMEOUT_S),
)


# The red-first run's environment (review round 3, D-GATE-997): built from an allowlist, never
# inherited, and digested exactly as the run receives it. It follows item 131's gate launcher
# (scripts/gate_launcher.py PASS_THROUGH, D-GATE-983), which this base does not have yet: the
# same machine facts pass through; the locale is fixed, PATH is rebuilt, and HOME and the
# temporary folders point into the run's own folder.
RED_FIRST_PASS_THROUGH = (
    # Windows
    "PATHEXT",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "ALLUSERSPROFILE",
    "PUBLIC",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)",
    "COMMONPROGRAMW6432",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "OS",
    "USERNAME",
    "USERDOMAIN",
    "COMPUTERNAME",
    # Linux and macOS
    "USER",
    "LOGNAME",
    "SHELL",
    "TZ",
    "TERM",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "__CF_USER_TEXT_ENCODING",
    # certificates and the browsers Playwright installed
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "PLAYWRIGHT_BROWSERS_PATH",
)
# Set for every run. A -q or -p in PYTEST_ADDOPTS must not change how the run is read.
RED_FIRST_FIXED_ENV = {"LANG": "C.UTF-8", "KESTREL_HEADLESS": "1", "PYTEST_ADDOPTS": ""}
# Stand-ins for the run's own folders: the digest holds these, the run gets the real paths.
RUN_WORKTREE = "<worktree>"
RUN_WORK = "<work>"


def _scrubbed_path(*, nt: bool | None = None) -> str:
    """The interpreter's folder, git's and PowerShell 7's folders where the gate found them, and
    the system essentials (Windows PowerShell 5.1 included), nothing else. Without PowerShell a
    Windows test that runs it fails the same way on a fix's parent and on the fix, which
    red-first reads as fails_on_fix (0a0fd341, D-GATE-1012)."""
    nt = os.name == "nt" if nt is None else nt
    dirs = [os.path.dirname(sys.executable)]
    for tool in ("git", "pwsh"):
        found = shutil.which(tool)
        if found:
            dirs.append(os.path.dirname(found))
    if nt:
        root = os.environ.get("SYSTEMROOT", r"C:\Windows")
        dirs += [os.path.join(root, "System32"), root, os.path.join(root, "System32", "Wbem"),
                 os.path.join(root, "System32", "WindowsPowerShell", "v1.0")]
    else:
        dirs += ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return os.pathsep.join(dict.fromkeys(dirs))


def red_first_child_env(browser_path: str | None, *, live: bool) -> dict[str, str]:
    """The whole environment of a red-first pytest run, with RUN_WORKTREE and RUN_WORK standing
    in for that run's folders. The run receives exactly this mapping (_materialize), and the
    signed record digests exactly this mapping (red_first_env), so nothing the run can see is
    left out of the record. A browser run (live) gets a live browser and the browser path."""
    env = {name: os.environ[name] for name in RED_FIRST_PASS_THROUGH if name in os.environ}
    env.update(RED_FIRST_FIXED_ENV)
    env["PATH"] = _scrubbed_path()
    env["HOME"] = os.path.join(RUN_WORK, "home")
    for name in ("TMPDIR", "TMP", "TEMP"):
        env[name] = os.path.join(RUN_WORK, "tmp")
    env["PYTHONPATH"] = os.pathsep.join([RUN_WORKTREE, RUN_WORK])
    if live:
        # A browser test skips unless KESTREL_LIVE_BROWSER=1, and a skip would read as a pass
        # on the parent; the browser the gate found (or the one named for this machine) goes
        # with it.
        env["KESTREL_LIVE_BROWSER"] = "1"
        path = os.environ.get(BROWSER_PATH_ENV) or browser_path
        if path:
            env[BROWSER_PATH_ENV] = path
    return env


def _materialize(template: dict[str, str], worktree: Path, work: Path) -> dict[str, str]:
    return {
        name: value.replace(RUN_WORKTREE, str(worktree)).replace(RUN_WORK, str(work))
        for name, value in template.items()
    }


def normalized_child_env(env: dict[str, str], worktree: str) -> dict[str, str]:
    """A run's real environment with its folders put back to the stand-ins (for checking)."""
    work = os.path.dirname(env.get("TMPDIR", ""))
    return {
        name: value.replace(str(worktree), RUN_WORKTREE).replace(work, RUN_WORK)
        for name, value in env.items()
    }


def red_first_env(browser_path: str | None, *, live: bool | None = None) -> dict[str, str]:
    """What can change a red-first run's outcome, for the signed record (D-GATE-997): the
    Python, every installed package, the platform, and a digest of the run's whole environment
    (red_first_child_env, review round 3). `live` defaults to "a browser was found"."""
    import platform  # noqa: PLC0415  (only the gate needs it)

    live = browser_path is not None if live is None else live
    return {
        "python": f"{platform.python_implementation()} {platform.python_version()}",
        "packages": _redfirst_sign().packages_digest(),
        "platform": f"{sys.platform} {platform.machine()}",
        "child": _redfirst_sign().child_digest(red_first_child_env(browser_path, live=live)),
    }


def _pytest(
    worktree: Path,
    files: list[str],
    *,
    ids: list[str] | None = None,
    browser_path: str | None = None,
    plugin: str = _REPORT_PLUGIN,
) -> tuple[int, RunOutcome | None]:
    """One pytest run in a worktree: its exit code and its per-test record (D-GATE-963)."""
    work = Path(tempfile.mkdtemp(prefix="kestrel-redfirst-report-"))
    try:
        (work / f"{RED_FIRST_REPORT_PLUGIN}.py").write_text(plugin, encoding="utf-8")
        report = work / "outcome.json"
        (work / "home").mkdir()
        (work / "tmp").mkdir()
        live = any(PurePosixPath(f.split("::")[0]).name.endswith("_browser.py") for f in files)
        # Exactly the digested environment, with this run's folders filled in (D-GATE-997).
        env = _materialize(red_first_child_env(browser_path, live=live), worktree, work)
        cmd = [sys.executable, *RED_FIRST_PYTEST_ARGS, *(ids or files)]
        proc = subprocess.run(
            cmd,
            cwd=worktree,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            encoding="utf-8",
            errors="replace",
        )
        timed_out = proc.returncode == 1 and ended_by_timeout(proc.stdout or "")
        return proc.returncode, read_outcome(report) or read_events(
            work / "events.jsonl", timed_out=timed_out
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _make_worktree(sha: str, parent: Path, repo: Path) -> Path:
    path = parent / sha.replace("^", "-parent")[:14]
    added = _git("worktree", "add", "--detach", "--force", str(path), sha, cwd=repo)
    if added.returncode:
        raise RuntimeError(f"git worktree add {path} {sha} failed: {added.stderr.strip()}")
    return path


# Only browser DISCOVERY comes from the gated head, never its launch configuration
# (D-GATE-963): the head's tests/browser.py finds the browser on this machine (a parent that
# predates the Chrome for Testing lookup on macOS finds none and skips), and the path reaches
# the commit's own harness as KESTREL_BROWSER_PATH, which every tests/browser.py has honored
# since 2026-10-17. The commit's own launch switches still apply, so its result is its own.
BROWSER_PATH_ENV = "KESTREL_BROWSER_PATH"


def head_browser_path(repo: Path) -> str | None:
    """The browser the gated head's tests/browser.py finds (its fallback_chromium), or None."""
    harness = repo / "tests" / "browser.py"
    if not harness.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_kestrel_red_first_head_browser", harness)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        find = getattr(module, "fallback_chromium", None)
        path = find() if callable(find) else None
    except Exception as exc:  # noqa: BLE001 (a harness that cannot load finds no browser)
        print(f"    red-first: the head's browser discovery failed ({exc!r})", file=sys.stderr)
        return None
    return path if isinstance(path, str) and Path(path).is_file() else None


def _outcomes(run: RunOutcome | None) -> dict[str, str] | None:
    return None if run is None else {nodeid: kind for nodeid, (kind, _r) in run.tests.items()}


def _verdict_word(reason: str | None) -> str:
    if reason is None:
        return "ok"
    return "not_proven" if isinstance(reason, NotProven) else "failed"


def _test_sources(source: str | None) -> dict[str, str]:
    """name ("Class::test" or "test") -> its source with decorators, for every test function."""
    if source is None:
        return {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    out: dict[str, str] = {}

    def visit(body, prefix):
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, prefix + node.name + "::")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test"):
                    out[prefix + node.name] = ast.unparse(node)

    visit(tree.body, "")
    return out


def own_tests(sha: str, files: list[str], repo: Path) -> set[str]:
    """Node ids (without parameters) of the tests the commit adds or whose own source it changes
    (#324): only these can prove it. A test that fails on the parent but which the commit did not
    touch is an unrelated failure, never proof."""
    own: set[str] = set()
    for f in files:
        if not (PurePosixPath(f).name.startswith("test_") and f.endswith(".py")):
            continue
        old = _git("show", f"{sha}^:{f}", cwd=repo)
        new = _git("show", f"{sha}:{f}", cwd=repo)
        before = _test_sources(old.stdout if old.returncode == 0 else None)
        for name, src in _test_sources(new.stdout if new.returncode == 0 else None).items():
            if before.get(name) != src:
                own.add(f"{f}::{name}")
    return own


def only_own(parent: RunOutcome, own: set[str], files: list[str]) -> RunOutcome:
    """The parent's record cut to the commit's own tests; a collection error of one of the
    commit's modules stays (the new tests could not even load on the old code)."""
    return RunOutcome({
        n: v for n, v in parent.tests.items()
        if n.split("[", 1)[0] in own or (v[0] == "error" and n in files)
    })


def _red_first_attempt(
    sha: str, test_files: list[str], scratch: Path, repo: Path, browser: str | None
) -> tuple[str | None, dict]:
    """One parent run and, when tests fail there, one fix run, each in a fresh worktree:
    (the verdict, the attempt's record: exit codes and per-test outcomes)."""
    wt = _make_worktree(f"{sha}^", scratch, repo)
    try:
        _git("checkout", sha, "--", *test_files, cwd=wt)
        # Every changed file under tests/ is checked out (fixtures, maps, conftest), but only the
        # test modules are pytest targets: a .toml or .json target is a usage error (status 4).
        targets = [
            f
            for f in test_files
            if PurePosixPath(f).name.startswith("test_") and f.endswith(".py")
        ]
        code, parent = _pytest(wt, targets, browser_path=browser)
        if parent is not None:
            parent = only_own(parent, own_tests(sha, test_files, repo), test_files)
            if code in (1, 2) and not parent.ids("failed", "error"):
                code = 0  # only tests the commit did not touch failed: no proof (#324)
        failing = parent.ids("failed", "error") if parent else []
        fix_exit = None
        fix = None
        if code in (1, 2) and failing:
            fixed = _make_worktree(sha, scratch / "fix", repo)
            try:
                fix_exit, fix = _pytest(fixed, test_files, ids=failing, browser_path=browser)
            finally:
                _git("worktree", "remove", "--force", str(fixed), cwd=repo)
        reason = red_first_verdict(code, fix_exit, parent, fix)
        return reason, {
            "verdict": _verdict_word(reason),
            "kind": reason.kind if isinstance(reason, Conviction) else "",
            "parent_exit": code,
            "parent": _outcomes(parent),
            "fix_exit": fix_exit,
            "fix": _outcomes(fix),
        }
    finally:
        _git("worktree", "remove", "--force", str(wt), cwd=repo)


def red_first_commit(
    sha: str,
    test_files: list[str],
    scratch: Path,
    repo: Path | None = None,
    attempts: list[dict] | None = None,
) -> str | None:
    """Run one fix commit's tests on its parent. Returns None (proved) or the reason; a
    NotProven reason when the tests skipped, ran nothing or left no record (D-GATE-963).

    A Conviction (the new tests pass on the parent, or still fail on the fix) may be a flake, so
    the whole pair runs once more in fresh worktrees (D-GATE-998). It stands only when the second
    attempt convicts the same way; when the two disagree the commit is NOT PROVEN (waivable,
    never ok), so the retry can turn a false conviction into not proven and never a failure into
    a pass. Each attempt's record is appended to `attempts` when it is given."""
    repo = repo or ROOT
    browser = head_browser_path(repo) if any(_is_browser_test(f) for f in test_files) else None
    reason, first = _red_first_attempt(sha, test_files, scratch, repo, browser)
    runs = [first]
    if isinstance(reason, Conviction):
        again, second = _red_first_attempt(sha, test_files, scratch / "retry", repo, browser)
        runs.append(second)
        if not (isinstance(again, Conviction) and again.kind == reason.kind):
            reason = NotProven(
                f"not proven: the first attempt convicted it ({reason}) but the second, in fresh "
                f"worktrees, ended {second['verdict']}, so the two attempts disagree (a flaky "
                "test or a loaded machine)"
            )
    if attempts is not None:
        attempts.extend(runs)
    return reason


def _registered_worktrees(repo: Path) -> list[str]:
    out = _git("worktree", "list", "--porcelain", cwd=repo).stdout.splitlines()
    return [line[len("worktree ") :] for line in out if line.startswith("worktree ")]


def _scratch_parent() -> Path:
    """The folder every run makes its kestrel-redfirst- folder in (the system temporary folder)."""
    return Path(tempfile.gettempdir()).resolve()


def _scratch_root(path: str, parent: Path) -> Path | None:
    """The run folder a worktree path lies under: a kestrel-redfirst- folder directly inside
    `parent`, or None. A folder of that name anywhere else is not one of ours (round 2 of #280)."""
    try:
        rel = Path(path).resolve().relative_to(parent)
    except ValueError:
        return None
    if len(rel.parts) < 2 or not rel.parts[0].startswith(RED_FIRST_SCRATCH_PREFIX):
        return None
    return parent / rel.parts[0]


def _pid_alive(pid: int) -> bool:
    """True unless the process is proven gone. Never os.kill(pid, 0) on Windows: signal 0 is
    CTRL_C_EVENT there (KF-083)."""
    try:
        import psutil  # noqa: PLC0415  (a runtime dependency; imported where it is needed)
    except ImportError:
        if sys.platform == "win32":
            return True  # unknown: keep the worktrees rather than remove a live run's
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except (OSError, ValueError):
            return True  # PermissionError: it exists and is someone else's; anything else: unknown
        return True
    return psutil.pid_exists(pid)


def _owner_pid(root: Path) -> int | None:
    """The pid in a run folder's owner record, or None when there is no valid record: missing,
    unreadable, not a regular file, or anything but a positive decimal number."""
    owner = root / RED_FIRST_OWNER
    try:
        if owner.is_symlink() or not owner.is_file():
            return None
        text = owner.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    match = re.fullmatch(r"([1-9][0-9]{0,9})\n?", text)
    return int(match.group(1)) if match else None


def _owner_dead(root: Path) -> bool:
    """True only when the owner record reads cleanly and its process is proven gone. An owner
    that cannot be read is unknown, and an unknown owner's worktrees stay (round 2 of #280)."""
    pid = _owner_pid(root)
    return pid is not None and not _pid_alive(pid)


def _drop_worktree(path: str, repo: Path) -> None:
    # Locked worktrees (a git killed mid-add leaves one locked) need the second --force, and a
    # locked registration whose folder is gone survives `prune` until it is unlocked.
    _git("worktree", "unlock", path, cwd=repo)
    _git("worktree", "remove", "--force", "--force", path, cwd=repo)


def remove_red_first_worktrees(repo: Path, scratch: Path | None = None) -> list[str]:
    """Remove red-first temporary worktrees and their folders, then prune. Only a worktree under
    a kestrel-redfirst- folder directly in the temporary folder is ever a candidate. With
    `scratch` (the caller's own run folder), every one under that folder; without, every one
    whose folder holds a valid owner record (written by red_first_run) of a process proven dead.
    Every other worktree, whatever its name or location, is never touched. Returns the paths
    removed."""
    parent = _scratch_parent()
    own = scratch.resolve() if scratch is not None else None
    removed: list[str] = []
    roots: set[Path] = set()
    for path in _registered_worktrees(repo):
        root = _scratch_root(path, parent)
        if root is None:
            continue
        if own is not None:
            if root != own:  # the caller's own folder: it wrote the record itself
                continue
        elif not _owner_dead(root):  # no valid record, a live owner, or an unknown one
            continue
        _drop_worktree(path, repo)
        removed.append(path)
        roots.add(root)
    if own is not None and own.parent == parent and own.name.startswith(RED_FIRST_SCRATCH_PREFIX):
        roots.add(own)
    for root in roots:
        shutil.rmtree(root, ignore_errors=True)
    _git("worktree", "prune", cwd=repo)
    return removed


@dataclass
class RedFirstResult:
    """Everything one red-first run decided (#280, D-GATE-960 to D-GATE-962). `checked` holds one
    entry per fix commit that ran (sha, subject, kind, verdict, seconds); `unchecked` the ones the
    budget or the browser switch left out; `waived` the unchecked ones a recorded waiver names."""

    problems: list[str]
    warnings: list[str]
    checked: list[dict]
    unchecked: list[dict]
    waived: list[dict]
    budget_s: float
    elapsed_s: float
    workers: int
    # Signed records (D-GATE-997): commits a valid record proved without a run, commits run,
    # and stored records refused (each refused one was run).
    records: dict = field(default_factory=lambda: {"verified": 0, "recomputed": 0, "refused": 0})
    # Set only while inherited debt is in range (D-GATE-1001); None leaves the record as it was.
    debt: dict | None = None

    def record(self, commit: str) -> dict:
        """The red-first part of the gate record (.gate/red-first.json, copied into full.json)."""
        return {
            "commit": commit,
            "budget_s": round(self.budget_s),
            "elapsed_s": round(self.elapsed_s),
            "workers": self.workers,
            "checked": self.checked,
            "unchecked": self.unchecked,
            "waived": self.waived,
            "problems": self.problems,
            "records": self.records,
            **({} if self.debt is None else {"debt": self.debt}),
        }


def red_first_workers() -> int:
    """Parallel red-first runs for commits without a browser test: a quarter of the CPUs, at most
    four (measured on wave 3: 8 commits in 97 s on four workers against about 327 s serial)."""
    return max(1, min(RED_FIRST_MAX_WORKERS, (os.cpu_count() or 1) // 4))


def red_first_budget(plain: int, browser: int, workers: int) -> float:
    """The stage's time budget, scaled with the work it has to do (#280, D-GATE-961): the old
    600 s floor, or the allowance for each pool round plus each serial browser commit, whichever
    is larger."""
    rounds = -(-plain // max(1, workers))
    return float(
        max(
            RED_FIRST_BUDGET_SECONDS,
            rounds * RED_FIRST_SECONDS_PER_COMMIT + browser * RED_FIRST_SECONDS_PER_BROWSER_COMMIT,
        )
    )


def _is_browser_test(path: str) -> bool:
    return PurePosixPath(path).name.endswith("_browser.py")


def read_waivers(text: str | None, decisions: str) -> tuple[list[dict], list[str]]:
    """(valid waivers, warnings) from docs/handoff/red-first-waivers.toml (D-GATE-962).

    A waiver is a `[[waiver]]` table with `commit` (at least 10 hex characters of the sha),
    `decision` (an ID that opens an entry in
    the private decision log) and a `reason` that is a non-empty string
    (`reason = false` is no reason).
    An entry that misses any of them waives nothing, and a warning says why."""
    if not text:
        return [], []
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return [], [
            f"WARNING red-first: {RED_FIRST_WAIVERS} is not valid TOML ({exc}); no waiver applies."
        ]
    known = recorded_ids(decisions)
    valid: list[dict] = []
    warnings: list[str] = []
    entries = data.get("waiver", [])
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        commit = str(entry.get("commit", "")).strip().lower()
        decision = str(entry.get("decision", "")).strip()
        # A reason is a TOML string; str(False) would read as the reason "False" (KF-091).
        raw_reason = entry.get("reason")
        reason = raw_reason.strip() if isinstance(raw_reason, str) else ""
        why = None
        if not re.fullmatch(r"[0-9a-f]{10,40}", commit):
            why = "commit must be at least 10 hex characters of the sha"
        elif decision not in known:
            why = f"decision {decision or '(none)'} opens no entry in the private decision log"
        elif not reason:
            why = "it gives no reason"
        if why:
            warnings.append(
                f"WARNING red-first: the waiver for {commit or '(no commit)'} in "
                f"{RED_FIRST_WAIVERS} waives nothing: {why}."
            )
            continue
        valid.append({"commit": commit, "decision": decision, "reason": reason})
    return valid, warnings


def red_first_problems(
    base: str, *, budget: float | None = None, log=print, repo: Path | None = None
) -> tuple[list[str], list[str]]:
    """(problems, warnings) for every `fix:` commit on base..HEAD that adds or changes tests."""
    result = red_first_run(base, budget=budget, log=log, repo=repo)
    return result.problems, result.warnings


def _fix_commits(revs: list[str], repo: Path, log) -> list[tuple[str, str, list[str], bool]]:
    """(sha, subject, changed files under tests/, has a browser test) for each fix commit that
    changes a test module."""
    out: list[tuple[str, str, list[str], bool]] = []
    for sha in revs:
        subject = _git("show", "-s", "--format=%s", sha, cwd=repo).stdout.strip()
        if not is_fix_subject(subject):
            continue
        files = [
            f
            for f in _git(
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                "--diff-filter=AM",
                sha,
                cwd=repo,
            ).stdout.splitlines()
            if f.startswith("tests/")
        ]
        tests = [
            f for f in files if PurePosixPath(f).name.startswith("test_") and f.endswith(".py")
        ]
        if not tests:
            log(f"    red-first {sha[:10]} {subject[:60]}: no test file changed, skipped")
            continue
        out.append((sha, subject, files, any(_is_browser_test(f) for f in tests)))
    return out


# ---- inherited red-first debt (D-GATE-1001) -----------------------------------------------------
#
# Each function takes the manifest as an argument; None means scripts/red_first_debt.py.


def debt_manifest():
    """scripts/red_first_debt.py, or None where this tree does not carry it (the public one)."""
    here = Path(__file__).resolve().parent
    if not (here / "red_first_debt.py").is_file():
        return None
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    import red_first_debt  # noqa: PLC0415  (private; absent from the public tree)

    return red_first_debt


def _is_ancestor(older: str, newer: str, repo: Path) -> bool:
    return _git("merge-base", "--is-ancestor", older, newer, cwd=repo).returncode == 0


def _main_ref(repo: Path) -> str | None:
    """origin/main, else main. KESTREL_DIFF_BASE is never read: a nearer stress base must not
    switch the rule off."""
    for ref in ("origin/main", "main"):
        if _git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}", cwd=repo).returncode == 0:
            return ref
    return None


def debt_state(repo: Path | None = None, manifest=None) -> list[str]:
    """The manifest commits that are on HEAD and not on main. Empty: the rule is inactive."""
    repo = repo or ROOT
    manifest = manifest or debt_manifest()
    if manifest is None or public_export_note(repo):
        return []
    main_ref = _main_ref(repo)
    return [
        sha for sha, _kind in manifest.INHERITED
        if _is_ancestor(sha, "HEAD", repo)
        and not (main_ref and _is_ancestor(sha, main_ref, repo))
    ]


def debt_history_problems(repo: Path | None = None, manifest=None) -> list[str]:
    """While the rule is active: the manifest is as frozen, HEAD contains the baseline, and
    every commit after it descends from it. Runs no test."""
    repo = repo or ROOT
    manifest = manifest or debt_manifest()
    active = debt_state(repo, manifest)
    if not active:
        return []
    changed = manifest.manifest_problems()
    if changed:
        return changed
    baseline = manifest.BASELINE
    if not _is_ancestor(baseline, "HEAD", repo):
        return [
            f"RULE inherited debt: the baseline {baseline[:10]} is not an ancestor of HEAD "
            f"({len(active)} manifest commit(s) are); rebase this branch onto "
            "distantsoil/int/wave10."
        ]
    listed = merged_before_rule_problems(repo, manifest)
    if listed:
        return listed
    main_ref = _main_ref(repo)
    after = _git("rev-list", "HEAD", f"^{baseline}", *([f"^{main_ref}"] if main_ref else []),
                 cwd=repo)
    # No ^main here: with two bottom commits git keeps the descendants of EITHER, so a merged
    # branch cut from main would pass unseen.
    path = _git("rev-list", "--ancestry-path", f"{baseline}..HEAD", cwd=repo)
    if after.returncode != 0 or path.returncode != 0:
        return ["RULE inherited debt: git could not list the commits after the baseline"]
    descendants = set(path.stdout.split())
    stray = [sha for sha in after.stdout.split() if sha not in descendants]
    if not stray:
        return []
    names = "; ".join(
        _git("show", "-s", "--format=%h %s", sha, cwd=repo).stdout.strip()[:80]
        for sha in stray[:5]
    )
    return [
        f"RULE inherited debt: {len(stray)} commit(s) after the baseline do not descend from it "
        f"(unrebased history merged in): {names}; rebase them onto distantsoil/int/wave10 "
        "instead of merging."
    ]


def merged_before_rule(manifest) -> set[str]:
    """The fix: commits after the baseline that were merged before the Red-test rule
    (D-GATE-2086); an invented manifest without the list has none."""
    return {sha for sha, _kind in getattr(manifest, "MERGED_BEFORE_RULE", ())}


def merged_before_rule_problems(repo: Path, manifest) -> list[str]:
    """Each listed commit merged before the rule is a fix: subject, after the baseline and on
    HEAD; otherwise the list is refused before any test runs (D-GATE-2086)."""
    out = []
    for sha in sorted(merged_before_rule(manifest)):
        full = _git("rev-parse", "--verify", "-q", f"{sha}^{{commit}}", cwd=repo).stdout.strip()
        subject = _git("show", "-s", "--format=%s", full, cwd=repo).stdout.strip() if full else ""
        if not (full and _is_ancestor(full, "HEAD", repo)):
            why = "is not on HEAD"
        elif not is_fix_subject(subject):
            why = "is not a fix: commit"
        elif _is_ancestor(full, manifest.BASELINE, repo):
            why = "is not after the baseline"
        else:
            continue
        out.append(f"RULE inherited debt: the merged-before-rule commit {sha[:10]} {why}; "
                   "the list cannot excuse it (D-GATE-2086)")
    return out


def debt_platform_problems(platform: str = sys.platform, manifest=None) -> list[str]:
    """The exact list was measured on one platform and is checked only there (D-GATE-1001)."""
    manifest = manifest or debt_manifest()
    if platform == manifest.PLATFORM:
        return []
    return [
        "RULE inherited debt: the debt manifest is recorded for macOS; this full gate runs on "
        f"{platform}, so the inherited list was not checked and this is not a pass. Run the full "
        "gate on the Mac. The one Windows proof is: uv run --extra dev python "
        f"scripts/test_floor.py --red-first-only {manifest.WINDOWS_PROOF}"
    ]


def red_first_class(entry: dict) -> str:
    """One commit's class from what its run gave: `reason` (red_first_commit's) and `attempts`,
    or `not_run`."""
    if entry.get("not_run"):
        return "not_run"
    reason = entry.get("reason")
    if reason is None:
        return "ok"
    if isinstance(reason, Conviction):
        return reason.kind
    if isinstance(reason, NotProven):
        # A second attempt is made only after a conviction, so not proven after two means the
        # attempts disagreed.
        return "disagreed" if len(entry.get("attempts") or []) > 1 else "not_proven"
    return "failed_other"


# R5's report: the call phase only, so a setup or teardown error is never read as a failing test.
_CALL_PLUGIN = """\
import json
import os

_TESTS = {}


def pytest_collectreport(report):
    if report.failed:
        _TESTS[report.nodeid] = ["error", ""]


def pytest_runtest_logreport(report):
    if report.when == "call":
        if _TESTS.get(report.nodeid, [""])[0] != "error":
            _TESTS[report.nodeid] = [report.outcome, ""]
    elif report.failed:
        _TESTS[report.nodeid] = ["error", ""]
    elif report.skipped:
        _TESTS[report.nodeid] = ["skipped", ""]


def pytest_sessionfinish(session, exitstatus):
    with open(os.path.join(os.path.dirname(__file__), "outcome.json"), "w", encoding="utf-8") as f:
        json.dump(_TESTS, f)
"""

RED_TEST_LINE = re.compile(r"^Red-test: (tests/\S+\.py::\S+)$", re.MULTILINE)


def _is_test_or_doc(path: str) -> bool:
    # The timing log is under docs/.
    return path.startswith(("tests/", "docs/")) or path.endswith(".md") or path == "working.log"


def _not_as(run: RunOutcome | None, ids: list[str], wanted: str) -> list[str]:
    """The named ids that were not all `wanted` in this run, each with what they were."""
    wrong = []
    for nodeid in ids:
        got = {
            kind for test, (kind, _r) in (run.tests if run else {}).items()
            if test == nodeid or test.startswith((f"{nodeid}[", f"{nodeid}::"))
        }
        if got != {wanted}:
            wrong.append(f"{nodeid} ({', '.join(sorted(got)) or 'not collected'})")
    return wrong


def _named_attempt(
    sha: str, ids: list[str], files: list[str], scratch: Path, repo: Path, browser: str | None
) -> str | None:
    """The named tests on the parent (all failed) and on the fix (all passed), or why not."""
    for rev, folder, wanted, where in (
        (f"{sha}^", "parent", "failed", "the parent"),
        (sha, "fix", "passed", "the fix"),
    ):
        worktree = _make_worktree(rev, scratch / folder, repo)
        try:
            _code, run = _pytest(
                worktree, files, ids=ids, browser_path=browser, plugin=_CALL_PLUGIN
            )
        finally:
            _git("worktree", "remove", "--force", str(worktree), cwd=repo)
        wrong = _not_as(run, ids, wanted)
        if wrong:
            return f"on {where} not {wanted}: {'; '.join(wrong[:5])}"
    return None


RED_TEST_CORRECTION_LINE = re.compile(
    r"^Red-test-correction: ([0-9a-f]{10,40}) (tests/\S+?\.py::.+?)[ \t]*$", re.MULTILINE
)


def red_test_corrections(sha: str, repo: Path | None = None) -> list[str]:
    """The named tests that commits after `sha` (its descendants up to HEAD) put in place of its
    Red-test: lines, or [] when none does. A pushed fix's message cannot change, so a later
    commit may narrow what proves it: a parametrized test whose old guard cases already passed
    before the fix is named by its new cases alone. The line is `Red-test-correction: <at least
    10 hex characters of the fix> <node id>`; the node id runs to the end of the line, so a case
    id with spaces fits. new_fix_problems refuses a correction that names anything the fix did
    not name, and the corrected ids still fail on the parent and pass on the fix (D-GATE-1011)."""
    repo = repo or ROOT
    text = _git("log", "--ancestry-path", "--format=%B%x00", f"{sha}..HEAD", cwd=repo).stdout
    found = [nodeid for prefix, nodeid in RED_TEST_CORRECTION_LINE.findall(text)
             if sha.startswith(prefix)]
    return list(dict.fromkeys(found))


def new_fix_problems(sha: str, repo: Path | None = None, scratch: Path | None = None) -> list[str]:
    """A fix: after the baseline is proven only by the tests its Red-test: lines name: they
    precede it, fail on its parent as committed and pass on it, twice (D-GATE-1001)."""
    repo = repo or ROOT
    head = f"RULE inherited debt: {sha[:10]}"
    message = _git("show", "-s", "--format=%B", sha, cwd=repo).stdout
    ids = list(dict.fromkeys(RED_TEST_LINE.findall(message)))
    if not ids:
        return [f"{head} is a fix: with no `Red-test: tests/<file>.py::<test>` line"]
    corrected = red_test_corrections(sha, repo)
    if corrected:
        wider = [c for c in corrected
                 if not any(c == i or c.startswith(f"{i}[") for i in ids)]
        if wider:
            return [f"{head}: a Red-test-correction widens its named tests with "
                    f"{', '.join(wider[:5])}; a correction only narrows them (D-GATE-1011)"]
        ids = corrected
    changed = _git("diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", sha,
                   cwd=repo).stdout.split("\0")
    changed = [name for name in changed if name]
    if all(_is_test_or_doc(name) for name in changed):
        return [f"{head} is a fix: that changes only tests and docs; that cannot satisfy red-first"]
    files = list(dict.fromkeys(nodeid.split("::")[0] for nodeid in ids))
    for name in files:
        if _git("cat-file", "-e", f"{sha}^:{name}", cwd=repo).returncode != 0:
            return [f"{head}: the named test file {name} is not on the parent, so it does not "
                    "precede the fix"]
        if name in changed:
            return [f"{head}: the fix changes its own named test file {name}; commit the red "
                    "test first"]
    own_scratch = scratch is None
    if own_scratch:
        scratch = Path(tempfile.mkdtemp(prefix=RED_FIRST_SCRATCH_PREFIX, dir=_scratch_parent()))
        (scratch / RED_FIRST_OWNER).write_text(str(os.getpid()), encoding="utf-8")
    browser = head_browser_path(repo) if any(_is_browser_test(f) for f in files) else None
    try:
        outcomes = [
            _named_attempt(sha, ids, files, scratch / f"{sha[:12]}-{n}", repo, browser)
            for n in (1, 2)
        ]
    finally:
        if own_scratch:
            remove_red_first_worktrees(repo, scratch)
    failed = [why for why in outcomes if why]
    if not failed:
        return []
    disagreed = " (the two attempts disagree)" if len(failed) == 1 else ""
    return [f"{head}: not proven by its named tests{disagreed}: {failed[0]}"]


def _debt_verdict(
    manifest, repo: Path, base: str, entries: list[dict]
) -> tuple[list[str], list[list[str]]]:
    """(problems, the inherited pairs found): the classes of the commits before the baseline
    against the manifest, exactly, and no waiver beside it."""
    results = {e["sha"]: e["class"] for e in entries}
    found = {sha: kind for sha, kind in results.items() if kind != "ok"}
    expected = dict(manifest.INHERITED)
    problems = []
    for sha in sorted(set(found) | set(expected)):
        if found.get(sha) == expected.get(sha):
            continue
        subject = _git("show", "-s", "--format=%s", sha, cwd=repo).stdout.strip()[:70]
        problems.append(
            f"RULE inherited debt: {sha[:10]} {subject}: expected {expected.get(sha, 'ok')}, "
            f"got {results.get(sha, 'not in range')}"
        )
    in_range = _git("rev-list", f"{base}..HEAD", cwd=repo).stdout.split()
    try:
        data = tomllib.loads(_file_text(repo / RED_FIRST_WAIVERS) or "")
    except tomllib.TOMLDecodeError:
        data = {}  # read_waivers warns about it
    entries_in_file = data.get("waiver", [])
    for waiver in entries_in_file if isinstance(entries_in_file, list) else []:
        named = str(waiver.get("commit", "")).strip().lower() if isinstance(waiver, dict) else ""
        if re.fullmatch(r"[0-9a-f]{7,40}", named) and any(s.startswith(named) for s in in_range):
            problems.append("RULE inherited debt: a waiver cannot stand beside the debt manifest")
            break
    return problems, sorted([sha, kind] for sha, kind in found.items())


ONLY_RECORD = ".gate/red-first-windows.json"


def red_first_only(sha: str, repo: Path | None = None, platform: str | None = None) -> int:
    """Red-first for one fix: commit and nothing else: the one run that has to be made on
    Windows (D-GATE-1001). Exit 0 only for `ok` on win32. Reads and writes no signed record."""
    repo = repo or ROOT
    platform = sys.platform if platform is None else platform
    full = ""
    if re.fullmatch(r"[0-9a-f]{7,40}", sha):
        full = _git("rev-parse", "--verify", "-q", f"{sha}^{{commit}}", cwd=repo).stdout.strip()
    subject = _git("show", "-s", "--format=%s", full, cwd=repo).stdout.strip() if full else ""
    if not (full and is_fix_subject(subject) and _is_ancestor(full, "HEAD", repo)):
        print("Red-first only: refused; name the sha of a fix: commit that is on HEAD.")
        return 1
    commits = _fix_commits([full], repo, print)
    if not commits:
        print(f"Red-first only: {full[:10]} not_run on {platform}; not proven.")
        return 1
    files = commits[0][2]
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    attempts: list[dict] = []
    scratch = Path(tempfile.mkdtemp(prefix=RED_FIRST_SCRATCH_PREFIX, dir=_scratch_parent()))
    try:
        (scratch / RED_FIRST_OWNER).write_text(str(os.getpid()), encoding="utf-8")
        reason = red_first_commit(full, files, scratch, repo, attempts)
    finally:
        remove_red_first_worktrees(repo, scratch)
    own = sorted(own_tests(full, files, repo))
    kind = red_first_class({"reason": reason, "attempts": attempts})
    record = {
        "sha": full,
        "head": _git("rev-parse", "HEAD", cwd=repo).stdout.strip(),
        "platform": platform,
        "logic": _redfirst_sign().logic_version(),
        "own_tests": own,
        "class": kind,
        "attempts": attempts,
        "started": started,
        "ended": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    target = repo / ONLY_RECORD
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    if kind == "ok" and platform == "win32":
        print(f"Red-first only: {full[:10]} ok on win32 ({len(own)} own tests); recorded in "
              f"{ONLY_RECORD}.")
        return 0
    if reason is not None:
        print(f"    {reason}")
    print(f"Red-first only: {full[:10]} {kind} on {platform}; not proven.")
    return 1


def red_first_run(
    base: str,
    *,
    budget: float | None = None,
    log=print,
    repo: Path | None = None,
    workers: int | None = None,
    records=None,
    only: set[str] | None = None,
    check_browser: bool | None = None,
    manifest=None,
    platform: str | None = None,
) -> RedFirstResult:
    """Check every `fix:` commit on base..HEAD that adds or changes a test module (D-TEST-6).

    Commits without a browser test run in a pool, each in its own temporary worktrees; browser
    commits run one at a time after them. `budget` None scales it with the work
    (red_first_budget). A commit not checked within the budget, or a browser commit while
    RED_FIRST_CHECK_BROWSER is off, is a problem unless a recorded waiver names it (#280): the
    stage can no longer end incomplete with only a warning.

    `records` (a redfirst_sign.Store) turns on signed records (D-GATE-997): a commit whose
    stored record verifies against facts derived now, with verdict ok, counts as checked without
    a run; every other commit runs as before and its result is signed and kept. `only` limits
    the run to those full shas (the post-commit precheck). `check_browser` None follows
    RED_FIRST_CHECK_BROWSER; a precheck passes its own choice instead of changing that global."""
    repo = repo or ROOT
    workers = workers or red_first_workers()
    note = public_export_note(repo)
    if note:
        return RedFirstResult([], [note], [], [], [], 0.0, 0.0, workers)
    stale = remove_red_first_worktrees(repo)
    if stale:
        log(f"    red-first: removed {len(stale)} worktree(s) an earlier run left behind")
    revs = _git("rev-list", "--no-merges", "--reverse", f"{base}..HEAD", cwd=repo).stdout.split()
    started = time.monotonic()
    commits = _fix_commits(revs, repo, log)
    if only is not None:
        commits = [c for c in commits if c[0] in only]
    browser_on = RED_FIRST_CHECK_BROWSER if check_browser is None else check_browser
    # Inherited debt (D-GATE-1001). `only` is the post-commit precheck, which gives no verdict.
    debt: dict | None = None
    inherited: set[str] = set()
    new_commits: list[tuple[str, str]] = []
    new_failures: list[str] = []
    manifest = manifest or debt_manifest()
    if only is None and debt_state(repo, manifest):
        platform = sys.platform if platform is None else platform
        debt = {
            "baseline": manifest.BASELINE, "digest": manifest.DIGEST, "platform": platform,
            "inherited": [], "new_commits": [], "new_failures": [], "history": "ok",
            "merged_before_rule": [],
        }
        refused = debt_history_problems(repo, manifest)
        if refused:
            debt["history"] = "failed"
        refused = refused or debt_platform_problems(platform, manifest)
        if refused:  # no test runs: the list cannot be accepted here
            return RedFirstResult(refused, [], [], [], [], 0.0, 0.0, workers, debt=debt)
        inherited = {sha for sha, _kind in manifest.INHERITED}
        commits = [c for c in commits if _is_ancestor(c[0], manifest.BASELINE, repo)]
        # Every fix: after the baseline, with or without a test file of its own, except the
        # ones the manifest lists as merged before the Red-test rule (D-GATE-2086).
        excused = merged_before_rule(manifest)
        for sha in revs:
            subject = _git("show", "-s", "--format=%s", sha, cwd=repo).stdout.strip()
            if is_fix_subject(subject) and not _is_ancestor(sha, manifest.BASELINE, repo):
                if sha in excused:
                    debt["merged_before_rule"].append(sha)
                else:
                    new_commits.append((sha, subject))
    if records is not None:
        records.key(create=False)
        if records.key_note:
            log(f"    red-first: {records.key_note}")
    counts = {"verified": 0, "recomputed": 0, "refused": 0}
    counts_lock = threading.Lock()
    plain = [c for c in commits if not c[3]]
    browser = [c for c in commits if c[3]]
    if budget is None:
        budget = red_first_budget(
            len(plain), len(browser) if browser_on else 0, workers
        )
    problems: list[str] = []
    warnings: list[str] = []
    checked: list[dict] = []
    unchecked: list[dict] = []
    stop = threading.Event()
    scratch = Path(tempfile.mkdtemp(prefix=RED_FIRST_SCRATCH_PREFIX, dir=_scratch_parent()))

    def one(item: tuple[str, str, list[str], bool]) -> None:
        if stop.is_set():  # interrupted or timed out: start nothing new
            return
        try:
            check(item)
        except BaseException:
            stop.set()  # a timeout or crash anywhere in one commit's step starts no other
            raise

    def proved_by_record(sha: str, files: list[str], is_browser: bool):
        """(the facts a record must match, whether a stored record already proves them)."""
        if records is None:
            return None, False
        env = red_first_env(head_browser_path(repo) if is_browser else None, live=is_browser)
        facts = records.facts(sha, files, list(RED_FIRST_PYTEST_ARGS), env)
        record, refused = records.lookup(facts)
        with counts_lock:
            counts["refused"] += 1 if refused else 0
            counts["verified" if record is not None else "recomputed"] += 1
        if refused:
            log(f"    red-first {sha[:10]}: stored record(s) refused "
                f"({', '.join(dict.fromkeys(refused))}); running it")
        return facts, record is not None

    def check(item: tuple[str, str, list[str], bool]) -> None:
        sha, subject, files, is_browser = item
        entry = {"sha": sha, "subject": subject, "kind": "browser" if is_browser else "plain"}
        facts, proved = (
            (None, False) if sha in inherited else proved_by_record(sha, files, is_browser)
        )

        def classed(**run) -> dict:
            return {} if debt is None else {"class": red_first_class(run)}

        if proved:
            checked.append({**entry, "verdict": "ok", "seconds": 0.0, "source": "record",
                            **classed(reason=None)})
            log(f"    red-first {sha[:10]} {subject[:60]}: ok (a signed record proves it)")
            return
        if is_browser and not browser_on:
            unchecked.append({**entry, "why": "browser commits are switched off",
                              **classed(not_run=True)})
            return
        if time.monotonic() - started > budget:
            unchecked.append({**entry, "why": f"over the {budget:.0f}s budget",
                              **classed(not_run=True)})
            return
        began = time.monotonic()
        own = scratch / sha[:12]
        own.mkdir()
        attempts: list[dict] = []
        reason = red_first_commit(sha, files, own, repo, attempts)
        seconds = round(time.monotonic() - began, 1)
        if records is not None and facts is not None:
            kept = records.save({
                "v": records.version,
                "origin": facts.origin,
                "logic": facts.logic,
                "sha": facts.sha,
                "parent": facts.parent,
                "tests": facts.tests,
                "argv": facts.argv,
                "env": facts.env,
                "verdict": _verdict_word(reason),
                "reason": "" if reason is None else str(reason),
                "attempts": attempts,
                "seconds": seconds,
            })
            if kept:
                log(f"    red-first {sha[:10]}: record not kept ({', '.join(kept)})")
        if len(attempts) > 1:
            log(f"    red-first {sha[:10]}: retried once; attempts: "
                + ", ".join(a["verdict"] for a in attempts))
        if isinstance(reason, NotProven):
            # A skip proves nothing: the commit counts as not checked, so it fails the gate
            # unless a waiver names it (D-GATE-963, D-GATE-960, D-GATE-962).
            unchecked.append({**entry, "why": str(reason), "seconds": seconds,
                              **classed(reason=reason, attempts=attempts)})
            log(
                f"    red-first {sha[:10]} {subject[:60]}: NOT PROVEN [{entry['kind']}, "
                f"{seconds:.0f}s]: {reason}"
            )
            return
        verdict = "ok" if reason is None else "failed"
        checked.append({**entry, "verdict": verdict, "seconds": seconds,
                        **classed(reason=reason, attempts=attempts)})
        if reason is None:
            log(
                f"    red-first {sha[:10]} {subject[:60]}: ok (a new test fails on the parent)"
                f" [{entry['kind']}, {seconds:.0f}s]"
            )
            return
        log(f"    red-first {sha[:10]} {subject[:60]}: FAILED [{entry['kind']}, {seconds:.0f}s]")
        problems.append(
            f"RULE red-first: commit {sha[:10]} ({subject[:70]}): {reason}. Fix: write a "
            f"test that drives the real route or entry point and fails on the old code "
            f"(run `git stash` or check out {sha[:10]}^ and run the test to see it fail), "
            "then amend the commit; see D-TEST-6."
        )

    pool: ThreadPoolExecutor | None = None
    # Everything after the folder exists runs inside this try, so every exception path (the
    # owner record, the pool, a commit, a timeout or Ctrl+C) reaches the same cleanup.
    try:
        (scratch / RED_FIRST_OWNER).write_text(str(os.getpid()), encoding="utf-8")
        pool = ThreadPoolExecutor(max_workers=workers)
        # Plain commits in parallel: each has its own worktrees, and a test without a browser
        # binds no fixed port. Browser commits after them, one at a time.
        list(pool.map(one, plain))
        pool.shutdown(wait=True)
        for item in browser:
            one(item)
        for sha, subject in new_commits:
            began = time.monotonic()
            found = new_fix_problems(sha, repo, scratch / "new")
            new_failures += found
            checked.append({
                "sha": sha, "subject": subject, "kind": "new",
                "verdict": "failed" if found else "ok",
                "class": "failed_other" if found else "ok",
                "seconds": round(time.monotonic() - began, 1),
            })
            log(f"    red-first {sha[:10]} {subject[:60]}: "
                + ("FAILED [new]" if found else "ok (its named tests, twice) [new]")
                + (" (named tests corrected by a later commit, D-GATE-1011)"
                   if not found and red_test_corrections(sha, repo) else ""))
    finally:
        # Also on a timeout or Ctrl+C (BaseException): queued commits are dropped, the ones in
        # flight finish their current step, then every worktree of this run goes, locked or not.
        stop.set()
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        remove_red_first_worktrees(repo, scratch)
    order = {sha: i for i, sha in enumerate(revs)}
    checked.sort(key=lambda e: order[e["sha"]])
    unchecked.sort(key=lambda e: order[e["sha"]])
    problems.sort()
    if debt is not None:
        before = [e for e in checked + unchecked if e["kind"] != "new"]
        problems, debt["inherited"] = _debt_verdict(manifest, repo, base, before)
        debt["new_commits"] = [sha for sha, _subject in new_commits]
        debt["new_failures"] = new_failures
        log(f"    red-first: inherited debt: {len(manifest.INHERITED)} listed, "
            f"{len(debt['inherited'])} found; merged before the Red-test rule: "
            f"{len(merged_before_rule(manifest))} listed, {len(debt['merged_before_rule'])} "
            f"in range; new fix commits: {len(new_commits)}, new failures: {len(new_failures)}")
        _waivers, warned = read_waivers(
            _file_text(repo / RED_FIRST_WAIVERS),
            _file_text(repo / "the private decision log") or "",
        )
        return RedFirstResult(
            problems + new_failures, warned, checked, unchecked, [], budget,
            time.monotonic() - started, workers, counts, debt=debt,
        )
    waivers, waiver_warnings = read_waivers(
        _file_text(repo / RED_FIRST_WAIVERS), _file_text(repo / "the private decision log") or ""
    )
    warnings += waiver_warnings
    waived: list[dict] = []
    still_open: list[dict] = []
    for entry in unchecked:
        match = next((w for w in waivers if entry["sha"].startswith(w["commit"])), None)
        if match:
            waived.append({**entry, "decision": match["decision"], "reason": match["reason"]})
        else:
            still_open.append(entry)
    if waived:
        warnings.append(
            f"WARNING red-first: {len(waived)} fix commit(s) NOT checked, waived in "
            f"{RED_FIRST_WAIVERS}: "
            + "; ".join(
                f"{e['sha'][:10]} {e['subject'][:60]} ({e['decision']}: {e['reason']})"
                for e in waived
            )
        )
    if still_open:
        problems.append(
            f"RULE red-first: {len(still_open)} fix commit(s) were NOT checked or NOT proven "
            f"(budget {budget:.0f}s, {len(checked)} checked): "
            + "; ".join(f"{e['sha'][:10]} {e['subject'][:60]} ({e['why']})" for e in still_open)
            + ". Fix: run the full gate on a machine with time, and where a test was skipped, "
            "on one where it can run (the reason says why it skipped), or record a waiver for each "
            f"commit in {RED_FIRST_WAIVERS} (commit, a decision recorded in "
            "the private decision log, reason); see D-GATE-960."
        )
    return RedFirstResult(
        problems,
        warnings,
        checked,
        unchecked,
        waived,
        budget,
        time.monotonic() - started,
        workers,
        counts,
    )


def gate_records(repo: Path):
    """The full gate's record store (scripts/redfirst_sign.py, D-GATE-997): this repository and
    the machine key. Imported here so check.py needs no import of its own."""
    return _redfirst_sign().default_store(repo)


def _redfirst_sign():
    """scripts/redfirst_sign.py, loaded only when records are used (it imports nothing from
    here at load, so there is no cycle)."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import redfirst_sign  # noqa: PLC0415

    return redfirst_sign


def _file_text(path: Path) -> str | None:
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None


# ---- check 5: user-facing commits come with release notes (D-CI-17) ----------------------------

VERSION_LINE = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.MULTILINE)
USER_FACING_SUBJECT = re.compile(r"^(feat|fix)(\([^)]*\))?!?:")
VERSION_FILE = "kestrel/__init__.py"
CHANGELOG_FILE = "CHANGELOG.md"
BULLET_LINE = re.compile(r"^\s*[-*]\s+\S")


def _version_at(rev: str, repo: Path) -> str | None:
    proc = _git("show", f"{rev}:{VERSION_FILE}", cwd=repo)
    match = VERSION_LINE.search(proc.stdout) if proc.returncode == 0 else None
    return match.group(1) if match else None


def _changelog_at(rev: str, repo: Path) -> str:
    proc = _git("show", f"{rev}:{CHANGELOG_FILE}", cwd=repo)
    return proc.stdout if proc.returncode == 0 else ""


def _section(text: str, name: str) -> str:
    """The body of the `## [name]` section (case-insensitive), or ''."""
    body: list[str] = []
    inside = False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = f"[{name.lower()}]" in line.lower()
            continue
        if inside:
            body.append(line)
    return "\n".join(body)


def _bullets(text: str) -> set[str]:
    return {ln.strip() for ln in text.splitlines() if BULLET_LINE.match(ln)}


def changelog_problems(base: str, *, repo: Path | None = None) -> list[str]:
    """Every feat:/fix: commit on base..HEAD that changes kestrel/ needs release notes.

    On a branch that bumps `__version__`: the new version's CHANGELOG section must gain a bullet
    somewhere in base..HEAD, and no such commit may come after the last CHANGELOG.md change (a
    commit that edits CHANGELOG.md itself counts as its own follow-up). Without a bump: the
    `## [Unreleased]` section must gain a bullet (INSTRUCTIONS.md section 9 step 9). 0.7.5 shipped
    without the notes for the Score again work. Skipped on the public export, which carries no
    branch history."""
    repo = repo or ROOT
    if public_export_note(repo):
        return []
    revs = _git("rev-list", "--no-merges", "--reverse", f"{base}..HEAD", cwd=repo).stdout.split()

    def files_of(sha: str) -> list[str]:
        out = _git("diff-tree", "--no-commit-id", "--name-only", "-r", sha, cwd=repo).stdout
        return [_norm(f) for f in out.splitlines()]

    touched = [files_of(sha) for sha in revs]
    user_facing: list[int] = []
    for i, sha in enumerate(revs):
        subject = _git("show", "-s", "--format=%s", sha, cwd=repo).stdout.strip()
        if USER_FACING_SUBJECT.match(subject) and any(
            f.startswith("kestrel/") and f != VERSION_FILE for f in touched[i]
        ):
            user_facing.append(i)
    if not user_facing:
        return []
    def label(i: int) -> str:
        subject = _git("show", "-s", "--format=%s", revs[i], cwd=repo).stdout.strip()
        return f"{revs[i][:7]} {subject}"

    names = "; ".join(label(i) for i in user_facing)
    head_version = _version_at("HEAD", repo)
    bumped = head_version is not None and head_version != _version_at(base, repo)
    section = head_version if bumped else "Unreleased"
    old_text, new_text = _changelog_at(base, repo), _changelog_at("HEAD", repo)
    added = _bullets(_section(new_text, section or "")) - _bullets(old_text)
    problems: list[str] = []
    if not added:
        problems.append(
            f"RULE changelog: {len(user_facing)} feat:/fix: commit(s) change kestrel/ but "
            f"CHANGELOG.md gained no bullet in its [{section}] section on this branch: {names}. "
            f"Fix: add their user-facing notes to the [{section}] section of CHANGELOG.md."
        )
    if bumped:
        last_changelog = max((i for i, f in enumerate(touched) if CHANGELOG_FILE in f), default=-1)
        late = [i for i in user_facing if i > last_changelog]
        if late:
            late_names = "; ".join(label(i) for i in late)
            problems.append(
                f"RULE changelog: version {head_version} was bumped, but feat:/fix: commit(s) "
                f"came after the last CHANGELOG.md edit: {late_names}. Fix: add their "
                f"user-facing notes to the [{head_version}] section of CHANGELOG.md in a later "
                "commit."
            )
    return problems


# ---- git plumbing for the other three checks ---------------------------------------------------


def _show(base: str, path: str) -> str | None:
    proc = _git("show", f"{base}:{path}")
    return proc.stdout if proc.returncode == 0 else None


def _read(path: str) -> str | None:
    file = ROOT / path
    return file.read_text(encoding="utf-8", errors="replace") if file.is_file() else None


def branch_messages(base: str) -> str:
    return _git("log", "--format=%B", f"{base}..HEAD").stdout


def _quality_lint(
    changed_lines: dict[str, set[int]],
    problems: list[str],
    warnings: list[str],
    *,
    base: str | None = None,
    history: bool = True,
) -> None:
    """Quality lint on the test files that changed. Without history (the public export) every
    changed test file is linted on its changed lines only, as an existing file."""
    for name in sorted(changed_lines):
        key = _norm(name)
        file_name = PurePosixPath(key).name
        if (
            key.startswith("tests/")
            and key.endswith(".py")
            and (file_name.startswith("test_") or file_name.endswith("_browser.py"))
        ):
            src = _read(key)
            if src is None:
                continue
            new_file = history and base is not None and _show(base, key) is None
            for finding in quality_findings(key, src, None if new_file else changed_lines[name]):
                (warnings if finding.warning else problems).append(str(finding))


def run_static(
    base: str, changed_lines: dict[str, set[int]], changed_names: list[str]
) -> tuple[list[str], list[str]]:
    """Floor, protected paths and quality lint against the real repository. On the public export
    only the quality lint runs (see public_export_note)."""
    problems: list[str] = []
    warnings: list[str] = []
    note = public_export_note()
    if note:
        warnings.append(note)
        _quality_lint(changed_lines, problems, warnings, history=False)
        return problems, warnings
    problems += debt_history_problems(ROOT)  # before any test stage (D-GATE-1001)
    messages = branch_messages(base)

    # floor: every test file at the base, with renames followed
    status = _git("diff", "-M", "--name-status", base).stdout.splitlines()
    renames: dict[str, str] = {}
    for row in status:
        parts = row.split("\t")
        if parts[0].startswith("R") and len(parts) == 3:
            renames[_norm(parts[1])] = _norm(parts[2])
    base_files = [
        f
        for f in _git("ls-tree", "-r", "--name-only", base, "tests").stdout.splitlines()
        if f.endswith(".py")
    ]
    before: dict[str, str | None] = {}
    after: dict[str, str | None] = {}
    changed_set = {_norm(n) for n in changed_names} | set(renames)
    for f in base_files:
        key = _norm(f)
        if key not in changed_set and (ROOT / key).is_file():
            continue  # untouched file: its counts cannot have moved
        before[key] = _show(base, f)
        after[key] = _read(renames.get(key, key))
    justified = justified_paths(messages, list(before))
    removals_text = _read(REMOVALS_FILE)
    if removals_text:
        justified |= set(read_removals(removals_text)) & set(before)
    problems += floor_problems(before, after, justified)

    # protected paths (a deleted protected file also counts as changed)
    deleted = [r.split("\t")[1] for r in status if r.startswith("D\t")]
    texts = ("pyproject.toml", "tests/test_contracts.py")
    problems += protected_problems(
        sorted(set(changed_names) | set(deleted)),
        {t: _show(base, t) for t in texts},
        {t: _read(t) for t in texts},
        messages,
        _read("the private decision log") or "",
    )

    problems += changelog_problems(base)
    _quality_lint(changed_lines, problems, warnings, base=base)
    return problems, warnings


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--red-first-only"]:
        if isinstance(sys.stdout, io.TextIOWrapper):  # cp1252 on Windows must not crash it
            sys.stdout.reconfigure(errors="backslashreplace")
        return red_first_only(argv[1] if len(argv) == 2 else "")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import diff_gate  # noqa: PLC0415

    base, note = diff_gate.diff_base()
    if base is None:
        print(note)
        return 1
    names, lines = diff_gate.git_changes(base)
    problems, warnings = run_static(base, lines, names)
    for line in [*warnings, *problems]:
        print(line)
    print("test floor: " + ("FAILED" if problems else "ok"))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
