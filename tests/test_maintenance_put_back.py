"""#163 A5 (first half): one put-back step that fails does not cost the steps after it.

After a restore or a reset has committed, the app is put back into a working state: the caches
that would answer from the old data, this computer's tunnel key, the shipped sources and layouts,
the enabled tracks, and for a restore the draft epoch. Each step runs on its own. A step that
fails is logged by name and kind only, every later step still runs, and the operation then ends
unfinished (#163 A5 outcome half): the restore answers with the approved M6 words, the reset raises
SetupUnfinished (DAT-011) caused by that first failure. tests/test_restore_reset_outcome.py holds
the words each one shows.

The harness is the one in tests/test_maintenance_owner.py: every slow step is a fake that records
its call. Offline, invented text only."""
from __future__ import annotations

import asyncio

import pytest
from structlog.testing import capture_logs

from tests import test_maintenance_owner as owner_tests
from tests.test_maintenance_owner import (
    _closed,
    _drive,
    _fake_reset_steps,
    _fake_restore_steps,
    _settle,
    _start,
)

maint = owner_tests.maint  # the fixture: every precondition these tests assert on

# The put-back steps of each operation, in the order they run: (the name its fake records, the
# step name in the log).
PUT_BACK = {
    "restore": [
        ("reset_cache", "reset_cache"),
        ("ensure_tunnel_key", "ensure_tunnel_key"),
        ("_forget_caches", "forget_caches"),
        ("_seed_shipped_sources", "seed_shipped_sources"),
        ("_seed_shipped_layouts", "seed_shipped_layouts"),
        ("_load_enabled_tracks", "load_enabled_tracks"),
        ("new_epoch", "new_epoch"),
    ],
    "reset": [
        ("seed_config", "seed_config"),
        ("_forget_caches", "forget_caches"),
        ("_seed_shipped_sources", "seed_shipped_sources"),
        ("_seed_shipped_layouts", "seed_shipped_layouts"),
        ("_load_enabled_tracks", "load_enabled_tracks"),
    ],
}
CASES = [(path, i) for path, steps in PUT_BACK.items() for i in range(len(steps))]
COMMIT = {"restore": "restore_while_running", "reset": "_clear_files"}


class _Invented(Exception):
    """A failure no real step raises, so the test can tell its own from any other."""


M6 = ("Your data was restored, but Kestrel could not finish refreshing it. Restart Kestrel to "
      "try again.")


def _ended_unfinished(task, path: str, first: Exception) -> None:
    """The data changed and a setup step failed: never success, never a crash. The restore says
    M6; the reset ends with SetupUnfinished whose cause is the first failure."""
    from kestrel.services import reset as reset_mod

    if path == "restore":
        assert task.exception() is None, f"the restore raised {task.exception()!r}"
        body = task.result().body.decode()
        assert M6 in body and "Restore complete" not in body, body
        return
    exc = task.exception()
    assert isinstance(exc, reset_mod.SetupUnfinished), repr(exc)
    assert exc.__cause__ is first


def _owner_of(state, path: str, recorded: str):
    """The module object a put-back step is looked up on when it runs."""
    from kestrel import paths
    from kestrel.services import import_draft
    from kestrel.services import reset as reset_mod
    from kestrel.web import auth as auth_mod

    return {
        "reset_cache": auth_mod,
        "ensure_tunnel_key": auth_mod,
        "_forget_caches": reset_mod,
        "seed_config": paths,
        "new_epoch": import_draft,
    }.get(recorded, state.app)


def _fail(state, monkeypatch, path: str, recorded: str) -> _Invented:
    """Make one put-back step record its call and then raise. Returns the exception it raises."""
    boom = _Invented(f"invented failure text of {recorded}")
    is_async = recorded in ("ensure_tunnel_key",) or recorded.startswith(("_seed", "_load"))

    async def failing(*_a, **_kw):
        state.calls.append(recorded)
        await asyncio.sleep(0)
        raise boom

    def failing_sync(*_a, **_kw):
        state.calls.append(recorded)
        raise boom

    monkeypatch.setattr(_owner_of(state, path, recorded), recorded,
                        failing if is_async else failing_sync)
    return boom


async def _run_once(state, path: str):
    """One whole restore or reset request. Returns its task (ended) and the captured log."""
    with capture_logs() as logs:
        task, _steps = await _drive(_start(path))
        await _settle(state, 1000)
    assert not _closed(), "the hold stayed closed"
    return task, logs


def _fakes(state, monkeypatch, path: str) -> None:
    fake = _fake_restore_steps if path == "restore" else _fake_reset_steps
    fake(state, monkeypatch, refuse_at_wait=False)


def _after_commit(state, path: str) -> list[str]:
    return state.calls[state.calls.index(COMMIT[path]) + 1:]


