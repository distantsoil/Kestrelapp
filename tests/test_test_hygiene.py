"""Guard: no test module reads the clock at import time.

A module-level `NOW = datetime.now()` freezes at collection, so a test that runs after midnight
(or a day-boundary in CI's timezone) compares against a stale date. Compute the value inside a
function called at use time instead.
"""

from __future__ import annotations

import ast
from pathlib import Path

CLOCK_CALLS = {
    ("datetime", "now"), ("datetime", "utcnow"), ("date", "today"), ("time", "time"),
    ("datetime", "today"),
}
TESTS = Path(__file__).parent


def _is_clock_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if isinstance(f, ast.Attribute):
        # datetime.now(), datetime.datetime.now(), date.today(), time.time()
        owner = f.value
        name = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", None)
        return (name, f.attr) in CLOCK_CALLS
    return False


def _import_time_clock_reads(tree: ast.Module) -> list[int]:
    """Line numbers of top-level assignments whose value contains a clock call. Function and
    lambda bodies are skipped (they run at use time); class bodies and default args run at
    import and are checked."""
    hits: list[int] = []

    def visit(node: ast.AST) -> bool:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return False
        if _is_clock_call(node):
            return True
        return any(visit(child) for child in ast.iter_child_nodes(node))

    def scan(body: list[ast.stmt]) -> None:
        for stmt in body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                if stmt.value is not None and visit(stmt.value):
                    hits.append(stmt.lineno)
            elif isinstance(stmt, ast.ClassDef):
                scan(stmt.body)
            elif isinstance(stmt, (ast.If, ast.Try, ast.With)):
                for field in ("body", "orelse", "finalbody"):
                    scan(getattr(stmt, field, []))

    scan(tree.body)
    return hits


