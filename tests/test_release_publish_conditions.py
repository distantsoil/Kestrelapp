"""release.yml: a job skipped by design never blocks publishing; a failed or cancelled one does.

Issue #292, owner decision 2026-12-03 ("Approve all", option A, D-REL-641). On the 0.7.7 tag run
the release was published but the website (latest.json) and Homebrew tap jobs were skipped,
because their `if:` had no status-check function: GitHub then applies an implicit `success()`
over the whole dependency chain, and a signing job skipped by design upstream of the release
makes that false. The feed had to be pushed by hand (working.log, 2026-11-22 22:00 UTC).

These tests read release.yml as data and evaluate each publish job's `if:` with a small pure
model of GitHub's documented rule. Nothing here runs a workflow or touches the network.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
RELEASE_YML = ROOT / ".github" / "workflows" / "release.yml"

# A tag push of a stable version: the only event on which every publish job is meant to run.
TAG_CONTEXT = {
    "github.event_name": "push",
    "github.ref": "refs/tags/v1.2.3",
    "github.ref_name": "v1.2.3",
    "needs.preflight.outputs.is_version_tag": "true",
}

# The website job's if: on main 62bd2ce7 (release.yml line 1255), the one the 0.7.7 run used.
WEBSITE_IF_BEFORE_292 = (
    "github.event_name == 'push' && needs.preflight.outputs.is_version_tag == 'true' "
    "&& !contains(github.ref_name, '-')"
)


def _jobs(text: str | None = None) -> dict:
    data = yaml.safe_load(text if text is not None else RELEASE_YML.read_text(encoding="utf-8"))
    return data["jobs"]


def _needs(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


# ------------------------------------------------------------- a model of GitHub's expressions
#
# DOC (docs.github.com, Actions > Reference > Expressions > Status check functions, read from
# github/docs content/actions/reference/workflows-and-actions/expressions.md on 2026-12-02):
#   "A default status check of `success()` is applied unless you include one of these functions."
#   failure(): "If you have a chain of dependent jobs, `failure()` returns `true` if any ancestor
#   job fails."
#   cancelled(): "Returns `true` if the workflow was canceled."
#   always(): "Causes the step to always execute, and returns `true`, even when canceled."
# DOC (data/reusables/actions/jobs/section-using-jobs-in-a-workflow-needs.md, same day):
#   "If a job fails or is skipped, all jobs that need it are skipped unless the jobs use a
#   conditional expression that causes the job to continue. If a run contains a series of jobs
#   that need each other, a failure or skip applies to all jobs in the dependency chain from the
#   point of failure or skip onwards."
# So a job-level success() is true only when every ancestor job (the whole chain, not only the
# direct needs) succeeded; a skipped ancestor makes it false. The 0.7.7 tag run is the observed
# case: the release job (which has !cancelled() && !failure()) ran, and the website job, whose
# only direct needs both succeeded, was skipped (test_the_model_reproduces_the_0_7_7_tag_run).
# Not modelled (none is used by these jobs' if:): numbers, null, < and >, format(), fromJSON().
# String comparison and startsWith/contains are case-insensitive in GitHub; the model lowers both.

STATUS_FUNCTIONS = frozenset({"success", "failure", "cancelled", "always"})

_TOKEN = re.compile(
    r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<op>&&|\|\||==|!=|!|\(|\)|,)"
    r"|(?P<bool>true|false)\b|(?P<name>[A-Za-z_][A-Za-z0-9_.\-]*))"
)


def _tokenize(expression: str) -> list[tuple[str, str]]:
    text = expression.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(text):
        if text[pos:].strip() == "":
            break
        match = _TOKEN.match(text, pos)
        if match is None:
            raise ValueError(f"cannot read the expression at {text[pos:]!r}")
        kind = match.lastgroup
        assert kind is not None
        tokens.append((kind, match.group(kind)))
        pos = match.end()
    return tokens


def _parse(expression: str) -> tuple:
    """Parse into a tuple tree: ('or'|'and', a, b), ('not', a), ('eq'|'ne', a, b),
    ('call', name, args), ('ctx', dotted.name), ('lit', value)."""
    tokens = _tokenize(expression)
    pos = 0

    def peek() -> tuple[str, str] | None:
        return tokens[pos] if pos < len(tokens) else None

    def take(value: str | None = None) -> tuple[str, str]:
        nonlocal pos
        token = peek()
        if token is None or (value is not None and token[1] != value):
            raise ValueError(f"expected {value!r} in {expression!r}, found {token!r}")
        pos += 1
        return token

    def parse_or() -> tuple:
        node = parse_and()
        while peek() == ("op", "||"):
            take()
            node = ("or", node, parse_and())
        return node

    def parse_and() -> tuple:
        node = parse_unary()
        while peek() == ("op", "&&"):
            take()
            node = ("and", node, parse_unary())
        return node

    def parse_unary() -> tuple:
        if peek() == ("op", "!"):
            take()
            return ("not", parse_unary())
        node = parse_primary()
        if peek() in (("op", "=="), ("op", "!=")):
            op = take()[1]
            node = ("eq" if op == "==" else "ne", node, parse_primary())
        return node

    def parse_primary() -> tuple:
        kind, value = take()
        if kind == "str":
            return ("lit", value[1:-1].replace("''", "'"))
        if kind == "bool":
            return ("lit", value == "true")
        if (kind, value) == ("op", "("):
            node = parse_or()
            take(")")
            return node
        if kind == "name":
            if peek() == ("op", "("):
                take("(")
                args: list[tuple] = []
                while peek() != ("op", ")"):
                    args.append(parse_or())
                    if peek() == ("op", ","):
                        take(",")
                take(")")
                return ("call", value, args)
            return ("ctx", value)
        raise ValueError(f"unexpected {value!r} in {expression!r}")

    tree = parse_or()
    if pos != len(tokens):
        raise ValueError(f"trailing tokens in {expression!r}: {tokens[pos:]!r}")
    return tree


def _calls(tree: tuple) -> set[str]:
    if tree[0] == "call":
        found = {tree[1]}
        for arg in tree[2]:
            found |= _calls(arg)
        return found
    return set().union(*(_calls(t) for t in tree[1:] if isinstance(t, tuple)))


def _conjuncts(tree: tuple) -> list[tuple]:
    """The top-level terms joined by &&: each must hold for the job to run."""
    if tree[0] == "and":
        return _conjuncts(tree[1]) + _conjuncts(tree[2])
    return [tree]


def _truthy(value: object) -> bool:
    return value not in (False, None, "", 0)


def _evaluate(tree: tuple, context: dict[str, str], status: dict[str, Callable[[], bool]]):
    op = tree[0]
    if op == "lit":
        return tree[1]
    if op == "ctx":
        if tree[1] not in context:
            raise KeyError(f"the model has no value for {tree[1]}")
        return context[tree[1]]
    if op == "not":
        return not _truthy(_evaluate(tree[1], context, status))
    if op == "and":
        return _truthy(_evaluate(tree[1], context, status)) and _truthy(
            _evaluate(tree[2], context, status)
        )
    if op == "or":
        return _truthy(_evaluate(tree[1], context, status)) or _truthy(
            _evaluate(tree[2], context, status)
        )
    if op in ("eq", "ne"):
        left = str(_evaluate(tree[1], context, status)).lower()
        right = str(_evaluate(tree[2], context, status)).lower()
        return (left == right) is (op == "eq")
    name, args = tree[1], tree[2]
    if name in STATUS_FUNCTIONS:
        return status[name]()
    values = [str(_evaluate(arg, context, status)).lower() for arg in args]
    if name == "startsWith":
        return values[0].startswith(values[1])
    if name == "contains":
        return values[1] in values[0]
    raise KeyError(f"the model has no function {name}()")


def job_runs(
    expression: str,
    *,
    ancestors: dict[str, str],
    needs_results: dict[str, str],
    run_cancelled: bool,
    context: dict[str, str],
) -> bool:
    """Whether GitHub starts a job, from its `if:` and the results of the jobs before it.

    `ancestors` maps every job in the job's dependency chain to its result ('success',
    'failure', 'cancelled' or 'skipped'); `needs_results` the direct needs only, which is all
    `needs.<job>.result` can read.
    """
    tree = _parse(expression)
    if not (_calls(tree) & STATUS_FUNCTIONS):
        tree = ("and", ("call", "success", []), tree)  # DOC: the default status check
    status: dict[str, Callable[[], bool]] = {
        "success": lambda: (
            not run_cancelled and all(result == "success" for result in ancestors.values())
        ),
        "failure": lambda: any(result == "failure" for result in ancestors.values()),
        "cancelled": lambda: run_cancelled,
        "always": lambda: True,
    }
    values = dict(context)
    for need, result in needs_results.items():
        values[f"needs.{need}.result"] = result
    return _truthy(_evaluate(tree, values, status))


def _ancestors(jobs: dict, name: str) -> set[str]:
    found: set[str] = set()
    stack = _needs(jobs[name])
    while stack:
        need = stack.pop()
        if need not in found:
            found.add(need)
            stack.extend(_needs(jobs[need]))
    return found


def _topological(jobs: dict) -> list[str]:
    order: list[str] = []

    def visit(name: str) -> None:
        if name in order:
            return
        for need in _needs(jobs[name]):
            visit(need)
        order.append(name)

    for name in jobs:
        visit(name)
    return order


# ------------------------------------------------------------------------ which jobs publish

_PUBLISH_COMMAND = re.compile(
    r"\bgit\s+push\b|\bgh\s+release\s+(create|upload|edit|delete)\b"
    r"|\bgh\s+api\b[^\n]*-X\s*(POST|PATCH|PUT|DELETE)\b"
)
_PUBLISH_ACTIONS = ("softprops/action-gh-release@",)


def _publishes(job: dict) -> bool:
    for step in job.get("steps", []):
        if _PUBLISH_COMMAND.search(str(step.get("run", ""))):
            return True
        if str(step.get("uses", "")).startswith(_PUBLISH_ACTIONS):
            return True
    return False


def _publish_jobs(jobs: dict) -> list[str]:
    return [name for name, job in jobs.items() if _publishes(job)]


def test_the_publish_jobs_are_found_by_what_they_do():
    # A new job that pushes or publishes joins the checks below without editing this file.
    assert set(_publish_jobs(_jobs())) == {"release", "website", "homebrew-tap"}
    assert _publishes({"steps": [{"run": "cd site\ngit push"}]})
    assert _publishes({"steps": [{"run": 'gh api -X PATCH "repos/x/releases/1" -F draft=false'}]})
    assert _publishes({"steps": [{"uses": "softprops/action-gh-release@abc # v3"}]})
    assert not _publishes({"steps": [{"run": "gh release view v1 > /dev/null"}]})
    assert not _publishes({"steps": [{"run": "gh release download v1 --pattern X"}]})


# ------------------------------------------------------------------- the structural guarantee


def _failure_guarded(jobs: dict, name: str) -> set[str]:
    """The ancestors whose failure or cancellation is certain to stop this job from running.

    `!failure()` guards every ancestor; `needs.<n>.result == 'success'` guards n and, because
    n then ran, everything n's own `if:` guards. An if: with no status-check function gets the
    implicit success(), which guards everything but also blocks on a skip.
    """
    tree = _parse(str(jobs[name]["if"]))
    if not (_calls(tree) & STATUS_FUNCTIONS):
        return _ancestors(jobs, name)
    guarded: set[str] = set()
    for term in _conjuncts(tree):
        if term == ("not", ("call", "failure", [])):
            guarded |= _ancestors(jobs, name)
        if (
            term[0] == "eq"
            and term[1][0] == "ctx"
            and term[2] == ("lit", "success")
            and re.fullmatch(r"needs\.[A-Za-z0-9_\-]+\.result", term[1][1])
        ):
            need = term[1][1].split(".")[1]
            guarded |= {need} | _failure_guarded(jobs, need)
    return guarded


@pytest.mark.parametrize("name", ["release", "website", "homebrew-tap"])
def test_every_publish_job_states_its_status_check_and_guards_every_job_before_it(name):
    jobs = _jobs()
    assert name in _publish_jobs(jobs)
    tree = _parse(str(jobs[name]["if"]))
    terms = _conjuncts(tree)
    # A status-check function overrides the implicit success(), so a skip by design upstream
    # (a signing job on a dry run or with no signing configured) cannot silently skip it.
    assert _calls(tree) & STATUS_FUNCTIONS, f"{name}: implicit success() over the needs chain"
    # A cancelled run publishes nothing, so never always(), and !cancelled() must hold.
    assert "always" not in _calls(tree), name
    assert ("not", ("call", "cancelled", [])) in terms, name
    # A failed or cancelled job anywhere before it blocks it.
    assert _failure_guarded(jobs, name) == _ancestors(jobs, name), name


def test_the_guard_check_finds_an_unguarded_job():
    jobs = {
        "a": {"if": "true"},
        "b": {"needs": ["a"], "if": "!cancelled() && !failure()"},
        "c": {"needs": ["b"], "if": "!cancelled() && needs.b.result == 'success'"},
        "d": {"needs": ["a", "c"], "if": "!cancelled() && needs.c.result == 'success'"},
        "e": {"needs": ["c"], "if": "!cancelled()"},
        "f": {"needs": ["a"], "if": "!cancelled() && needs.a.result != 'success'"},
    }
    assert _failure_guarded(jobs, "c") == {"a", "b"}
    assert _failure_guarded(jobs, "d") == {"a", "b", "c"}
    assert _failure_guarded(jobs, "e") == set()
    assert _failure_guarded(jobs, "f") == set()


# A job's result is 'success', 'failure', 'cancelled' or 'skipped'. A job can be cancelled while
# the run goes on (DOC, workflow syntax, jobs.<job_id>.timeout-minutes: "The maximum number of
# minutes to let a job run before GitHub automatically cancels it."), and then cancelled() stays
# false (INFERRED from "Returns `true` if the workflow was canceled.", not observed) and
# failure() sees no failure. So `!cancelled() && !failure()` does not stop on it: only
# an allow-list of results on each need does (review round 1 of #292, D-REL-641).
ALLOWED_RESULTS = frozenset({"success", "skipped"})
_RESULT = re.compile(r"needs\.([A-Za-z0-9_\-]+)\.result")


def _allow_list(term: tuple) -> tuple[str, frozenset[str]] | None:
    """(need, results) when the term is `needs.n.result == 'a'` or an || chain of those for one
    need, else None."""
    if term[0] == "eq" and term[1][0] == "ctx" and term[2][0] == "lit":
        match = _RESULT.fullmatch(term[1][1])
        return (match.group(1), frozenset({str(term[2][1])})) if match else None
    if term[0] == "or":
        left, right = _allow_list(term[1]), _allow_list(term[2])
        if left and right and left[0] == right[0]:
            return left[0], left[1] | right[1]
    return None


def _result_checks_that_are_not_allow_lists(tree: tuple) -> list[tuple]:
    """Every comparison of a needs.<n>.result that is a negative check (!=) or that allows a
    result other than success or skipped."""
    found: list[tuple] = []
    if tree[0] in ("eq", "ne") and any(
        side[0] == "ctx" and _RESULT.fullmatch(side[1]) for side in tree[1:]
    ):
        allowed = _allow_list(tree)
        if tree[0] == "ne" or allowed is None or not allowed[1] <= ALLOWED_RESULTS:
            found.append(tree)
        return found
    for part in tree[1:]:
        if isinstance(part, tuple):
            found += _result_checks_that_are_not_allow_lists(part)
        elif isinstance(part, list):
            for arg in part:
                found += _result_checks_that_are_not_allow_lists(arg)
    return found


def _result_guarded(jobs: dict, name: str) -> set[str]:
    """The ancestors whose result, when it is anything but success or skipped, is certain to
    stop this job: those a top-level allow-list names, and when that list is success only, what
    that need's own if: guards (it ran). `!failure()` counts for nothing here."""
    tree = _parse(str(jobs[name]["if"]))
    if not (_calls(tree) & STATUS_FUNCTIONS):
        return _ancestors(jobs, name)
    guarded: set[str] = set()
    for term in _conjuncts(tree):
        allowed = _allow_list(term)
        if allowed is None or not allowed[1] <= ALLOWED_RESULTS:
            continue
        need, results = allowed
        guarded.add(need)
        if results == {"success"}:
            guarded |= _result_guarded(jobs, need)
    return guarded


