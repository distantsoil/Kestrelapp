"""#230 step 3 review round 2: a refused online send is never shown in its internal words.

The send plan and the guard store a refusal as "hosted send refused: ..." (logs and quarantine
rows keep it). Every surface that shows a model failure to a person routes it through
`kestrel.errors.refused_send_words`, or keeps the approved sentence that surface already had,
so the person reads "Nothing was sent. Online models are off." (#228), the held sentence, or the
unreadable-setting sentence, never the internal string. One test per surface. Invented values
only; nothing touches the network.
"""

from __future__ import annotations

import pytest

from kestrel import errors
from kestrel.llm.consent import SWITCHED_OFF_REFUSAL
from kestrel.llm.guard import GuardResult
from kestrel.pipeline._shared import HOSTED_REFUSAL, UNREADABLE_REFUSAL
from kestrel.services import online_consent

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

INTERNAL = "hosted send refused"
CASES = [
    (SWITCHED_OFF_REFUSAL, online_consent.HOSTED_OFF),
    (HOSTED_REFUSAL, online_consent.HELD),
    (UNREADABLE_REFUSAL, "Kestrel could not read your privacy setting, so nothing was sent."),
]


# ------------------------------------------------------------------------ the one translation
@pytest.mark.parametrize(("stored", "words"), CASES)
def test_each_refusal_has_its_approved_words(stored, words):
    assert errors.refused_send_words(stored) == words
    # Wherever it sits inside a stored line.
    assert errors.refused_send_words(f"t2 quarantine: {stored}") == words


def test_an_unknown_refusal_still_reads_as_not_sent():
    assert errors.refused_send_words("hosted send refused: something new") == (
        "Nothing was sent. Kestrel refused this online send.")


def test_anything_else_is_not_a_refusal():
    for text in (None, "", "request error: Kestrel could not reach the AI.", "HTTP 500"):
        assert errors.refused_send_words(text) is None


def test_the_online_consent_sentences_are_the_same_objects():
    """One definition each: the route refusals and the translation cannot drift."""
    assert online_consent.HOSTED_OFF == errors.REFUSED_OFF
    assert online_consent.HELD == errors.REFUSED_HELD


# ----------------------------------------------- surface 1: the resume assessment (Documents)
@pytest.mark.parametrize("quarantined", [False, True])
def test_the_resume_assessment_shows_its_refusal_words(quarantined):
    """The reviewer's case: the guard refuses the repair (tick gone stale) without a quarantine,
    and the page showed "Could not reach the model: hosted send refused: ..."."""
    from kestrel.docs.assess import failure_error

    res = GuardResult(ok=False, error=SWITCHED_OFF_REFUSAL, quarantined=quarantined)
    assert failure_error(res) == "Not sent: online sending was turned off before this was sent."


# ------------------------------------------------------- surface 2: background task failures
@pytest.mark.parametrize(("stored", "words"), CASES)
def test_a_stored_task_failure_shows_the_words(stored, words):
    """Runs, Today and every page that shows a task's stored failure (errors.shown_failure)."""
    for record in (stored, errors.coded_record(stored, None, RuntimeError("x"))):
        assert errors.shown_failure(record) == words


# ---------------------------------------------------- surface 3: the cover letter (Role page)
def test_the_guards_online_off_refusal_is_marked_refused():
    """The letter page picks its sentence from GuardResult.refused; the guard's own online-off
    refusal (#282) sets it, so the letter says online models are off."""
    from kestrel.web.pages.role import _failure_sentence

    draft = GuardResult(ok=False, error=SWITCHED_OFF_REFUSAL, refused=True)
    assert _failure_sentence(draft) == online_consent.HOSTED_OFF


# --------------------------------------------- surface 4 and 5: the deeper read (two routes)
@pytest.mark.parametrize(("stored", "words"), CASES)
def test_the_deeper_read_refusal_shows_the_words(monkeypatch, stored, words):
    import html
    import json
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from kestrel.pipeline import tier3
    from kestrel.web import app as web_app
    from kestrel.web.pages import escalate

    async def transmit(*_a, **_k):
        return SimpleNamespace(sent=False, evaluation_id=None, error=stored)

    from kestrel import paths
    from kestrel.db import migrate

    migrate.run_migrations(paths.db_path())
    monkeypatch.setattr(escalate, "transmit_escalation", transmit)
    monkeypatch.setattr(tier3, "transmit_escalation", transmit)
    with TestClient(web_app.build_app()) as c:
        page = c.post("/opportunities/1/escalate/confirm", data={"confirmation_token": "t"})
        shown = html.unescape(page.text)
        assert INTERNAL not in shown.lower() and words in shown
        r = c.post("/opportunities/1/role/deeper/send",
                   data={"confirmed": "1", "confirmation_token": "t"})
        toast = json.loads(r.headers["HX-Trigger"])["k-toast"]["message"]
        assert INTERNAL not in toast.lower() and toast == words


