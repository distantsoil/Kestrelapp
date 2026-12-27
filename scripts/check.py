"""Run what CI runs, locally, before a push (D-CI-2).

GitHub Actions minutes are metered (Windows 2x, macOS 10x), so CI confirms rather than
discovers: lint, the full test suite (which includes the workflow, installer-script and
third-party-notice guards), in that order, stopping at the first failure.

    uv run --extra dev python scripts/check.py          # everything, plus the midnight run
                                                        # (only after --quick passed here)
    uv run --extra dev python scripts/check.py --quick  # lint, packaging guards, static checks
                                                        # and merge record tests (D-GATE-1026)
    uv run --extra dev python scripts/check.py --fast   # quick plus the whole suite, no coverage,
                                                        # no browser stage (slow PCs, D-TEST-8)

The full gate also (D-TEST-7): runs the browser test files mapped from the files this branch
changed (tests/browser_map.toml; a UI file that maps to nothing fails), and fails when fewer than
80 percent of the lines changed under kestrel/ are executed by a test. --quick only checks the
map is complete for the changed files and prints which browser files would run.

Every tier also runs the D-TEST-8 static checks on what the branch changed (scripts/static_checks.py
and scripts/test_floor.py): new pyright errors, ruff BLE001/S110/ASYNC/RUF006 on changed lines, the
assertion floor, protected paths and the test-quality lint. The full gate adds the red-first proof
for `fix:` commits. Each failure names the rule, the file:line and the fix.
    uv run --extra dev python scripts/check.py --workers 0  # serial comparison

Fail-fast order (D-CI-610 to D-CI-616): the full gate runs the tests this branch's change selects
first (S4), then the failures the last gate recorded (S5), then up to 12 selected browser files
(S6), then the whole suite exactly as before (S7), the stress run (S8), more than 12 browser files
(S9), diff coverage (S10) and the red-first proof (S11). Each test stage stops at its first
failure and names it. S4 to S6 repeat tests S7 runs anyway, so nothing is skipped or moved out.
    uv run --extra dev python scripts/check.py --keep-going  # the old order, every test run to
                                                             # its end (also KESTREL_KEEP_GOING=1)

Windows-only behavior still needs the Windows CI job; everything else should be green here
before anything is pushed.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import allowed_skips  # noqa: E402  (same folder)
import diff_gate  # noqa: E402  (sits beside this script; the path is added just above)
import error_code_base  # noqa: E402  (same folder)
import static_checks  # noqa: E402  (same folder)
import stress  # noqa: E402  (same folder)
import test_floor  # noqa: E402  (same folder)

# test_ruff_security: ruff passes a security noqa with no reason, only this test fails it.
QUICK_TESTS = ["tests/test_packaging.py", "tests/test_notices.py", "tests/test_ruff_security.py"]


def record_tests() -> list[str]:
    """The record tests scripts/merge_child.py runs on every merge (RECORD_TESTS), which the quick
    tier runs too (D-GATE-1026): read from that script, never copied, so the lists cannot drift.
    Empty only in the public export, told apart the way _export_lint does: it has no publicize.py
    (publicize.EXCLUDE drops it, with merge_child.py and the record tests). In the private tree a
    missing merge_child.py or an empty list raises RecordTestsMissing; the quick tier fails."""
    here = Path(__file__).resolve().parent
    if not (here / "publicize.py").is_file():
        return []
    if not (here / "merge_child.py").is_file():
        raise RecordTestsMissing(
            "scripts/merge_child.py is missing from this private tree (scripts/publicize.py is "
            "here), so the quick tier cannot read the record tests every merge runs")
    import merge_child  # noqa: PLC0415  (same folder; private, absent from the public export)

    found = list(merge_child.RECORD_TESTS)
    if not found:
        raise RecordTestsMissing("merge_child.RECORD_TESTS is empty; the quick tier runs the "
                                 "record tests every merge runs and cannot run none")
    return found


class RecordTestsMissing(RuntimeError):
    """The private tree has no record tests to give the quick tier (D-GATE-1026)."""


# CI's environment (ci.yml `env:`); without it a desktop session takes the tray/browser paths.
# A caller's PYTEST_ADDOPTS or PYTEST_PLUGINS could pick which tests run (D-GATE-37702).
CI_ENV = {"KESTREL_HEADLESS": "1", "PYTEST_ADDOPTS": "", "PYTEST_PLUGINS": ""}
# The full gate also runs the clock-boundary run (D-TEST-3, #116): the "today" and "this month"
# modules again with the clock frozen just after midnight. --quick and CI leave it off.
FULL_GATE_ENV = {"KESTREL_BOUNDARY": "1"}

# Fail-fast (D-CI-610 to D-CI-616). The plugin stops a stage at its first failure, under xdist
# too (D-CI-611); it is a pytest option so a child pytest never inherits it.
FAILFAST_PLUGIN = ("-p", "tests.failfast_plugin")
FAILFAST_OPTION = "--kestrel-failfast-file"
# The off switch for a gate started by gate.py or a hook, which cannot pass --keep-going
# (D-CI-614, D-CI-616): "1" gives the old order and the old commands.
KEEP_GOING_ENV = "KESTREL_KEEP_GOING"
# Selected browser files run before the suite when there are this many or fewer (D-CI-613):
# measured at about 27 s a file on four workers, so 12 files is about five minutes.
EARLY_BROWSER_MAX = 12
# S4 repeats tests S7 runs anyway; past this many files it would nearly repeat the suite, so it
# steps aside and S7 (fail-fast too) finds the failure (D-CI-610).
CHANGED_TESTS_MAX = 60
# The last gate's first failure, replayed first next time (D-CI-612). Git-ignored, beside gate.py's
# records but under its own name, so gate.py and push_gated.py never read it.
FAILFAST_RECORD = diff_gate.ROOT / ".gate" / "failfast-last.json"
# The red-first stage's checked and unchecked commits (#280, D-GATE-960); gate.py copies it into
# .gate/full.json when it belongs to the run's commit.
RED_FIRST_RECORD = diff_gate.ROOT / ".gate" / "red-first.json"
RECORD_VERSION = 1
RECORD_MAX_IDS = 50
# Fifty IDs of this length stay far below Windows' 32,767-character command line.
RECORD_MAX_ID_CHARS = 400


# Each top-level step's wall time, in run order, for the end-of-run summary (D-GATE-3341).
STAGE_TIMES: list[tuple[str, float]] = []
# Every pytest run the gate starts lists its slowest tests (pytest's own report, D-GATE-3342).
DURATIONS_OPTION = "--durations=10"


def _timed[T](label: str, step: Callable[[], T]) -> T:
    """Run one step and record its wall time; the step's result is returned unchanged."""
    started = time.monotonic()
    try:
        return step()
    finally:
        STAGE_TIMES.append((label, time.monotonic() - started))


def stage_report(total_s: float) -> str:
    """The stage times in run order and the total; empty when no step ran."""
    if not STAGE_TIMES:
        return ""
    rows = [f"{seconds:7.0f}s  {label}" for label, seconds in STAGE_TIMES]
    return "\n".join(["==> stage times (wall clock, in run order):", *rows,
                      f"{total_s:7.0f}s  total"]) + "\n"


def _closing_line(line: str) -> bool:
    """A line that opens the gate's closing lines: a failure, a pass line or the debt line. The
    stage times print just before it, so the closing lines stay last (gate.py reads the last)."""
    return (line.startswith(("Not ready to push", "FIRST FAILURE in stage "))
            or line in PASS_LINES.values()
            or (bool(_DEBT_RUN) and line == _DEBT_RUN[0].DEBT_LINE))


def _run(label: str, cmd: list[str]) -> bool:
    print(f"==> {label}: {' '.join(cmd)}", flush=True)
    started = time.monotonic()
    ok = subprocess.run(
        cmd, check=False, env={**os.environ, **CI_ENV}, cwd=diff_gate.ROOT
    ).returncode == 0
    print(f"    {'ok' if ok else 'FAILED'} ({time.monotonic() - started:.0f}s)", flush=True)
    return ok