@pytest.mark.parametrize("name", ["release", "website", "homebrew-tap"])
def test_every_publish_job_allows_each_job_before_it_only_success_or_skipped(name):
    jobs = _jobs()
    tree = _parse(str(jobs[name]["if"]))
    assert _result_checks_that_are_not_allow_lists(tree) == [], name
    assert _result_guarded(jobs, name) == _ancestors(jobs, name), name


def test_the_result_check_refuses_a_negative_check_and_a_bare_status_guard():
    jobs = {
        "a": {"if": "true"},
        "s": {"needs": ["a"], "if": "true"},
        "b": {"needs": ["a", "s"], "if": "!cancelled() && !failure()"},
        "c": {"needs": ["a"], "if": "!cancelled() && needs.a.result != 'failure'"},
        "d": {
            "needs": ["a", "s"],
            "if": "!cancelled() && needs.a.result == 'success' && "
            "(needs.s.result == 'success' || needs.s.result == 'skipped')",
        },
        "e": {"needs": ["d"], "if": "!cancelled() && needs.d.result == 'success'"},
        "f": {"needs": ["a"], "if": "!cancelled() && (needs.a.result == 'success' || true)"},
        "g": {
            "needs": ["a"],
            "if": "!cancelled() && (needs.a.result == 'success' || needs.a.result == 'cancelled')",
        },
    }
    assert _result_guarded(jobs, "b") == set()  # !failure() does not see a cancelled job
    assert _result_guarded(jobs, "c") == set()
    assert _result_checks_that_are_not_allow_lists(_parse(jobs["c"]["if"])) == [
        ("ne", ("ctx", "needs.a.result"), ("lit", "failure"))
    ]
    assert _result_guarded(jobs, "d") == {"a", "s"}
    assert _result_guarded(jobs, "e") == {"a", "d", "s"}
    assert _result_guarded(jobs, "f") == set()
    assert _result_guarded(jobs, "g") == set()
    assert len(_result_checks_that_are_not_allow_lists(_parse(jobs["g"]["if"]))) == 1
    assert _result_checks_that_are_not_allow_lists(_parse(jobs["d"]["if"])) == []


