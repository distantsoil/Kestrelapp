"""Review round 1 of issues 368 and 369 (addenda to D-PRIV-36801 and D-PRIV-36802): a restore
with the AI and connection settings box ticked keeps this computer's acceptance record whole.

Invariant: a restore never brings in consent and never hides a notice this computer still owes
the person. What the disclosure said when it was accepted (`acknowledged_terms`) is a mapping,
so a restore sees it as leaves below the always-kept key; each leaf is this computer's, like the
key. Cloud-safe: a migrated SQLite file, no network."""
from __future__ import annotations

import pytest

from kestrel.services import backup
from tests import test_notice_owed_368 as n
from tests._crawl_support import stale_terms
from tests.test_hosted_mode import _db_settings

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

TERMS = "llm.hosted_mode.acknowledged_terms"


@pytest.mark.parametrize("opt_in", [False, True])
def test_the_notice_survives_restoring_a_backup_made_before_accepting(tmp_path, opt_in):
    """Accept online models, change the Other service address (the tick is cleared), then
    restore your own backup from before you accepted: the notice shown before is still shown."""
    n._fresh_db()
    archive = n.create_backup(tmp_path)  # holds no acceptance at all
    n._accepted_with_the_older_notice_closed()
    with n._app() as c:
        n._save_address(c, n.FIRST)
        n._save_address(c, n.SECOND)
        assert n._shows(n._notice(c))
    kept = n._get(TERMS)
    assert kept
    n.restore_backup(archive, restore_local_settings=opt_in)
    assert n._get(TERMS) == kept
    with n._app() as c:
        assert n._shows(n._notice(c))


@pytest.mark.parametrize("opt_in", [False, True])
def test_a_restore_never_makes_a_stale_acceptance_current(tmp_path, opt_in):
    """This computer accepted an older disclosure (online paused); the backup holds an acceptance
    of the current one. Restoring it must not turn online models back on."""
    n._fresh_db()
    n._accepted()
    archive = n.create_backup(tmp_path)
    n._fresh_db()
    n._accepted()
    n._put(TERMS, stale_terms())
    assert not _db_settings().llm.hosted_mode.active
    n.restore_backup(archive, restore_local_settings=opt_in)
    assert n._get(TERMS) == stale_terms()
    hosted = _db_settings().llm.hosted_mode
    assert not hosted.acknowledgement_current and not hosted.active


def test_a_restore_onto_a_computer_that_never_accepted_brings_no_acceptance(tmp_path):
    n._fresh_db()
    n._accepted()
    archive = n.create_backup(tmp_path)
    n._fresh_db()
    n.restore_backup(archive, restore_local_settings=True)
    hosted = _db_settings().llm.hosted_mode
    assert not hosted.enabled and not hosted.acknowledged_at and not hosted.acknowledged_terms


@pytest.mark.parametrize("key", sorted(backup.ALWAYS_KEPT_KEYS))
def test_every_always_kept_key_keeps_what_is_below_it(key):
    assert backup._always_kept(key)
    assert backup._always_kept(f"{key}.any.leaf")
    assert not backup._always_kept(f"{key}_other")
