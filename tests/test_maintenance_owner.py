"""#163 A1: one owner for a restore or a reset (D-QUEUE-15402).

Only `maintenance.begin` closes the hold and only `_run`'s `finally` reopens it. The request owns
nothing after `begin`. Nothing in Kestrel cancels `_run`.

Kestrel modules are imported inside each test, so the base gives a failing test, not a collection
error. Every slow step is an async fake that records its call; `asyncio.to_thread` runs its
function inline after one `sleep(0)`, so a run takes the same number of loop steps every time.
Offline, invented text only."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
KESTREL = ROOT / "kestrel"


def _maintenance():
    """The coordinator module, or None on a base that has none."""
    if importlib.util.find_spec("kestrel.services.maintenance") is None:
        return None
    from kestrel.services import maintenance

    return maintenance


def _closed() -> bool:
    """Is a restore or reset holding maintenance? The base's lock stands in before A1."""
    m = _maintenance()
    if m is not None:
        return m.closed()
    from kestrel.web import app as app_mod

    return app_mod.maintenance_lock().locked()


def _owner():
    """The coordinator's owner, or None on a base that has no coordinator."""
    m = _maintenance()
    return None if m is None else m.owner()


async def _hold_maintenance():
    """Make another restore own maintenance until the returned coroutine function is awaited.
    After A1: a `begin` whose body waits on an event. On the base: the maintenance lock held."""
    m = _maintenance()
    if m is None:  # the base, for the red-first run on the parent commit
        from kestrel.web import app as app_mod

        lock = app_mod.maintenance_lock()
        await lock.acquire()

        async def undo_lock() -> None:
            lock.release()

        return undo_lock
    release = asyncio.Event()

    async def body() -> None:
        await release.wait()

    op = m.begin("restore", body)

    async def undo() -> None:
        release.set()
        await op.task

    return undo


@pytest.fixture
def maint(monkeypatch, tmp_path):
    """Every precondition these tests assert on, set here and put back in teardown (KF-006): the
    worker's pause and idle events, the work loops (none running, no app stop), no maintenance
    owner, a private temp folder for the restore's scratch, and the inline `to_thread`."""
    from kestrel.web import app as app_mod

    idle = asyncio.Event()
    idle.set()
    monkeypatch.setattr(app_mod, "_paused", asyncio.Event())
    monkeypatch.setattr(app_mod, "_cycle_idle", idle)
    monkeypatch.setattr(
        app_mod, "_work_loops", {"stop": None, "worker": None, "lane": None, "app_stop": None}
    )
    m = _maintenance()
    if m is not None:
        monkeypatch.setattr(m, "_owner", None)
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(scratch_root))

    async def inline_to_thread(func, /, *args, **kwargs):
        await asyncio.sleep(0)
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline_to_thread)
    state = SimpleNamespace(app=app_mod, scratch_root=scratch_root, calls=[], admitted=[])
    yield state
    if m is not None:
        assert m.owner() is None, "a test left an operation owning maintenance"


def _scratch_left(state) -> list[str]:
    return sorted(
        p.name for p in state.scratch_root.iterdir() if p.name.startswith("kestrel-upload-")
    )


def _record(state, name, result=None):
    async def fake(*_a, **_kw):
        state.calls.append(name)
        await asyncio.sleep(0)
        return result

    return fake


def _record_sync(state, name, result=None):
    def fake(*_a, **_kw):
        state.calls.append(name)
        return result

    return fake


def _spy_admission(state, monkeypatch):
    """Record when the operation is admitted: `maintenance.begin` once it exists, the base's
    `worker_held` (entered right after the lock) before it."""
    m = _maintenance()
    if m is not None:
        real = m.begin

        def begin(*a, **kw):
            state.admitted.append(True)
            return real(*a, **kw)

        monkeypatch.setattr(m, "begin", begin)
        return
    real_held = state.app.worker_held

    def held():
        state.admitted.append(True)
        return real_held()

    monkeypatch.setattr(state.app, "worker_held", held)


class _Upload:
    filename = "invented-backup.zip"

    async def read(self) -> bytes:
        await asyncio.sleep(0)
        return b"PK invented bytes"

    async def close(self) -> None:
        return None


class _Request:
    async def form(self):
        return {"backup_file": _Upload()}