# ----------------------------------------------------------------------- the simulated matrix

_SIGNING_JOBS = {"macos-sign", "macos-sign-test", "windows-sign", "windows-sign-test"}


def _simulate(
    jobs: dict,
    given: dict[str, str],
    *,
    run_cancelled: bool = False,
    fails_when_run: frozenset[str] = frozenset(),
    context: dict[str, str] = TAG_CONTEXT,
) -> dict[str, str]:
    """Each publish job's result, from the given results of every job that is not one.

    A publish job that runs ends in 'success', or 'failure' when it is in `fails_when_run`.
    """
    publish = set(_publish_jobs(jobs))
    results = dict(given)
    for name in _topological(jobs):
        if name not in publish:
            assert name in results, f"the scenario gives no result for {name}"
            continue
        runs = job_runs(
            str(jobs[name]["if"]),
            ancestors={a: results[a] for a in _ancestors(jobs, name)},
            needs_results={n: results[n] for n in _needs(jobs[name])},
            run_cancelled=run_cancelled,
            context=context,
        )
        results[name] = ("failure" if name in fails_when_run else "success") if runs else "skipped"
    return {name: results[name] for name in publish}


def _upstream(jobs: dict, **overrides: str) -> dict[str, str]:
    publish = set(_publish_jobs(jobs))
    results = {name: "success" for name in jobs if name not in publish}
    results.update({k.replace("_", "-"): v for k, v in overrides.items()})
    return results


