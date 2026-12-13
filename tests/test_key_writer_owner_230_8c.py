"""#230 step 8c (D-ARCH-21): one writer for the model keys.

Invariant: no model key is written to Kestrel's key store except by kestrel.llm.consent
(save_key, remove_key), and each of the nine old call sites stores the same key name and value
as before. The four job-source keys in kestrel/web/pages/sources.py stay on
providers.write_secret (memo 1.3), and so does the Other service's private address
(OTHER_SERVICE_URL_SECRET), which is not a key. No key value is ever logged or printed: every
key here is an invented key-shaped string, and no assertion message carries one.

The write_secret sites before this step (14 in 7 files, scripts/inventory.py consent_write_sites
at fa21db1e): settings.py 3, sources.py 4, lan_servers.py 2, other_service.py 2, cli.py 1,
hosted_connect.py 1, setup.py 1.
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

# Invented, key-shaped, never a real key of any provider.
INVENTED_KEY = "invented-key-8c-0000-aaaa-bbbb-cccc"
INVENTED_KEY_2 = "invented-key-8c-1111-dddd-eeee-ffff"

# The write_secret calls that stay outside the owner, by (file, function): the four job-source
# keys, and the Other service's address in key_action (its key goes through the owner).
STAYS_ON_WRITE_SECRET = [
    ("kestrel/services/other_service.py", "key_action"),
    ("kestrel/web/pages/sources.py", "save_adzuna_credentials"),
    ("kestrel/web/pages/sources.py", "save_rrs_key"),
    ("kestrel/web/pages/sources.py", "save_sam_key"),
    ("kestrel/web/pages/sources.py", "save_usajobs_credentials"),
]


def test_the_owner_has_the_key_functions():
    from kestrel.llm import consent

    for name in ("save_key", "remove_key"):
        assert callable(getattr(consent, name, None)), f"kestrel.llm.consent.{name} is missing"


def test_only_the_job_source_keys_and_the_service_address_are_written_outside_the_owner():
    sites = [s for s in inv.consent_write_sites(family="key") if s.path != OWNER_FILE]
    assert sorted((s.path, s.function) for s in sites) == STAYS_ON_WRITE_SECRET


def test_the_owner_writes_keys_in_one_place():
    owner = [s for s in inv.consent_write_sites(family="key") if s.path == OWNER_FILE]
    assert [s.function for s in owner] == ["save_key"]


def test_a_scratch_second_key_writer_is_named_by_file_and_line(tmp_path):
    root = tree(tmp_path, {
        "kestrel/web/__init__.py": "",
        "kestrel/web/scratch.py":
            "def sneak(prov, v):\n    prov.write_secret('OPENAI_API_KEY', v)\n",
    })
    assert writers_outside_owner(inv, "key", root) == ["kestrel/web/scratch.py:2 in sneak"]


# ---- the owner --------------------------------------------------------------------------------


def _record_write_secret(monkeypatch) -> list[tuple[str, str]]:
    from kestrel.llm import providers as prov

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(prov, "write_secret", lambda env, value: calls.append((env, value)))
    return calls


def test_save_key_and_remove_key_store_through_write_secret(monkeypatch):
    from kestrel.llm import consent

    calls = _record_write_secret(monkeypatch)
    consent.save_key("OPENAI_API_KEY", INVENTED_KEY)
    consent.remove_key("ANTHROPIC_API_KEY")
    # An empty value removes, as write_secret always did (the blank Settings form clears).
    consent.save_key("OPENROUTER_API_KEY", "")
    assert calls == [("OPENAI_API_KEY", INVENTED_KEY), ("ANTHROPIC_API_KEY", ""),
                     ("OPENROUTER_API_KEY", "")]


def test_save_key_round_trip_on_disk_logs_no_key(capsys):
    import structlog

    from kestrel.config import get_secret
    from kestrel.llm import consent

    with structlog.testing.capture_logs() as logs:
        consent.save_key("OPENMODEL_API_KEY", INVENTED_KEY)
        assert get_secret("OPENMODEL_API_KEY") == INVENTED_KEY
        consent.remove_key("OPENMODEL_API_KEY")
        assert get_secret("OPENMODEL_API_KEY") is None
    assert "OPENMODEL_API_KEY" not in paths.dotenv_path().read_text(encoding="utf-8")
    out = capsys.readouterr()
    assert INVENTED_KEY not in repr(logs) + out.out + out.err


@pytest.mark.parametrize("env, value", [
    ("bad name", INVENTED_KEY),
    ("OPENAI_API_KEY", INVENTED_KEY + "\nINJECTED=1"),
    ("KESTREL_LOG_LEVEL", "DEBUG"),
], ids=["unsafe-name", "line-break", "not-a-key-name"])
def test_save_key_refuses_what_write_secret_refuses_without_echoing_the_value(env, value):
    from kestrel.llm import consent
    from kestrel.llm.providers import SecretWriteError

    with pytest.raises(SecretWriteError) as exc:
        consent.save_key(env, value)
    assert INVENTED_KEY not in str(exc.value)


# ---- the nine callers go through the owner ------------------------------------------------------


@pytest.fixture
def owner_calls(monkeypatch) -> list[tuple[str, str, str]]:
    """Record the owner's calls, and make any direct write_secret of a model key fail the test.
    The job-source keys and the service address are let through to a recorder."""
    from kestrel.llm import consent
    from kestrel.llm import providers as prov

    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(consent, "save_key", lambda env, value: calls.append(("save", env, value)))
    monkeypatch.setattr(consent, "remove_key", lambda env: calls.append(("remove", env, "")))

    def direct(env, value):
        if env.endswith("_URL_SECRET"):
            calls.append(("direct", env, "<address>"))
            return
        raise AssertionError(f"a model key was written around the owner: {env}")

    monkeypatch.setattr(prov, "write_secret", direct)
    return calls


def test_setup_obtain_key_saves_through_the_owner(monkeypatch, owner_calls):
    import typer

    from kestrel import setup as setup_mod
    from kestrel.llm import providers as prov

    monkeypatch.setattr(prov, "secret_present", lambda env: False)
    monkeypatch.setattr(typer, "prompt", lambda *a, **k: f"  {INVENTED_KEY}  ")
    assert setup_mod._obtain_key(setup_mod.SetupState(), "Invented", "OPENAI_API_KEY") is True
    assert owner_calls == [("save", "OPENAI_API_KEY", INVENTED_KEY)]


def test_cli_provider_set_key_saves_through_the_owner(owner_calls):
    from typer.testing import CliRunner

    from kestrel.cli import app

    result = CliRunner().invoke(app, ["provider", "set-key", "openai", "--key",
                                      f" {INVENTED_KEY} "])
    assert result.exit_code == 0
    assert INVENTED_KEY not in result.output
    assert owner_calls == [("save", "OPENAI_API_KEY", INVENTED_KEY)]


def _client():
    from fastapi.testclient import TestClient

    from kestrel.db.engine import forget_engine
    from kestrel.web.app import build_app

    migrate.run_migrations()
    forget_engine()
    return TestClient(build_app(worker=False))


@pytest.mark.parametrize("value, expected", [
    (INVENTED_KEY, [("save", "OPENAI_API_KEY", INVENTED_KEY)]),
    ("", [("save", "OPENAI_API_KEY", "")]),
], ids=["save", "blank-clears"])
def test_settings_key_form_saves_or_clears_through_the_owner(owner_calls, value, expected):
    with _client() as c:
        r = c.post("/settings/hosted/key", data={"backend": "openai", "api_key": value},
                   headers={"HX-Request": "true"})
    assert r.status_code == 200
    assert INVENTED_KEY not in r.text
    assert owner_calls == expected


def _openai_backend():
    from kestrel.config import get_settings
    from kestrel.llm import providers as prov

    return prov.external_backends(get_settings())["openai"]


def test_settings_keybox_save_and_remove_go_through_the_owner(owner_calls):
    from kestrel.web.pages import settings as settings_page

    backend = _openai_backend()
    saved = asyncio.run(settings_page._keybox_op("save", backend, "Invented", INVENTED_KEY))
    removed = asyncio.run(settings_page._keybox_op("remove", backend, "Invented", ""))
    assert saved["ok"] is True and removed["ok"] is True
    assert INVENTED_KEY not in saved["text"] + removed["text"]
    assert owner_calls == [("save", "OPENAI_API_KEY", INVENTED_KEY),
                           ("remove", "OPENAI_API_KEY", "")]


def test_connect_saves_the_pasted_key_through_the_owner(monkeypatch, owner_calls):
    from kestrel.config import get_settings
    from kestrel.llm import providers as prov
    from kestrel.services import hosted_connect

    async def verified(*_a, **_k):
        return SimpleNamespace(ok=True, detail="")

    async def listed(*_a, **_k):
        return []

    monkeypatch.setattr(prov, "verify_key", verified)
    monkeypatch.setattr(prov, "list_models", listed)
    monkeypatch.setattr(prov, "models_fit_for_tier3", lambda models, backend: [])
    out = asyncio.run(hosted_connect._connect_provider(
        None, get_settings(), provider="openai", api_key=f" {INVENTED_KEY} ", acknowledged=True,
        free_only=False, switch=False, profile=None))
    # No model fits the empty invented list, so Connect stops after saving the key, as before.
    assert out.ok is False and out.detail.startswith("Key saved. No model fits")
    assert INVENTED_KEY not in out.headline + out.detail
    assert owner_calls == [("save", "OPENAI_API_KEY", INVENTED_KEY)]


def _lan_settings(names: list[str]):
    backend = SimpleNamespace(location="lan", base_url="http://192.168.7.7:9000")
    return SimpleNamespace(llm=SimpleNamespace(backends={n: backend for n in names}, tiers={}))


class _Recorder:
    def __init__(self) -> None:
        self.added: list[tuple[str, object]] = []
        self.executed = 0

    async def get(self, _model, _key):
        return None

    def add(self, row) -> None:
        self.added.append((row.key, row.value))

    async def execute(self, _stmt):
        self.executed += 1


def test_lan_save_and_remove_server_go_through_the_owner(owner_calls):
    from kestrel.services import lan_servers as lan

    rec = _Recorder()
    name, _msg, ok = asyncio.run(lan.save_server(
        rec, base_url="http://192.168.7.7:9000", kind="other", api_key=f" {INVENTED_KEY} "))
    assert ok is True
    ok, _msg = asyncio.run(lan.remove_server(rec, _lan_settings([name]), name))
    assert ok is True
    env = lan.key_env(name)
    assert owner_calls == [("save", env, INVENTED_KEY), ("remove", env, "")]


def test_other_service_saves_its_key_through_the_owner_and_its_address_as_before(owner_calls):
    from kestrel.services import other_service

    settings = SimpleNamespace(llm=SimpleNamespace(backends={}))
    out = asyncio.run(other_service.key_action(
        "save", "https://invented-service.example/v1", INVENTED_KEY, None, settings))
    assert out["ok"] is True
    assert owner_calls == [("save", other_service.KEY_ENV, INVENTED_KEY),
                           ("direct", other_service.URL_ENV, "<address>")]


# ---- when a server's key is cleared (8b's open question; D-ARCH-21 keeps the base order) ------


def _seed_server(name: str) -> None:
    migrate.run_migrations()

    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine)() as s:
                await s.execute(delete(Setting))
                s.add(Setting(key=f"llm.backends.{name}", value={"base_url": "http://x:1"}))
                await s.commit()
        finally:
            await engine.dispose()

    asyncio.run(go())


def test_the_server_key_is_cleared_after_its_delete_runs_and_before_the_commit(monkeypatch):
    """When the key is cleared, the row is still committed (a second connection reads it), and
    the removing session has already sent its DELETE (it reads no row). After the commit the row
    is gone. 8b's tests pin that a failed DELETE leaves the key; this pins the commit side."""
    import sqlite3

    from kestrel.llm import providers as prov
    from kestrel.services import lan_servers as lan

    name = "lan_invented_box"
    key = f"llm.backends.{name}"
    _seed_server(name)
    seen: list[tuple[str, bool]] = []

    def committed() -> bool:
        conn = sqlite3.connect(paths.db_path())
        try:
            row = conn.execute("SELECT 1 FROM setting WHERE key = ?", (key,)).fetchone()
            return row is not None
        finally:
            conn.close()

    real_write = prov.write_secret

    def write_secret(env, value):
        seen.append((env, committed()))
        real_write(env, value)

    monkeypatch.setattr(prov, "write_secret", write_secret)

    def statement_sent(_conn, _cursor, statement, _params, _context, _many):
        # Every DELETE the removing session sends, in order with the key clear above: the
        # order itself is pinned, so clearing the key before the DELETE goes red here.
        if statement.lstrip().upper().startswith("DELETE"):
            seen.append(("delete sent", committed()))

    async def go():
        from sqlalchemy import event

        engine = make_async_engine(paths.db_path())
        event.listen(engine.sync_engine, "before_cursor_execute", statement_sent)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                ok, _ = await lan.remove_server(s, _lan_settings([name]), name)
                assert ok is True
                in_session = (await s.execute(select(Setting).where(Setting.key == key))).first()
                seen.append(("session sees the row", in_session is not None))
                await s.commit()
        finally:
            await engine.dispose()

    asyncio.run(go())
    assert seen == [("delete sent", True), (lan.key_env(name), True),
                    ("session sees the row", False)]
    assert committed() is False