@pytest.mark.parametrize(("path", "i"), CASES, ids=[f"{p}-{PUT_BACK[p][i][1]}" for p, i in CASES])
async def test_a_failed_put_back_step_does_not_cost_the_later_ones(path, i, maint, monkeypatch):
    _fakes(maint, monkeypatch, path)
    recorded, step = PUT_BACK[path][i]
    boom = _fail(maint, monkeypatch, path, recorded)

    task, logs = await _run_once(maint, path)

    expected = [name for name, _step in PUT_BACK[path]]
    assert _after_commit(maint, path) == expected, (
        f"after {step} failed, the put-back ran {_after_commit(maint, path)}"
    )
    # The operation ends unfinished, caused by the step's own failure.
    _ended_unfinished(task, path, boom)
    failed = [e for e in logs if e["event"] == "put_back_step_failed"]
    assert failed == [
        {"event": "put_back_step_failed", "log_level": "warning", "step": step,
         "error_type": "_Invented"}
    ], failed


@pytest.mark.parametrize("path", ["restore", "reset"])
async def test_two_failed_steps_are_both_logged_and_the_first_one_is_the_cause(
    path, maint, monkeypatch
):
    _fakes(maint, monkeypatch, path)
    (first, first_step), (later, later_step) = PUT_BACK[path][1], PUT_BACK[path][-1]
    boom = _fail(maint, monkeypatch, path, first)
    _fail(maint, monkeypatch, path, later)

    task, logs = await _run_once(maint, path)

    assert _after_commit(maint, path) == [name for name, _step in PUT_BACK[path]]
    _ended_unfinished(task, path, boom)
    steps = [e["step"] for e in logs if e["event"] == "put_back_step_failed"]
    assert steps == [first_step, later_step]


@pytest.mark.parametrize("path", ["restore", "reset"])
async def test_a_put_back_log_line_never_carries_the_failure_text(path, maint, monkeypatch):
    _fakes(maint, monkeypatch, path)
    _fail(maint, monkeypatch, path, "_seed_shipped_sources")

    _task, logs = await _run_once(maint, path)

    lines = [e for e in logs if e["event"] == "put_back_step_failed"]
    assert len(lines) == 1
    assert "invented failure text" not in repr(lines[0])


@pytest.mark.parametrize("path", ["restore", "reset"])
async def test_a_put_back_with_no_failure_runs_each_step_once_in_order(path, maint, monkeypatch):
    """Passes before the change too: the order and the outcome of a clean run are unchanged."""
    _fakes(maint, monkeypatch, path)

    task, logs = await _run_once(maint, path)

    assert _after_commit(maint, path) == [name for name, _step in PUT_BACK[path]]
    assert task.exception() is None
    assert [e for e in logs if e["event"] == "put_back_step_failed"] == []


@pytest.mark.parametrize("path", ["restore", "reset"])
async def test_a_refused_operation_runs_no_put_back_step(path, maint, monkeypatch):
    """Passes before the change too (#163 A2): a refusal changed nothing, so nothing is put back."""
    fake = _fake_restore_steps if path == "restore" else _fake_reset_steps
    fake(maint, monkeypatch, refuse_at_wait=True)

    await _run_once(maint, path)

    ran = {name for name, _step in PUT_BACK[path]} & set(maint.calls)
    assert ran == set(), f"a refused {path} ran {sorted(ran)}"


# --------------------------------------------------------------- teardown is never swallowed
TEARDOWN = [asyncio.CancelledError, KeyboardInterrupt, SystemExit]
POSITIONS = {"first": "own_first", "middle": "seed_shipped_layouts", "last": "own_last"}
ORDER = ["own_first", "forget_caches", "seed_shipped_sources", "seed_shipped_layouts",
         "load_enabled_tracks", "own_last"]


@pytest.mark.parametrize("position", list(POSITIONS))
@pytest.mark.parametrize("kind", TEARDOWN, ids=lambda k: k.__name__)
def test_a_teardown_signal_in_a_put_back_step_is_never_swallowed(kind, position, monkeypatch):
    """A cancel, a Ctrl+C or an exit raised by a step is process teardown, not a failed step: it
    leaves `put_back` at once as itself, is not logged as a failed step, and no later step runs.
    The coroutine is stepped by hand (every step here is synchronous), so the signal never
    reaches an event loop or the test runner."""
    from types import SimpleNamespace

    from kestrel.services import reset as reset_mod

    raiser = POSITIONS[position]
    signal = kind("invented teardown")
    ran: list[str] = []

    def step(name):
        def call():
            ran.append(name)
            if name == raiser:
                raise signal
        return call

    monkeypatch.setattr(reset_mod, "_forget_caches", step("forget_caches"))
    app = SimpleNamespace(
        _seed_shipped_sources=step("seed_shipped_sources"),
        _seed_shipped_layouts=step("seed_shipped_layouts"),
        _load_enabled_tracks=step("load_enabled_tracks"),
    )
    coro = reset_mod.put_back(
        app, first=[("own_first", step("own_first"))], last=[("own_last", step("own_last"))]
    )
    with capture_logs() as logs:
        try:
            coro.send(None)
        except BaseException as exc:  # noqa: BLE001 - the test's own subject
            raised = exc
        finally:
            coro.close()
    assert raised is signal, f"put_back ended with {raised!r}"
    assert ran == ORDER[: ORDER.index(raiser) + 1], f"steps run after the signal: {ran}"
    assert [e for e in logs if e["event"] == "put_back_step_failed"] == []
