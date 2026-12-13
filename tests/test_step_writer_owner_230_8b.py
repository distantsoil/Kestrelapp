"""#230 step 8b (D-ARCH-20): one writer for the step and server rows.

Invariant: no row of llm.tiers.*, llm.hosted_tiers.* or llm.backends.* is written except by
kestrel.llm.consent (assign_step, unassign_step, set_local_model, save_backend, remove_backend,
set_backend_option, and the pure assign_step_rows and backend_option_row for the rows setup and
Connect write in one batch), and each writes the same keys, values and order the old site wrote.
Assigning a step turns nothing on: the switch rows are step 8a's and are not written here.

The write sites before this step (37 in 7 files, scripts/inventory.py consent_write_sites at
1cb763f7): web/pages/settings.py 12, services/hosted_models.py 8, services/lan_servers.py 6,
setup.py 5, cli.py 2, services/hosted_connect.py 2, web/pages/models_ui.py 2. All rows, names and
values here are invented.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import make_async_engine
from kestrel.db.models import Setting
from tests.owner_writes_230 import OWNER_FILE, load_inventory, tree, writers_outside_owner

inv = load_inventory()
pytestmark = pytest.mark.usefixtures("_isolate_data_home")

OTHER = {"ui.theme": "dark", "llm.hosted_mode.enabled": False, "llm.mode": "local"}
OWNER_NAMES = ("assign_step", "unassign_step", "set_local_model", "save_backend",
               "remove_backend", "set_backend_option", "assign_step_rows", "backend_option_row")


def test_the_owner_has_the_step_functions():
    from kestrel.llm import consent

    for name in OWNER_NAMES:
        assert callable(getattr(consent, name, None)), f"kestrel.llm.consent.{name} is missing"


def test_no_step_row_is_written_outside_the_owner():
    assert writers_outside_owner(inv, "steps") == []


def test_a_scratch_second_step_writer_is_named_by_file_and_line(tmp_path):
    root = tree(tmp_path, {
        OWNER_FILE:
            'async def assign_step(s, t):\n    await _put(s, f"llm.tiers.{t}.model", "m")\n',
        "kestrel/services/__init__.py": "",
        "kestrel/services/scratch.py":
            'async def sneak(s, t):\n    await _put(s, f"llm.hosted_tiers.{t}.backend", "b")\n',
    })
    assert writers_outside_owner(inv, "steps", root) == ["kestrel/services/scratch.py:2 in sneak"]


def test_a_scratch_server_row_writer_is_also_named(tmp_path):
    root = tree(tmp_path, {
        "kestrel/web/__init__.py": "",
        "kestrel/web/scratch.py":
            'async def sneak(s, n):\n    await _put(s, f"llm.backends.{n}", {})\n',
    })
    assert writers_outside_owner(inv, "steps", root) == ["kestrel/web/scratch.py:2 in sneak"]


@pytest.mark.parametrize("call", [
    '_write_row(s, f"llm.tiers.{t}.model", "m")',
    '_drop_row(s, f"llm.backends.{t}")',
])
def test_the_owners_row_helpers_called_from_elsewhere_are_named(tmp_path, call):
    """The owner writes through _write_row and _drop_row; a module that borrowed either one to
    write a step row itself is a second writer and is found."""
    root = tree(tmp_path, {
        "kestrel/web/__init__.py": "",
        "kestrel/web/scratch.py": f"async def sneak(s, t):\n    await {call}\n",
    })
    assert writers_outside_owner(inv, "steps", root) == ["kestrel/web/scratch.py:2 in sneak"]


# ---- the pure rows ----------------------------------------------------------------------------


@pytest.mark.parametrize("tier, online, expected", [
    ("tier1", False, [("llm.tiers.tier1.backend", "svc"), ("llm.tiers.tier1.model", "m-1")]),
    ("tier1", True,
     [("llm.hosted_tiers.tier1.backend", "svc"), ("llm.hosted_tiers.tier1.model", "m-1")]),
    # The deeper read is online in both modes and has always lived in the first set.
    ("frontier", True,
     [("llm.tiers.frontier.backend", "svc"), ("llm.tiers.frontier.model", "m-1")]),
    ("frontier", False,
     [("llm.tiers.frontier.backend", "svc"), ("llm.tiers.frontier.model", "m-1")]),
])
def test_assign_step_rows_are_backend_then_model_in_the_right_set(tier, online, expected):
    from kestrel.llm import consent

    assert list(consent.assign_step_rows(tier, "svc", "m-1", online=online).items()) == expected


@pytest.mark.parametrize("option, value, key", [
    ("protocol", "messages", "llm.backends.svc.protocol"),
    ("zdr", True, "llm.backends.svc.hosted.zdr"),
    ("data_collection", "deny", "llm.backends.svc.hosted.data_collection"),
    ("reasoning_effort", None, "llm.backends.svc.hosted.reasoning_effort"),
])
def test_backend_option_row_is_the_one_row(option, value, key):
    from kestrel.llm import consent

    assert consent.backend_option_row("svc", option, value) == {key: value}


@pytest.mark.parametrize("option", ["", "api_key", "base_url", "hosted", "hosted.zdr", "zdr.x",
                                    "protocol\n", "data_collection ", "prótocol"])
def test_an_option_outside_the_closed_set_is_refused_with_a_fixed_message(option):
    from kestrel.llm import consent

    with pytest.raises(ValueError) as exc:
        consent.backend_option_row("svc", option, "x")
    assert str(exc.value) == "not a backend option this writer stores"
    rec = _Recorder()
    with pytest.raises(ValueError):
        asyncio.run(consent.set_backend_option(rec, "svc", option, "x"))
    assert rec.added == [] and rec.deleted == []


# ---- the async writers ------------------------------------------------------------------------


def _run(fn, seed: dict) -> dict:
    """Empty the settings, seed `seed`, run `fn(session)`, commit, and return every stored row
    (so one test may call this more than once)."""
    migrate.run_migrations()

    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            maker = async_sessionmaker(engine, expire_on_commit=False)
            async with maker() as s:
                await s.execute(delete(Setting))
                for k, v in seed.items():
                    s.add(Setting(key=k, value=v))
                await s.commit()
            async with maker() as s:
                await fn(s)
                await s.commit()
            async with maker() as s:
                return {r.key: r.value for r in (await s.execute(select(Setting))).scalars()}
        finally:
            await engine.dispose()

    return asyncio.run(go())


class _Recorder:
    """Stands in for a session: records each row as it is written or removed, in order."""

    def __init__(self, held: dict | None = None) -> None:
        self.held = {k: Setting(key=k, value=v) for k, v in (held or {}).items()}
        self.added: list[tuple[str, object]] = []
        self.deleted: list[str] = []

    async def get(self, _model, key):
        return self.held.get(key)

    def add(self, row) -> None:
        self.added.append((row.key, row.value))

    async def delete(self, row) -> None:
        self.deleted.append(row.key)


def test_assign_step_writes_backend_then_model():
    from kestrel.llm import consent

    rec = _Recorder()
    asyncio.run(consent.assign_step(rec, "tier2", "svc", "m-2", online=True))
    assert rec.added == [("llm.hosted_tiers.tier2.backend", "svc"),
                         ("llm.hosted_tiers.tier2.model", "m-2")]
    assert rec.deleted == []


@pytest.mark.parametrize("seed", [
    {}, {"llm.tiers.tier1.backend": "old", "llm.tiers.tier1.model": "old-m"}])
def test_assign_step_stores_both_rows_and_leaves_the_rest(seed):
    from kestrel.llm import consent

    keep = {**OTHER, "llm.hosted_tiers.tier1.model": "other-set", "llm.tiers.tier2.model": "t2"}
    stored = _run(lambda s: consent.assign_step(s, "tier1", "svc", "m-1", online=False),
                  {**keep, **seed})
    assert stored == {**keep, "llm.tiers.tier1.backend": "svc", "llm.tiers.tier1.model": "m-1"}


def test_unassign_step_removes_backend_then_model_and_only_them():
    from kestrel.llm import consent

    pair = {"llm.hosted_tiers.docsel.backend": "svc", "llm.hosted_tiers.docsel.model": "m-3"}
    rec = _Recorder(pair)
    asyncio.run(consent.unassign_step(rec, "docsel", online=True))
    assert rec.deleted == list(pair) and rec.added == []
    keep = {**OTHER, "llm.tiers.docsel.model": "local-m", "llm.hosted_tiers.tier1.model": "x"}
    assert _run(lambda s: consent.unassign_step(s, "docsel", online=True), {**keep, **pair}) == keep


def test_unassign_step_twice_and_on_no_rows_is_the_same_as_once():
    from kestrel.llm import consent

    async def twice(s):
        await consent.unassign_step(s, "tier1", online=False)
        await consent.unassign_step(s, "tier1", online=False)

    seed = {**OTHER, "llm.tiers.tier1.backend": "svc", "llm.tiers.tier1.model": "m-1"}
    assert _run(twice, seed) == OTHER
    assert _run(twice, OTHER) == OTHER


def test_set_local_model_writes_only_the_model_row_and_none_removes_it():
    from kestrel.llm import consent

    rec = _Recorder()
    asyncio.run(consent.set_local_model(rec, "tier1", "kestrel-tier1-x"))
    assert rec.added == [("llm.tiers.tier1.model", "kestrel-tier1-x")] and rec.deleted == []
    seed = {**OTHER, "llm.tiers.tier1.backend": "lan_box", "llm.tiers.tier1.model": "old",
            "llm.hosted_tiers.tier1.model": "online-m"}
    put = _run(lambda s: consent.set_local_model(s, "tier1", "kestrel-tier1-x"), seed)
    assert put == {**seed, "llm.tiers.tier1.model": "kestrel-tier1-x"}
    gone = _run(lambda s: consent.set_local_model(s, "tier1", None), seed)
    assert gone == {k: v for k, v in seed.items() if k != "llm.tiers.tier1.model"}


def test_save_and_remove_backend_touch_only_that_server_row():
    from kestrel.llm import consent

    row = {"base_url": "http://192.168.7.7:9000", "external": False, "server_kind": "other"}
    rec = _Recorder()
    asyncio.run(consent.save_backend(rec, "lan_box", row))
    assert rec.added == [("llm.backends.lan_box", row)]
    seed = {**OTHER, "llm.backends.lan_other": {"base_url": "http://192.168.7.8:9000"},
            "llm.backends.lan_box.protocol": "messages"}
    saved = _run(lambda s: consent.save_backend(s, "lan_box", row), seed)
    assert saved == {**seed, "llm.backends.lan_box": row}
    assert _run(lambda s: consent.remove_backend(s, "lan_box"), saved) == seed
    assert _run(lambda s: consent.remove_backend(s, "lan_box"), seed) == seed


def test_set_backend_option_stores_the_one_row():
    from kestrel.llm import consent

    rec = _Recorder()
    asyncio.run(consent.set_backend_option(rec, "svc", "data_collection", "allow"))
    assert rec.added == [("llm.backends.svc.hosted.data_collection", "allow")]
    seed = {**OTHER, "llm.backends.svc.hosted.zdr": True}
    stored = _run(lambda s: consent.set_backend_option(s, "svc", "reasoning_effort", None),
                  seed)
    assert stored == {**seed, "llm.backends.svc.hosted.reasoning_effort": None}


def test_no_step_writer_touches_a_switch_or_run_card_row():
    """Assigning a step turns nothing on: after every writer here has run, the rows that say
    whether online models are on are the ones that were seeded."""
    from kestrel.llm import consent

    switch = {"llm.hosted_mode.enabled": False, "llm.hosted_mode.acknowledged_at": None,
              "llm.mode": "local", "setup.run_choice": "local"}

    async def every(s):
        await consent.assign_step(s, "tier1", "svc", "m-1", online=True)
        await consent.assign_step(s, "frontier", "svc", "m-9", online=True)
        await consent.set_local_model(s, "tier2", "kestrel-tier2-x")
        await consent.save_backend(s, "svc", {"external": True})
        await consent.set_backend_option(s, "svc", "protocol", "responses")
        await consent.unassign_step(s, "tier1", online=True)
        await consent.remove_backend(s, "svc")

    stored = _run(every, switch)
    assert {k: stored[k] for k in switch} == switch
    assert sorted(set(stored) - set(switch)) == [
        "llm.backends.svc.protocol", "llm.tiers.frontier.backend", "llm.tiers.frontier.model",
        "llm.tiers.tier2.model"]


# ---- the callers keep their rows --------------------------------------------------------------


def test_setup_hosted_rows_hold_the_step_rows_in_the_old_order():
    """`kestrel setup --hosted` and Connect write setup.hosted_rows: each routed step's backend
    then model, in HOSTED_ROUTES order, the deeper read in the first set and the rest in the
    online set, as before."""
    from kestrel import setup as setup_mod
    from kestrel.config import get_settings
    from kestrel.llm import providers as prov

    backend = get_settings().llm.backends["frontier"]
    picks = {t: prov.ModelInfo(id=f"vendor/model-{t}") for t in setup_mod.PICK_TIERS}
    rows = setup_mod.hosted_rows("frontier", backend, picks, "2026-01-02T03:04:05+00:00",
                                 terms={"invented": 1})
    expected = []
    for tier, pick in setup_mod.HOSTED_ROUTES:
        head = "llm.tiers" if tier == "frontier" else "llm.hosted_tiers"
        expected += [(f"{head}.{tier}.backend", "frontier"),
                     (f"{head}.{tier}.model", f"vendor/model-{pick}")]
    assert [kv for kv in rows.items() if kv[0].startswith(("llm.tiers.", "llm.hosted_tiers."))] \
        == expected


def _lan_settings(tiers: dict[str, str]):
    backend = SimpleNamespace(location="lan", base_url="http://192.168.7.7:9000")
    return SimpleNamespace(llm=SimpleNamespace(
        backends={"lan_box": backend, "lan_other": backend},
        tiers={t: SimpleNamespace(backend=b) for t, b in tiers.items()}))


def test_lan_assign_tier_and_reset_tier_write_the_first_set():
    from kestrel.services import lan_servers as lan

    rec = _Recorder()
    ok, _msg = asyncio.run(lan.assign_tier(rec, _lan_settings({}), "tier1", "lan_box", " m-1 "))
    assert ok is True
    assert rec.added == [("llm.tiers.tier1.backend", "lan_box"), ("llm.tiers.tier1.model", "m-1")]
    seed = {**OTHER, "llm.tiers.tier1.backend": "lan_box", "llm.tiers.tier1.model": "m-1",
            "llm.hosted_tiers.tier1.model": "online-m"}
    assert _run(lambda s: lan.reset_tier(s, "tier1"), seed) == {
        **OTHER, "llm.hosted_tiers.tier1.model": "online-m"}


def test_lan_remove_server_drops_its_steps_and_its_row_and_nothing_else(monkeypatch):
    from kestrel.llm import providers as prov
    from kestrel.services import lan_servers as lan

    monkeypatch.setattr(prov, "write_secret", lambda env, value: None)
    seed = {**OTHER,
            "llm.backends.lan_box": {"base_url": "http://192.168.7.7:9000"},
            "llm.backends.lan_other": {"base_url": "http://192.168.7.8:9000"},
            "llm.tiers.tier1.backend": "lan_box", "llm.tiers.tier1.model": "m-1",
            "llm.tiers.tier2.backend": "lan_other", "llm.tiers.tier2.model": "m-2"}
    settings = _lan_settings({"tier1": "lan_box", "tier2": "lan_other"})
    stored = _run(lambda s: lan.remove_server(s, settings, "lan_box"), seed)
    assert stored == {k: v for k, v in seed.items()
                      if k not in ("llm.backends.lan_box", "llm.tiers.tier1.backend",
                                   "llm.tiers.tier1.model")}


@pytest.mark.parametrize("default, expected", [
    ({"backend": "svc", "model": "default-m"},
     {"llm.hosted_tiers.tier1.backend": "svc", "llm.hosted_tiers.tier1.model": "default-m"}),
    (None, {}),
])
def test_reset_override_restores_the_default_rows_or_removes_them(default, expected):
    from kestrel.services import hosted_models as hm

    seed = {**OTHER, "llm.hosted_tiers.tier1.backend": "svc",
            "llm.hosted_tiers.tier1.model": "override-m",
            "llm.hosted_tiers.tier2.model": "untouched",
            hm.DEFAULTS_KEY: {"tier1": default},
            hm.OVERRIDES_KEY: {"tier1": {"backend": "svc", "model": "override-m"}}}

    async def go(s):
        assert (await hm.reset_override(s, "tier1"))[0] is True

    stored = _run(go, seed)
    assert stored == {**OTHER, "llm.hosted_tiers.tier2.model": "untouched",
                      hm.DEFAULTS_KEY: {"tier1": default}, hm.OVERRIDES_KEY: {}, **expected}


@pytest.mark.parametrize("before, new", [
    ({}, "kestrel-tier1-new"),
    ({"llm.tiers.tier1.model": "kestrel-tier1-old"}, "kestrel-tier1-new"),
    ({"llm.tiers.tier1.model": "kestrel-tier1-old"}, None),
])
def test_undo_restores_the_rows_the_owner_changed(before, new):
    """The Models page Undo token still puts back exactly the rows a change wrote."""
    from kestrel.llm import consent
    from kestrel.web.pages import models_ui

    seed = {**OTHER, "llm.tiers.tier1.backend": "ollama", **before}

    async def change_then_undo(s):
        snap = await models_ui.snapshot(s, "tier1", None)
        await consent.set_local_model(s, "tier1", new)
        token = await models_ui.store_snapshot(s, "tier1", snap)
        await s.commit()
        assert await models_ui.undo_tier(s, "tier1", token) is True

    assert _run(change_then_undo, seed) == seed


# ---- call sites no earlier test pinned (each survived a one-line mutation before these) -------


def _stored() -> dict:
    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine)() as s:
                return {r.key: r.value for r in (await s.execute(select(Setting))).scalars()}
        finally:
            await engine.dispose()

    return asyncio.run(go())


def test_cli_provider_use_writes_the_deeper_read_backend_then_model():
    from typer.testing import CliRunner

    from kestrel.cli import app
    from kestrel.db.engine import reset_engine

    migrate.run_migrations(paths.db_path())
    asyncio.run(reset_engine())
    try:
        result = CliRunner().invoke(app, ["provider", "use", "frontier", "vendor/model-deep"])
    finally:
        asyncio.run(reset_engine())
    assert result.exit_code == 0, result.output
    steps = [kv for kv in _stored().items()
             if kv[0].startswith(("llm.tiers.", "llm.hosted_tiers."))]
    assert steps == [("llm.tiers.frontier.backend", "frontier"),
                     ("llm.tiers.frontier.model", "vendor/model-deep")]


@pytest.mark.parametrize("protocol, expected", [
    ("messages", {"llm.backends.openmodel.protocol": "messages"}),
    ("responses", {"llm.backends.openmodel.protocol": "responses"}),
    ("something-else", {}),
    ("", {}),
])
def test_settings_deeper_read_form_stores_only_a_listed_protocol(protocol, expected):
    from tests.test_hosted_mode import _fresh_app

    client = _fresh_app()
    r = client.post("/settings/hosted/model", data={
        "backend": "openmodel", "model": "vendor/model-deep", "protocol": protocol})
    assert r.status_code == 200
    stored = _stored()
    assert {k: v for k, v in stored.items() if k.startswith("llm.backends.")} == expected
    assert (stored["llm.tiers.frontier.backend"], stored["llm.tiers.frontier.model"]) == (
        "openmodel", "vendor/model-deep")


def test_connect_stores_allow_for_free_models_and_deny_when_going_back_to_paid(monkeypatch):
    """Connect's privacy row follows the model choice: free models need allow; a later connect
    without free models goes back to deny."""
    import respx
    from httpx import Response

    from tests.test_hosted_mode import _fresh_app

    base = "https://openrouter.ai/api/v1"
    free = {"prompt": "0", "completion": "0"}
    paid = {"prompt": "0.000003", "completion": "0.000015"}
    models = {"data": [
        {"id": f"vendor/{name}", "context_length": 64000, "pricing": price,
         "supported_parameters": ["structured_outputs"]}
        for name, price in (("free-a", free), ("free-b", free), ("paid-a", paid),
                            ("paid-b", paid))]}
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented-not-a-key")
    client = _fresh_app()
    key = "llm.backends.frontier.hosted.data_collection"

    def connect(data: dict) -> None:
        with respx.mock as router:
            router.get(f"{base}/key").mock(
                return_value=Response(200, json={"data": {"label": "k", "is_free_tier": False}}))
            router.get(f"{base}/models").mock(return_value=Response(200, json=models))
            r = client.post("/settings/hosted/connect",
                            data={"provider": "openrouter", "ack": "on", **data})
        assert "Connected to OpenRouter" in r.text

    assert key not in _stored()
    connect({"free_only": "on", "allow_training": "on"})
    assert _stored()[key] == "allow"
    connect({})
    assert _stored()[key] == "deny"


# ---- review round 1: a repeated assignment keeps its timestamp; the key outlives a failed delete


OLD_STAMP = "2026-01-02T03:04:05+00:00"


def _stamps(fn, seed: dict) -> dict:
    """Seed `seed` with OLD_STAMP on every row, run `fn(session)`, commit, and return each row's
    (value, whether its timestamp is still OLD_STAMP)."""
    migrate.run_migrations()

    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            maker = async_sessionmaker(engine, expire_on_commit=False)
            async with maker() as s:
                await s.execute(delete(Setting))
                for k, v in seed.items():
                    s.add(Setting(key=k, value=v, updated_at=OLD_STAMP))
                await s.commit()
            async with maker() as s:
                await fn(s)
                await s.commit()
            async with maker() as s:
                return {r.key: (r.value, r.updated_at == OLD_STAMP)
                        for r in (await s.execute(select(Setting))).scalars()}
        finally:
            await engine.dispose()

    return asyncio.run(go())


def test_cli_provider_use_twice_leaves_the_rows_and_their_timestamps_alone():
    """`kestrel provider use` with what is already stored writes nothing, as before step 8b."""
    from typer.testing import CliRunner

    from kestrel.cli import app
    from kestrel.db.engine import reset_engine

    seed = {"llm.tiers.frontier.backend": "frontier",
            "llm.tiers.frontier.model": "vendor/model-deep"}

    async def nothing(_s):
        return None

    assert _stamps(nothing, seed) == {k: (v, True) for k, v in seed.items()}
    asyncio.run(reset_engine())
    try:
        result = CliRunner().invoke(app, ["provider", "use", "frontier", "vendor/model-deep"])
    finally:
        asyncio.run(reset_engine())
    assert result.exit_code == 0, result.output

    async def read():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine)() as s:
                return {r.key: (r.value, r.updated_at == OLD_STAMP)
                        for r in (await s.execute(select(Setting))).scalars()}
        finally:
            await engine.dispose()

    assert asyncio.run(read()) == {k: (v, True) for k, v in seed.items()}


def test_the_models_page_pick_of_the_stored_model_keeps_its_timestamp():
    from kestrel.llm import consent

    seed = {"llm.tiers.tier1.model": "kestrel-tier1-x"}
    same = _stamps(lambda s: consent.set_local_model(s, "tier1", "kestrel-tier1-x"), seed)
    assert same == {"llm.tiers.tier1.model": ("kestrel-tier1-x", True)}
    other = _stamps(lambda s: consent.set_local_model(s, "tier1", "kestrel-tier1-y"), seed)
    assert other == {"llm.tiers.tier1.model": ("kestrel-tier1-y", False)}


def test_assign_step_restamps_a_repeat_only_for_the_forms_that_always_did():
    """The Settings and network forms stamped a row they saved again unchanged (their _set and
    _put did); the command line did not. Both stamp a real change."""
    from kestrel.llm import consent

    seed = {"llm.tiers.frontier.backend": "svc", "llm.tiers.frontier.model": "m-1"}
    keys = list(seed)
    form = _stamps(lambda s: consent.assign_step(s, "frontier", "svc", "m-1", online=True), seed)
    assert [form[k] for k in keys] == [("svc", False), ("m-1", False)]
    quiet = _stamps(lambda s: consent.assign_step(s, "frontier", "svc", "m-1", online=True,
                                                  stamp=False), seed)
    assert [quiet[k] for k in keys] == [("svc", True), ("m-1", True)]
    changed = _stamps(lambda s: consent.assign_step(s, "frontier", "svc", "m-2", online=True,
                                                    stamp=False), seed)
    assert [changed[k] for k in keys] == [("svc", True), ("m-2", False)]


def test_a_failed_delete_of_the_server_row_leaves_its_key_alone(monkeypatch):
    """lan_servers.remove_server clears the server's key only once its row's delete has gone to
    the database: a delete that fails raises there, with the key untouched and the row kept."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from kestrel.llm import providers as prov
    from kestrel.services import lan_servers as lan

    cleared: list[tuple[str, str]] = []
    monkeypatch.setattr(prov, "write_secret", lambda env, value: cleared.append((env, value)))
    seed = {"llm.backends.lan_box": {"base_url": "http://192.168.7.7:9000"}}
    settings = _lan_settings({})
    migrate.run_migrations()

    async def go(fail: bool):
        engine = make_async_engine(paths.db_path())
        try:
            maker = async_sessionmaker(engine, expire_on_commit=False)
            async with maker() as s:
                await s.execute(delete(Setting))
                for k, v in seed.items():
                    s.add(Setting(key=k, value=v))
                await s.execute(text("DROP TRIGGER IF EXISTS invented_delete_fault"))
                if fail:
                    await s.execute(text(
                        "CREATE TRIGGER invented_delete_fault BEFORE DELETE ON setting "
                        "BEGIN SELECT RAISE(ABORT, 'invented fault'); END"))
                await s.commit()
            where = "nowhere"
            async with maker() as s:
                try:
                    await lan.remove_server(s, settings, "lan_box")
                except DBAPIError:
                    where = "remove_server"
                else:
                    try:
                        await s.commit()
                    except DBAPIError:
                        where = "commit"
            async with maker() as s:
                await s.execute(text("DROP TRIGGER IF EXISTS invented_delete_fault"))
                await s.commit()
                kept = (await s.get(Setting, "llm.backends.lan_box")) is not None
            return where, kept
        finally:
            await engine.dispose()

    assert asyncio.run(go(fail=True)) == ("remove_server", True)
    assert cleared == []
    assert asyncio.run(go(fail=False)) == ("nowhere", False)
    assert cleared == [("LAN_BOX_API_KEY", "")]


