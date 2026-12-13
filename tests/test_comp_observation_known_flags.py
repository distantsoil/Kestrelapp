"""comp_observation.currency_known and interval_known: whether an observation's currency and
period were stated (D-SCORE-920).

Migration 0045 adds both columns. An existing row takes the records of the posting it came from
only when that posting still holds exactly the observed pay (same figures, currency and period);
every other existing row stays NULL, which the similar-roles numbers and the comp range read as
not stated and leave out (owner, 2026-12-07: "only compare pay stated in dollars"; a day rate
only when the day was stated). The posting's records are its current ones: Kestrel cannot tell
what it said when the observation was written, and the owner chose to trust them ("No, trust the
postings current record"), so a record that changed with the same pay is copied as it is now. A
backup from before 0045 is migrated the same way when it is restored; a restore from 0045 or
later copies the columns as they are. Downgrade drops both columns and keeps every row, and loses
the marks written since 0045 that the rule cannot rebuild (owner: "Yes, accept it"). (r9) 0045
also records every kept role's stored pre_score once, for change 2's correction (D-SCORE-921), and
a re-seen posting's observations of unchanged pay take its new record. Invented data only; no
network, no model."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from alembic import command

from kestrel import paths
from kestrel.db import migrate
from kestrel.services import backup


def _go(db: Path, direction: str, rev: str) -> None:
    with paths.resource_path(paths.packaged_migrations()) as mig_dir:
        cfg = migrate._config(str(mig_dir), db)
        (command.upgrade if direction == "up" else command.downgrade)(cfg, rev)


_OPP = ("INSERT INTO opportunity (id, track, opp_type, remote_type, comp_source, "
        "description_tokens, first_seen_at, last_seen_at, seen_count, ghost_score, version, "
        "is_canonical, liveness, stage, pre_score, comp_min, comp_max, comp_currency, "
        "comp_interval, comp_currency_known, comp_interval_known) VALUES (?, 'employment', "
        "'job_posting', 'remote', 'structured', 0, '2026-01-01', '2026-01-01', 1, 0.1, 1, 1, "
        "'unknown', 'new', 0, ?, ?, ?, ?, ?, ?)")
_OBS = ("INSERT INTO comp_observation (id, opportunity_id, normalized_title, min, max, currency, "
        "interval, source, observed_at) VALUES (?, ?, 'operations analyst', ?, ?, ?, ?, "
        "'structured', '2026-01-01')")


_PAY = (50_000, 60_000, "USD", "year")
_NEW_PAY = (70_000, 80_000, "USD", "year")


def _seed_at_0044(db: Path) -> None:
    """Observations on a 0044 database, one or more per case, written as ingest would have: each
    posting as it stood when an observation was written, then its later changes."""
    _go(db, "up", "0044")
    con = sqlite3.connect(db)
    try:
        # (id, pay, currency_known, interval_known)
        con.executemany(_OPP, [
            (1, *_PAY, 1, 0),        # stated dollars, an assumed year, unchanged
            (2, *_PAY, 0, 1),        # assumed dollars, a stated year, unchanged
            (3, *_PAY, 1, 1),        # its pay changes below
            (4, *_PAY, None, None),  # from before migrations 0037 and 0040
            (5, *_PAY, 0, 1),        # both records change below (to stated, assumed), same pay
            (6, *_PAY, 1, 1),        # its currency record changes to assumed below, same pay
            (7, *_PAY, 0, 0),        # its pay changes, then changes back, now stated, below
        ])
        con.executemany(_OBS, [
            (1, 1, *_PAY), (2, 2, *_PAY), (3, 3, *_PAY), (4, 4, *_PAY),
            (5, None, *_PAY),  # no posting linked
            (6, 5, *_PAY), (7, 6, *_PAY), (8, 7, *_PAY),
        ])
        con.execute("UPDATE opportunity SET comp_min = 70000, comp_max = 80000 WHERE id = 3")
        con.execute("UPDATE opportunity SET comp_currency_known = 1, comp_interval_known = 0 "
                    "WHERE id = 5")
        con.execute("UPDATE opportunity SET comp_currency_known = 0 WHERE id = 6")
        con.execute("UPDATE opportunity SET comp_min = 70000, comp_max = 80000 WHERE id = 7")
        con.execute(_OBS, (9, 7, *_NEW_PAY))
        con.execute("UPDATE opportunity SET comp_min = 50000, comp_max = 60000, "
                    "comp_currency_known = 1, comp_interval_known = 1 WHERE id = 7")
        con.execute(_OBS, (10, 7, *_PAY))
        con.commit()
    finally:
        con.close()


def _known(db: Path) -> dict[int, tuple]:
    """{observation id: (currency_known, interval_known)}."""
    con = sqlite3.connect(db)
    try:
        return {i: (c, p) for i, c, p in con.execute(
            "SELECT id, currency_known, interval_known FROM comp_observation ORDER BY id")}
    finally:
        con.close()


_NONE = (None, None)
_EXPECTED = {1: (1, 0), 2: (0, 1), 3: _NONE, 4: _NONE, 5: _NONE, 6: (1, 0), 7: (0, 1),
             8: (1, 1), 9: _NONE, 10: (1, 1)}


def test_0045_sits_on_0044_and_is_head():
    from alembic.script import ScriptDirectory

    with paths.resource_path(paths.packaged_migrations()) as mig_dir:
        script = ScriptDirectory.from_config(migrate._config(str(mig_dir), ":memory:"))
    assert script.get_revision("0045").down_revision == "0044"
    assert migrate.head_revision() == "0045"


def test_upgrade_records_only_what_the_linked_posting_still_states(tmp_path):
    db = tmp_path / "k.db"
    _seed_at_0044(db)
    _go(db, "up", "head")
    assert _known(db) == _EXPECTED


def test_upgrade_trusts_the_postings_current_record_and_cannot_prove_its_history(tmp_path):
    """Owner, 2026-12-07: "No, trust the postings current record". With the same pay, the record
    is the posting's record now, whatever it was when the observation was written: Kestrel kept
    no history of it, so this cannot prove provenance. Pinned case by case."""
    db = tmp_path / "k.db"
    _seed_at_0044(db)
    _go(db, "up", "head")
    known = _known(db)
    # Written while the dollars were assumed and the year stated; the posting now states the
    # dollars and assumes the year: marked so, both records as they are today.
    assert known[6] == (1, 0)
    assert known[7] == (0, 1)  # written while stated; the posting assumes the dollars now
    # The same pay seen again after a change: both observations of it take today's records,
    # and the one in between (pay the posting no longer shows) has none.
    assert (known[8], known[9], known[10]) == ((1, 1), _NONE, (1, 1))
    assert known[4] == _NONE  # the posting is from before 0037 and 0040: no record to copy
    assert known[5] == _NONE  # no posting linked


@pytest.mark.parametrize("field, posting_pay", [
    pytest.param("min", (51_000, 60_000, "USD", "year"), id="minimum"),
    pytest.param("max", (50_000, 61_000, "USD", "year"), id="maximum"),
    pytest.param("currency", (50_000, 60_000, "GBP", "year"), id="currency"),
    pytest.param("interval", (50_000, 60_000, "USD", "day"), id="period"),
])
def test_upgrade_copies_a_record_only_when_each_part_of_the_pay_matches(
        tmp_path, field, posting_pay):
    """The posting's record describes the pay it shows now. If any one of the minimum, maximum,
    currency or period differs from what the observation holds, the record belongs to other pay
    and is not copied: a dollar observation never takes the stated-dollars record of a posting
    that now says pounds. The same posting with the pay matching copies both records."""
    db = tmp_path / "k.db"
    _go(db, "up", "0044")
    con = sqlite3.connect(db)
    try:
        con.executemany(_OPP, [(1, *posting_pay, 1, 1), (2, *_PAY, 1, 1)])
        con.executemany(_OBS, [(1, 1, *_PAY), (2, 2, *_PAY)])
        con.commit()
    finally:
        con.close()
    _go(db, "up", "head")
    assert _known(db) == {1: _NONE, 2: (1, 1)}, field


_OBS_HEAD = ("INSERT INTO comp_observation (id, opportunity_id, normalized_title, min, max, "
             "currency, interval, source, observed_at, currency_known, interval_known) VALUES "
             "(?, ?, 'operations analyst', ?, ?, ?, ?, 'structured', '2026-01-01', ?, ?)")


def test_a_round_trip_through_0044_loses_marks_the_posting_no_longer_backs(tmp_path):
    """Owner, 2026-12-07: "Yes, accept it". A mark written after 0045 lives only in the column;
    downgrading drops it, and upgrading again rebuilds only what the posting still backs. An
    observation whose posting has changed its pay since comes back NULL, so the similar-roles
    numbers and the comp range leave it out from then on."""
    db = tmp_path / "k.db"
    _go(db, "up", "head")
    con = sqlite3.connect(db)
    try:
        con.execute(_OPP, (1, *_PAY, 1, 1))
        con.execute(_OBS_HEAD, (1, 1, *_PAY, 1, 1))  # written by ingest at 0045
        con.execute("UPDATE opportunity SET comp_min = 70000, comp_max = 80000 WHERE id = 1")
        con.execute(_OBS_HEAD, (2, 1, *_NEW_PAY, 1, 1))  # the changed pay, written by ingest
        con.commit()
    finally:
        con.close()
    assert _known(db) == {1: (1, 1), 2: (1, 1)}
    _go(db, "down", "0044")
    _go(db, "up", "head")
    assert _known(db) == {1: _NONE, 2: (1, 1)}


def test_downgrade_drops_the_column_and_keeps_every_row(tmp_path):
    db = tmp_path / "k.db"
    _seed_at_0044(db)
    _go(db, "up", "head")
    _go(db, "down", "0044")
    con = sqlite3.connect(db)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(comp_observation)")}
        assert "currency_known" not in cols and "interval_known" not in cols
        assert con.execute("SELECT COUNT(*) FROM comp_observation").fetchone()[0] == 10
    finally:
        con.close()
    _go(db, "up", "head")  # and up again, the same records
    assert _known(db) == _EXPECTED


def test_a_backup_from_before_0045_is_restored_with_the_same_records(tmp_path):
    """Restore migrates an older backup's private copy to head (backup._work_copy), then imports
    the columns our schema has (backup._import_rows)."""
    staged = tmp_path / "staged" / backup.DB_NAME
    staged.parent.mkdir()
    _seed_at_0044(staged)
    work, _ = backup._work_copy(staged, tmp_path / "work")
    assert _known(work) == _EXPECTED
    target = tmp_path / "target.db"
    migrate.run_migrations(target)
    backup._import_rows(work, target)
    assert _known(target) == _EXPECTED


def test_a_backup_from_0045_keeps_its_records(tmp_path):
    staged = tmp_path / "staged" / backup.DB_NAME
    staged.parent.mkdir()
    _seed_at_0044(staged)
    _go(staged, "up", "head")
    con = sqlite3.connect(staged)
    try:
        con.execute("UPDATE comp_observation SET currency_known = 1, interval_known = 0 "
                    "WHERE id = 5")
        con.commit()
    finally:
        con.close()
    work, _ = backup._work_copy(staged, tmp_path / "work")
    target = tmp_path / "target.db"
    migrate.run_migrations(target)
    backup._import_rows(work, target)
    assert _known(target) == {**_EXPECTED, 5: (1, 0)}


def test_a_stored_leads_pay_with_no_stated_period_stays_out_of_the_salary_pools(tmp_path):
    """A lead's budget with no period, observed before 0045: its posting still shows the same pay,
    so 0045 copies the posting's records, stated dollars and an assumed "year" (1, 0). 0045 does
    nothing else to it; the pools read the linked posting's track and leave a lead's assumed
    period out (owner item 9: an assumed period is a salary's only). Five such leads beside four
    salaries leave the salary pool at four, too few, rather than nine."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from kestrel.intelligence.comp import comp_range

    db = tmp_path / "k.db"
    _go(db, "up", "0044")
    budget = (120_000, 150_000, "USD", "year")
    con = sqlite3.connect(db)
    try:
        con.executemany(_OPP, [(i, 70_000 + i, 80_000 + i, "USD", "year", 1, 1)
                               for i in range(1, 5)])
        con.executemany(_OPP, [(i, *budget, 1, 0) for i in range(5, 10)])
        con.execute("UPDATE opportunity SET track = 'consulting', opp_type = 'contract_posting' "
                    "WHERE id >= 5")
        con.executemany(_OBS, [(i, i, 70_000 + i, 80_000 + i, "USD", "year")
                               for i in range(1, 5)])
        con.executemany(_OBS, [(i, i, *budget) for i in range(5, 10)])
        con.commit()
    finally:
        con.close()
    _go(db, "up", "head")
    assert _known(db) == {**{i: (1, 1) for i in range(1, 5)}, **{i: (1, 0) for i in range(5, 10)}}

    async def pool():
        engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
        try:
            async with async_sessionmaker(engine)() as s:
                return await comp_range(s, normalized_title="operations analyst")
        finally:
            await engine.dispose()

    rng = asyncio.run(pool())
    assert (rng.n, rng.sufficient) == (4, False)


# ------------------------------------------------- the stored pre_score record (D-SCORE-920/921)
_PRE_SCORES = "tier0_pay_share.pre_score"


def _pre_scores(db: Path) -> dict | None:
    import json

    con = sqlite3.connect(db)
    try:
        row = con.execute("SELECT value FROM setting WHERE key = ?", (_PRE_SCORES,)).fetchone()
    finally:
        con.close()
    return None if row is None else json.loads(row[0])


def _seed_roles_at_0044(db: Path) -> None:
    """(id, stage, stored pre_score, comp_min, comp_max): every stage, with and without a figure."""
    _go(db, "up", "0044")
    con = sqlite3.connect(db)
    try:
        for rid, stage, pre, lo, hi in [
            (1, "t0_pass", 2.5, 50_000, 60_000), (2, "t2_done", 3.0, None, 80_000),
            (3, "new", 0.0, 50_000, 60_000), (4, "t0_reject", 0.0, 50_000, 60_000),
            (5, "t1_reject", 1.2, 50_000, 60_000), (6, "t1_pass", 1.7, None, None),
            (7, "error", 0.4, 50_000, 60_000), (8, "t3_done", 4.25, 50_000, 60_000),
            (9, "quarantined", 0.0, 50_000, 60_000),
        ]:
            con.execute(_OPP, (rid, lo, hi, "GBP", "year", 1, 1))
            con.execute("UPDATE opportunity SET stage = ?, pre_score = ? WHERE id = ?",
                        (stage, pre, rid))
        con.commit()
    finally:
        con.close()


_RECORDED = {"1": 2.5, "2": 3.0, "7": 0.4, "8": 4.25, "9": 0.0}


def test_upgrade_records_the_stored_pre_score_of_every_kept_role_with_a_figure(tmp_path):
    """Change 2's correction needs to know which stored values still carry the old pay share:
    only a role scored before this upgrade does. Not recorded: a role Tier 0 has not scored
    (new), one a rule or the quick screen set aside, and one with no posted figure."""
    db = tmp_path / "k.db"
    _seed_roles_at_0044(db)
    assert _pre_scores(db) is None
    _go(db, "up", "head")
    assert _pre_scores(db) == _RECORDED


def test_a_second_upgrade_keeps_the_first_record_and_a_downgrade_leaves_it(tmp_path):
    db = tmp_path / "k.db"
    _seed_roles_at_0044(db)
    _go(db, "up", "head")
    _go(db, "down", "0044")
    assert _pre_scores(db) == _RECORDED
    con = sqlite3.connect(db)
    try:
        con.execute("UPDATE opportunity SET pre_score = 9.5 WHERE id = 1")
        con.execute(_OPP, (10, 50_000, 60_000, "GBP", "year", 1, 1))
        con.execute("UPDATE opportunity SET stage = 't0_pass', pre_score = 1.0 WHERE id = 10")
        con.commit()
    finally:
        con.close()
    _go(db, "up", "head")
    assert _pre_scores(db) == _RECORDED


def test_a_new_install_records_nothing_to_correct(tmp_path):
    """No kept role has a figure: no row is written (a fresh install writes no setting)."""
    db = tmp_path / "k.db"
    migrate.run_migrations(db)
    assert _pre_scores(db) is None


def test_the_record_is_kept_out_of_the_config_layer(tmp_path):
    """One row holds every kept role: the polled settings read must not fetch it."""
    from sqlalchemy.dialects import sqlite

    from kestrel.services import setting_overrides as so

    assert so.is_config_key(_PRE_SCORES) is False
    db = tmp_path / "k.db"
    _seed_roles_at_0044(db)
    _go(db, "up", "head")
    sql = str(so.config_rows_select().compile(
        dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}))
    con = sqlite3.connect(db)
    try:
        assert _PRE_SCORES not in {k for k, _v in con.execute(sql)}
        assert con.execute("SELECT COUNT(*) FROM setting WHERE key = ?",
                           (_PRE_SCORES,)).fetchone()[0] == 1
    finally:
        con.close()