def test_no_test_module_reads_the_clock_at_import_time():
    offenders = []
    for path in sorted(TESTS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders += [f"{path.name}:{line}" for line in _import_time_clock_reads(tree)]
    assert not offenders, (
        "module-level clock reads freeze at collection; make them functions called at use "
        f"time: {offenders}"
    )


def test_the_guard_catches_a_clock_read_and_ignores_function_bodies():
    bad = ast.parse("import datetime\nNOW = datetime.datetime.now()\nT: float = time.time()\n")
    assert _import_time_clock_reads(bad) == [2, 3]
    ok = ast.parse("def now():\n    return datetime.now()\nX = lambda: date.today()\n")
    assert _import_time_clock_reads(ok) == []


# ---- No test builds on a clock name the stress run rebinds ------------------------------------
# tests/boundary_clock.py rebinds each test module's `date` and `datetime` names (D-CI-26). A class
# or alias made from one of them at use time gets the stand-in, not the real class: it works only
# while the metaclasses happen to agree. Capture the real class at module level (_REAL_DATE = date).

_CLOCK_NAMES = {"date", "datetime"}


def _builds_on_a_clock_name(tree: ast.Module) -> list[int]:
    """Line numbers of a class based on a bare `date`/`datetime`, and of a function-level alias of
    one that the function did not import itself (a local import is never rebound)."""
    hits = {n.lineno for n in ast.walk(tree) if isinstance(n, ast.ClassDef)
            and any(isinstance(b, ast.Name) and b.id in _CLOCK_NAMES for b in n.bases)}
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        local = {a.asname or a.name for n in ast.walk(fn) if isinstance(n, ast.ImportFrom)
                 for a in n.names}
        hits |= {n.lineno for n in ast.walk(fn) if isinstance(n, ast.Assign)
                 and isinstance(n.value, ast.Name) and n.value.id in _CLOCK_NAMES - local}
    return sorted(hits)


def test_no_test_builds_on_a_clock_name_the_stress_run_rebinds():
    offenders = []
    for path in sorted(TESTS.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders += [f"{path.name}:{line}" for line in _builds_on_a_clock_name(tree)]
    assert not offenders, f"capture the real class at module level and build on that: {offenders}"


def test_the_clock_name_guard_flags_and_clears_the_right_shapes():
    bad = ast.parse("def f():\n    class A(date):\n        pass\n    real = datetime\n")
    assert _builds_on_a_clock_name(bad) == [2, 4]
    ok = ast.parse("_REAL = date\nclass A(_REAL):\n    pass\n"
                   "def f():\n    from datetime import datetime\n    real = datetime\n")
    assert _builds_on_a_clock_name(ok) == []


# ---- D-TEST-3: no "now -/+ a few minutes" seeds outside clock_seed ----------------------------
# A row seeded at `datetime.now(UTC) - timedelta(minutes=5)` and then counted as "today" or "this
# month" fails for the first minutes of every day or month. Use `clock_seed.ago_within`.

_SMALL_UNITS = {"minutes", "hours", "seconds", "milliseconds", "microseconds"}
_CLOCK_SEED_NAMES = {"ago_within", "frozen_datetime", "clock_seed"}

# (file, substring of the offending source line, reason). Only rows deliberately in the past or
# future that no day or month count reads. Keep this short.
SMALL_DELTA_ALLOWLIST: list[tuple[str, str, str]] = [
    ("test_settings_extension_browser.py",
     "at = (datetime.now(UTC) - timedelta(minutes=2, seconds=20)).isoformat()",
     "extension.last_seen for the relative used-2-minutes-ago pill; no day count reads it"),
    ("test_run_summary.py", "lease_until=iso(datetime.now(UTC) + timedelta(minutes=5))",
     "live task lease five minutes ahead (future); no count reads it"),
    ("test_run_summary.py", "return iso(datetime.now(UTC) + timedelta(minutes=5))",
     "_live() lease five minutes ahead (future); no count reads it"),
    ("test_runs_browser.py", "task.lease_until = iso(datetime.now(UTC) + timedelta(minutes=5))",
     "task lease five minutes ahead (future); no count reads it"),
    ("test_runs_browser.py",
     "run.started_at = iso(datetime.now(UTC) - timedelta(minutes=minutes_ago))",
     "elapsed minutes on a running run's card, set exactly; clamping would change the minutes"),
    ("rescoring_helpers.py", "until = iso(", "lease expiry five minutes ahead; no count reads it"),
    ("runs_seed.py", "now - timedelta(hours=hours)", "history rows are 26 hours or older"),
    ("test_intelligence_liveness.py", "_hours = (now - timedelta(hours=",
     "liveness recheck cadence in hours; no day count"),
    ("test_needs_try.py", "created_at=iso(datetime.now(UTC) + timedelta(minutes=",
     "evaluation or failure made newer than a quarantine row (future); no day count reads it"),
    ("test_queue_held_tasks.py", "updated_at=iso(datetime.now(UTC) - timedelta(seconds=seconds))",
     "ages a row past SWEEP_SECONDS (60 s); an absolute interval, no day count reads it"),
    ("test_queue_held_tasks.py", "t.retry_at = iso(datetime.now(UTC) + timedelta(minutes=10))",
     "sets a future retry backoff (10 min ahead); read only as 'after now', no day or month count"),
    ("test_run_model_choice.py", "timedelta(minutes=5)", "run drawer span; no day count reads it"),
    ("test_runs_browser.py", "timedelta(seconds=30)", "scrape duration of 30 s; no day count"),
    ("test_scan_activity.py", "timedelta(", "lease and hold windows around now; no day count"),
    ("test_sources_browser.py", "timedelta(hours=", "relative 'hours ago' labels on source rows"),
    ("test_surfaces.py", "timedelta(**k)", "relative_time check against a fixed 2026-10-24 now"),
    ("test_surfaces.py", "timedelta(days=1)", "next action dated yesterday: overdue at any hour"),
    ("test_updater.py", "timedelta(hours=", "update reminder in the future; no day count"),
    ("test_score_again.py", "seeded_at - timedelta(",
     "Tier 2 completions a minute apart from one read, for the pace; no day count reads them, "
     "and clamping packs the spacing just after midnight"),
    ("test_stage_priority.py", "datetime.now(UTC) + timedelta(hours=1)",
     "lease_until one hour ahead (future); in-flight check only, no day or month count"),
]


def _small_timedelta(node: ast.AST) -> bool:
    """A `timedelta(...)` call that spans under two days or is hours/minutes/seconds based."""
    if not (isinstance(node, ast.Call) and (
            getattr(node.func, "id", None) == "timedelta"
            or getattr(node.func, "attr", None) == "timedelta")):
        return False
    if len(node.args) >= 2:  # timedelta(days, seconds, ...)
        return True
    for kw in node.keywords:
        if kw.arg is None:  # timedelta(**kw): a helper that takes any unit, so assume small
            return True
        if kw.arg in _SMALL_UNITS:
            return True
        if kw.arg == "days":
            v = kw.value
            if isinstance(v, ast.Constant) and isinstance(v.value, (int, float)):
                if v.value < 2:
                    return True
            elif isinstance(v, ast.UnaryOp) or not isinstance(v, ast.Constant):
                return False  # a variable or expression: cannot tell, not flagged
    for arg in node.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float)) and arg.value < 2:
            return True
    return False


