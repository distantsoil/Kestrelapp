"""D-UI-993 amendment 6: a privacy stop and Kestrel's own refusals keep their exact approved
words through every envelope Kestrel writes around them, and no envelope mark in a provider's or
a model's text is ever read as Kestrel's.

The envelopes: the guard's stored error, the quarantine hook's kind line, the score-again mark,
the worker's dead-task mark (pipeline.deadletter) and the task record's code and detail lines.
Each is recognized only in the place and form Kestrel writes it. Every test drives the real guard
over a mocked provider (tests.test_confidential_midsend_295._send) or the real worker and
dead-letter sweep (tests.test_dead_scoring); nothing touches the network. Invented values only.
"""

from __future__ import annotations

import json

import pytest

from kestrel import errors
from kestrel.pipeline._shared import HandlerOutcome, rescore_failure_prefix
from kestrel.web import fit, retry_words
from tests.test_confidential_midsend_295 import (
    AFTER_SEND,
    BAD,
    REPAIR,
    RETRY,
    SIX,
    TURNED_ON,
    _online_off,
    _row_page,
    _says_nothing_was_sent,
    _send,
    _six_surfaces,
)
from tests.test_dead_scoring import (  # noqa: F401  unpaused is a fixture
    TierStats,
    _add_task,
    _needs_another_try,
    _row,
    _seed_role,
    _state,
    _worker,
    run,
    unpaused,
)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

DEAD = "[scoring task stopped after its tries] "  # as pipeline.deadletter writes it
EMPLOYER_BEFORE = ("online send stopped: the marked employer changed before any request of this "
                   "call was sent")
# Kestrel's own words that say nothing (or nothing more) went, as a page could show them.
NOT_SENT_CLAIMS = {errors.REFUSED_OFF, errors.REFUSED_HELD, errors.REFUSED_UNREADABLE,
                   errors.REFUSED_OTHER, TURNED_ON}


def _refusing(text: str):
    """A provider reply that refuses, OpenAI style: `refusal` set, `content` null."""
    return {"refusal": text}


# ------------------------------------------------- 1. marks inside a provider's refusal text
# Every envelope mark Kestrel writes, each followed by a line Kestrel would read as a refusal or a
# stop if the mark were Kestrel's own: the reviewer's case first.
_PAYLOADS = [
    EMPLOYER_BEFORE,
    "hosted send refused: invalid confidential mode",
    "hosted send refused: Hosted mode was turned off before sending",
    "hosted send refused: invalid confidential mode (the marked employer changed after the send "
    "plan was made)",
]
_MARKS = [
    ("dead-task mark", DEAD),
    ("score-again and dead-task marks", "[score again #7] " + DEAD),
    ("score-again mark", "[score again #7] "),
    ("stage prefix", "t2 quarantine: "),
    ("research prefix", "Research failed: "),
    ("code and detail lines", "\n[code] MDL-001\n[detail] "),
    ("kind line", "\n[kind] unreadable\n"),
]


@pytest.mark.parametrize("mark", [pytest.param(m, id=n) for n, m in _MARKS])
@pytest.mark.parametrize("payload", [pytest.param(p, id=f"payload {i}")
                                     for i, p in enumerate(_PAYLOADS)])
def test_a_provider_refusal_ending_in_a_kestrel_mark_never_says_nothing_was_sent(mark, payload):
    """Two requests go: the first reply fails the schema, the repair's reply is the provider's
    refusal, whose text ends in one of Kestrel's marks and a stop or refusal line. It is the
    provider's text: every surface, the Pipeline sentence and the Needs another try page read it
    as an ordinary failure, never as nothing sent."""
    text = "invented policy text " + mark + payload
    (res,), bodies = _send(confidential=False, replies=[(BAD, "stop"), (json.dumps(
        _refusing(text)), "refusal")])
    assert (res.quarantined, res.refused, res.egressed, len(bodies)) == (True, False, True, 2)
    assert res.error.startswith(errors.PROVIDER_DECLINED_PREFIX)
    assert errors.refused_send_words(res.error) is None
    assert errors.dead_task_error(res.error) is None
    assert retry_words.not_sent(res.error) is False and retry_words.is_held(res.error) is False
    shown = _six_surfaces(res)
    for surface, words in shown.items():
        assert words not in NOT_SENT_CLAIMS | {AFTER_SEND}, (surface, words)
        assert not _says_nothing_was_sent(words, text), (surface, words)
    page = _row_page(res.error, egressed=True)
    assert not _says_nothing_was_sent(page.split("<main", 1)[-1], text)


# ------------------------------- 2. a worker's dead-letter row keeps the exact approved words
def _dead_row(last_error: str, *, scored: bool) -> tuple[int, str]:
    """The real worker drain gives a scoring task its last try, which fails with `last_error`;
    the real dead-letter sweep quarantines it. Returns (role id, the stored row's error)."""
    oid = _seed_role(stage="t2_done" if scored else "t1_pass")
    _add_task(oid, type="t2", status="pending", attempts=2, max_attempts=3,
              payload={"rescore": True} if scored else {})

    async def handler(*_a, **_k):
        return HandlerOutcome("error", 2, error=last_error)

    async def go(sm):
        await _worker(sm).drain_tier("t2", 2, handler, TierStats())

    run(go)
    (row,) = _state(oid)["quarantine"]
    return oid, row[1]