RAN = {"release": "success", "website": "success", "homebrew-tap": "success"}
NONE = {"release": "skipped", "website": "skipped", "homebrew-tap": "skipped"}

# (case, upstream results, run cancelled, publish jobs that fail when run, expected results)
SCENARIOS = [
    ("every upstream job succeeded", {}, False, frozenset(), RAN),
    (
        "a production-signed tag push: the by-hand signing tests are skipped by design",
        {
            "macos_sign_test": "skipped",
            "windows_sign_test": "skipped",
            "macos_sign_check": "skipped",
        },
        False,
        frozenset(),
        RAN,
    ),
    (
        "signing not configured: every signing job is skipped by design",
        {
            "macos_sign": "skipped",
            "macos_sign_test": "skipped",
            "windows_tools": "skipped",
            "windows_sign": "skipped",
            "windows_sign_test": "skipped",
            "windows_verify": "skipped",
        },
        False,
        frozenset(),
        RAN,
    ),
    (
        "the macOS signing job failed",
        {"macos_sign": "failure", "macos_sign_test": "skipped", "windows_sign_test": "skipped"},
        False,
        frozenset(),
        NONE,
    ),
    (
        "the Windows signing job failed",
        {
            "windows_sign": "failure",
            "windows_verify": "skipped",
            "macos_sign_test": "skipped",
            "windows_sign_test": "skipped",
        },
        False,
        frozenset(),
        NONE,
    ),
    (
        "the run was cancelled during Windows signing",
        {"windows_sign": "cancelled", "windows_verify": "skipped", "windows_sign_test": "skipped"},
        True,
        frozenset(),
        NONE,
    ),
    (
        "the release job failed: the feed and the tap must not run",
        {"macos_sign_test": "skipped", "windows_sign_test": "skipped"},
        False,
        frozenset({"release"}),
        {"release": "failure", "website": "skipped", "homebrew-tap": "skipped"},
    ),
    (
        "the website job failed: the tap must not run",
        {"macos_sign_test": "skipped", "windows_sign_test": "skipped"},
        False,
        frozenset({"website"}),
        {"release": "success", "website": "failure", "homebrew-tap": "skipped"},
    ),
]