def _is_now_call(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"now", "utcnow"}
            and getattr(node.func.value, "id", getattr(node.func.value, "attr", None))
            in {"datetime", "dt"})


def _now_names(tree: ast.Module) -> set[str]:
    """Names assigned straight from `datetime.now(...)` anywhere in the file."""
    names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and _is_now_call(n.value):
            names |= {t.id for t in n.targets if isinstance(t, ast.Name)}
        elif isinstance(n, ast.AnnAssign) and n.value is not None and _is_now_call(n.value):
            if isinstance(n.target, ast.Name):
                names.add(n.target.id)
    return names


def small_delta_clock_seeds(source: str, filename: str = "<src>") -> list[tuple[int, str]]:
    """(line, source line) of each `now +/- small timedelta` not routed through clock_seed."""
    tree = ast.parse(source, filename=filename)
    lines = source.splitlines()
    now_names = _now_names(tree)
    parents: dict[int, ast.AST] = {}
    for p in ast.walk(tree):
        for c in ast.iter_child_nodes(p):
            parents[id(c)] = p

    def is_now(e: ast.AST) -> bool:
        return _is_now_call(e) or (isinstance(e, ast.Name) and e.id in now_names)

    def via_clock_seed(n: ast.AST) -> bool:
        cur: ast.AST | None = n
        while cur is not None and not isinstance(cur, ast.stmt):
            if isinstance(cur, ast.Call):
                f = cur.func
                if (getattr(f, "id", None) in _CLOCK_SEED_NAMES
                        or getattr(f, "attr", None) in _CLOCK_SEED_NAMES):
                    return True
            cur = parents.get(id(cur))
        return False

    hits = []
    for n in ast.walk(tree):
        if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Sub)):
            if ((is_now(n.left) and _small_timedelta(n.right))
                    or (is_now(n.right) and _small_timedelta(n.left))):
                if not via_clock_seed(n):
                    hits.append((n.lineno, lines[n.lineno - 1].strip()))
    return hits


def test_no_test_seeds_now_minus_a_small_delta_outside_clock_seed():
    offenders = []
    for path in sorted(TESTS.rglob("*.py")):
        if path.name == "clock_seed.py":
            continue
        rel = path.relative_to(TESTS).as_posix()
        for line, text in small_delta_clock_seeds(path.read_text(encoding="utf-8"), rel):
            if any(f == rel and sub in text and why for f, sub, why in SMALL_DELTA_ALLOWLIST):
                continue
            offenders.append(f"{rel}:{line}: {text}")
    assert not offenders, (
        "now -/+ a few minutes crosses the day or month a test counts it in (D-TEST-2/3). Seed "
        "with clock_seed.ago_within(...), or allowlist a row no day/month count reads, with a "
        "reason, in SMALL_DELTA_ALLOWLIST:\n" + "\n".join(offenders)
    )


def test_the_small_delta_guard_flags_and_clears_the_right_shapes():
    flag = small_delta_clock_seeds
    assert flag("x = datetime.now(UTC) - timedelta(minutes=5)")
    assert flag("now = datetime.now(UTC)\ny = now - timedelta(hours=3)")
    assert flag("now = datetime.now(UTC)\ny = timedelta(seconds=9) + now")
    assert flag("x = datetime.now(UTC) - timedelta(days=1)")
    assert flag("x = datetime.now(UTC) - timedelta(days=0.1)")
    assert flag("def _ago(**kw):\n    return datetime.now(UTC) - timedelta(**kw)")
    assert not flag("x = datetime.now(UTC) - timedelta(days=9)")
    assert not flag("x = other - timedelta(minutes=5)")
    assert not flag("x = ago_within(timedelta(minutes=5), s, horizon=h)")
    assert not flag("x = ago_within(datetime.now(UTC) - timedelta(minutes=5), s)")


