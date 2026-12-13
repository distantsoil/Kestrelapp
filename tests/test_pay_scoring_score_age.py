"""Older scores after evaluate/v5 (issue 319 change 2, D-SCORE-921).

evaluate/v5 renders byte for byte as evaluate/v4 for every role that is not a no-read role (a role
with a posted figure that `margin.floor_comparable` refuses). So while v5 is current, a v4 read is
current on any other role (no older line, no strip, not counted) and older on a no-read role, and
an evaluate/v2 read with no corrections (`SAME_WHEN_EMPTY`) stays current except on a no-read role.
With the internal setting at v4 everything reads as it does today.

S-1 v5 current. S-2 the setting at v4 (a control, green before the change).
The rules are pure: the roles and reads are invented namespaces, nothing touches a database, a
model or a network."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kestrel.config import bind_disclosure, get_settings
from kestrel.learning import score_age

SCORED_AT = "2026-11-01T09:00:00.000000+00:00"
BEFORE = "2026-10-01T09:00:00.000000+00:00"  # a correction made before the read
AFTER = "2026-11-20T09:00:00.000000+00:00"  # one made after it
V5 = {"employment": "evaluate/v5", "consulting": "evaluate_consulting/v5"}
_VER = {"employment": "evaluate", "consulting": "evaluate_consulting"}


def _role(**kw) -> SimpleNamespace:
    base = dict(
        id=41, track="employment", opp_type="job_posting", title="Operations Analyst",
        description_md="Reports.", comp_min=48_000.0, comp_max=60_000.0, comp_currency="GBP",
        comp_currency_known=True, comp_interval="year", comp_interval_known=True,
        comp_source="structured", trigger_data=None, event_date=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _usd(**kw) -> SimpleNamespace:
    return _role(**{"comp_currency": "USD", **kw})


def _lead(**kw) -> SimpleNamespace:
    base = dict(track="consulting", opp_type="contract_posting", comp_min=40.0, comp_max=60.0,
                comp_currency="USD", comp_interval="hour")
    base.update(kw)
    return _role(**base)


_NO_FIGURE = dict(comp_min=None, comp_max=None, comp_currency=None, comp_currency_known=None,
                  comp_interval=None, comp_interval_known=None, comp_source="none")

# Every named case with a posted figure and no read.
NO_READ = [
    pytest.param(_role(), id="gbp"),
    pytest.param(_role(comp_currency="EUR"), id="eur"),
    pytest.param(_role(comp_currency="CHF"), id="chf"),
    pytest.param(_role(comp_currency="eur"), id="eur-lowercase"),
    pytest.param(_usd(comp_currency_known=False), id="assumed-usd"),
    pytest.param(_role(comp_currency=None, comp_currency_known=None), id="null-currency"),
    pytest.param(_usd(comp_currency_known=None), id="null-currency-known"),
    pytest.param(_lead(), id="lead-usd-hour"),
    pytest.param(_lead(comp_interval="week", comp_min=400.0, comp_max=500.0), id="lead-week"),
    pytest.param(_lead(comp_interval="month", comp_min=4000.0, comp_max=5000.0), id="lead-month"),
    pytest.param(_lead(comp_interval="year", comp_interval_known=False, comp_min=300.0,
                       comp_max=500.0), id="lead-year-no-period"),
    pytest.param(_lead(comp_interval=None, comp_interval_known=None, comp_min=300.0,
                       comp_max=500.0), id="lead-null-period"),
    pytest.param(_lead(comp_interval="day", comp_currency="GBP", comp_min=400.0,
                       comp_max=500.0), id="lead-gbp-day"),
    pytest.param(_lead(comp_interval="day", comp_currency_known=False, comp_min=400.0,
                       comp_max=500.0), id="lead-assumed-usd-day"),
    pytest.param(_lead(comp_interval="day", comp_interval_known=False, comp_min=400.0,
                       comp_max=500.0), id="lead-usd-assumed-day"),
]

# Roles whose prompt v5 renders exactly as v4.
SAME_AS_V4 = [
    pytest.param(_usd(), id="stated-usd"),
    pytest.param(_usd(comp_currency="usd"), id="stated-usd-lowercase"),
    pytest.param(_usd(comp_interval_known=False), id="stated-usd-no-period"),
    pytest.param(_lead(comp_interval="day", comp_min=400.0, comp_max=500.0), id="lead-usd-day"),
    pytest.param(_role(**_NO_FIGURE), id="no-figure"),
    pytest.param(_lead(**_NO_FIGURE), id="lead-no-figure"),
    pytest.param(_role(opp_type="trigger_event", event_date="2026-10-20",
                       trigger_data={"event_type": "funding", "evidence_quote": "Raised."},
                       description_md=None, **_NO_FIGURE), id="trigger-event"),
]

# A comparable role and a role with no posted figure (an evaluate/v2 read stays current on them).
V2_CURRENT = [
    pytest.param(_usd(), id="stated-usd"),
    pytest.param(_lead(comp_interval="day", comp_min=400.0, comp_max=500.0), id="lead-usd-day"),
    pytest.param(_role(**_NO_FIGURE), id="no-figure"),
    pytest.param(_lead(**_NO_FIGURE), id="lead-no-figure"),
]


def _read(role, version: str, **kw) -> SimpleNamespace:
    base = dict(id=7, opportunity_id=role.id, tier=2, track=role.track,
                prompt_version=f"{_VER[role.track]}/{version}", created_at=SCORED_AT,
                correction_ids=[], blocks={}, updated_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _note(role, *, cid: int = 3, at: str = BEFORE) -> SimpleNamespace:
    """A `posting` correction on this role that the prompt states."""
    return SimpleNamespace(
        id=cid, scope="posting", track=role.track, opportunity_id=role.id,
        requirement_text="Weekly operations reporting", requirement_hash="h-weekly",
        operator_state="met", kestrel_state="missing", reason="misread",
        note="They mean the Monday summary.", archived_at=None, story_deleted_at=None,
        story_id=None, created_at=at, updated_at=at,
    )


def _same_when_pay_read():
    from kestrel.learning.score_age import SAME_WHEN_PAY_READ

    assert SAME_WHEN_PAY_READ == {"evaluate/v5": "evaluate/v4",
                                  "evaluate_consulting/v5": "evaluate_consulting/v4"}


def _assert_current(role, ev, corrections=()) -> None:
    rows = list(corrections)
    assert score_age.is_older(role, ev, rows) is False
    assert score_age.changed_things(role, ev, rows) == 0


# ------------------------------------------------------------------------- S-1: v5 current
@pytest.mark.parametrize("role", SAME_AS_V4)
def test_s1_a_v4_read_is_current_while_v5_is_current_on_a_role_v5_renders_as_v4(role):
    _same_when_pay_read()
    with score_age.pinned(V5):
        ev = _read(role, "v4")
        _assert_current(role, ev)
        assert score_age.needs_corrections(role, ev) is True  # the corrections rule decides
        # A correction the read was given stays current; one added after marks it, as for v5.
        note = _note(role)
        _assert_current(role, _read(role, "v4", correction_ids=[note.id]), [note])
        late = _note(role, at=AFTER)
        assert score_age.is_older(role, _read(role, "v4", correction_ids=[late.id]), [late])


@pytest.mark.parametrize("role", NO_READ)
def test_s1_a_v4_read_is_older_on_a_no_read_role_while_v5_is_current(role):
    _same_when_pay_read()
    with score_age.pinned(V5):
        ev = _read(role, "v4")
        assert score_age.is_older(role, ev) is True
        assert score_age.needs_corrections(role, ev) is False  # older by its version alone
        # The strip counts the lines its block states, as for any version-older read.
        note = _note(role)
        given = _read(role, "v4", correction_ids=[note.id])
        assert score_age.is_older(role, given, [note]) is True
        assert score_age.changed_things(role, given, [note]) == 1


@pytest.mark.parametrize("role", [*SAME_AS_V4, *NO_READ])
def test_s1_a_v3_read_is_older_while_v5_is_current(role):
    _same_when_pay_read()
    with score_age.pinned(V5):
        ev = _read(role, "v3")
        assert score_age.is_older(role, ev) is True
        assert score_age.needs_corrections(role, ev) is False


@pytest.mark.parametrize("role", [*SAME_AS_V4, *NO_READ])
def test_s1_a_v5_read_follows_the_corrections_rule_as_today(role):
    _same_when_pay_read()
    with score_age.pinned(V5):
        _assert_current(role, _read(role, "v5"))
        note = _note(role)
        _assert_current(role, _read(role, "v5", correction_ids=[note.id]), [note])
        late = _note(role, at=AFTER)
        missed = _read(role, "v5", correction_ids=[late.id])
        assert score_age.is_older(role, missed, [late]) is True
        assert score_age.changed_things(role, missed, [late]) == 1


@pytest.mark.parametrize("role", NO_READ)
def test_s1_a_v2_read_with_no_corrections_is_older_on_a_no_read_role(role):
    _same_when_pay_read()
    with score_age.pinned(V5):
        ev = _read(role, "v2")
        assert score_age.is_older(role, ev) is True
        assert score_age.is_older(role, ev, []) is True


@pytest.mark.parametrize("role", V2_CURRENT)
def test_s1_a_v2_read_with_no_corrections_is_current_on_a_comparable_or_no_figure_role(role):
    _same_when_pay_read()
    with score_age.pinned(V5):
        ev = _read(role, "v2")
        _assert_current(role, ev)
        assert score_age.needs_corrections(role, ev) is True
        # A v2 read was given no block, so a line in it now makes it older, as today.
        assert score_age.is_older(role, ev, [_note(role)]) is True


# ------------------------------------------------------------- S-2: the setting at v4 (control)
def _v4_versions() -> dict[str, str]:
    s = get_settings().model_copy(deep=True)
    s.scoring.evaluate_version = "v4"
    bind_disclosure(s)
    return score_age.versions_for(s)


@pytest.mark.parametrize("role", [*SAME_AS_V4, *NO_READ])
def test_s2_with_the_setting_at_v4_a_v4_read_is_current_on_every_role(role):
    versions = _v4_versions()
    assert versions == {"employment": "evaluate/v4", "consulting": "evaluate_consulting/v4"}
    with score_age.pinned(versions):
        _assert_current(role, _read(role, "v4"))
        note = _note(role)
        _assert_current(role, _read(role, "v4", correction_ids=[note.id]), [note])
        assert score_age.is_older(role, _read(role, "v3")) is True


@pytest.mark.parametrize("role", NO_READ)
def test_s2_with_the_setting_at_v4_a_v2_read_with_no_corrections_on_a_no_read_role_is_current(
        role):
    with score_age.pinned(_v4_versions()):
        _assert_current(role, _read(role, "v2"))