@pytest.mark.parametrize(
    ("upstream", "cancelled", "fails", "expected"),
    [s[1:] for s in SCENARIOS],
    ids=[s[0] for s in SCENARIOS],
)
def test_publishing_follows_option_a_in_every_case(upstream, cancelled, fails, expected):
    jobs = _jobs()
    got = _simulate(
        jobs, _upstream(jobs, **upstream), run_cancelled=cancelled, fails_when_run=fails
    )
    assert got == expected


def test_every_signing_job_is_upstream_of_the_release():
    # The scenarios above mean something only while the signing jobs sit before the release.
    assert _SIGNING_JOBS | {"windows-verify"} <= _ancestors(_jobs(), "release")


def test_a_prerelease_tag_publishes_the_release_and_never_the_feed_or_the_tap():
    jobs = _jobs()
    context = dict(TAG_CONTEXT, **{"github.ref": "refs/tags/v1.2.3-rc.1"})
    context["github.ref_name"] = "v1.2.3-rc.1"
    got = _simulate(jobs, _upstream(jobs, macos_sign_test="skipped"), context=context)
    assert got == {"release": "success", "website": "skipped", "homebrew-tap": "skipped"}


# ------------------------------------------- the whole workflow, every job's own if: evaluated


def _tag_push(sign_mode: str, mac_sign_mode: str) -> dict[str, str]:
    return dict(
        TAG_CONTEXT,
        **{
            "github.repository": "distantsoil/Kestrelapp",
            "inputs.platform": "",
            "needs.preflight.outputs.sign_mode": sign_mode,
            "needs.preflight.outputs.mac_sign_mode": mac_sign_mode,
        },
    )