def test_a_backup_from_before_0045_is_restored_with_its_own_record(tmp_path):
    """The work copy is migrated to head, so its record is made from the backup's own roles and
    comes across with them (`setting` is a restored table)."""
    staged = tmp_path / "staged" / backup.DB_NAME
    staged.parent.mkdir()
    _seed_roles_at_0044(staged)
    work, _ = backup._work_copy(staged, tmp_path / "work")
    target = tmp_path / "target.db"
    migrate.run_migrations(target)
    assert _pre_scores(target) is None
    backup._import_rows(work, target)
    assert _pre_scores(target) == _RECORDED


# --------------------------------------------- the same pay with a new record (normalize, r9)
def _raw(text: str, *, assumed: bool, high: float = 60_000.0):
    from kestrel.ingest.base import RawPosting

    return RawPosting(external_id="1", url="u", title="Operations Analyst", org_name="Acme",
                      description_md=text, comp_min=50_000.0, comp_max=high, comp_currency="USD",
                      comp_interval="year", comp_currency_assumed=assumed)


@pytest.mark.parametrize("before, after", [(False, True), (True, False)])
async def test_a_record_change_alone_updates_the_postings_observation(sm, before, after):
    """A re-seen posting whose figures are unchanged but whose record of what was stated changed
    (a board starts sending its currency, or stops) used to leave its observation with the old
    record, so a pool counted an assumed currency as stated. The posting's observations of that
    pay now take the posting's record, as 0045 copies it; a changed figure is still a new
    observation beside the old one."""
    from sqlalchemy import select

    from kestrel.db.models import CompObservation, Source
    from kestrel.ingest.normalize import normalize_and_store

    async with sm() as s:
        src = Source(track="employment", kind="greenhouse", name="s", config={}, enabled=True)
        s.add(src)
        await s.flush()
        await normalize_and_store(s, _raw("First text about reporting work.", assumed=not before),
                                  source=src)
        await s.commit()
        res = await normalize_and_store(
            s, _raw("Second, quite different text about dashboards and trainings.",
                    assumed=not after), source=src)
        await s.commit()
        assert res.action == "reseen_changed"
        assert res.opportunity.comp_currency_known is after
        obs = (await s.execute(select(CompObservation))).scalars().all()
        assert [(o.min, o.max, o.currency_known) for o in obs] == [(50_000.0, 60_000.0, after)]
        await normalize_and_store(
            s, _raw("Third text, again different, about finance operations.", assumed=not after,
                    high=70_000.0), source=src)
        await s.commit()
        obs = (await s.execute(
            select(CompObservation).order_by(CompObservation.id))).scalars().all()
        assert [(o.max, o.currency_known) for o in obs] == [(60_000.0, after), (70_000.0, after)]