# ------------------------------------------------- surface 6: company research (Orgs page)
@pytest.mark.parametrize(("stored", "words"), CASES)
def test_a_refused_company_research_records_the_words(stored, words):
    from kestrel.research.company import failed_summary

    assert failed_summary(stored) == f"Research failed: {words}"
    assert failed_summary(None) == "Research failed: unknown error"


# --------------------------------------------------- surface 7: resume import (Documents)
@pytest.mark.parametrize(("stored", "words"), CASES)
def test_a_refused_resume_import_step_shows_the_words(stored, words):
    from kestrel.docs.imports import _plain_failure

    assert _plain_failure(stored) == words


# --------------------------------------------- surface 8: Needs another try, Show details
@pytest.mark.parametrize(("stored", "words"), CASES)
def test_the_retry_row_records_the_words(stored, words):
    from kestrel.web.retry_words import recorded_words

    assert recorded_words(stored) == words


# --------------------------------------------------------- surface 9: Sources, Run now
async def test_a_source_run_refusal_shows_the_words(monkeypatch):
    from types import SimpleNamespace

    from kestrel import paths
    from kestrel.db import migrate
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import Source
    from kestrel.ingest import runner
    from kestrel.web.pages import sources

    migrate.run_migrations(paths.db_path())
    async with get_sessionmaker()() as s:
        src = Source(track="employment", kind="greenhouse", name="Invented board",
                     config={"board": "invented"}, enabled=True)
        s.add(src)
        await s.commit()
        source_id = src.id

    async def run(*_a, **_k):
        return SimpleNamespace(status="partial", counts={"new": 0}, error=SWITCHED_OFF_REFUSAL)

    monkeypatch.setattr(runner, "run_source", run)
    text = await sources._trigger_run(source_id)
    assert INTERNAL not in text.lower() and online_consent.HOSTED_OFF in text


# ---------------------------- surface 10: a stored research summary (Orgs page, API, MCP)
@pytest.mark.parametrize(("stored", "words"), CASES)
def test_a_stored_research_failure_is_shown_in_the_words(stored, words):
    """A research row saved before round 2 holds "Research failed: hosted send refused: ...";
    every reader of the stored summary shows it in the person's words (#230 round 3)."""
    from types import SimpleNamespace

    from kestrel.web.company_view import redact_research

    row = SimpleNamespace(researched_at="2026-11-30T00:00:00Z", insufficient_sources=True,
                          summary_md=f"Research failed: {stored}", angle=None, unknowns=[])
    shown = redact_research(row, lambda text: text)["summary_md"]
    assert shown == f"Research failed: {words}"
    assert errors.refusal_shown(f"Research failed: {stored}", failed=True) == (
        f"Research failed: {words}")
    assert errors.refusal_shown("A plain summary.", failed=True) == "A plain summary."
    # A record the application did not mark failed is the model's text, never translated.
    assert errors.refusal_shown(f"Research failed: {stored}", failed=False) == (
        f"Research failed: {stored}")


# -------------------- round 3: a repair withheld after the first request went out is not "not sent"
REPAIR_REFUSAL = ("hosted send refused: online sending was turned off after the first "
                  "request was sent, so the repair was not sent")


def test_a_withheld_repair_after_a_sent_request_is_never_called_not_sent():
    """The first request reached the online model; the repair was withheld because the tick went
    stale. No surface may say nothing was sent (#230 step 3 round 3)."""
    from kestrel.docs.assess import failure_error
    from kestrel.web.pages.role import _failure_sentence

    words = errors.refused_send_words(REPAIR_REFUSAL)
    assert words == errors.REFUSED_OFF_AFTER_SEND
    res = GuardResult(ok=False, error=REPAIR_REFUSAL, egressed=True, refused=True)
    for shown in (words, failure_error(res), _failure_sentence(res),
                  errors.shown_failure(REPAIR_REFUSAL)):
        low = shown.lower()
        assert "not sent:" not in low and "nothing was sent" not in low, shown
        assert INTERNAL not in low, shown