def _simulate_all(
    jobs: dict,
    context: dict[str, str],
    *,
    outcome: dict[str, str] | None = None,
    run_cancelled: bool = False,
) -> dict[str, str]:
    """Every job's result. Each job's own if: decides whether it runs; a job that runs ends in
    'success' unless `outcome` gives it another result ('failure' or 'cancelled')."""
    outcome = outcome or {}
    results: dict[str, str] = {}
    for name in _topological(jobs):
        runs = job_runs(
            str(jobs[name].get("if", "true")),
            ancestors={a: results[a] for a in _ancestors(jobs, name)},
            needs_results={n: results[n] for n in _needs(jobs[name])},
            run_cancelled=run_cancelled,
            context=context,
        )
        results[name] = outcome.get(name, "success") if runs else "skipped"
    return results


_SIGNING_SETUPS = {
    "production signing": ("production", "production"),
    "no signing configured": ("none", "none"),
    "Windows signed, macOS not": ("production", "none"),
    "macOS signed, Windows not": ("none", "production"),
}


@pytest.mark.parametrize("setup", list(_SIGNING_SETUPS))
def test_a_stable_tag_push_publishes_whatever_signing_skips_by_design(setup):
    jobs = _jobs()
    results = _simulate_all(jobs, _tag_push(*_SIGNING_SETUPS[setup]))
    assert {name: results[name] for name in _publish_jobs(jobs)} == RAN
    # what was skipped was skipped by the jobs' own conditions, never by a failure
    assert set(results.values()) <= {"success", "skipped"}
    assert {"macos-sign-test", "windows-sign-test"} <= {
        n for n, r in results.items() if r == "skipped"
    }


def _jobs_that_run(setup: str) -> list[str]:
    jobs = _jobs()
    publish = set(_publish_jobs(jobs))
    results = _simulate_all(jobs, _tag_push(*_SIGNING_SETUPS[setup]))
    return [n for n, r in results.items() if r == "success" and n not in publish]


_ONE_JOB_ENDS_BADLY = [
    (setup, job, result)
    for setup in _SIGNING_SETUPS
    for job in _jobs_that_run(setup)
    for result in ("cancelled", "failure")
]