def _fake_restore_steps(state, monkeypatch, *, refuse_at_wait: bool, refuse_at_stop: bool = False):
    from kestrel.services import backup as backup_mod
    from kestrel.services import import_draft
    from kestrel.services import reset as reset_mod
    from kestrel.web import auth as auth_mod

    result = SimpleNamespace(parts_failed=[], summary_lines=lambda: ["Invented summary line."])
    monkeypatch.setattr(backup_mod, "check_backup", _record_sync(state, "check_backup"))
    monkeypatch.setattr(
        backup_mod, "restore_while_running", _record(state, "restore_while_running", result)
    )
    monkeypatch.setattr(auth_mod, "reset_cache", _record_sync(state, "reset_cache"))
    monkeypatch.setattr(auth_mod, "ensure_tunnel_key", _record(state, "ensure_tunnel_key"))
    monkeypatch.setattr(reset_mod, "_forget_caches", _record_sync(state, "_forget_caches"))
    monkeypatch.setattr(import_draft, "new_epoch", _record_sync(state, "new_epoch", "e-1"))
    _fake_seeds(state, monkeypatch)
    if refuse_at_wait:
        monkeypatch.setattr(state.app, "wait_for_idle_cycle", _record(state, "wait", False))
    if refuse_at_stop:  # #163 A3: a loop did not return by the deadline (design 3 step 5)
        monkeypatch.setattr(state.app, "stop_parked_loops", _record(state, "stop", False))


def _fake_reset_steps(state, monkeypatch, *, refuse_at_wait: bool, refuse_at_stop: bool = False):
    from kestrel import paths
    from kestrel.services import backup as backup_mod
    from kestrel.services import reset as reset_mod

    def create_backup(out):
        state.calls.append("create_backup")
        made = Path(out) / f"invented-backup-{len(state.calls)}.zip"
        made.write_bytes(b"PK")
        return made

    async def empty_tables(_sm, on_emptied=None, *, keep_keys=None):
        state.calls.append("_empty_tables")
        await asyncio.sleep(0)
        if on_emptied is not None:
            on_emptied()
        return 3

    monkeypatch.setattr(backup_mod, "create_backup", create_backup)
    monkeypatch.setattr(reset_mod, "_empty_tables", empty_tables)
    monkeypatch.setattr(
        reset_mod, "_clear_files", _record_sync(state, "_clear_files", ([], [], []))
    )
    monkeypatch.setattr(paths, "seed_config", _record_sync(state, "seed_config"))
    monkeypatch.setattr(reset_mod, "_forget_caches", _record_sync(state, "_forget_caches"))
    _fake_seeds(state, monkeypatch)
    if refuse_at_wait:
        monkeypatch.setattr(state.app, "wait_for_idle_cycle", _record(state, "wait", False))
    if refuse_at_stop:  # #163 A3: a loop did not return by the deadline (design 3 step 5)
        monkeypatch.setattr(state.app, "stop_parked_loops", _record(state, "stop", False))


def _fake_seeds(state, monkeypatch):
    for name in ("_seed_shipped_sources", "_seed_shipped_layouts", "_load_enabled_tracks"):
        monkeypatch.setattr(state.app, name, _record(state, name))


def _start(path: str):
    """The request, as a coroutine function: the restore route handler, or reset_in_app."""
    if path == "restore":
        from kestrel.web.pages import settings as settings_page

        return lambda: settings_page.restore_from_upload(_Request())
    from kestrel.services import reset as reset_mod

    return lambda: reset_mod.reset_in_app(None, keep_keys=True)


DESTRUCTIVE = {"restore": "restore_while_running", "reset": "_empty_tables"}


async def _drive(start, cancel_at=frozenset(), limit=100_000) -> tuple[asyncio.Task, int]:
    """Run the request as a task, one `sleep(0)` per step, cancelling it at the given steps.
    Returns the task and how many steps it took to end."""
    task = asyncio.ensure_future(start())
    k = 0
    while not task.done():
        await asyncio.sleep(0)
        k += 1
        if k in cancel_at:
            task.cancel()
        assert k < limit, "the request never ended"
    if not task.cancelled():
        task.exception()  # retrieved: a refused reset raises ResetBusy by design
    return task, k


async def _settle(state, bound: int) -> None:
    """Step until nothing else runs and no scratch folder is left, at most `bound` steps."""
    me = asyncio.current_task()
    for _ in range(bound):
        others = [t for t in asyncio.all_tasks() if t is not me and not t.done()]
        if not others and not _closed() and not _scratch_left(state):
            return
        await asyncio.sleep(0)


# --- T1 -----------------------------------------------------------------------------------------


