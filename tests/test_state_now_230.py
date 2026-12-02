"""#230 step 2, one reader: every reader of the stored consent state asks
`setup_state.state_now`, and each reader keeps its own answer for a missing row and for a
database that cannot be read.

The five readers: the client's `_stored_online_rows` (through `online_send_held_now`), the
worker's `Worker._hosted_now`, the send plan's `_shared._hosted_switched_off`,
`setup_state.online_not_in_use_now` and `hosted_models._online_not_in_use`. Invented values only;
nothing here touches the network.
"""

from __future__ import annotations

import pytest
from sqlalchemy.exc import OperationalError

from kestrel import paths
from kestrel.config import HostedMode, get_settings
from kestrel.db import migrate
from kestrel.db.engine import get_sessionmaker
from kestrel.db.models import Setting
from kestrel.pipeline import _shared
from kestrel.services import hosted_models, setup_state

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

ACK = "2026-10-01T00:00:00+00:00"


def _active_settings():
    """Settings with online switched on and the disclosure ticked as it reads now."""
    settings = get_settings().model_copy(deep=True)
    hm = settings.llm.hosted_mode
    hm.enabled = True
    hm.acknowledged_at = ACK
    hm.acknowledged_terms = HostedMode().disclosure_terms()
    assert hm.active
    return settings


async def _db(rows: dict[str, object] | None = None):
    """The app's own database, migrated, holding `rows`."""
    migrate.run_migrations(paths.db_path())
    sm = get_sessionmaker()
    async with sm() as s:
        for key, value in (rows or {}).items():
            await s.merge(Setting(key=key, value=value))
        await s.commit()
    return sm


def _online_rows(**card: str) -> dict[str, object]:
    rows: dict[str, object] = {
        "llm.hosted_mode.enabled": True,
        "llm.hosted_mode.acknowledged_at": ACK,
        "llm.hosted_mode.acknowledged_terms": HostedMode().disclosure_terms(),
    }
    if "choice" in card:
        rows["setup.run_choice"] = card["choice"]
    if "mode" in card:
        rows["llm.mode"] = card["mode"]
    return rows


@pytest.fixture
def calls(monkeypatch) -> list[str]:
    """Each call of the one reader, recorded; it still reads."""
    seen: list[str] = []
    real = setup_state.state_now

    def spy(conn, keys=None):
        seen.append(type(conn).__name__)
        return real(conn, keys)

    monkeypatch.setattr(setup_state, "state_now", spy)
    monkeypatch.setattr("kestrel.llm.consent.state_now", spy)
    return seen


def _unreadable(monkeypatch) -> None:
    def broken(conn, keys=None):
        raise OperationalError("select", {}, Exception("database is locked"))

    monkeypatch.setattr(setup_state, "state_now", broken)
    monkeypatch.setattr("kestrel.llm.consent.state_now", broken)


# ------------------------------------------------------------------------- the reader itself
async def test_state_now_reads_the_switch_rows_and_the_card_rows_and_nothing_else():
    rows = _online_rows(choice="local", mode="local")
    sm = await _db(
        {**rows, "llm.hosted_tiers.tier2.model": "vendor/invented-model", "confidential_mode": True}
    )
    async with sm() as s:
        found = await s.run_sync(setup_state.state_now)
    assert found == rows


async def test_state_now_leaves_out_a_row_that_is_not_stored():
    sm = await _db({"llm.hosted_mode.enabled": False})
    async with sm() as s:
        assert await s.run_sync(setup_state.state_now) == {"llm.hosted_mode.enabled": False}


# --------------------------------------------------------------------- 1. the client's reader
async def test_the_client_reads_through_state_now(calls):
    await _db(_online_rows(choice="local", mode="local"))
    assert await setup_state.online_send_held_now(_active_settings()) == setup_state.LOCAL_CHOSEN
    assert calls == ["Connection"]


async def test_the_client_says_could_not_read_when_the_database_fails(monkeypatch):
    await _db(_online_rows(choice="hosted", mode="hosted"))
    _unreadable(monkeypatch)
    assert (
        await setup_state.online_send_held_now(_active_settings()) == setup_state.STATE_UNREADABLE
    )


async def test_the_client_judges_its_own_settings_when_nothing_is_stored():
    assert not paths.db_path().exists()
    assert await setup_state.online_send_held_now(_active_settings()) is None


# --------------------------------------------------------------------- 2. the worker's reader
async def test_the_worker_reads_through_state_now(calls):
    from kestrel.pipeline.worker import Worker
    from tests.pipeline_fakes import FakeLLM

    sm = await _db(_online_rows(choice="local", mode="local"))
    settings = _active_settings()
    hm = await Worker(sm, FakeLLM(settings), settings)._hosted_now()
    assert calls == ["Session"]
    assert hm._run_card == {"setup.run_choice": "local", "llm.mode": "local"}