@pytest.mark.parametrize(
    ("setup", "job", "result"),
    _ONE_JOB_ENDS_BADLY,
    ids=[f"{s}-{j}-{r}" for s, j, r in _ONE_JOB_ENDS_BADLY],
)
def test_one_upstream_job_cancelled_or_failed_while_the_run_goes_on_publishes_nothing(
    setup, job, result
):
    # The run itself is not cancelled: one job timed out or was cancelled on its own.
    jobs = _jobs()
    results = _simulate_all(jobs, _tag_push(*_SIGNING_SETUPS[setup]), outcome={job: result})
    assert {name: results[name] for name in _publish_jobs(jobs)} == NONE


@pytest.mark.parametrize("result", ["cancelled", "failure"])
@pytest.mark.parametrize(
    ("job", "expected"),
    [
        ("release", {"website": "skipped", "homebrew-tap": "skipped"}),
        ("website", {"release": "success", "homebrew-tap": "skipped"}),
    ],
)
def test_a_publish_job_cancelled_or_failed_while_the_run_goes_on_stops_the_ones_after(
    job, expected, result
):
    jobs = _jobs()
    got = _simulate_all(jobs, _tag_push("production", "production"), outcome={job: result})
    assert got[job] == result
    assert {name: got[name] for name in expected} == expected


# --------------------------------------------------------- the model pinned to GitHub's rules


def test_the_model_reproduces_the_0_7_7_tag_run():
    # Observed (working.log 2026-11-22 22:00 UTC, run 45071552047): the release was published,
    # website and homebrew-tap were skipped. The website if: was then WEBSITE_IF_BEFORE_292.
    jobs = _jobs()
    jobs["website"] = dict(jobs["website"], **{"if": WEBSITE_IF_BEFORE_292})
    given = _upstream(jobs, macos_sign_test="skipped", windows_sign_test="skipped")
    got = _simulate(jobs, given)
    assert got["release"] == "success"
    assert got["website"] == "skipped"


def _runs(expression: str, *, chain: dict[str, str], cancelled: bool = False) -> bool:
    return job_runs(
        expression,
        ancestors=chain,
        needs_results={k: v for k, v in chain.items() if not k.startswith("far-")},
        run_cancelled=cancelled,
        context={},
    )


def test_the_model_applies_the_documented_default_success_over_the_whole_chain():
    # "A default status check of success() is applied unless you include one of these functions."
    assert _runs("true", chain={"a": "success", "far-b": "success"})
    # "a failure or skip applies to all jobs in the dependency chain ... onwards"
    assert not _runs("true", chain={"a": "success", "far-b": "skipped"})
    assert not _runs("true", chain={"a": "success", "far-b": "failure"})
    assert not _runs("true", chain={"a": "success"}, cancelled=True)
    assert not _runs("needs.a.result == 'success'", chain={"a": "success", "far-b": "skipped"})


def test_the_model_reads_the_status_functions_as_documented():
    # failure(): "returns true if any ancestor job fails"
    assert _runs("failure()", chain={"a": "success", "far-b": "failure"})
    assert not _runs("failure()", chain={"a": "success", "far-b": "skipped"})
    # cancelled(): "Returns true if the workflow was canceled."
    assert not _runs("!cancelled()", chain={"a": "failure"}, cancelled=True)
    assert _runs("!cancelled()", chain={"a": "failure"})
    # always(): "returns true, even when canceled"
    assert _runs("always()", chain={"a": "cancelled"}, cancelled=True)
    # an explicit status function replaces the default, so a skip no longer blocks
    assert _runs("!cancelled() && !failure()", chain={"a": "success", "far-b": "skipped"})


def test_the_model_reads_github_expressions():
    tree = _parse("${{ !cancelled() && (a == 'x' || startsWith(b, 'Re')) && !contains(c, '-') }}")
    assert _calls(tree) == {"cancelled", "startsWith", "contains"}
    ctx = {"a": "y", "b": "refs/tags", "c": "v1"}
    status = {"cancelled": lambda: False}
    assert _evaluate(tree, ctx, status) is True  # startsWith is case-insensitive
    assert _evaluate(tree, dict(ctx, c="v1-rc"), status) is False
    assert _evaluate(_parse("'it''s' == 'IT''S'"), {}, {}) is True
    assert len(_conjuncts(tree)) == 3
    with pytest.raises(KeyError):
        _evaluate(_parse("needs.nobody.result == 'success'"), {}, {})
    with pytest.raises(ValueError):
        _parse("a == ")