async def test_a_reset_refused_for_another_owner_makes_no_backup(maint, monkeypatch):
    from kestrel.services import reset as reset_mod

    _fake_reset_steps(maint, monkeypatch, refuse_at_wait=False)
    out = reset_mod.backup_dir()
    out.mkdir(parents=True, exist_ok=True)
    before = sorted(p.name for p in out.iterdir())
    undo = await _hold_maintenance()
    try:
        with pytest.raises(reset_mod.ResetBusy) as caught:
            await reset_mod.reset_in_app(None, keep_keys=True)
    finally:
        await undo()
    assert caught.value.code == "DAT-003"
    after = sorted(p.name for p in out.iterdir())
    assert after == before, (
        f"a refused reset wrote a backup anyway: {sorted(set(after) - set(before))}"
    )
    assert "_empty_tables" not in maint.calls


# --- T2 -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "outcome", ["success", "refused at the wait", "refused at the stop-and-await"]
)
@pytest.mark.parametrize("path", ["restore", "reset"])
async def test_a_cancelled_request_does_not_stop_an_admitted_operation(
    path, outcome, maint, monkeypatch
):
    from structlog.testing import capture_logs

    fake = _fake_restore_steps if path == "restore" else _fake_reset_steps
    fake(maint, monkeypatch, refuse_at_wait=outcome == "refused at the wait",
         refuse_at_stop=outcome == "refused at the stop-and-await")
    _spy_admission(maint, monkeypatch)
    start = _start(path)
    destructive = DESTRUCTIVE[path]

    _, k_total = await _drive(start)
    await _settle(maint, 1000)
    baseline = list(maint.calls)
    assert baseline.count(destructive) == (1 if outcome == "success" else 0), baseline
    assert maint.admitted, "the uncancelled run never reached begin"

    passes = [frozenset({k}) for k in range(1, k_total + 1)]
    passes += [frozenset({k, k + 1}) for k in range(1, k_total + 1)]
    for cancel_at in passes:
        maint.calls.clear()
        maint.admitted.clear()
        with capture_logs() as logs:
            await _drive(start, cancel_at)
            await _settle(maint, 10 * k_total)
        where = f"{path}, {outcome}, cancelled at step(s) {sorted(cancel_at)}"
        assert not _closed(), f"the hold stayed closed: {where}"
        assert _owner() is None, f"an owner was left: {where}"
        assert not maint.app.is_paused(), f"the worker stayed paused: {where}"
        # Admitted: the uncancelled outcome. Not admitted: the destructive step never ran.
        reached = maint.calls == baseline if maint.admitted else destructive not in maint.calls
        assert reached, (
            f"admitted={bool(maint.admitted)}: an admitted operation did not reach the "
            f"uncancelled outcome, or a destructive step ran without begin: {where}: "
            f"{maint.calls} != {baseline}"
        )
        assert not _scratch_left(maint), f"the restore scratch folder was left: {where}"
        events = [e.get("event") for e in logs]
        assert "restore_failed" not in events, f"restore_failed logged: {where}"


# --- T3 -----------------------------------------------------------------------------------------


def _assigns_owner(node: ast.AST) -> bool:
    targets: list[ast.AST] = []
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AugAssign | ast.AnnAssign):
        targets = [node.target]
    for t in targets:
        if isinstance(t, ast.Name) and t.id == "_owner":
            return True
        if isinstance(t, ast.Attribute) and t.attr == "_owner":
            return True
    return False


def _is_task(target: str) -> bool:
    return target == "task" or target.endswith(".task")


def _has_await(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Await) for n in ast.walk(node))