# D-TEST-1006: a test file that starts a browser itself must run under the browser timeout.
BROWSER_LAUNCH_NAMES = {"launch_sync", "launch_async", "sync_playwright", "async_playwright"}


def _launches_browser(tree: ast.Module) -> bool:
    """True when the file names a browser launcher as code (an import, a call or an attribute).
    A name inside a string, such as a monkeypatch target, is not a launch."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in BROWSER_LAUNCH_NAMES:
            return True
        if isinstance(node, ast.Attribute) and node.attr in BROWSER_LAUNCH_NAMES:
            return True
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any(a.name.split(".")[-1] in BROWSER_LAUNCH_NAMES for a in node.names):
                return True
    return False


def _explicit_module_timeout(tree: ast.Module, floor: int) -> float | None:
    """The N of a module-level `pytestmark = pytest.mark.timeout(N)` (the name
    BROWSER_TEST_TIMEOUT_SECONDS counts as floor), or None. An explicit marker wins over the
    conftest rule, so a short one keeps the file under the default."""
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)):
            continue
        marks = node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else [node.value]
        for mark in marks:
            if (isinstance(mark, ast.Call) and isinstance(mark.func, ast.Attribute)
                    and mark.func.attr == "timeout" and mark.args):
                arg = mark.args[0]
                if isinstance(arg, ast.Name) and arg.id == "BROWSER_TEST_TIMEOUT_SECONDS":
                    return floor
                if isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float)):
                    return arg.value
    return None


def browser_files_under_default_timeout(directory: Path) -> list[str]:
    """Names of the test files in directory that launch a browser and would run under the 60 s
    default: the conftest rule gives no timeout and the module sets none of at least the browser
    timeout."""
    from tests import conftest

    floor = conftest.BROWSER_TEST_TIMEOUT_SECONDS

    class Item:
        def __init__(self, name: str):
            self.path = Path(name)
            self.markers: list[object] = []

        def get_closest_marker(self, _name):
            return None

        def add_marker(self, marker):
            self.markers.append(marker)

    bad = []
    for path in sorted(directory.glob("test_*.py")):
        name = path.name
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
        if not _launches_browser(tree):
            continue
        explicit = _explicit_module_timeout(tree, floor)
        if explicit is not None:
            if explicit < floor:
                bad.append(name)
            continue
        item = Item(str(path))
        conftest._timeout_for_browser_files([item])
        if not any(m.args and m.args[0] >= floor for m in item.markers):
            bad.append(name)
    return bad


def test_every_test_file_that_launches_a_browser_runs_under_the_browser_timeout():
    bad = browser_files_under_default_timeout(TESTS)
    assert not bad, (
        "these files start a browser but run under the 60 s default, shorter than Playwright's "
        "own 180 s launch default (D-TEST-1006). Name them *_browser.py or give them "
        f"pytestmark = pytest.mark.timeout(BROWSER_TEST_TIMEOUT_SECONDS): {bad}"
    )


def test_the_browser_timeout_guard_flags_and_clears_the_right_shapes(tmp_path):
    launch = "from tests.browser import launch_sync\ndef test_x():\n    launch_sync(None)\n"
    marked = "import pytest\npytestmark = pytest.mark.timeout(240)\n" + launch
    short = "import pytest\npytestmark = pytest.mark.timeout(60)\n" + launch
    string_only = "def test_x(monkeypatch):\n    monkeypatch.setattr(m, 'async_playwright', 1)\n"
    files = {"test_a.py": launch, "test_b_browser.py": launch, "test_c.py": marked,
             "test_d.py": short, "test_e.py": string_only, "test_f.py": "x = 1\n"}
    for name, source in files.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    assert browser_files_under_default_timeout(tmp_path) == ["test_d.py"]