async def test_the_worker_reads_as_off_when_the_database_fails(monkeypatch):
    from kestrel.pipeline.worker import Worker
    from tests.pipeline_fakes import FakeLLM

    sm = await _db(_online_rows(choice="hosted", mode="hosted"))
    settings = _active_settings()
    _unreadable(monkeypatch)
    hm = await Worker(sm, FakeLLM(settings), settings)._hosted_now()
    assert hm.enabled is False and hm.active is False


# ---------------------------------------------------------------- 3. the send plan's reader
async def test_the_send_plan_reads_through_state_now(calls):
    sm = await _db({"llm.hosted_mode.enabled": False})
    async with sm() as s:
        assert await _shared._hosted_switched_off(s) is True
    assert calls == ["Session"]


@pytest.mark.parametrize(
    ("rows", "off"),
    [
        ({}, False),  # a missing row is not "off"
        ({"llm.hosted_mode.enabled": True}, False),
        ({"llm.hosted_mode.acknowledged_at": ACK}, False),
        ({"llm.hosted_mode.enabled": False}, True),
        ({"llm.hosted_mode.acknowledged_at": ""}, True),
        ({"llm.hosted_mode.enabled": True, "llm.hosted_mode.acknowledged_at": None}, True),
        # Other switch rows and the card rows are not the switch.
        ({"llm.hosted_mode.redact_confidential": False, "setup.run_choice": "local"}, False),
    ],
)
async def test_the_send_plan_keeps_its_answer(rows, off):
    sm = await _db(rows)
    async with sm() as s:
        assert await _shared._hosted_switched_off(s) is off


async def test_the_send_plan_raises_when_the_database_fails(monkeypatch):
    sm = await _db()
    _unreadable(monkeypatch)
    async with sm() as s:
        with pytest.raises(OperationalError):
            await _shared._hosted_switched_off(s)


# ------------------------------------------------------------ 4. the provider reads' reader
async def test_online_not_in_use_now_reads_through_state_now(calls):
    sm = await _db(_online_rows(choice="local", mode="local"))
    async with sm() as s:
        why = await setup_state.online_not_in_use_now(s, _active_settings())
    assert why == setup_state.LOCAL_CHOSEN
    assert calls == ["Session"]


async def test_online_not_in_use_now_judges_the_card_rows_only():
    """A stored switch row does not stand in for the settings it was given (the old read passed
    the two card rows only)."""
    sm = await _db({"llm.hosted_mode.enabled": False, "setup.run_choice": "hosted"})
    async with sm() as s:
        assert await setup_state.online_not_in_use_now(s, _active_settings()) is None


async def test_online_not_in_use_now_raises_when_the_database_fails(monkeypatch):
    sm = await _db()
    _unreadable(monkeypatch)
    async with sm() as s:
        with pytest.raises(OperationalError):
            await setup_state.online_not_in_use_now(s, _active_settings())


# --------------------------------------------------------------- 5. the model list's reader
async def test_the_model_list_reads_through_state_now(calls):
    await _db(_online_rows(choice="local", mode="local"))
    assert await hosted_models._online_not_in_use() == setup_state.LOCAL_CHOSEN
    assert calls == ["Session"]


async def test_the_model_list_raises_when_the_database_fails(monkeypatch):
    await _db()
    _unreadable(monkeypatch)
    with pytest.raises(OperationalError):
        await hosted_models._online_not_in_use()


# ------------------------------------- review round 1: a broken row a narrow reader never read
async def _broken_terms_and(rows: dict[str, object]):
    """A stored acknowledged_terms row that is not JSON at all, beside `rows`: the send plan and
    the provider reads never read that key, so it must not change their answer."""
    from sqlalchemy import text

    sm = await _db(rows)
    async with sm() as s:
        await s.execute(
            text("INSERT INTO setting (key, value, updated_at) VALUES (:k, :v, :u)"),
            {"k": "llm.hosted_mode.acknowledged_terms", "v": "{not json", "u": ACK},
        )
        await s.commit()
    return sm


async def test_the_send_plan_ignores_a_broken_row_it_does_not_read():
    sm = await _broken_terms_and({"llm.hosted_mode.enabled": False})
    async with sm() as s:
        assert await _shared._hosted_switched_off(s) is True


async def test_the_provider_reads_ignore_a_broken_row_they_do_not_read():
    sm = await _broken_terms_and({"llm.hosted_mode.enabled": False, "setup.run_choice": "local"})
    async with sm() as s:
        why = await setup_state.online_not_in_use_now(s, _active_settings())
    assert why == setup_state.LOCAL_CHOSEN
