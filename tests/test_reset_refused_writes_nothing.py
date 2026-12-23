"""A refused in-app reset changes nothing (D-UI-31).

INVARIANT: when `reset_in_app` refuses with ResetBusy ("Nothing was deleted"), the data home and
the database are exactly as they were: no config file is written, no source row is added or
removed. Only the backup zip, written outside the data home before the check, is new.

Scratch data home only (the `_isolate_data_home` fixture); no network, no model."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import get_sessionmaker, reset_engine

pytestmark = pytest.mark.usefixtures("_isolate_data_home")


def _config_snapshot() -> dict[str, bytes]:
    cfg = paths.config_dir()
    return {f.name: f.read_bytes() for f in sorted(cfg.iterdir()) if f.is_file()}


async def _source_names(sm) -> list[str]:
    from kestrel.db.models import Source

    async with sm() as s:
        return sorted((await s.execute(select(Source.name))).scalars())


async def _refuse(monkeypatch) -> None:
    from kestrel.services import reset as reset_mod
    from kestrel.web import app as app_mod

    monkeypatch.setattr(reset_mod, "MAINTENANCE_WAIT_S", 0.05)
    monkeypatch.setattr(app_mod, "_cycle_idle", asyncio.Event())  # a cycle is mid-flight
    try:
        with pytest.raises(reset_mod.ResetBusy):
            await reset_mod.reset_in_app(get_sessionmaker())
    finally:
        app_mod._cycle_idle.set()


async def _fresh() -> None:
    await reset_engine()
    await asyncio.to_thread(migrate.run_migrations)


async def test_a_refused_reset_writes_no_config(monkeypatch):
    """The operator's config folder holds no *.yml (here: only a non-YAML file of theirs). A
    refused reset must not seed the shipped YAML into it."""
    await _fresh()
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    (paths.config_dir() / "notes.txt").write_text("operator file\n", encoding="utf-8")
    before = _config_snapshot()
    await _refuse(monkeypatch)
    after = _config_snapshot()
    assert sorted(set(after) - set(before)) == []
    assert after == before
    await reset_engine()


async def test_a_refused_reset_adds_no_source_row(monkeypatch):
    """The operator deleted a shipped source. A refused reset must not bring it back."""
    from kestrel.db.models import Source
    from kestrel.ingest.sources import sync_sources

    await _fresh()
    await asyncio.to_thread(paths.seed_config)
    sm = get_sessionmaker()
    async with sm() as s:
        await sync_sources(s)
        first = (await s.execute(select(Source).order_by(Source.id))).scalars().first()
        assert first is not None
        await s.delete(first)
        await s.commit()
    before = await _source_names(sm)
    await _refuse(monkeypatch)
    assert await _source_names(sm) == before
    await reset_engine()


async def test_a_successful_reset_still_reseeds(monkeypatch):
    """The other side of the fix: a reset that runs puts the shipped config and sources back."""
    from kestrel.services import reset as reset_mod

    await _fresh()
    await asyncio.to_thread(paths.seed_config)
    (paths.config_dir() / "notes.txt").write_text("operator file\n", encoding="utf-8")
    monkeypatch.setattr(reset_mod, "MAINTENANCE_WAIT_S", 0.05)
    await reset_mod.reset_in_app(get_sessionmaker())
    assert "sources.yml" in _config_snapshot()
    assert "filters.yml" in _config_snapshot()
    assert await _source_names(get_sessionmaker()) != []
    await reset_engine()


async def test_a_failure_after_emptying_still_reseeds(monkeypatch):
    """Review finding 5 still holds: once the tables are emptied, a failure clearing the files
    leaves the app reseeded, not half reset."""
    from kestrel.services import reset as reset_mod

    await _fresh()
    await asyncio.to_thread(paths.seed_config)
    monkeypatch.setattr(reset_mod, "MAINTENANCE_WAIT_S", 0.05)

    def broken(keep_keys):
        for f in paths.config_dir().glob("*.yml"):
            f.unlink()  # the config went, then the clearing failed
        raise RuntimeError("clearing failed")

    monkeypatch.setattr(reset_mod, "_clear_files", broken)
    with pytest.raises(RuntimeError, match="clearing failed"):
        await reset_mod.reset_in_app(get_sessionmaker())
    assert "sources.yml" in _config_snapshot()
    assert await _source_names(get_sessionmaker()) != []
    await reset_engine()


def _locked_sessionmaker(sm):
    """A sessionmaker whose commit fails as SQLite does under another writer: the one
    transaction that empties the tables rolls back, so nothing is deleted."""
    from sqlalchemy.exc import OperationalError

    def make():
        s = sm()

        async def commit():
            raise OperationalError("DELETE", {}, Exception("database is locked"))

        s.commit = commit
        return s

    return make


async def test_a_reset_whose_emptying_fails_writes_nothing(monkeypatch):
    """The emptying runs in one transaction. When it fails ("database is locked") nothing was
    deleted, so nothing is reseeded either: a shipped source the operator deleted stays deleted
    and no shipped YAML is written into their config folder."""
    from sqlalchemy.exc import OperationalError

    from kestrel.db.models import Source
    from kestrel.ingest.sources import sync_sources
    from kestrel.services import reset as reset_mod

    await _fresh()
    await asyncio.to_thread(paths.seed_config)
    sm = get_sessionmaker()
    async with sm() as s:
        await sync_sources(s)
        first = (await s.execute(select(Source).order_by(Source.id))).scalars().first()
        assert first is not None
        await s.delete(first)
        await s.commit()
    for f in paths.config_dir().glob("*.yml"):
        f.unlink()  # the operator's config holds no shipped YAML
    (paths.config_dir() / "notes.txt").write_text("operator file\n", encoding="utf-8")
    before_sources = await _source_names(sm)
    before_config = _config_snapshot()
    monkeypatch.setattr(reset_mod, "MAINTENANCE_WAIT_S", 0.05)
    with pytest.raises(OperationalError, match="database is locked"):
        await reset_mod.reset_in_app(_locked_sessionmaker(sm))
    assert await _source_names(sm) == before_sources
    assert _config_snapshot() == before_config
    await reset_engine()


async def test_a_cancel_that_arrives_during_the_commit_still_reseeds(monkeypatch):
    """A cancel can reach the task after the database has committed but before the commit call
    returns (aiosqlite commits on its own thread). The rows are gone, so the reset must still
    put the shipped config and sources back."""
    from kestrel.services import reset as reset_mod

    await _fresh()
    sm = get_sessionmaker()
    for f in paths.config_dir().glob("*.yml"):
        f.unlink()
    monkeypatch.setattr(reset_mod, "MAINTENANCE_WAIT_S", 0.05)
    running: list[asyncio.Task] = []

    def make():
        s = sm()
        real = s.commit

        async def commit():
            await real()
            running[0].cancel()
            await asyncio.sleep(0.01)

        s.commit = commit
        return s

    running.append(asyncio.create_task(reset_mod.reset_in_app(make)))
    with pytest.raises(asyncio.CancelledError):
        await running[0]
    # #163 A1: the cancel ends the request only; the reset it admitted runs to its own end.
    from kestrel.services import maintenance

    op = maintenance.owner()
    assert op is not None, "the cancelled request took the admitted reset down with it"
    await asyncio.wait([op.task])
    assert "sources.yml" in _config_snapshot()
    assert await _source_names(sm) != []
    await reset_engine()


def test_the_settings_page_reports_a_failed_emptying_as_nothing_deleted(monkeypatch):
    """The page says what happened: no "stopped part way" and no new draft epoch when the
    emptying failed, because nothing was deleted."""
    from test_import_draft_310 import _epoch_rows
    from test_onboarding import _app as onboarding_app

    from kestrel.web.pages import onboarding

    client = onboarding_app()
    client.get("/documents")
    locked = _locked_sessionmaker(onboarding.sessionmaker())
    before = _epoch_rows()
    monkeypatch.setattr(onboarding, "sessionmaker", lambda: locked)
    r = client.post(
        "/onboarding/restart",
        data={"choice": "clear", "confirm": "RESET", "keep_keys": "on"},
        follow_redirects=False,
    )
    assert "msg=reset_not_run" in r.headers["location"]
    assert _epoch_rows() == before
