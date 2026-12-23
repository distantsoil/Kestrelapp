"""#230 step 3, one rule with two purposes: `setup_state.may_send`.

INVARIANT: nothing reaches an online provider unless `may_send` allows the purpose the caller
names, and the two purposes answer differently on a default card: a send the person confirms
(inference) is not refused for a card the person never saved, while the provider reads
(provider_read) are: with no run choice saved, the model list, the balance and the page views'
reads stay off (owner, question 1 of the design memo; #283). `online_send_held` and
`online_not_in_use` are one-line delegates of it, under their own names.

Also #282: a stale tick refuses the send in the send plan with the switched-off words, never
reaching the client, whose refusal the guard reported as "could not reach the AI".

Invented values only; nothing here touches the network.
"""

from __future__ import annotations

import inspect

import pytest

from kestrel.config import HostedMode, get_settings
from kestrel.llm import consent

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

ACK = "2026-10-01T00:00:00+00:00"


def _settings(*, enabled=True, ticked=True, stale=False, card=None):
    settings = get_settings().model_copy(deep=True)
    hm = settings.llm.hosted_mode
    hm.enabled = enabled
    if ticked:
        hm.acknowledged_at = ACK
        terms = HostedMode().disclosure_terms()
        if stale:
            terms["tier2_ceiling_tokens"] = int(terms["tier2_ceiling_tokens"]) + 1
        hm.acknowledged_terms = terms
    hm._run_card = card
    return settings


def _state(**kw):
    return consent.OnlineState(**{"switch_on": True, "tick_current": True, "tick_stale": False,
                             "card_choice": "both", "card_is_stored": True, **kw})


# ------------------------------------------------------------------------- the rule, by purpose
@pytest.mark.parametrize(("state", "inference", "provider_read"), [
    (_state(), None, None),
    (_state(card_choice="hosted"), None, None),
    (_state(card_choice="local"), "local_chosen", "local_chosen"),
    # A default card: the person saved no choice (#283).
    (_state(card_choice="both", card_is_stored=False), None, "no_card"),
    (_state(card_choice="hosted", card_is_stored=False), None, "no_card"),
    (_state(card_choice="local", card_is_stored=False), None, "local_chosen"),
    # No card known at all (settings not built from the rows).
    (_state(card_choice=None, card_is_stored=False), None, "no_card"),
    (_state(switch_on=False), "switched_off", "switched_off"),
    (_state(tick_current=False, tick_stale=True), "tick_stale", "tick_stale"),
    (_state(tick_current=False), "not_ticked", "not_ticked"),
    (consent.UNREADABLE_STATE, "unreadable", "unreadable"),
])
def test_each_state_answers_per_purpose(state, inference, provider_read):
    assert consent.may_send(state, "inference").reason == inference
    assert consent.may_send(state, "provider_read").reason == provider_read
    assert consent.may_send(state, "inference").allowed is (inference is None)
    assert consent.may_send(state, "provider_read").allowed is (provider_read is None)


@pytest.mark.parametrize(("reason", "sentence"), [
    ("switched_off", consent.ONLINE_OFF), ("tick_stale", consent.ONLINE_OFF),
    ("not_ticked", consent.ONLINE_OFF),
    ("local_chosen", consent.LOCAL_CHOSEN), ("no_card", consent.NO_CARD),
    ("unreadable", consent.STATE_UNREADABLE),
])
def test_the_sentence_is_chosen_with_the_reason(reason, sentence):
    states = {"switched_off": _state(switch_on=False),
              "tick_stale": _state(tick_current=False, tick_stale=True),
              "not_ticked": _state(tick_current=False),
              "local_chosen": _state(card_choice="local"),
              "no_card": _state(card_is_stored=False),
              "unreadable": consent.UNREADABLE_STATE}
    decision = consent.may_send(states[reason], "provider_read")
    assert (decision.reason, decision.sentence) == (reason, sentence)


@pytest.mark.parametrize(("state", "reason"), [
    (_state(), None),
    (_state(card_is_stored=False), None),  # a default card: Connect ran on the base (#230 r1)
    (_state(card_choice=None, card_is_stored=False), None),
    (_state(card_choice="local"), "local_chosen"),
    (_state(card_choice="local", card_is_stored=False), "local_chosen"),
    (_state(switch_on=False), "switched_off"),
    (_state(tick_current=False, tick_stale=True), "tick_stale"),
    (consent.UNREADABLE_STATE, "unreadable"),
])
def test_connect_keeps_the_rule_it_had_before_283(state, reason):
    """#283 changed the provider reads only. The person's own Connect press under standing
    consent still runs on a card with no saved choice, and still stops for Local, the switch,
    the tick and an unreadable state."""
    assert consent.may_send(state, "connect").reason == reason


def test_the_no_card_sentence_is_the_one_the_owner_approved():
    """Owner, item 88, 2026-12-01: "Approve as written" (D-ARCH-11 amendment)."""
    assert consent.NO_CARD == (
        "No choice is saved under Settings > This computer, so online models are not in use. "
        "Choose Online model or Both there to use them.")