SKIP_LINE = re.compile(r"^SKIPPED \[(\d+)\] (.+?): (.*)$")
PASSED_COUNT = re.compile(r"\b(\d+) passed\b")
# How many tests the last _run_pytest saw pass (None: its summary line named none), so a run that
# executed nothing, or only skipped, is never counted as a pass (D-CI-39); and its exit code, which
# S5 reads (D-CI-612).
LAST_RUN: dict[str, int | None] = {"passed": None, "exit": None}
BROWSER_WORDS = ("browser", "playwright", "edge", "chromium")


def worker_count(value: str) -> int:
    if value == "auto":
        return max(1, min(8, (os.cpu_count() or 1) // 2))
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("workers must be auto or a nonnegative integer") from exc
    if count < 0:
        raise argparse.ArgumentTypeError("workers must be auto or a nonnegative integer")
    return count


BROWSER_WORKER_CAP = 4


CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC_CGROUP = Path("/proc/self/cgroup")


def _quota_cpus(quota: int, period: int) -> int | None:
    return max(1, -(-quota // period)) if quota > 0 and period > 0 else None


def _v2_limit(folder: Path) -> int | None:
    parts = (folder / "cpu.max").read_text(encoding="utf-8").split()
    return _quota_cpus(int(parts[0]), int(parts[1])) if len(parts) == 2 and parts[0] != "max" \
        else None


def _v1_limit(folder: Path) -> int | None:
    return _quota_cpus(int((folder / "cpu.cfs_quota_us").read_text(encoding="utf-8")),
                       int((folder / "cpu.cfs_period_us").read_text(encoding="utf-8")))


def _cgroup_folders(root: Path) -> list[tuple[str, Path]]:
    """This process's own cgroup folders from /proc/self/cgroup, each followed by its ancestors
    up to the mount (a quota set on a parent limits the child too; D-CI-594). Without a cgroup
    namespace the own folder is a path below the mount, not the mount itself. When the file
    cannot be read, the mounts alone, as before."""
    try:
        lines = PROC_CGROUP.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    out: list[tuple[str, Path]] = []
    for line in lines:
        fields = line.split(":", 2)
        if len(fields) != 3:
            continue
        hier, controllers, rel = fields
        if hier == "0" and controllers == "":
            kind, mount = "v2", root
        elif "cpu" in controllers.split(","):
            kind, mount = "v1", root / "cpu"
        else:
            continue
        folder = mount / rel.lstrip("/")
        while True:
            out.append((kind, folder))
            if folder == mount or mount not in folder.parents:
                break
            folder = folder.parent
    return out or [("v2", root), ("v1", root / "cpu")]


def _cgroup_cpu_limit(root: Path | None = None) -> int | None:
    """The whole CPUs a cgroup quota allows this process, rounded up, or None with no quota
    (D-CI-590): the tightest quota on its own cgroup or any ancestor (D-CI-594). Formats from
    the kernel's cgroup documentation: v2 `cpu.max` is "$MAX $PERIOD" with MAX "max" for no
    limit; v1 `cpu.cfs_quota_us` is -1 for no limit, beside `cpu.cfs_period_us`. A file that
    is missing or unreadable is no quota, never a guess."""
    root = CGROUP_ROOT if root is None else root
    limits: list[int] = []
    for kind, folder in _cgroup_folders(root):
        try:
            limit = _v2_limit(folder) if kind == "v2" else _v1_limit(folder)
        except (OSError, ValueError, IndexError):
            continue
        if limit:
            limits.append(limit)
    return min(limits) if limits else None


def _usable_cpus() -> int:
    """The CPUs this process may use: its affinity, capped by a cgroup quota (D-CI-590); where
    the platform cannot say (no affinity call, or the call fails), the machine's count; never
    less than 1 (D-CI-38)."""
    try:
        usable = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else 0
    except OSError:
        usable = 0
    usable = usable or os.cpu_count() or 1
    limit = _cgroup_cpu_limit()
    return min(usable, limit) if limit else usable


def browser_worker_count(value: str) -> int:
    """`auto` is one worker per CPU up to BROWSER_WORKER_CAP (D-CI-35): a browser test is CPU
    bound (about 2 CPU-seconds each, half of it Chromium), so more workers than CPUs only slow
    every page toward the 30 s waits; an explicit number is taken as given."""
    if value == "auto":
        return max(1, min(BROWSER_WORKER_CAP, _usable_cpus()))
    return worker_count(value)


def _coverage_run_env(cov_env: dict[str, str]) -> dict[str, str]:
    """The environment of every stage that adds to the diff-coverage data (S6, S7, S9): one data
    file, and line coverage through sys.monitoring on Python 3.12+. The default tracer loses the
    lines that run after SQLAlchemy's async greenlet bridge, so tested lines read as missed
    (D-GATE-940); it also slowed the browser stage by about a fifth (D-CI-35)."""
    tracer = {"COVERAGE_CORE": "sysmon"} if sys.version_info >= (3, 12) else {}
    return {**cov_env, **tracer}


def _run_pytest(
    cmd: list[str], *, extra_env: dict[str, str] | None = None
) -> tuple[bool, list[tuple[int, str, str]]]:
    """Run pytest with -rs, echo its output, and return (ok, [(count, where, reason)])."""
    # Reporting only: selection and outcomes are unchanged. Placed after "pytest" so the command's
    # end stays as before (scripts/shadow_trial.py finds S7 by its last option).
    at = cmd.index("pytest") + 1 if "pytest" in cmd else len(cmd)
    cmd = [*cmd[:at], DURATIONS_OPTION, *cmd[at:]]
    print(f"==> pytest: {' '.join(cmd)}", flush=True)
    started = time.monotonic()
    proc = subprocess.Popen(
        cmd, env={**os.environ, **CI_ENV, **(extra_env or {})}, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", cwd=diff_gate.ROOT,
    )
    skips: list[tuple[int, str, str]] = []
    LAST_RUN["passed"] = None
    LAST_RUN["exit"] = None
    assert proc.stdout is not None
    for line in proc.stdout:
        print(line, end="", flush=True)
        if counted := PASSED_COUNT.search(line):
            LAST_RUN["passed"] = int(counted.group(1))
        if m := SKIP_LINE.match(line.rstrip()):
            skips.append((int(m.group(1)), m.group(2), m.group(3)))
    code = proc.wait()
    LAST_RUN["exit"] = code
    ok = code == 0
    print(f"    {'ok' if ok else 'FAILED'} ({time.monotonic() - started:.0f}s)", flush=True)
    return ok, skips


def _report_skips(skips: list[tuple[int, str, str]]) -> None:
    """A skip is never silent: total, reasons, and a WARNING when browser tests did not run
    (the stale-assertion CI failure that Edge-less local runs used to hide)."""
    total = sum(n for n, _, _ in skips)
    print(f"Skipped tests: {total}")
    reasons: dict[str, int] = {}
    for n, _where, reason in skips:
        reasons[reason] = reasons.get(reason, 0) + n
    for reason, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
        print(f"  {n:3d}  {reason[:140]}")
    browser = [(n, w, r) for n, w, r in skips if any(k in r.lower() for k in BROWSER_WORDS)
               and "KESTREL_LIVE_BROWSER" not in r]
    if browser:
        count = sum(n for n, _, _ in browser)
        print(f"WARNING: {count} browser test(s) were SKIPPED, so the UI/PDF gates did not run "
              "here. Install Edge, run `uv run playwright install chromium`, or set "
              "KESTREL_BROWSER_PATH, then re-run before pushing:")
        for _n, where, reason in browser:
            print(f"  - {where}: {reason[:120]}")


def _plan_diff_guards() -> tuple[list[str], dict[str, set[int]], list[str]] | None:
    """Work out the branch's changes once. Returns (browser test files to run, changed lines,
    unmapped UI files), or None when git has no base to diff against."""
    base, note = diff_gate.diff_base()
    if base is None:
        print(f"==> diff guards: {note}")
        return None
    print(f"==> diff guards: {note}")
    names, lines = diff_gate.git_changes(base)
    dirty = subprocess.run(
        ["git", "status", "--porcelain"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
        cwd=diff_gate.ROOT,
    ).stdout
    if problem := diff_gate.empty_diff_problem(names, lines, dirty):
        print(f"==> diff guards: {problem}")
        return None
    if not names and not lines:
        print("==> diff guards: NOTHING TO COMPARE: no file differs from the base, so no browser "
              "file was selected and no line was measured")
    browser, unmapped = diff_gate.select_browser_tests(names, diff_gate.load_map())
    print(f"==> diff base {base[:10]}: {len(names)} changed file(s), "
          f"{len(browser)} browser test file(s) selected")
    return browser, lines, unmapped


def _report_unmapped(unmapped: list[str]) -> None:
    print("Not ready to push: these changed UI files map to no browser test file. Add them to "
          "tests/browser_map.toml:")
    for path in unmapped:
        print(f"  - {path}")


def _diff_coverage_gate(cov_json: Path, lines: dict[str, set[int]]) -> bool:
    cov = json.loads(cov_json.read_text(encoding="utf-8"))
    notes: list[str] = []
    pct, total, covered, uncovered = diff_gate.diff_coverage(lines, cov, notes=notes)
    for note in notes:
        print(f"==> diff coverage note: {note}")
    if pct is None:
        print("Diff coverage: no Python lines changed under kestrel/ (nothing to measure)")
        return True
    ok = pct >= diff_gate.DIFF_COVERAGE_MIN
    print(f"==> diff coverage: {covered}/{total} changed lines executed ({pct:.1f}%), "
          f"minimum {diff_gate.DIFF_COVERAGE_MIN:.0f}% {'ok' if ok else 'FAILED'}")
    if not ok:
        print("Changed lines no test executed:")
        for path, nums in uncovered.items():
            print(f"  {path}: {', '.join(map(str, nums))}")
    return ok


SKIP_REPORTS = diff_gate.ROOT / ".gate"  # the full gate's reports, kept for the command below


def _skips_allowed(junit: Path) -> bool:
    """Every test this stage skipped is in tests/allowed_skips.txt for this system, with the same
    reason (#328, D-GATE-37701). A report that cannot be read fails: nothing was checked."""
    try:
        new, _old = allowed_skips.difference([junit])
    except (OSError, ValueError, SyntaxError) as exc:  # a broken report is a SyntaxError
        print(f"Not ready to push: the skipped tests could not be checked ({exc}).")
        return False
    if not new:
        return True
    print(f"{len(new)} skipped test(s) that tests/allowed_skips.txt does not list for "
          f"{sys.platform}:")
    for test, reason in sorted(new):
        print(f"  {test} | {reason}")
    if sys.platform not in {system for system, _test, _reason in allowed_skips.read_list()}:
        print(f"The list has no lines for {sys.platform} yet, because no full gate has finished "
              'there since the list was made. The steps are under "Tests the full gate may '
              'skip" in docs/DEVELOPERS.md.')
    print("Not ready to push: make them run here, or, if they cannot, list them: "
          f"python scripts/allowed_skips.py --write {junit}")
    return False


def _browser_evidence_gate(junit: Path, files: list[str]) -> bool:
    """Every selected browser file must have at least one PASSED test (D-TEST-7). Reads the junit
    XML of the live browser run; an unreadable report is a failure, never a pass."""
    try:
        problems = diff_gate.browser_evidence(junit.read_text(encoding="utf-8"), files)
    except OSError as exc:
        print(f"Not ready to push: the browser test report could not be read ({exc}).")
        return False
    except SyntaxError as exc:
        print(f"Not ready to push: the browser test report is not valid XML ({exc}).")
        return False
    for path, problem in sorted(problems.items()):
        print(f"Not ready to push: {path}: {problem}. {_evidence_hint(problem)}")
    return not problems


# An opt-in variable a skip reason asks for, other than the one every browser stage sets.
_OPT_IN = re.compile(r"\b(KESTREL_(?!LIVE_BROWSER\b)[A-Z0-9_]+=1)\b")


def _evidence_hint(problem: str) -> str:
    """What to do about a browser file with no passed test (D-CI-627). A skip reason that names
    an opt-in variable (the soak tier's KESTREL_LAYOUT_CRAWL=1) is the real cause, so the hint
    names that variable instead of asking for a browser that is already installed."""
    if match := _OPT_IN.search(problem):
        return (f"Its tests skip because the file needs the opt-in variable {match.group(1)}, "
                "which the gate does not set; a soak-tier file belongs in [soak] in "
                "tests/browser_map.toml and runs with scripts/soak.py, not in the gate.")
    return "Install Edge or Chromium, or set KESTREL_BROWSER_PATH, and re-run."


def _coverage_step(
    py: str, cov_env: dict[str, str], scratch: Path, lines: dict[str, set[int]]
) -> bool:
    """Write the JSON report from the combined coverage data and apply the diff threshold."""
    cov_json = scratch / "coverage.json"
    report = subprocess.run(
        [py, "-m", "coverage", "json", "-q", "-o", str(cov_json)],
        env={**os.environ, **cov_env}, check=False, cwd=diff_gate.ROOT,
    )
    if report.returncode != 0 or not cov_json.is_file():
        print("Not ready to push: no coverage data was written.")
        return False
    if not _diff_coverage_gate(cov_json, lines):
        print("Not ready to push: add tests that run the changed lines above.")
        return False
    return True


def _static_gates() -> bool:
    """The D-TEST-8 checks on this branch's changes (all tiers). Prints every problem, not only
    the first, so one run shows the whole list."""
    base, note = diff_gate.diff_base()
    if base is None:
        print(f"Not ready to push: the static checks cannot run, {note}. Run "
              "`git fetch origin main`.")
        return False
    print("==> static checks (pyright on changed files, changed-line lint, test floor, "
          "protected paths, test quality)", flush=True)
    names, lines = diff_gate.git_changes(base)
    problems: list[str] = []
    warnings: list[str] = []
    try:
        problems += static_checks.type_check_changed(names)
        problems += static_checks.lint_changed(lines)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        problems.append(f"RULE static checks: could not run ({exc}). Fix: "
                        "`uv sync --extra dev`, then re-run.")
    more_problems, more_warnings = test_floor.run_static(base, lines, names)
    problems += more_problems
    problems += error_code_base.problems(base)  # codes stay permanent across branches (D-ERR-6)
    warnings += more_warnings
    for line in [*warnings, *problems]:
        print(line)
    if problems:
        print(f"Not ready to push: {len(problems)} static check problem(s) above. Each names the "
              "rule and the fix.")
    return not problems


# The debt manifest, set by this run's red-first stage while inherited debt is in range: the full
# gate then ends with its debt line, never the pass line (D-GATE-1001).
_DEBT_RUN: list = []


def _red_first_gate() -> bool:
    base, note = diff_gate.diff_base()
    if base is None:
        print(f"Not ready to push: the red-first proof cannot run, {note}. Run "
              "`git fetch origin main`.")
        return False
    # Inherited debt (D-GATE-1001): history first, before anything runs.
    manifest = test_floor.debt_manifest()
    history = test_floor.debt_history_problems(diff_gate.ROOT, manifest)
    if history:
        for line in history:
            print(line)
        print(f"Not ready to push: {len(history)} inherited debt problem(s) above.")
        return False
    print("==> red-first proof for fix: commits (D-TEST-6)", flush=True)
    # Signed records (D-GATE-997): a verified ok record stands for a run; the rest run here.
    result = test_floor.red_first_run(base, records=test_floor.gate_records(diff_gate.ROOT))
    _write_red_first_record(result)
    _DEBT_RUN[:] = [] if result.debt is None else [manifest]
    for line in [*result.warnings, *result.problems]:
        print(line)
    print(f"    red-first: {len(result.checked)} checked, {len(result.unchecked)} not checked "
          f"({len(result.waived)} waived), {result.elapsed_s:.0f}s of a {result.budget_s:.0f}s "
          f"budget on {result.workers} worker(s); records: {result.records['verified']} "
          f"verified, {result.records['recomputed']} run, {result.records['refused']} refused",
          flush=True)
    if result.problems:
        print(f"Not ready to push: {len(result.problems)} red-first problem(s): commits "
              "without a failing test, or not checked and not waived.")
    return not result.problems


def _write_red_first_record(result: test_floor.RedFirstResult) -> None:
    """The commits the stage checked and did not check, for gate.py to copy into full.json
    (#280, D-GATE-960). A record that cannot be written never changes the verdict."""
    head = test_floor._git("rev-parse", "HEAD", cwd=diff_gate.ROOT).stdout.strip()
    record = {
        **result.record(head),
        "written": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        # gate.py's id for this run: how it tells this record from a stale one (D-GATE-960).
        "run_id": os.environ.get("KESTREL_GATE_RUN_ID", ""),
    }
    try:
        RED_FIRST_RECORD.parent.mkdir(parents=True, exist_ok=True)
        RED_FIRST_RECORD.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"    note: the red-first record was not written ({exc})")


def _export_lint(py: str) -> bool:
    """Export the working tree the way the public sync does and lint the result (D-CI-27), so a
    pattern that only breaks after the private-to-public rewrites (ledger row 9) fails here, not
    in the public gate. Public-only files come from the public repo verbatim and are skipped.
    The public tree has no publicize.py: it is the export, which the ruff step already linted."""
    if not (diff_gate.ROOT / "scripts" / "publicize.py").is_file():
        print("==> export lint: this tree is the public export; the ruff step above linted it")
        return True
    print("==> export lint (publicize the working tree, then ruff on the export)", flush=True)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="kestrel-export-") as scratch:
        out = Path(scratch) / "export"
        proc = subprocess.run(
            [py, str(diff_gate.ROOT / "scripts" / "publicize.py"), str(diff_gate.ROOT), str(out),
             "--private-repo", str(diff_gate.ROOT), "--lint-only"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            cwd=diff_gate.ROOT,
        )
        if proc.returncode != 0:
            print((proc.stdout + proc.stderr).strip())
            print("Not ready to push: the public export failed; add a sanitizer rule in "
                  "scripts/publicize.py, never edit the public tree.")
            return False
        lint = subprocess.run(
            [py, "-m", "ruff", "check", "--no-cache", str(out)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, cwd=diff_gate.ROOT,
        )
        if lint.returncode != 0:
            print(lint.stdout.replace(str(out) + os.sep, "").strip())
            print("Not ready to push: lint fails on the public export (the rewrites above change "
                  "these lines); fix the private source or the rewrite rule.")
            return False
    print(f"    ok ({time.monotonic() - started:.0f}s)", flush=True)
    return _ship_preflight(py)


# scripts/ship.py PREFLIGHT_LINE: the gate runs the offline preflight (no public clone)
SHIP_PREFLIGHT_LINE = "Ship preflight passed (offline: public clone checks and CodeQL not run)."


def _ship_preflight(py: str) -> bool:
    """Run the private ship's export-side checks on a scratch export of HEAD (D-GATE-980), so a
    head the ship would refuse fails in the first stage, not after the full gate. It pushes and
    syncs nothing. Passes only on exit 0 with the exact last line. The public tree has no
    scripts/ship.py and steps aside."""
    ship = diff_gate.ROOT / "scripts" / "ship.py"
    if not ship.is_file():
        return True
    print("==> ship preflight (the ship's export checks on HEAD; nothing synced or pushed)",
          flush=True)
    started = time.monotonic()
    proc = subprocess.run(
        [py, "-B", str(ship), "--preflight"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, cwd=diff_gate.ROOT,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},  # no __pycache__ in the checkout
    )
    lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
    last = lines[-1].strip() if lines else ""
    if proc.returncode != 0 or last != SHIP_PREFLIGHT_LINE:
        print("\n".join(lines[-20:]))
        print("Not ready to push: the ship preflight failed; the real ship would refuse this "
              "head (fix the private source or a scripts/publicize.py rule).")
        return False
    print(f"    ok ({time.monotonic() - started:.0f}s)", flush=True)
    return True


def _stress_gate(py: str, alone: bool = False) -> bool:
    """The stress run over the tests this branch affects (D-CI-26, scripts/stress.py). Run alone
    (`--stress`), KESTREL_DIFF_BASE may name a nearer base, so a child or a merge stresses what it
    changed and not everything since main (D-PROC-15). Inside the full gate the base is main."""
    override = base_override(alone)
    base, note = diff_gate.diff_base(override) if override else diff_gate.diff_base()
    if base is None:
        print(f"Not ready to push: the stress run needs a git base ({note}).")
        return False
    if override:
        print(f"==> stress: {note}", flush=True)
    names, _lines = diff_gate.git_changes(base)
    texts = stress.read_test_texts(diff_gate.ROOT)
    files = stress.affected_test_files(names, texts, stress.read_texts("kestrel", diff_gate.ROOT),
                                       diff_gate.file_set_changes(base))  # D-GATE-2081
    if not alone:  # the full gate only; --stress alone, merges included, runs what it did
        left_out = _tooling_left_out(base)
        files = [f for f in files if f not in left_out]
    runs = stress.plan(files, stress.clock_seeding(files, texts),
                       now=datetime.now(UTC))
    if not runs:
        print("==> stress run: no affected test files")
        return True
    print(f"==> stress run: {len(files)} affected test file(s); budget "
          f"{stress.BUDGET_S // 60} min for repeats", flush=True)
    started = time.monotonic()
    longest_s = 0.0  # the longest run over every affected file so far (D-CI-591)
    orders = 0
    failures: list[tuple[str, str]] = []
    for run in runs:
        if run.repeat and not stress.budget_allows(time.monotonic() - started, longest_s):
            print(f"==> stress: {orders} of {stress.REPEATS} random orders ran; the longest full "
                  f"run took {longest_s:.0f}s, so another would pass the "
                  f"{stress.BUDGET_S // 60} min budget (D-CI-29)", flush=True)
            break
        print(f"==> stress: {run.label}", flush=True)
        run_started = time.monotonic()
        if run.hold_port:
            with stress.PortHolder() as held:
                if held.already_taken:
                    print(f"    port {held.port} is already in use (held by another process)")
                ok, _skips = _run_pytest(stress.pytest_args(py, run), extra_env=run.env)
        else:
            ok, _skips = _run_pytest(stress.pytest_args(py, run), extra_env=run.env)
        replay = None
        if not ok:
            # Keep going: every condition runs, so one gate finds every failure (D-CI-34).
            env = " ".join(f"{k}={v}" for k, v in run.env.items())
            replay = f"{env} {' '.join(stress.pytest_args('python', run))}".strip()
            failures.append((run.label, replay))
        elif not LAST_RUN["passed"]:
            # Exit code 0 with no test passed is a condition that tested nothing (D-CI-39).
            failures.append((f"{run.label} (ran no test that passed)",
                             " ".join(stress.pytest_args("python", run))))
        if "random order" in run.label:
            orders += 1
        if run.files == files:
            # Not the first order alone: one that failed in seconds (a collection error) would
            # make a full repeat look cheap and run every repeat past the budget (D-CI-591).
            longest_s = max(longest_s, time.monotonic() - run_started)
    if failures:
        print(f"==> stress: {len(failures)} of the conditions that ran failed; every one is "
              "listed here with its own Replay line", flush=True)
        for label, replay in failures:
            print(f"  FAILED: {label}\n  Replay: {replay}")
        names = "; ".join(label for label, _ in failures)
        print(f"Not ready to push: the stress run failed ({len(failures)} condition(s): {names}). "
              "A test that passes alone but fails here is order-, port- or clock-dependent; "
              "fix its cause.")
        return False
    print(f"    stress run ok ({time.monotonic() - started:.0f}s, {orders} random order(s))",
          flush=True)
    return True


def _tooling_left_out(base: str | None = None) -> list[str]:
    """The script-test files this change cannot affect, printed so the gate's log says what did
    not run. Without a base every test runs."""
    base = base or diff_gate.diff_base()[0]
    changed = diff_gate.every_changed_path(base) if base else None
    left = diff_gate.tooling_left_out(changed)
    if left:
        print(f"==> {len(left)} script test file(s) not run: only app code and app tests changed "
              f"(issue 245; list in {diff_gate.TOOLING_LIST}; base_health runs them)",
              flush=True)
    return left


def base_override(alone: bool, environ: dict[str, str] | None = None) -> str | None:
    """KESTREL_DIFF_BASE for the stress tier run alone; None, with a printed note when the
    variable is set, for every other tier (they always compare with main)."""
    value = (os.environ if environ is None else environ).get(diff_gate.BASE_ENV, "").strip()
    if not value:
        return None
    if not alone:
        print(f"==> {diff_gate.BASE_ENV}={value} is ignored by this tier; it compares with main "
              "(only --stress honors it)", flush=True)
        return None
    return value


# ---- fail-fast (D-CI-610 to D-CI-616) ----------------------------------------------------------


def keep_going(args: argparse.Namespace, environ: dict[str, str] | None = None) -> bool:
    """--keep-going or KESTREL_KEEP_GOING=1: the old order and commands, every test stage run to
    its end (D-CI-614, D-CI-616)."""
    value = (os.environ if environ is None else environ).get(KEEP_GOING_ENV, "").strip()
    return bool(args.keep_going) or value == "1"


def _with_failfast(cmd: list[str], first: Path) -> list[str]:
    """The command with the fail-fast plugin and its file added after `-p no:cacheprovider`;
    nothing else changes (the invariant test strips exactly these three items, D-CI-610)."""
    at = cmd.index("no:cacheprovider") + 1
    return [*cmd[:at], *FAILFAST_PLUGIN, FAILFAST_OPTION, str(first), *cmd[at:]]


def _read_first_failure(first: Path) -> str | None:
    """The node ID in a stage's first-failure file; "" when the file exists but cannot be read
    (it still fails the stage); None when there is no file."""
    if not first.exists():
        return None
    try:
        return first.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _failfast_stage(
    stage: str, cmd: list[str], *, extra_env: dict[str, str] | None, fail_fast: bool,
) -> tuple[bool, list[tuple[int, str, str]], str | None]:
    """Run one pytest stage; return (passed, skips, first failure).

    With fail-fast the stage gets a fresh empty folder and a file path inside it that does not
    exist yet, so no earlier stage or gate can leave a file behind (D-CI-611). A stage passes only
    when pytest exits 0 AND that file does not exist (G5): a test held back by the plugin can never
    turn into a pass."""
    if not fail_fast:
        ok, skips = _run_pytest(cmd, extra_env=extra_env)
        return ok, skips, None
    folder = Path(tempfile.mkdtemp(prefix="kestrel-failfast-"))
    first = folder / "first-failure"
    try:
        ok, skips = _run_pytest(_with_failfast(cmd, first), extra_env=extra_env)
        failed = _read_first_failure(first)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if failed is not None:
        ok = False
        print(f"FIRST FAILURE in stage {stage}: {failed or '(the failure file was unreadable)'}",
              flush=True)
        if failed:
            write_record(FAILFAST_RECORD, [failed], stage)
    return ok, skips, failed


def _head_sha() -> str:
    proc = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=False, cwd=diff_gate.ROOT)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def write_record(path: Path, failed: list[str], stage: str) -> None:
    """Write the record atomically: a uniquely named temporary file beside it, then os.replace,
    so a crash leaves the old record or the new one, and two gates never share a temporary name.
    Any OSError is one printed note: the record never changes a gate's result (D-CI-612)."""
    data = {"version": RECORD_VERSION, "sha": _head_sha(), "failed": failed, "stage": stage}
    tmp = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="failfast-", suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)
    except OSError as exc:
        print(f"==> fail-fast record not written ({exc}); the gate's result is unchanged",
              flush=True)
        if tmp:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass  # a scanner holding it; the next gate writes a new name


def safe_test_id(value: object, root: Path) -> bool:
    """A node ID the record may replay (G6): a string of at most RECORD_MAX_ID_CHARS characters
    (fifty fit on a Windows command line) with no control character, written as
    `tests/...` (so it can never be read as a pytest option), naming a `test_*.py` file that,
    once resolved, lies inside root/tests (so `tests/../x` cannot leave it) and exists."""
    if not isinstance(value, str) or "::" not in value or len(value) > RECORD_MAX_ID_CHARS:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    file_part = value.split("::", 1)[0]
    parts = PurePosixPath(file_part).parts
    if parts[:1] != ("tests",):
        return False
    if not (parts[-1].startswith("test_") and parts[-1].endswith(".py")):
        return False
    target = (root / file_part).resolve()
    if not target.is_relative_to((root / "tests").resolve()):
        return False
    return target.is_file()


def read_record(path: Path, root: Path) -> tuple[list[str], str]:
    """(IDs to replay, a note). A missing, empty, corrupt or wrong-shaped record gives no IDs and
    never an error: S5 steps aside and S7 runs everything (fail closed, D-CI-612)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], "no record of an earlier failure"
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"the record could not be read ({exc.__class__.__name__})"
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return [], "the record is not valid JSON"
    if not isinstance(data, dict) or data.get("version") != RECORD_VERSION \
            or not isinstance(data.get("failed"), list):
        return [], "the record has an unknown shape"
    ids: list[str] = []
    for item in data["failed"]:
        if safe_test_id(item, root) and item not in ids:
            ids.append(item)
        if len(ids) == RECORD_MAX_IDS:
            break
    sha = data.get("sha") if isinstance(data.get("sha"), str) else ""
    head = _head_sha()
    note = f"from commit {sha[:7]}, a hint only" if sha and sha != head else "from this commit"
    return ids, note


def is_browser_test(name: str) -> bool:
    path = PurePosixPath(name)
    return path.parts[:1] == ("tests",) and path.name.startswith("test_") \
        and path.name.endswith("_browser.py")


def _changed_selection() -> tuple[list[str], list[str]]:
    """(S4's test files, changed browser test files). S4 takes what the stress run takes
    (stress.affected_test_files: changed test files, the files that name a changed module, helper
    users); a changed `*_browser.py` file joins the browser files run live (D-CI-615)."""
    base, _note = diff_gate.diff_base()
    if base is None:
        return [], []
    names, _lines = diff_gate.git_changes(base)
    texts = stress.read_test_texts(diff_gate.ROOT)
    tests = stress.affected_test_files(names, texts, stress.read_texts("kestrel", diff_gate.ROOT))
    tests = [t for t in tests if (diff_gate.ROOT / t).is_file()]
    changed = sorted(n for n in names if is_browser_test(n) and (diff_gate.ROOT / n).is_file())
    soak = set(diff_gate.load_map().soak)
    live = [n for n in changed if PurePosixPath(n).name not in soak]
    _report_soak_not_run([n for n in changed if PurePosixPath(n).name in soak])
    return tests, live


def _report_soak_not_run(files: list[str]) -> None:
    """A changed soak-tier browser file is never run live by the gate (D-CI-627): its tests skip
    without their own opt-in variable, and D-UI-937 keeps the crawl soak only. Say so by name,
    with the command that does run it, so the change is not mistaken for gated."""
    for path in files:
        print(f"==> changed browser test file NOT RUN in the gate (soak tier only, D-UI-937): "
              f"{path}. Run it with KESTREL_LAYOUT_CRAWL=1 KESTREL_LIVE_BROWSER=1 "
              f"uv run --extra dev pytest {path}, or scripts/soak.py --only crawl", flush=True)


def _junit_path(args: argparse.Namespace, key: str, fallback: Path | None) -> Path | None:
    """Where a stage writes its junit report: --junit-dir/<key>.xml when given (the acceptance
    comparison reads one per stage), else the fallback."""
    if getattr(args, "junit_dir", None):
        folder = Path(args.junit_dir)
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{key}.xml"
    return fallback


def _required_stages(browser: list[str], fail_fast: bool) -> list[str]:
    """The stages a full gate must have run before its pass line, worked out apart from the list
    that runs them (G4): the whole suite, stress, the browser files when any are selected, diff
    coverage and red-first. A stage dropped from the run list cannot reach "Ready to push."."""
    required = ["S7 suite", "S8 stress"]
    if browser:
        early = fail_fast and len(browser) <= EARLY_BROWSER_MAX
        required.append("S6 browser" if early else "S9 browser")
    return [*required, "S10 coverage", "S11 red-first"]


PASS_LINES = {
    "full": "Ready to push.",
    "quick": "Quick checks passed; run the full check before pushing.",
    "fast": "Fast checks passed; run the full check before pushing.",
    "stress": "Stress checks passed; run the full check before pushing.",
}


class _LastLine:
    """Pass stdout through unchanged while remembering the last non-empty line written.

    With `closing`, output from the first line it accepts is held until release(), which writes
    the stage times before it, so the gate's closing lines stay its last lines (D-GATE-3341)."""

    def __init__(self, inner, closing: Callable[[str], bool] | None = None) -> None:
        self.inner = inner
        self.last = ""
        self.not_ready = ""
        self._partial = ""
        self.closing = closing
        self.held: list[str] | None = None

    def write(self, text: str) -> int:
        start = self._partial
        self._partial += text
        *lines, self._partial = self._partial.split("\n")
        for line in lines:
            if line.strip():
                self.last = line.strip()
                if line.startswith("Not ready to push") and not self.not_ready:
                    self.not_ready = line.strip()
        if self.held is not None:
            self.held.append(text)
            return len(text)
        if self.closing is not None:
            offset = 0
            for at, segment in enumerate(text.split("\n")):
                # Only a line that begins in this write: its start is not out yet.
                if (at or not start) and segment.strip() and self.closing(segment.strip()):
                    self.inner.write(text[:offset])
                    self.held = [text[offset:]]
                    return len(text)
                offset += len(segment) + 1
        return self.inner.write(text)

    def release(self, report: str) -> None:
        """Write the report, then everything held, in order."""
        held, self.held = self.held, None
        lead = "\n" if report and held is None and self._partial else ""
        self.inner.write(lead + report + "".join(held or []))
        self.inner.flush()

    def flush(self) -> None:
        self.inner.flush()

    def final_line(self) -> str:
        return self._partial.strip() or self.last

    def __getattr__(self, name: str):
        return getattr(self.inner, name)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--quick", action="store_true",
                        help="lint, the packaging guards, the static checks and the record "
                             "tests every merge runs")
    parser.add_argument("--fast", action="store_true",
                        help="quick plus the whole suite, without coverage or the browser stage")
    parser.add_argument("--stress", action="store_true",
                        help="only the stress run over the tests this branch affects (the full "
                             "gate runs it too)")
    parser.add_argument("--workers", type=worker_count,
                        default=os.environ.get("KESTREL_TEST_WORKERS", "auto"), metavar="N",
                        help="workers (default: KESTREL_TEST_WORKERS or half the CPUs, "
                             "capped at 8, minimum 1); 0 runs serially")
    parser.add_argument("--browser-workers", type=browser_worker_count,
                        default=os.environ.get("KESTREL_BROWSER_WORKERS", "auto"), metavar="N",
                        help="workers for the live browser stage (default: one per CPU, at most "
                             f"{BROWSER_WORKER_CAP}; each test is CPU bound, and more workers "
                             "than CPUs push slow pages past the 30 s waits)")
    parser.add_argument("--junitxml", metavar="PATH", help="write test outcomes for comparison")
    parser.add_argument("--junit-dir", metavar="DIR",
                        help="write one junit report per test stage into DIR (the fail-fast "
                             "acceptance comparison, D-CI-610)")
    parser.add_argument("--keep-going", action="store_true",
                        help="the old order: every test stage runs to its end and lists every "
                             f"failure (also {KEEP_GOING_ENV}=1; D-CI-614)")
    parser.add_argument("--verify-full", action="store_true",
                        help="only say whether the full gate may start; runs nothing")
    return parser


def _never_fail_on_a_character() -> None:
    """A character the output encoding cannot hold is escaped, never fatal. On Windows stdout
    redirected to a file is cp1252, and one U+FFFD in a test's output crashed the gate."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def main(argv: list[str] | None = None) -> int:
    """Run the gate. The exit code always matches the words: 0 only when no "Not ready" line was
    printed and the last line is this tier's pass line (INSTRUCTIONS.md section 6), so
    `check.py && git push` is safe."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if sum((args.quick, args.fast, args.stress)) > 1:
        parser.error("choose one of --quick, --fast or --stress")
    tier = ("quick" if args.quick else "fast" if args.fast
            else "stress" if args.stress else "full")
    _never_fail_on_a_character()
    real = sys.stdout
    tee = _LastLine(real, _closing_line)
    sys.stdout = tee
    STAGE_TIMES.clear()
    started = time.monotonic()
    try:
        code = _gate(args)
    finally:
        sys.stdout = real
        try:  # reporting only: a failure here never changes the gate's result (D-GATE-3341)
            report = stage_report(time.monotonic() - started)
        except Exception:  # noqa: BLE001
            report = ""
        tee.release(report)
    last = tee.final_line()
    if code != 0:
        return code
    if tee.not_ready:
        print("Not ready to push: a stage printed a failure but the gate went on "
              f"({tee.not_ready!r}).")
        return 1
    if tier == "full" and _DEBT_RUN and last == _DEBT_RUN[0].DEBT_LINE:
        return 1  # every stage passed, and it is still not a pass: the words and the code agree
    if last != PASS_LINES[tier]:
        print(f"Not ready to push: the gate stopped without its pass line (last line: {last!r}).")
        return 1
    return code


def _known_facts_line() -> str | None:
    """How the known-facts register divides (enforced, debt, practice), from the pre-flight
    tool beside this file. None where that tool is absent: it is not part of every copy of this
    tree. A register that cannot be read is said, never skipped silently."""
    tool = Path(__file__).resolve().parent / "preflight.py"
    if not tool.is_file():
        return None
    import preflight  # noqa: PLC0415  (same folder; present only beside the register)

    try:
        return preflight.count_line()
    except (OSError, ValueError) as exc:
        return f"Known facts: the register could not be read ({exc})"


def _gate(args: argparse.Namespace) -> int:
    py = sys.executable
    _DEBT_RUN.clear()
    if args.stress:  # the export lint and ship preflight run in every tier (D-GATE-980)
        # The stress tier runs no static stage, so the history check is here (D-GATE-1001).
        history = test_floor.debt_history_problems(diff_gate.ROOT)
        if history:
            for line in history:
                print(line)
            print(f"Not ready to push: {len(history)} inherited debt problem(s) above.")
            return 1
        if (not _timed("export lint and ship preflight", lambda: _export_lint(py))
                or not _timed("stress", lambda: _stress_gate(py, True))):
            return 1
        print(PASS_LINES["stress"])
        return 0
    base_override(False)  # says so when the variable is set and this tier ignores it
    plan = _plan_diff_guards()
    if plan is not None and plan[2]:
        _report_unmapped(plan[2])
        return 1
    if plan is None:
        print("Not ready to push: the diff guards (static checks, red-first proof, browser files "
              "for touched pages, diff coverage) need a git base to compare with and something "
              "to compare; run `git fetch origin main` (or create main) and run this again. "
              "No tier passes without them (D-CI-37).")
        return 1
    if args.quick:
        facts = _known_facts_line()
        if facts:
            print(f"==> {facts}", flush=True)
    steps = [("ruff", [py, "-m", "ruff", "check", "."])]
    try:
        tests = [*QUICK_TESTS, *record_tests()] if args.quick else []
    except RecordTestsMissing as exc:
        print(f"Not ready to push: {exc} (D-GATE-1026).")
        return 1
    for label, cmd in steps:
        if not _timed(label, lambda: _run(label, cmd)):  # noqa: B023  (called at once)
            print("Not ready to push: fix the failure above first.")
            return 1
    if not _timed("static checks", _static_gates):
        return 1
    if not _timed("export lint and ship preflight", lambda: _export_lint(py)):
        return 1
    fail_fast = not keep_going(args)
    if not fail_fast:
        print("==> keep-going: the old order; every test stage runs to its end (D-CI-614)",
              flush=True)
    pytest_args = [py, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
                   "-n", str(args.workers), "--dist", "worksteal", "--max-worker-restart", "0"]
    light = args.quick or args.fast  # no coverage, no browser stage
    junit_main = args.junitxml or _junit_path(
        args, "s7-suite", None if light else SKIP_REPORTS / "s7-suite.xml")
    if junit_main:
        pytest_args.extend(["--junitxml", str(junit_main)])
    scratch = tempfile.TemporaryDirectory(prefix="kestrel-cov-")
    cov_env = {"COVERAGE_FILE": str(Path(scratch.name) / ".coverage")}
    if light:
        label = "quick tests" if args.quick else "S7 suite"
        ok, skips, _first = _timed(label, lambda: _failfast_stage(
            "S7 suite", [*pytest_args, *tests], extra_env=None, fail_fast=fail_fast))
        _report_skips(skips)
        if not ok:
            print("Not ready to push: fix the failure above first.")
            return 1
        if plan[0]:
            print("Browser files the full gate would run for this branch: " + " ".join(plan[0]))
        if args.fast:
            print("Fast checks passed; run the full check before pushing.")
        else:
            print("Quick checks passed; run the full check before pushing.")
        return 0
    stages, browser = _full_stages(py, args, plan, pytest_args, cov_env, Path(scratch.name),
                                   fail_fast)
    if not _run_stages(stages, _required_stages(browser, fail_fast)):
        return 1
    dirty = subprocess.run(
        ["git", "status", "--porcelain"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
        cwd=diff_gate.ROOT,
    ).stdout.strip()
    if dirty:
        print("Checked the working tree, which has uncommitted changes; they are NOT in the push:")
        print(dirty)
    if FAILFAST_RECORD.exists():
        write_record(FAILFAST_RECORD, [], "ready")  # cleared only by a whole passing gate
    if _DEBT_RUN:
        if sys.platform != _DEBT_RUN[0].PLATFORM:
            print("Not ready to push: the inherited debt list is checked only on macOS.")
            return 1
        print(_DEBT_RUN[0].DEBT_LINE)
        return 0
    print("Ready to push.")
    return 0


Stage = tuple[str, Callable[[], bool]]


def _run_stages(stages: list[Stage], required: list[str]) -> bool:
    """Run the stages in order and stop at the first that fails (its own "Not ready" line is
    the last line). The gate passes only when every required stage ran (G4)."""
    ran: list[str] = []
    for name, run in stages:
        if not _timed(name, run):
            return False
        ran.append(name)
    missing = [name for name in required if name not in ran]
    if missing:
        print(f"Not ready to push: the gate skipped required stage(s) {', '.join(missing)}; "
              "it cannot pass without them (D-CI-610).")
        return False
    return True


def _full_stages(
    py: str, args: argparse.Namespace, plan: tuple[list[str], dict[str, set[int]], list[str]],
    pytest_args: list[str], cov_env: dict[str, str], scratch: Path, fail_fast: bool,
) -> tuple[list[Stage], list[str]]:
    """The full gate's stages after the static checks, in order, and the browser files it runs.

    Fail-fast (D-CI-610): S4 changed-file tests, S5 the last gate's failures, S6 up to
    EARLY_BROWSER_MAX browser files, S7 the whole suite, S8 stress, S9 more browser files, S10
    diff coverage, S11 red-first. S7 is the old suite command plus the plugin and --cov-append
    (so S6's coverage is kept); S4 to S6 only repeat tests S7 runs. Keep-going (D-CI-614): the
    old order and the old commands exactly: S7, S8, S9 with the mapped files, S10, S11."""
    browser_files, changed_lines, _unmapped = plan
    changed_tests, changed_browser = _changed_selection() if fail_fast else ([], [])
    browser = [*browser_files, *(f for f in changed_browser if f not in browser_files)]
    if changed_browser:
        print("==> changed browser test file(s), run live (D-CI-615): "
              + " ".join(changed_browser), flush=True)
    stages: list[Stage] = []
    if fail_fast:
        if len(changed_tests) > CHANGED_TESTS_MAX:
            print(f"==> S4 changed-file tests: {len(changed_tests)} files would nearly repeat "
                  "the suite; S7 runs them all, fail-fast (D-CI-610)", flush=True)
        elif changed_tests:
            stages.append(("S4 changed", lambda: _changed_tests_stage(py, args, changed_tests)))
        stages.append(("S5 last failures", lambda: _last_failures_stage(py, args, browser)))
        if browser and len(browser) <= EARLY_BROWSER_MAX:
            stages.append(("S6 browser", lambda: _browser_stage(
                py, args, browser, cov_env, "S6 browser", fail_fast)))
    cov_args = ["--cov=kestrel", "--cov-append", "--cov-report="] if fail_fast \
        else ["--cov=kestrel", "--cov-report="]
    def suite() -> bool:
        ignored = [f"--ignore={f}" for f in _tooling_left_out()]
        # Before the coverage flags: shadow_trial finds this run by how its command ends.
        suite_cmd = [*pytest_args, *ignored, *cov_args]
        ok, skips, _first = _failfast_stage("S7 suite", suite_cmd,
                                            extra_env={**FULL_GATE_ENV,
                                                       **_coverage_run_env(cov_env)},
                                            fail_fast=fail_fast)
        _report_skips(skips)
        if not ok:
            print("Not ready to push: fix the failure above first.")
            return False
        return _skips_allowed(diff_gate.ROOT / suite_cmd[suite_cmd.index("--junitxml") + 1])

    stages.append(("S7 suite", suite))
    stages.append(("S8 stress", lambda: _stress_gate(py)))
    if browser and (not fail_fast or len(browser) > EARLY_BROWSER_MAX):
        stages.append(("S9 browser", lambda: _browser_stage(
            py, args, browser, cov_env, "S9 browser", fail_fast)))
    stages.append(("S10 coverage", lambda: _coverage_step(py, cov_env, scratch, changed_lines)))
    stages.append(("S11 red-first", _red_first_gate))
    return stages, browser


def _changed_tests_stage(py: str, args: argparse.Namespace, files: list[str]) -> bool:
    """S4: the test files this change selects, first, under the full gate's environment and
    without coverage (S7 measures it). A run that collected nothing (exit 5) is a note."""
    print(f"==> S4 changed-file tests: {len(files)} file(s) this change selects, run first "
          "(D-CI-610)", flush=True)
    cmd = [py, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
           "-n", str(min(args.workers, stress.WORKERS)), "--dist", "load",
           "--max-worker-restart", "0"]
    junit = _junit_path(args, "s4-changed", None)
    if junit:
        cmd.extend(["--junitxml", str(junit)])
    ok, _skips, first = _failfast_stage("S4 changed", [*cmd, *files],
                                        extra_env=dict(FULL_GATE_ENV), fail_fast=True)
    if ok:
        return True
    if first is None and LAST_RUN["exit"] == 5:
        print("==> S4 note: the selected files hold no test to run; S7 runs every test")
        return True
    print("Not ready to push: a test this change selects failed (stage S4); fix it first.")
    return False


def _last_failures_stage(py: str, args: argparse.Namespace, browser: list[str]) -> bool:
    """S5: replay the last gate's recorded first failure, alone, before anything slow. Only IDs
    this gate runs anyway: a non-browser test, or a browser test whose file is in this run's
    browser selection (run live). It fails the gate only on a real failure (exit 1 or a
    first-failure file); any other result is a note that never starts with "Not ready to push"
    (G8), because S6, S7 and S9 run every test anyway (D-CI-612)."""
    ids, note = read_record(FAILFAST_RECORD, diff_gate.ROOT)
    plain = [i for i in ids if not is_browser_test(i.split("::", 1)[0])]
    live = [i for i in ids if i.split("::", 1)[0] in browser and i not in plain]
    if not plain and not live:
        print(f"==> S5 last run's failures: nothing to replay ({note})", flush=True)
        return True
    print(f"==> S5 last run's failures: {len(plain) + len(live)} test(s), {note} (D-CI-612)",
          flush=True)
    groups = (("s5-last", plain, dict(FULL_GATE_ENV)),
              ("s5-last-browser", live, {**FULL_GATE_ENV, "KESTREL_LIVE_BROWSER": "1"}))
    for key, group, env in groups:
        if not group:
            continue
        cmd = [py, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", "-n", "0"]
        junit = _junit_path(args, key, None)
        if junit:
            cmd.extend(["--junitxml", str(junit)])
        # No OSError handler here: one around the whole stage could also swallow an error raised
        # after a failure was recorded (Codex round 2). RECORD_MAX_ID_CHARS keeps the command
        # line short enough to start; any other error stops the gate, never passes it.
        ok, _skips, first = _failfast_stage("S5 last failures", [*cmd, *group], extra_env=env,
                                            fail_fast=True)
        if first is not None or LAST_RUN["exit"] == 1:
            print("Not ready to push: a test that failed in the last gate still fails (stage "
                  "S5); fix it first.")
            return False
        if not ok:
            print(f"==> S5 note: pytest exit {LAST_RUN['exit']} on the recorded test(s) (renamed, "
                  "or not collected here); a hint only, S7 still runs every test")
        elif not LAST_RUN["passed"]:
            print("==> S5 note: the hint ran no test that passed (skipped here); a hint only, "
                  "S7 still runs every test")
    return True


def _browser_stage(py: str, args: argparse.Namespace, browser: list[str],
                   cov_env: dict[str, str], stage: str, fail_fast: bool) -> bool:
    """S6 or S9: the selected browser files, live, adding to the coverage data, then the per-file
    evidence check (every file has a passed test, D-TEST-7). Browser tests are gated off in the
    main run."""
    key = "s6-browser" if stage.startswith("S6") else "s9-browser"
    junit = _junit_path(args, key, SKIP_REPORTS / f"{key}.xml")
    assert junit is not None  # the fallback is never None
    browser_args = [py, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
                    "-n", str(args.browser_workers), "--dist", "worksteal",
                    "--max-worker-restart", "0"]
    ok, bskips, _first = _failfast_stage(
        stage,
        [*browser_args, "--cov=kestrel", "--cov-append", "--cov-report=",
         "--junitxml", str(junit), *browser],
        extra_env={**_coverage_run_env(cov_env), "KESTREL_LIVE_BROWSER": "1"},
        fail_fast=fail_fast,
    )
    _report_skips(bskips)
    if not ok:
        print("Not ready to push: a browser test for a touched page failed.")
        return False
    return _browser_evidence_gate(junit, browser) and _skips_allowed(junit)


# ---- quick before full (D-PROC-65) --------------------------------------------------------------
# The record and the refusal live at the command-line entry, so every way of running the gate as a
# script meets them and an in-process main() is unchanged.

QUICK_RECORD = Path(".gate") / "check-quick.json"
QUICK_RULE = "RULE quick before full: "
QUICK_VERSION = 1
# Test settings that change what the full gate proves; it never inherits them (D-PROC-92).
INHERITED_SETTINGS = ("KESTREL_FROZEN_AT", "KESTREL_CLOCK_RATE", "KESTREL_BROWSER_WORKERS")
SETTINGS_RULE = "RULE full gate settings: "
VERIFIED_LINE = "Full gate may start."


def _head_of(root: Path) -> str:
    proc = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=False, cwd=root)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _tree_changes(root: Path) -> list[str]:
    """Uncommitted paths. gate.py owns this answer (D-PROC-18); the public export has no gate.py
    and lists everything git status names."""
    if Path(__file__).with_name("gate.py").is_file():
        import gate  # noqa: PLC0415  (same folder; not part of every copy of this tree)

        return gate.dirty_paths(root)
    out = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True,
                         text=True, encoding="utf-8", errors="replace", check=False).stdout
    return [line[3:].strip().strip('"') for line in out.splitlines() if line.strip()]


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_quick_record(root: Path, record: dict) -> None:
    path = root / QUICK_RECORD
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        print(f"note: the quick record was not written ({exc})")


def _recorded_quick(argv: list[str] | None, root: Path) -> int:
    """Run the quick tier and record how it ended, a failure or a crash included, so a later
    failure always overwrites an earlier pass."""
    record = {"version": QUICK_VERSION, "tier": "quick", "sha_start": _head_of(root),
              "dirty_start": _tree_changes(root), "started": _utc_now()}
    _never_fail_on_a_character()  # main() sees the wrapper below, not the real stream
    real = sys.stdout
    tee = _LastLine(real)
    code = 1  # what the interpreter exits with when main() raises
    sys.stdout = tee
    try:
        code = main(argv)
    finally:
        sys.stdout = real
        last = tee.final_line()
        record.update(sha_end=_head_of(root), dirty_end=_tree_changes(root), exit=code,
                      last_line=last, passed=code == 0 and last == PASS_LINES["quick"],
                      ended=_utc_now(), platform=sys.platform)
        _write_quick_record(root, record)
    return code


def quick_record_problems(root: Path) -> list[str]:
    """Why the recorded quick run does not cover this commit and tree; empty when it does."""
    try:
        record = json.loads((root / QUICK_RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        record = None
    head = _head_of(root)
    problems: list[str] = []
    if (not isinstance(record, dict) or record.get("version") != QUICK_VERSION
            or record.get("tier") != "quick"):
        problems.append("no quick record; run python scripts/check.py --quick (or python "
                        "scripts/gate.py quick) on this commit first (a fast or full run does "
                        "not count)")
    else:
        if (record.get("passed") is not True or record.get("exit") != 0
                or record.get("last_line") != PASS_LINES["quick"]):
            problems.append("the last quick run did not pass (last line: "
                            f"{record.get('last_line')!r})")
        started = str(record.get("sha_start"))
        if started != record.get("sha_end"):
            problems.append("a commit was made while the quick run ran; run it again")
        if not head or started != head:
            problems.append(f"the quick run was on {started[:10]}, HEAD is {head[:10]}; run it "
                            "again on this commit")
        seen = [record.get("dirty_start"), record.get("dirty_end")]
        if seen != [[], []]:
            names = dict.fromkeys(str(p) for part in seen if isinstance(part, list) for p in part)
            problems.append(f"the quick run saw uncommitted changes ({', '.join(list(names)[:5])});"
                            " commit and run it again")
    if now := _tree_changes(root):
        problems.append(f"the tree has uncommitted changes ({', '.join(now[:5])}); commit them "
                        "and run the quick check again")
    return [QUICK_RULE + problem for problem in problems]


def inherited_setting_problems(environ: dict[str, str] | None = None) -> list[str]:
    """One problem per test setting present, empty included. The value is never printed."""
    environ = os.environ if environ is None else environ
    return [f"{SETTINGS_RULE}{name} is set; unset it (env -u {name} <command>) and launch again"
            for name in INHERITED_SETTINGS if name in environ]


def _missing_model_files() -> list[str]:
    from kestrel.llm import inprocess_embed  # noqa: PLC0415  (only the full gate needs the app)

    return inprocess_embed.missing_files()


def prerequisite_problems() -> list[str]:
    """What the suite would otherwise skip for: a full gate with a skipped check proves less."""
    problems = []
    if shutil.which("node") is None:
        problems.append("Node.js is not on PATH, so the script tests would be skipped; install "
                        "it from https://nodejs.org and launch again")
    if missing := _missing_model_files():
        problems.append(f"the bundled embedding model is missing ({', '.join(missing)}), so its "
                        "offline test would be skipped; run uv run python "
                        "scripts/fetch_embed_model.py and launch again")
    return [f"RULE full gate prerequisites: {problem}" for problem in problems]


def self_review_problems(root: Path) -> list[str]:
    """Why no self-review covers this commit. Asked only in the private tree, whose review tool
    sits beside this file."""
    if test_floor.public_export_note(root) or not Path(__file__).with_name(
            "self_review.py").is_file():
        return []
    import self_review  # noqa: PLC0415  (same folder; not part of every copy of this tree)

    return self_review.problems(root)


def full_start_problems(root: Path, environ: dict[str, str] | None = None) -> list[str]:
    """Everything that must hold before the full gate's first stage."""
    return (quick_record_problems(root) + inherited_setting_problems(environ)
            + self_review_problems(root))


def _cli(argv: list[str] | None = None, root: Path | None = None) -> int:
    """The script's entry: records a quick run, and starts the full gate only after one."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    root = root or diff_gate.ROOT
    chosen = [name for name in ("quick", "fast", "stress") if getattr(args, name)]
    if args.verify_full:
        if chosen:
            parser.error("--verify-full takes no tier")
        problems = full_start_problems(root)
        for problem in problems:
            print(problem)
        if problems:
            print(f"Not ready to push: the full gate may not start ({len(problems)} "
                  "precondition problem(s) above).")
            return 1
        print(VERIFIED_LINE)
        return 0
    if chosen == ["quick"]:
        return _recorded_quick(argv, root)
    # The machine's prerequisites are asked here, not in --verify-full: the hook's own tests run
    # that for real, and must not depend on what the machine has installed.
    if not chosen and (problems := full_start_problems(root) + prerequisite_problems()):
        for problem in problems:
            print(problem)
        print(f"Not ready to push: the full gate did not start ({len(problems)} precondition "
              "problem(s) above).")
        return 1
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(_cli())