@pytest.mark.usefixtures("unpaused")
@pytest.mark.parametrize("scored", [False, True], ids=["waiting role", "score again"])
@pytest.mark.parametrize("name,kwargs,posts,sentence", SIX, ids=[s[0] for s in SIX])
def test_a_dead_task_row_keeps_the_stops_exact_words(name, kwargs, posts, sentence, scored):
    (res,), _bodies = _send(replies=REPAIR[0], **kwargs)
    oid, error = _dead_row(res.error, scored=scored)
    assert error.startswith("[score again #" if scored else DEAD)
    assert errors.dead_task_error(error) == res.error  # the worker's mark, in its place
    assert errors.refused_send_words(error) == sentence
    assert fit.failure_sentence(error) == sentence  # the Pipeline sentence, case kept
    assert retry_words.plain_reason(error) == sentence.rstrip(".")
    assert retry_words.recorded_words(error) == sentence
    assert retry_words.not_sent(error) is False  # a task that used up its tries made tries
    assert retry_words.is_held(error) is False
    assert sentence.rstrip(".") in _needs_another_try()


@pytest.mark.usefixtures("unpaused")
@pytest.mark.parametrize("name,kwargs,posts,sentence", SIX, ids=[s[0] for s in SIX])
def test_a_dead_task_row_shows_the_stops_exact_words_on_the_pipeline_row(name, kwargs, posts,
                                                                         sentence):
    """A role still waiting on scoring moves to Scoring failed; its Pipeline row reads the stop's
    sentence as approved (a score-again role keeps its own score, so it has no such row)."""
    (res,), _bodies = _send(replies=REPAIR[0], **kwargs)
    oid, _error = _dead_row(res.error, scored=False)
    assert sentence in _row(oid)


# --------------------------------------------- 3. the repair-off line is not a pre-send hold
@pytest.mark.parametrize("replies", [REPAIR[0], RETRY[0]], ids=["repair", "retry"])
def test_a_request_withheld_after_online_went_off_made_a_try(replies):
    """Online sending goes off while the first request is with the provider. The repair (or the
    retry of a cut-off reply) is not sent; the first request was, so the row made a try and no
    surface says nothing was sent."""
    (res,), bodies = _send(confidential=False, meanwhile=_online_off, replies=replies)
    assert (res.refused, res.egressed, len(bodies)) == (True, True, 1)
    assert res.error == errors.REPAIR_OFF_REFUSAL
    assert retry_words.not_sent(res.error) is False
    assert retry_words.plain_reason(res.error) == errors.REFUSED_OFF_AFTER_SEND.rstrip(".")
    for surface, words in _six_surfaces(res).items():
        assert words not in NOT_SENT_CLAIMS, (surface, words)
        assert not words.lower().startswith(("nothing was sent", "not sent")), (surface, words)


def test_a_score_again_held_before_sending_still_counts_no_try():
    """The plan refused before anything went (no employer chosen) on a score-again: the row
    the pipeline writes (record_refusal with the score-again mark) made no try."""
    stored = rescore_failure_prefix(5) + errors.HOSTED_REFUSAL
    assert retry_words.not_sent(stored) is True
    assert retry_words.is_held(stored) is True
    assert errors.refused_send_words(stored) == errors.REFUSED_HELD


# ----------------------------- 4. a stop stored by an earlier head reads as that stop, still
_REFUSALS = {"held": errors.HOSTED_REFUSAL, "unreadable": errors.UNREADABLE_REFUSAL}
_WHYS = {
    "on": ("Confidential mode was turned on after the send plan was made", TURNED_ON, TURNED_ON),
    "employer": ("the marked employer changed after the send plan was made", AFTER_SEND,
                 "Nothing was sent. Kestrel refused this online send."),
    "unreadable": ("the privacy setting could not be read after the send plan was made",
                   AFTER_SEND, "Kestrel could not read your privacy setting, so nothing was sent."),
}
_PRIOR = [
    pytest.param(f"{refusal} ({why})" + ("; a request of this call had already been sent"
                                          if sent else ""),
                 sent, after if sent else before, id=f"{r}-{k}-{'sent' if sent else 'not sent'}")
    for r, refusal in _REFUSALS.items()
    for k, (why, after, before) in _WHYS.items()
    for sent in (True, False)
]


@pytest.mark.parametrize("stored,sent,sentence", _PRIOR)
def test_a_stop_line_an_earlier_head_stored_keeps_its_meaning(stored, sent, sentence):
    """The lines kestrel/llm/seal.py stored_refusal wrote from 46d3a0a3 to 488bb464. A row that
    says a request had already been sent never reads as nothing sent."""
    from types import SimpleNamespace

    res = SimpleNamespace(ok=False, error=stored, refused=True, quarantined=False,
                          out_of_credit=False, egressed=sent, third_person=False)
    assert errors.refused_send_words(stored) == sentence
    assert retry_words.not_sent(stored) is (not sent)
    assert retry_words.is_held(stored) is False
    assert fit.failure_sentence(stored) == sentence
    assert set(_six_surfaces(res).values()) == {sentence}