def test_key_checks_and_local_calls_are_always_allowed():
    for state in (consent.UNREADABLE_STATE, _state(switch_on=False), _state(card_is_stored=False)):
        assert consent.may_send(state, "key_check").allowed
        assert consent.may_send(state, "local").allowed


def test_an_escalation_needs_its_approval():
    refused = consent.may_send(_state(switch_on=False), "escalation")
    assert (refused.allowed, refused.reason) == (False, "not_confirmed")
    assert consent.may_send(_state(switch_on=False), "escalation", approval=object()).allowed


def test_an_unknown_purpose_is_an_error():
    with pytest.raises(ValueError):
        consent.may_send(_state(), "inferance")


# ---------------------------------------------------------------------- reading OnlineState
def test_state_of_reads_the_switch_the_tick_and_the_card():
    s = consent.state_of(_settings(card={"setup.run_choice": "hosted", "llm.mode": "hosted"}))
    assert s == consent.OnlineState(True, True, False, "hosted", True)


def test_state_of_judges_rows_given_for_this_call_over_the_loaded_card():
    s = consent.state_of(_settings(card={"setup.run_choice": "hosted"}),
                         {"setup.run_choice": "local"})
    assert (s.card_choice, s.card_is_stored) == ("local", True)


def test_state_of_marks_a_stale_tick():
    s = consent.state_of(_settings(stale=True, card={}))
    assert (s.switch_on, s.tick_current, s.tick_stale) == (True, False, True)


def test_state_of_reads_no_card_while_online_is_off():
    s = consent.state_of(_settings(enabled=False, card={"setup.run_choice": "hosted"}))
    assert (s.card_choice, s.card_is_stored) == (None, False)


# --------------------------------------------------- the two old rules are one-line delegates
@pytest.mark.parametrize("fn", [consent.online_send_held, consent.online_not_in_use])
def test_the_old_rules_are_one_line_delegates(fn):
    import ast
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
    body = [n for n in tree.body
            if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
    assert len(body) == 1 and isinstance(body[0], ast.Return), ast.dump(tree)
    calls = {n.func.id for n in ast.walk(body[0])
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "may_send" in calls and body[0].lineno == body[0].end_lineno


def test_the_default_card_answers_differently_per_purpose():
    """Owner question 1: on a default card (ticked, switched on, no choice saved) a confirmed
    send goes and the provider reads stay off. #283."""
    settings = _settings(card={})
    assert consent.online_send_held(settings) is None
    assert consent.online_not_in_use(settings, {}) in (consent.NO_CARD, consent.LOCAL_CHOSEN)
    # With a key saved the default card shows Both, and still no read.
    with_key = _settings(card={})
    with_key.llm.backends["frontier"].api_key = "sk-invented-0000"
    assert consent.run_choice(with_key, {}) == ("both", False)
    assert consent.online_not_in_use(with_key, {}) == consent.NO_CARD
    assert consent.online_send_held(with_key) is None


def test_a_saved_choice_keeps_the_reads_on():
    settings = _settings(card={})
    settings.llm.backends["frontier"].api_key = "sk-invented-0000"
    for choice in ("both", "hosted"):
        assert consent.online_not_in_use(settings, {"setup.run_choice": choice}) is None


# --------------------------------------------------------------- #282: a stale tick, the plan
async def _db(rows):
    from kestrel import paths
    from kestrel.db import migrate
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import Setting

    migrate.run_migrations(paths.db_path())
    sm = get_sessionmaker()
    async with sm() as s:
        for key, value in rows.items():
            await s.merge(Setting(key=key, value=value))
        await s.commit()
    return sm


def _stored(stale: bool) -> dict:
    terms = HostedMode().disclosure_terms()
    if stale:
        terms["tier2_ceiling_tokens"] = int(terms["tier2_ceiling_tokens"]) + 1
    return {"llm.hosted_mode.enabled": True, "llm.hosted_mode.acknowledged_at": ACK,
            "llm.hosted_mode.acknowledged_terms": terms}


@pytest.mark.parametrize(("stale", "refused"), [(True, True), (False, False)])
async def test_the_send_plan_refuses_a_stale_tick(stale, refused):
    """Settings loaded while online was in use; the tick went stale before the send."""
    from kestrel.pipeline import _shared

    sm = await _db(_stored(stale))
    async with sm() as s:
        assert await _shared._tick_stale_now(s, _settings(card={})) is refused


async def test_a_tick_row_that_no_longer_decodes_is_left_to_the_client():
    from sqlalchemy import text

    from kestrel.pipeline import _shared

    sm = await _db({"llm.hosted_mode.enabled": True, "llm.hosted_mode.acknowledged_at": ACK})
    async with sm() as s:
        await s.execute(
            text("INSERT INTO setting (key, value, updated_at) VALUES (:k, :v, :u)"),
            {"k": "llm.hosted_mode.acknowledged_terms", "v": "{not json", "u": ACK},
        )
        await s.commit()
    async with sm() as s:
        assert await _shared._tick_stale_now(s, _settings(card={})) is False