def test_the_after_send_sentence_is_the_one_the_owner_approved():
    """Owner, 2026-12-01: "Approved as written" (D-ARCH-11 amendment)."""
    assert errors.REFUSED_OFF_AFTER_SEND == (
        "The first request went to the online model, but online models were turned off before "
        "Kestrel asked again, so the second request was not sent.")


# ------------- a send stopped in flight because Confidential mode changed (#295; owner W-20)
CHANGED_SENTENCE = ("Confidential mode was turned on while this was sending, so Kestrel stopped "
                    "it. Nothing more was sent.")


def _in_flight_words(stop) -> tuple[str, str]:
    """(stored line, what a person reads) for a send whose last look found `stop`."""
    from kestrel.llm.seal import Seal, SealRefused

    seal = Seal(external=True, refuse=None, broken="", digest="", again=lambda: stop)
    with pytest.raises(SealRefused) as caught:
        seal.last_look()
    assert caught.value.kind == stop.kind  # the typed fact, raised by the seal itself
    stored = caught.value.stored(False)  # the line the guard keeps when nothing had gone
    assert errors.stop_of(stored) == errors.SendStop(stop.kind, False)
    return stored, errors.refused_send_words(stored)


def _map(name):
    from kestrel.privacy import Employer, EmployerMap

    return EmployerMap([Employer(name=name, shown_as="a print workshop")])


OFF = (None, None)
UNREADABLE = ("invalid", None)
NO_EMPLOYER = ("no_employer", None)
UNREADABLE_SENTENCE = "Kestrel could not read your privacy setting, so nothing was sent."
OTHER_SENTENCE = "Nothing was sent. Kestrel refused this online send."


@pytest.mark.parametrize(("was", "now", "words"), [
    # (a) Confidential mode was turned on: the approved W-20 sentence.
    (OFF, (None, _map("Invented Works")), CHANGED_SENTENCE),
    (OFF, NO_EMPLOYER, CHANGED_SENTENCE),
    # (b) the marked employer changed while Confidential mode stayed on: the general refusal.
    ((None, _map("Invented Works")), (None, _map("Other Works")), OTHER_SENTENCE),
    ((None, _map("Invented Works")), NO_EMPLOYER, OTHER_SENTENCE),
    (NO_EMPLOYER, (None, _map("Invented Works")), OTHER_SENTENCE),
    # (c) the setting could not be read: the existing unreadable-setting sentence.
    (OFF, UNREADABLE, UNREADABLE_SENTENCE),
    ((None, _map("Invented Works")), UNREADABLE, UNREADABLE_SENTENCE),
])
def test_each_in_flight_stop_reads_its_own_sentence(was, now, words):
    from kestrel.pipeline._shared import privacy_stop

    stored, shown = _in_flight_words(privacy_stop(was, now))
    assert shown == words
    assert errors.refused_send_words(f"t2 quarantine: {stored}") == words
    assert errors.shown_failure(stored) == words
    assert INTERNAL not in shown.lower()


def test_an_unreadable_privacy_reread_reads_the_unreadable_sentence(monkeypatch):
    """The reread itself fails (a locked database): the (c) sentence, not the W-20 one."""
    from types import SimpleNamespace

    from kestrel.pipeline import _shared

    def boom(*_a, **_k):
        raise _shared._ReadWaited()

    monkeypatch.setattr(_shared, "_hiding_now", boom)
    again = _shared._privacy_again(SimpleNamespace(bind=None), None, OFF, master_id=None,
                                   also=None, always=False)
    stored, shown = _in_flight_words(again())
    assert shown == UNREADABLE_SENTENCE


def test_a_stop_is_still_the_plans_own_refusal_to_every_other_reader():
    """The stop is a str equal to the refusal it names, so held logic that compares it is
    unchanged."""
    from kestrel.pipeline._shared import privacy_stop

    assert privacy_stop(OFF, NO_EMPLOYER) == HOSTED_REFUSAL
    assert privacy_stop(OFF, UNREADABLE) == UNREADABLE_REFUSAL
    assert privacy_stop(OFF, OFF) is None


def test_the_in_flight_sentence_is_the_one_the_owner_approved():
    """Owner, 2026-12-05, item 31 ("Approve all as shown, with W-20 and W-84 fixes")."""
    assert errors.REFUSED_CONFIDENTIAL_CHANGED == CHANGED_SENTENCE
    assert "—" not in CHANGED_SENTENCE