def test_only_begin_closes_and_only_run_finally_reopens():
    module = KESTREL / "services" / "maintenance.py"
    assert module.exists(), "kestrel/services/maintenance.py (the one owner) does not exist"
    tree = ast.parse(module.read_text(encoding="utf-8"))
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}

    begin = funcs.get("begin")
    assert isinstance(begin, ast.FunctionDef), "begin must be a plain def"
    assert not _has_await(begin), "begin awaits: the owner check and the close must be one step"

    run = funcs.get("_run")
    assert isinstance(run, ast.AsyncFunctionDef), "_run must be a coroutine function"
    tries = [n for n in ast.walk(run) if isinstance(n, ast.Try) and n.finalbody]
    assert tries, "_run has no finally"
    final = tries[0].finalbody
    clear_at = next((i for i, s in enumerate(final) if _assigns_owner(s)), None)
    resolve_at = next((i for i, s in enumerate(final) if "finished" in ast.unparse(s)), None)
    first_await = next((i for i, s in enumerate(final) if _has_await(s)), len(final))
    assert clear_at is not None, "_run's finally does not clear the owner"
    assert resolve_at is not None, "_run's finally does not resolve finished"
    assert clear_at < first_await and resolve_at < first_await, (
        "an await comes before the owner is cleared and finished resolved"
    )

    allowed = {id(n) for n in ast.walk(begin)} | {id(n) for s in final for n in ast.walk(s)}
    # #163 A4 (review note on A1): the one other reopen, for a `_run` cancelled before its first
    # step, whose `finally` never runs. Synchronous, and only while that operation still owns.
    reopen = funcs.get("_reopen_if_never_ran")
    assert isinstance(reopen, ast.FunctionDef), "_reopen_if_never_ran must be a plain def"
    guards = [n for n in ast.walk(reopen)
              if isinstance(n, ast.If) and ast.unparse(n.test) == "_owner is op"]
    assert guards and any(_assigns_owner(s) for s in guards[0].body), (
        "_reopen_if_never_ran clears the owner other than under `if _owner is op`"
    )
    allowed |= {id(n) for n in ast.walk(guards[0])}
    module_level = {id(n) for n in tree.body if isinstance(n, ast.AnnAssign | ast.Assign)}
    for path in sorted(KESTREL.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        nodes = list(ast.walk(tree if path == module else ast.parse(source)))
        for n in nodes:
            if not _assigns_owner(n):
                continue
            if path == module and (id(n) in allowed or id(n) in module_level):
                continue
            rel = path.relative_to(ROOT)
            pytest.fail(f"{rel}:{n.lineno} assigns the maintenance owner outside begin and _run")
        for n in nodes:
            name = (
                n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute) else ""
            )
            assert name not in {"worker_held", "maintenance_lock"}, (
                f"{path.relative_to(ROOT)}:{n.lineno} still names {name}"
            )

    app_tree = ast.parse((KESTREL / "web" / "app.py").read_text(encoding="utf-8"))
    assert not [n for n in ast.walk(app_tree) if isinstance(n, ast.Name) and n.id == "_holds"], (
        "kestrel/web/app.py still counts holds in _holds"
    )

    cancels = [
        f"kestrel/{rel}:{n.lineno} ({ast.unparse(n.func.value)}.cancel())"
        for rel in ("services/maintenance.py", "web/pages/settings.py", "services/reset.py")
        for n in ast.walk(ast.parse((KESTREL / rel).read_text(encoding="utf-8")))
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "cancel"
        and _is_task(ast.unparse(n.func.value))
    ]
    assert not cancels, f"an operation's task is cancelled: {cancels}"


# --- T4 -----------------------------------------------------------------------------------------


async def test_a_tray_resume_does_not_reopen_and_a_second_op_is_refused(maint):
    m = _maintenance()
    assert m is not None, "no maintenance coordinator (kestrel.services.maintenance)"
    app_mod = maint.app
    release = asyncio.Event()

    async def body() -> str:
        await release.wait()
        return "done"

    op = m.begin("restore", body)
    try:
        app_mod.set_paused(False)  # the tray's Resume, mid-restore
        assert app_mod.is_paused(), "a tray Resume reopened the hold"
        with pytest.raises(m.Busy):
            m.begin("reset", body)
        assert m.owner() is op, "a refused second begin changed the owner"
    finally:
        release.set()
        assert await op.task == "done"
    assert await op.finished == "done"
    assert not app_mod.is_paused(), "the hold stayed closed after the operation ended"


# --- T5 (preserved: green on the base, and after A1 only because of the app-stopping check) -----


@pytest.mark.parametrize("path", ["restore", "reset"])
async def test_a_quit_during_the_wait_changes_nothing(path, maint, monkeypatch):
    fake = _fake_restore_steps if path == "restore" else _fake_reset_steps
    fake(maint, monkeypatch, refuse_at_wait=False)
    real_wait = maint.app.wait_for_idle_cycle
    waiting: list[float] = []

    async def wait(limit: float) -> bool:
        waiting.append(limit)
        return await real_wait(limit)

    monkeypatch.setattr(maint.app, "wait_for_idle_cycle", wait)
    maint.app._cycle_idle.clear()  # a worker cycle is still running
    app_stop = asyncio.Event()
    maint.app._work_loops["app_stop"] = app_stop
    request = asyncio.ensure_future(_start(path)())
    for _ in range(10_000):
        if waiting:
            break
        await asyncio.sleep(0)
    assert waiting, f"the {path} never reached the wait for the cycle"

    app_stop.set()  # what a quit does: the app's stop, then the request cut
    request.cancel()
    await asyncio.wait([request])
    maint.app._cycle_idle.set()
    await _settle(maint, 10_000)

    assert DESTRUCTIVE[path] not in maint.calls, f"a quit during the wait let the {path} run"
    assert not _closed(), "the hold stayed closed after the quit"
    assert not _scratch_left(maint), "the restore scratch folder was left"