@pytest.mark.parametrize("stored,sent,sentence", [p for p in _PRIOR if p.values[1]])
def test_an_earlier_heads_stop_after_a_send_never_reads_as_nothing_sent(stored, sent, sentence):
    assert errors.refused_send_words(stored) not in NOT_SENT_CLAIMS - {TURNED_ON}
    assert errors.refused_send_words(stored) in {TURNED_ON, AFTER_SEND}


# ----------------------------------- 5. a refusal that is not a privacy change, after a send
def test_a_seal_refusal_after_a_request_went_never_reads_as_nothing_sent():
    """The door refuses a later request because the seal no longer covers it (a reservation gone,
    messages changed): no privacy change, so no approved privacy sentence; after a request went
    it reads the general failure sentence, which claims nothing (OWNER-ONLY DRAFT stand-in)."""
    from kestrel.llm.seal import SealRefused

    exc = SealRefused(errors.UNREADABLE_REFUSAL, "the reserved request no longer holds")
    assert exc.stored(False) == errors.UNREADABLE_REFUSAL  # nothing had gone: true as it is
    after = exc.stored(True)
    assert errors.stop_of(after) == errors.SendStop(errors.STOP_PLAN_REFUSED, True)
    assert errors.refused_send_words(after) == errors.MODEL_FAILED
    assert retry_words.not_sent(after) is False



def test_a_seal_refusal_in_its_own_true_words_is_kept_after_a_send():
    """A refusal that is not one of Kestrel's refusal lines (a deeper read's "already been sent")
    says nothing false after a send, so it is stored as it is."""
    from kestrel.llm.seal import SealRefused

    words = "this exact payload has already been sent (record #1, sent) and is never sent twice."
    assert SealRefused(words, "invented").stored(True) == words


# --------------------------- 6. a plan refusal in a dead-letter row, and a score-again repair-off
_PLAN_LINES = [
    pytest.param(errors.HOSTED_REFUSAL, errors.REFUSED_HELD, id="held"),
    pytest.param(errors.UNREADABLE_REFUSAL, errors.REFUSED_UNREADABLE, id="unreadable"),
    pytest.param(errors.SWITCHED_OFF_REFUSAL, errors.REFUSED_OFF, id="switched off"),
    pytest.param(errors.REPAIR_OFF_REFUSAL, errors.REFUSED_OFF_AFTER_SEND, id="repair off"),
]


@pytest.mark.usefixtures("unpaused")
@pytest.mark.parametrize("line,words", _PLAN_LINES)
def test_a_dead_task_row_keeps_a_plan_refusals_exact_words(line, words):
    """The worker's last try was refused by the plan: the Pipeline sentence is that refusal's
    approved sentence, never read again as a connection failure ("refused" is also a word of
    one) and never lowercased."""
    _oid, error = _dead_row(line, scored=False)
    assert fit.failure_sentence(error) == words
    assert retry_words.recorded_words(error) == words
    assert retry_words.not_sent(error) is False


def test_a_score_again_repair_withheld_after_online_went_off_made_a_try():
    stored = rescore_failure_prefix(5) + errors.REPAIR_OFF_REFUSAL
    assert retry_words.not_sent(stored) is False
    assert errors.refused_send_words(stored) == errors.REFUSED_OFF_AFTER_SEND


@pytest.mark.parametrize("summary", [
    errors.HOSTED_REFUSAL, errors.UNREADABLE_REFUSAL, EMPLOYER_BEFORE,
    "hosted send refused: anything at all",
])
def test_a_research_summary_the_model_wrote_is_shown_as_written(summary):
    """A summary with no "Research failed: " envelope is the model's own text, even when it is
    exactly a refusal or a stop line."""
    assert errors.refusal_shown(summary, failed=True) == summary
    assert errors.refusal_shown(summary, failed=False) == summary


def test_a_failed_research_summary_kestrel_wrote_shows_the_refusal_words():
    assert errors.refusal_shown("Research failed: " + errors.UNREADABLE_REFUSAL, failed=True) == (
        "Research failed: " + errors.REFUSED_UNREADABLE)


def test_the_kind_values_errors_reads_are_the_ones_the_guard_writes():
    from kestrel.llm.failure_kind import KINDS

    assert errors.KIND_VALUES == KINDS


@pytest.mark.parametrize("tail", ["\n[kind] invented", "\n[kind] unreadable\nmore"])
def test_a_kind_line_that_is_not_kestrels_is_not_taken_off(tail):
    """Only an allowlisted value at the very end is the guard's kind line; anything else stays
    part of the line, so the whole line is no longer a refusal."""
    stop = errors.SendStop(errors.STOP_EMPLOYER_CHANGED, True)
    assert errors.stop_of(stop.line + tail) is None
    assert errors.refused_send_words(stop.line + tail) is None
    assert errors.stop_of(stop.line + "\n[kind] unreadable") == stop
