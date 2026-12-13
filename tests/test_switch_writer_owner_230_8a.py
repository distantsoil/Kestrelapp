"""#230 step 8a (D-ARCH-19): one writer for the online models switch.

Invariant: no row of the switch (llm.hosted_mode.enabled, .acknowledged_at, .acknowledged_terms)
is written except by kestrel.llm.consent (turn_on, turn_off, clear_tick, and turn_on_rows for
the rows setup and Connect write in one batch), and each writes the same keys, values and order
the old site wrote. Only the ticked form on this computer turns online on (that stays proved by
tests/test_online_write_sites.py, unchanged); any path may turn it off.

The write sites before this step (8, scripts/inventory.py consent_write_sites at 57959c7b):
web/pages/settings.py hosted_mode_toggle 1240 1241 1243 1256, setup.py hosted_rows 703 704 707,
services/other_service.py key_action 155. All rows and values here are invented.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import make_async_engine
from kestrel.db.models import Setting
from tests.owner_writes_230 import OWNER_FILE, load_inventory, tree, writers_outside_owner

inv = load_inventory()
pytestmark = pytest.mark.usefixtures("_isolate_data_home")

ENABLED = "llm.hosted_mode.enabled"
ACKED_AT = "llm.hosted_mode.acknowledged_at"
ACKED_TERMS = "llm.hosted_mode.acknowledged_terms"
NOW = "2026-01-02T03:04:05+00:00"
TERMS = {"tier1_head_tokens": 11, "sends": {"tier1": "an invented line"}}
OTHER = {"ui.theme": "dark", "llm.hosted_mode.free_only": True}


def test_the_owner_has_the_switch_functions():
    from kestrel.llm import consent

    for name in ("turn_on", "turn_off", "clear_tick", "turn_on_rows"):
        assert callable(getattr(consent, name, None)), f"kestrel.llm.consent.{name} is missing"


def test_no_switch_row_is_written_outside_the_owner():
    assert writers_outside_owner(inv, "switch") == []


def test_a_scratch_second_switch_writer_is_named_by_file_and_line(tmp_path):
    root = tree(tmp_path, {
        OWNER_FILE: 'async def turn_on(s):\n    await _set(s, "llm.hosted_mode.enabled", True)\n',
        "kestrel/web/__init__.py": "",
        "kestrel/web/scratch.py":
            'async def sneak(s):\n    await _set(s, "llm.hosted_mode.enabled", False)\n',
    })
    assert writers_outside_owner(inv, "switch", root) == ["kestrel/web/scratch.py:2 in sneak"]


def test_turn_on_rows_are_the_three_rows_in_the_old_order():
    from kestrel.llm import consent

    rows = consent.turn_on_rows(NOW, TERMS)
    assert list(rows.items()) == [(ENABLED, True), (ACKED_AT, NOW), (ACKED_TERMS, TERMS)]


def test_the_consent_rows_name_is_one_tuple_of_the_three_keys():
    from kestrel.llm import consent
    from kestrel.services import hosted_connect

    assert consent.CONSENT_ROWS == (ENABLED, ACKED_AT, ACKED_TERMS)
    assert hosted_connect.CONSENT_ROWS is consent.CONSENT_ROWS


def test_setup_hosted_rows_open_with_the_owner_rows():
    """`kestrel setup --hosted` and Connect write setup.hosted_rows: its switch rows are the
    owner's, first and in the order they had."""
    from kestrel import setup as setup_mod
    from kestrel.config import get_settings
    from kestrel.llm import consent
    from kestrel.llm import providers as prov

    backend = get_settings().llm.backends["frontier"]
    picks = {t: prov.ModelInfo(id=f"vendor/model-{t}") for t in ("tier1", "tier2", "docsel")}
    rows = setup_mod.hosted_rows("frontier", backend, picks, NOW, terms=TERMS)
    assert list(rows.items())[:3] == list(consent.turn_on_rows(NOW, TERMS).items())


# ---- the async writers, on a fresh database ---------------------------------------------------


def _run(fn, seed: dict) -> dict:
    """Seed `seed`, run `fn(session)`, commit, and return every stored row."""
    migrate.run_migrations()

    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            maker = async_sessionmaker(engine, expire_on_commit=False)
            async with maker() as s:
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
    """Stands in for a session: records each row as it is written, in order."""

    def __init__(self) -> None:
        self.added: list[tuple[str, object]] = []

    async def get(self, _model, _key):
        return None

    def add(self, row) -> None:
        self.added.append((row.key, row.value))


def test_turn_on_writes_the_three_rows_in_order():
    from kestrel.llm import consent

    rec = _Recorder()
    asyncio.run(consent.turn_on(rec, NOW, TERMS))
    assert rec.added == [(ENABLED, True), (ACKED_AT, NOW), (ACKED_TERMS, TERMS)]


@pytest.mark.parametrize("seed", [{}, {ENABLED: False, ACKED_AT: None, ACKED_TERMS: {"old": 1}}])
def test_turn_on_stores_the_rows_and_leaves_the_rest(seed):
    from kestrel.llm import consent

    stored = _run(lambda s: consent.turn_on(s, NOW, TERMS), {**OTHER, **seed})
    assert stored == {**OTHER, ENABLED: True, ACKED_AT: NOW, ACKED_TERMS: TERMS}


def test_turn_off_writes_only_enabled_false_and_keeps_the_record():
    from kestrel.llm import consent

    seed = {**OTHER, ENABLED: True, ACKED_AT: NOW, ACKED_TERMS: TERMS}
    rec = _Recorder()
    asyncio.run(consent.turn_off(rec))
    assert rec.added == [(ENABLED, False)]
    assert _run(consent.turn_off, seed) == {**seed, ENABLED: False}


def test_clear_tick_writes_only_acknowledged_at_none():
    from kestrel.llm import consent

    seed = {**OTHER, ENABLED: True, ACKED_AT: NOW, ACKED_TERMS: TERMS}
    rec = _Recorder()
    asyncio.run(consent.clear_tick(rec))
    assert rec.added == [(ACKED_AT, None)]
    assert _run(consent.clear_tick, seed) == {**seed, ACKED_AT: None}


def test_turn_off_twice_is_the_same_as_once():
    from kestrel.llm import consent

    async def twice(s):
        await consent.turn_off(s)
        await consent.turn_off(s)

    # No switch row yet: the second call must find the row the first one added, not add another.
    assert _run(twice, OTHER) == {**OTHER, ENABLED: False}