def test_a_failed_commit_after_remove_leaves_the_server_listed_and_a_second_remove_finishes():
    """The base order's exit: the commit fails (here a rollback), the server row is still there
    with its key gone, and pressing Remove again removes the row. Clearing the key only after the
    commit instead would leave a key with no row, and so no Remove button, when the clear fails."""
    from kestrel.config import get_secret
    from kestrel.llm import providers as prov
    from kestrel.services import lan_servers as lan

    name = "lan_invented_box"
    env = lan.key_env(name)
    _seed_server(name)
    prov.write_secret(env, INVENTED_KEY)

    async def remove(commit: bool) -> bool:
        engine = make_async_engine(paths.db_path())
        try:
            maker = async_sessionmaker(engine, expire_on_commit=False)
            async with maker() as s:
                ok, _ = await lan.remove_server(s, _lan_settings([name]), name)
                assert ok is True
                await (s.commit() if commit else s.rollback())
            async with maker() as s:
                return (await s.get(Setting, f"llm.backends.{name}")) is not None
        finally:
            await engine.dispose()

    assert asyncio.run(remove(commit=False)) is True
    assert get_secret(env) is None
    assert asyncio.run(remove(commit=True)) is False
    assert get_secret(env) is None


def _stored(keys: list[str]) -> dict[str, object]:
    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine)() as s:
                rows = (await s.execute(select(Setting).where(Setting.key.in_(keys)))).scalars()
                return {r.key: r.value for r in rows}
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _refusal(kind: str) -> Exception:
    from kestrel.llm import providers as prov

    if kind == "refused":
        return prov.SecretWriteError("invented refusal")
    return PermissionError(13, "invented unwritable key file")