def test_a_failed_delete_of_a_step_row_fails_in_reset_tier_not_later():
    """lan_servers.reset_tier sends its delete to the database before it returns, as before."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from kestrel.services import lan_servers as lan

    migrate.run_migrations()

    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            maker = async_sessionmaker(engine, expire_on_commit=False)
            async with maker() as s:
                await s.execute(delete(Setting))
                s.add(Setting(key="llm.tiers.tier1.model", value="m-1"))
                await s.execute(text("DROP TRIGGER IF EXISTS invented_delete_fault"))
                await s.execute(text(
                    "CREATE TRIGGER invented_delete_fault BEFORE DELETE ON setting "
                    "BEGIN SELECT RAISE(ABORT, 'invented fault'); END"))
                await s.commit()
            raised = False
            async with maker() as s:
                try:
                    await lan.reset_tier(s, "tier1")
                except DBAPIError:
                    raised = True
            async with maker() as s:
                await s.execute(text("DROP TRIGGER IF EXISTS invented_delete_fault"))
                await s.commit()
            return raised
        finally:
            await engine.dispose()

    assert asyncio.run(go()) is True


# ---- review round 2: the removals that were one DELETE statement still are ---------------------


def _on_a_database(fn, seed: dict, *, read_only: bool = False):
    """Seed `seed`, then run `fn(session)` and return (what it raised or None, each DELETE
    statement the database was sent with its values, in order). `read_only` makes SQLite refuse
    every write on that connection, as a database on a read-only disk does."""
    from sqlalchemy import event, text
    from sqlalchemy.exc import OperationalError

    migrate.run_migrations()

    async def go():
        engine = make_async_engine(paths.db_path())
        sent: list[tuple[str, tuple]] = []

        def record(_conn, _cursor, statement, parameters, _context, _many):
            if statement.startswith("DELETE"):
                sent.append((statement, tuple(parameters)))

        try:
            maker = async_sessionmaker(engine, expire_on_commit=False)
            async with maker() as s:
                await s.execute(delete(Setting))
                for k, v in seed.items():
                    s.add(Setting(key=k, value=v))
                await s.commit()
            event.listen(engine.sync_engine, "before_cursor_execute", record)
            raised = None
            async with maker() as s:
                if read_only:
                    await s.execute(text("PRAGMA query_only = ON"))
                try:
                    await fn(s)
                    await s.commit()
                except OperationalError as exc:
                    raised = type(exc).__name__
                finally:
                    await s.rollback()
                    await s.execute(text("PRAGMA query_only = OFF"))
            return raised, sent
        finally:
            await engine.dispose()

    return asyncio.run(go())


IN_TWO = "DELETE FROM setting WHERE setting.\"key\" IN (?, ?)"
IS_ONE = "DELETE FROM setting WHERE setting.\"key\" = ?"


def test_removing_a_server_with_no_stored_row_still_sends_its_delete(monkeypatch):
    """A server named in the configuration with no row in the database: remove_server sends the
    same statements as ever, so a database that cannot be written refuses, the error is raised
    there and the key is left alone."""
    from kestrel.llm import providers as prov
    from kestrel.services import lan_servers as lan

    cleared: list[tuple[str, str]] = []
    monkeypatch.setattr(prov, "write_secret", lambda env, value: cleared.append((env, value)))
    settings = _lan_settings({"tier1": "lan_box", "tier2": "lan_other"})
    steps = (IN_TWO, ("llm.tiers.tier1.backend", "llm.tiers.tier1.model"))
    row = (IS_ONE, ("llm.backends.lan_box",))

    raised, sent = _on_a_database(lambda s: lan.remove_server(s, settings, "lan_box"), {},
                                  read_only=True)
    assert (raised, sent, cleared) == ("OperationalError", [steps], [])

    raised, sent = _on_a_database(lambda s: lan.remove_server(s, settings, "lan_box"), {})
    assert (raised, sent, cleared) == (None, [steps, row], [("LAN_BOX_API_KEY", "")])


def test_reset_tier_with_no_stored_row_still_sends_its_delete():
    from kestrel.services import lan_servers as lan

    steps = (IN_TWO, ("llm.tiers.tier2.backend", "llm.tiers.tier2.model"))
    assert _on_a_database(lambda s: lan.reset_tier(s, "tier2"), {}, read_only=True) == (
        "OperationalError", [steps])
    assert _on_a_database(lambda s: lan.reset_tier(s, "tier2"), {}) == (None, [steps])


def test_the_models_page_reset_with_no_stored_row_still_sends_its_delete():
    """POST /models/change/<step>/reset sends its DELETE whether or not the row is there."""
    from sqlalchemy import event

    from kestrel.db.engine import get_engine
    from tests.test_hosted_mode import _fresh_app

    client = _fresh_app()
    sent: list[tuple[str, tuple]] = []

    def record(_conn, _cursor, statement, parameters, _context, _many):
        if statement.startswith("DELETE"):
            sent.append((statement, tuple(parameters)))

    sync_engine = get_engine().sync_engine
    event.listen(sync_engine, "before_cursor_execute", record)
    try:
        r = client.post("/models/change/tier1/reset")
    finally:
        event.remove(sync_engine, "before_cursor_execute", record)
    assert r.status_code == 200
    assert sent[:1] == [(IS_ONE, ("llm.tiers.tier1.model",))]


def test_the_other_removals_send_no_delete_for_a_row_that_is_not_there():
    """The forms that looked the row up first (Settings, the online picks, the Models page pick
    of the default) still do: no stored row, no statement."""
    from kestrel.llm import consent

    async def every(s):
        await consent.unassign_step(s, "tier1", online=True)
        await consent.unassign_step(s, "tier1", online=False)
        await consent.set_local_model(s, "tier1", None)

    assert _on_a_database(every, {}, read_only=True) == (None, [])