@pytest.mark.parametrize("kind", ["refused", "oserror"])
def test_a_failed_key_clear_on_remove_keeps_the_server_its_steps_and_its_remove_button(
    monkeypatch, kind,
):
    """Invariant: a failed clear of a server's key never lets its row be committed away, so the
    key is never left with no Remove button. The real route, a real database and the real key
    store; only the key store's refusal is injected. Pressing Remove again once the store
    accepts removes the row, the step and the key."""
    from kestrel.config import get_secret
    from kestrel.llm import providers as prov
    from kestrel.services import lan_servers as lan

    name = "lan_invented_box"
    env = lan.key_env(name)
    row_key = f"llm.backends.{name}"
    step_keys = ["llm.tiers.tier1.backend", "llm.tiers.tier1.model"]
    _seed_server(name)

    async def seed():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine)() as s:
                row = lan.backend_row("other", "http://192.168.7.7:9000", name, with_key=True)
                await s.execute(delete(Setting))
                s.add(Setting(key=row_key, value=row))
                s.add(Setting(key=step_keys[0], value=name))
                s.add(Setting(key=step_keys[1], value="invented-model-8c"))
                await s.commit()
        finally:
            await engine.dispose()

    asyncio.run(seed())
    prov.write_secret(env, INVENTED_KEY)
    real_write = prov.write_secret
    refused: list[str] = []

    def refuse_clear(env_name, value):
        if not value:
            refused.append(env_name)
            raise _refusal(kind)
        real_write(env_name, value)

    monkeypatch.setattr(prov, "write_secret", refuse_clear)
    with _client() as c:
        r = c.post("/models/network/remove", data={"server": name},
                   headers={"HX-Request": "true"})
        assert r.status_code == 200
        assert refused == [env]
        assert INVENTED_KEY not in r.text
        assert "Removed." not in r.text
        assert "could not be removed, so nothing was removed." in r.text
        assert f'data-testid="mo-nw-remove-{name}"' in r.text
        assert get_secret(env) == INVENTED_KEY
        kept = _stored([row_key, *step_keys])
        assert sorted(kept) == sorted([row_key, *step_keys])
        assert kept[step_keys[0]] == name

        monkeypatch.setattr(prov, "write_secret", real_write)
        again = c.post("/models/network/remove", data={"server": name},
                       headers={"HX-Request": "true"})
        assert again.status_code == 200
        assert "Removed." in again.text
        assert f'data-testid="mo-nw-remove-{name}"' not in again.text
    assert get_secret(env) is None
    assert _stored([row_key, *step_keys]) == {}
