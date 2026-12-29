"""A practice answer is never lost (D-UI-39961): whatever stops the feedback, the text the person
typed is in the box again with the reason, it survives a restart, and trying again stores it once.

The text belongs to its question, not to the question's place: after Skip, from an old page or when
the feedback comes late, it is never filed under another one (D-UI-39962, D-UI-39964).

Database and web layer only: the model is a stand-in and nothing touches the network."""

from __future__ import annotations

import asyncio
import html
import json
import re
import sqlite3

import httpx
import pytest

from kestrel import paths
from kestrel.db.models import MockSession
from kestrel.interview import mock as practice
from tests import prep_seed
from tests.test_interview_mock import _CapturingClient, _seed_opp
from tests.test_prep_screen import (
    LARK,
    _all,
    _client,
    _Fake,
    _fake_submit,
    _hosted,
    _hosted_on,
    _started,
)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

TYPED = 'I moved the "late" orders first, then < 3 days became the rule & it held.'
SUBMIT = "kestrel.web.pages.mock.submit_answer"


def _box(text: str) -> str | None:
    """What the answer box holds, as the browser would show it; None when there is no box."""
    m = re.search(r'<textarea name="answer"[^>]*>(.*?)</textarea>', text, re.S)
    return html.unescape(m.group(1)) if m else None


def _turn(text: str) -> str:
    """The question the page says it shows, as its form posts it."""
    return re.search(r'name="turn"[^>]*value="([^"]*)"', text).group(1)


def _asked(text: str) -> str:
    """The question waiting on the page."""
    return html.unescape(re.search(r'class="pp-qtext">(.*?)</span>', text, re.S).group(1))


def _raises(exc: BaseException):
    async def submit(*_a, **_k):
        raise exc

    return submit


async def _set_aside(*_a, **_k):
    return None


async def _role() -> int:
    _Fake.calls.clear()
    return (await prep_seed.seed_async(with_pack=True))[LARK]["opp"]


def _answers(ms: MockSession) -> list[str]:
    return [t["answer"] for t in ms.transcript if t.get("answer") is not None]


@pytest.mark.parametrize(("submit", "reason"), [
    (_raises(RuntimeError("connection refused")), "Practice needs the model running"),
    (_raises(httpx.ReadTimeout("timed out")), "Practice needs the model running"),
    (_set_aside, "The feedback failed and was set aside for review. Try again."),
], ids=["model-error", "timeout", "set-aside"])
async def test_a_failed_answer_stays_in_the_box_with_the_reason(monkeypatch, submit, reason):
    monkeypatch.setattr(SUBMIT, submit)
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        r = c.post(f"/mock/session/{ms.id}/answer", data={"answer": TYPED})
        assert reason in r.text
        assert _box(r.text) == TYPED
        assert ">0 words<" not in r.text
        assert _box(c.get(f"/prep/{opp}?tab=practice").text) == TYPED  # still there when reopened
    assert _answers((await _all(MockSession))[0]) == []


@pytest.mark.parametrize("held", [False, True], ids=["not-confirmed", "employer-held"])
async def test_a_refused_online_answer_stays_in_the_box_and_is_not_sent(monkeypatch, held):
    monkeypatch.setattr(SUBMIT, _fake_submit)
    _hosted(monkeypatch, employer="held" if held else "hidden")
    _hosted_on(monkeypatch)
    opp = await _role()
    form = {"answer": TYPED, "route_model": "hosted:vendor/model"} | (
        {"confirmed": "1"} if held else {})
    with _client() as c:
        ms = await _started(c, opp)
        r = c.post(f"/mock/session/{ms.id}/answer", data=form)
        assert "Nothing was sent." in r.text and _box(r.text) == TYPED
        assert _box(c.get(f"/prep/{opp}?tab=practice").text) == TYPED
        # keeping the text is not a confirmation: the same press again is refused again
        assert "Nothing was sent." in c.post(f"/mock/session/{ms.id}/answer", data=form).text
    assert not _Fake.calls


async def test_the_answer_is_stored_before_the_model_is_asked(monkeypatch):
    """The app killed while the model works: the text is on disk by then."""
    seen: list[str] = []

    async def submit(*_a, **_k):
        seen.append(json.dumps((await _all(MockSession))[0].transcript))
        raise RuntimeError("stopped")

    monkeypatch.setattr(SUBMIT, submit)
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        c.post(f"/mock/session/{ms.id}/answer", data={"answer": "I reordered the late orders."})
    assert "I reordered the late orders." in seen[0]


async def test_trying_again_stores_the_answer_once_and_empties_the_box(monkeypatch):
    monkeypatch.setattr(SUBMIT, _raises(RuntimeError("connection refused")))
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        first = c.post(f"/mock/session/{ms.id}/answer", data={"answer": TYPED})
        monkeypatch.setattr(SUBMIT, _fake_submit)
        again = c.post(f"/mock/session/{ms.id}/answer", data={"answer": _box(first.text)})
        assert "Answered it" in again.text and _box(again.text) == ""
        assert _box(c.get(f"/prep/{opp}?tab=practice").text) == ""
    row = (await _all(MockSession))[0]
    assert _answers(row) == [TYPED] and row.question_count == 1


async def test_an_answer_pressed_again_from_an_old_page_is_not_stored_twice(monkeypatch):
    """The window was reloaded while the model worked, the first press then finished, and the same
    text is sent again from the page that still shows the first question."""
    monkeypatch.setattr(SUBMIT, _fake_submit)
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        form = {"answer": TYPED, "turn": _turn(c.get(f"/prep/{opp}?tab=practice").text)}
        c.post(f"/mock/session/{ms.id}/answer", data=form)
        again = c.post(f"/mock/session/{ms.id}/answer", data=form)
        assert "Answered it" in again.text and 'data-testid="pp-error"' not in again.text
        # an edited text for that old question is handed back, not filed under the next one
        edited = c.post(f"/mock/session/{ms.id}/answer", data=form | {"answer": "A new version."})
        assert 'data-testid="pp-error"' in edited.text and _box(edited.text) == "A new version."
    assert _answers((await _all(MockSession))[0]) == [TYPED]
    assert len(_Fake.calls) == 1


class _Meanwhile(_CapturingClient):
    """A model that is slow enough for something else to happen first."""

    def __init__(self, act) -> None:
        super().__init__()
        self.act = act

    async def complete(self, **kw):
        act, self.act = self.act, None
        if act is not None:
            await act()
        return await super().complete(**kw)


async def _submit(sm, client, ms_id: int, text: str) -> str | None:
    """The name of what the caller was told, or None when the answer was accepted."""
    async with sm() as s:
        try:
            await practice.submit_answer(s, client, ms_id, text, proof_points=[], stories=[])
        except practice.QuestionMoved:
            return "QuestionMoved"
    return None


async def test_two_answers_at_work_at_once_keep_the_first_one_stored(sm):
    opp = await _seed_opp(sm)
    async with sm() as s:
        ms_id = (await practice.start_session(s, opp, "behavioral")).id

    async def first():
        assert await _submit(sm, _CapturingClient(), ms_id, "The first press.") is None
        assert await _submit(sm, _CapturingClient(), ms_id, "The next answer.") is None

    told = await _submit(sm, _Meanwhile(first), ms_id, "The second press.")
    async with sm() as s:
        ms = await s.get(MockSession, ms_id)
    assert _answers(ms) == ["The first press.", "The next answer."]
    assert ms.question_count == 2
    assert told == "QuestionMoved"


async def test_feedback_that_arrives_after_the_session_ended_does_not_reopen_it(sm):
    """It is stored with its answer; no new question is put into the ended session."""
    opp = await _seed_opp(sm)
    async with sm() as s:
        ms_id = (await practice.start_session(s, opp, "behavioral")).id
        await practice.keep_draft(s, ms_id, "Just in time.")

    async def end():
        async with sm() as s:
            await practice.end_session(s, ms_id)

    told = await _submit(sm, _Meanwhile(end), ms_id, "Just in time.")
    async with sm() as s:
        ms = await s.get(MockSession, ms_id)
    assert told is None
    assert ms.ended_at is not None and ms.question_count == 1 and len(ms.transcript) == 1
    assert _answers(ms) == ["Just in time."]
    assert ms.transcript[0]["scores"] and ms.mean_scores and "draft" not in ms.transcript[0]


async def test_a_session_ended_on_a_failed_answer_keeps_the_text(monkeypatch):
    monkeypatch.setattr(SUBMIT, _fake_submit)
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        c.post(f"/mock/session/{ms.id}/answer", data={"answer": "The first answer."})
        monkeypatch.setattr(SUBMIT, _raises(RuntimeError("connection refused")))
        c.post(f"/mock/session/{ms.id}/answer", data={"answer": "I cut the queue in half."})
        done = c.post(f"/mock/session/{ms.id}/end")
        assert "Session saved: 1 answer." in done.headers["HX-Trigger"]
        review = c.get(f"/mock/session/{ms.id}").text
        assert "I cut the queue in half." in review and "The first answer." in review
        # an answer sent from a tab that still shows the question is handed back as text
        late = c.post(f"/mock/session/{ms.id}/answer", data={"answer": "From the other tab."})
        assert "From the other tab." in late.text and 'data-testid="pp-error"' in late.text
        late = c.post(f"/mock/session/{ms.id}/end", data={"answer": "Ended twice."})
        assert "Ended twice." in late.text and 'data-testid="pp-error"' in late.text
        assert c.post("/mock/session/9999/end", data={"answer": "x"}).status_code == 404
    assert _answers((await _all(MockSession))[0]) == ["The first answer."]


async def test_ending_keeps_an_answer_that_was_not_sent_yet(monkeypatch):
    monkeypatch.setattr(SUBMIT, _fake_submit)
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        c.post(f"/mock/session/{ms.id}/answer", data={"answer": "The first answer."})
        assert 'hx-include="#pp-ans"' in c.get(f"/prep/{opp}?tab=practice").text
        c.post(f"/mock/session/{ms.id}/end", data={"answer": "Half an answer"})
        assert "Half an answer" in c.get(f"/mock/session/{ms.id}").text


class _Model(_CapturingClient):
    """The real `submit_answer` runs against this one. `act` happens once while it works."""

    act = None
    fail = False
    sends: list[str] = []

    def __init__(self, *_a, **_k) -> None:
        super().__init__()

    async def complete(self, **kw):
        cls = type(self)
        cls.sends.append(str(kw["messages"]))
        act, cls.act = cls.act, None
        if act is not None:
            await asyncio.to_thread(act)
        if cls.fail:
            raise RuntimeError("connection refused")
        return await super().complete(**kw)


@pytest.fixture
def model(monkeypatch):
    _Model.act, _Model.fail, _Model.sends = None, False, []
    monkeypatch.setattr("kestrel.llm.client.LLMClient", _Model)
    return _Model


async def _row() -> MockSession:
    return (await _all(MockSession))[0]


class _Page:
    """One open practice page: what it shows is what its form posts, until it is drawn again."""

    def __init__(self, c, opp: int, ms_id: int) -> None:
        self.c, self.url = c, f"/mock/session/{ms_id}"
        self.text = c.get(f"/prep/{opp}?tab=practice").text

    def press(self, what: str, typed: str | None = None) -> str:
        form = {"answer": _box(self.text) if typed is None else typed, "turn": _turn(self.text)}
        r = self.c.post(f"{self.url}/{what}", data=form)
        assert r.status_code == 200
        self.text = r.text
        return r.text


ERROR = 'data-testid="pp-error"'


@pytest.mark.parametrize("failed_first", [True, False], ids=["feedback-failed", "never-sent"])
async def test_skip_files_the_text_with_the_question_it_was_typed_for(model, failed_first):
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        page = _Page(c, opp, ms.id)
        first = _asked(page.text)
        if failed_first:
            model.fail = True
            page.press("answer", TYPED)
        page.press("skip", TYPED)
        second = _asked(page.text)
        assert second != first and _box(page.text) == ""  # nothing left under the new question
        assert _box(c.get(f"/prep/{opp}?tab=practice").text) == ""
        kept = (await _row()).transcript[0]
        assert (kept["question"], kept["answer"], kept["draft"]) == (first, None, TYPED)
        model.fail, model.sends = False, []
        page.press("answer", "The second answer.")
        page.press("answer", "The third answer.")
        row = await _row()
        assert [(t["question"], t["answer"]) for t in row.transcript[:2]] == [
            (first, None), (second, "The second answer.")]
        assert _answers(row) == ["The second answer.", "The third answer."]
        # unscored, uncounted, and never sent
        assert row.question_count == 2 and not kept["scores"]
        assert len(model.sends) == 2 and not any("became the rule" in m for m in model.sends)
        assert "Session saved: 2 answers." in c.post(
            f"/mock/session/{ms.id}/end").headers["HX-Trigger"]
        review = html.unescape(c.get(f"/mock/session/{ms.id}").text)
    under_first = review.split(first)[1].split(second)[0]
    assert TYPED in under_first and "You skipped this question." in under_first
    assert review.count(TYPED) == 1


async def test_skip_with_an_empty_box_keeps_nothing(model):
    """What must not change: skipping alone records nothing about the person."""
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        page = _Page(c, opp, ms.id)
        first = _asked(page.text)
        page.press("skip", "")
        assert _asked(page.text) != first
    assert len((await _row()).transcript) == 1


async def test_skip_with_no_other_question_keeps_the_text_in_the_box(monkeypatch):
    async def none_left(*_a, **_k):
        return None

    monkeypatch.setattr("kestrel.web.pages.mock.live_view", none_left)
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        stays = c.post(f"/mock/session/{ms.id}/skip", data={"answer": TYPED})
        assert "This one stays." in stays.headers["HX-Trigger"] and _box(stays.text) == TYPED
        assert _box(c.get(f"/prep/{opp}?tab=practice").text) == TYPED


async def test_a_page_that_shows_a_skipped_question_files_nothing_under_the_new_one(model):
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        old, other = _Page(c, opp, ms.id), _Page(c, opp, ms.id)
        other.press("skip", "")
        waiting = _asked(other.text)
        old_again = _Page(c, opp, ms.id)
        old_again.text = old.text
        old.press("answer", TYPED)
        assert ERROR in old.text and _box(old.text) == TYPED and _asked(old.text) == waiting
        # Skip from an old page must not skip a question that page never showed
        old_again.press("skip", "")
        assert _asked(old_again.text) == waiting and ERROR not in old_again.text
    row = await _row()
    assert [(t["question"], t["answer"], t.get("draft")) for t in row.transcript] == [
        (waiting, None, None)]
    assert model.sends == []


@pytest.mark.parametrize("press", ["answer", "skip", "end"])
async def test_text_handed_back_never_replaces_the_waiting_questions_own_text(model, press):
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        page, old = _Page(c, opp, ms.id), _Page(c, opp, ms.id)
        page.press("answer", "The first answer.")
        model.fail = True
        page.press("answer", "Its own text.")
        old.press("answer", "From the old tab.")
        assert ERROR in old.text and _box(old.text) == "From the old tab."
        old.press(press)
        assert "From the old tab." in old.text and ERROR in old.text
        row = await _row()
        assert row.transcript[1]["draft"] == "Its own text." and len(row.transcript) == 2
        assert (row.ended_at is not None) == (press == "end")


async def test_an_emptied_box_brings_the_waiting_questions_own_text_back(model):
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        page, old = _Page(c, opp, ms.id), _Page(c, opp, ms.id)
        page.press("answer", "The first answer.")
        model.fail = True
        page.press("answer", "Its own text.")
        old.press("answer", "From the old tab.")
        assert _box(old.text) == "From the old tab."
        old.press("answer", "")
        assert _box(old.text) == "Its own text."


async def test_skip_while_the_answer_is_judged_keeps_the_answer_and_its_score(model):
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        page, other = _Page(c, opp, ms.id), _Page(c, opp, ms.id)
        first = _asked(page.text)
        model.act = lambda: other.press("skip", TYPED)
        page.press("answer", TYPED)
        assert ERROR not in page.text and 'data-testid="pp-feedback"' in page.text
        assert _box(page.text) == "" and _asked(page.text) == _asked(other.text) != first
        assert "You skipped this question." not in page.text
    row = await _row()
    assert (row.transcript[0]["question"], row.transcript[0]["answer"]) == (first, TYPED)
    assert row.transcript[0]["scores"] and row.question_count == 1 and len(row.transcript) == 2


async def test_end_while_the_answer_is_judged_keeps_the_answer_and_its_score(model):
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        page, other = _Page(c, opp, ms.id), _Page(c, opp, ms.id)
        model.act = lambda: other.press("end", TYPED)
        page.press("answer", TYPED)
        assert ERROR not in page.text
        review = html.unescape(c.get(f"/mock/session/{ms.id}").text)
        assert TYPED in review and 'data-testid="pp-feedback"' in review
        assert "got no feedback" not in review
    row = await _row()
    assert row.ended_at is not None and row.question_count == 1 and _answers(row) == [TYPED]


def _under_its_answer(text: str, answer: str, kept: str) -> None:
    """`kept` is shown once, after the judged answer, and is said to have no feedback."""
    text = html.unescape(text)
    assert text.count(kept) == 1 and text.count("This answer got no feedback.") == 1
    assert kept in text.split(answer)[1].split("This answer got no feedback.")[0]


@pytest.mark.parametrize("press", ["skip", "end"])
async def test_text_changed_while_the_answer_is_judged_stays_with_its_question(model, press):
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        page, other = _Page(c, opp, ms.id), _Page(c, opp, ms.id)
        first = _asked(page.text)
        model.act = lambda: other.press(press, "The longer version.")
        page.press("answer", TYPED)
        _under_its_answer(page.text, TYPED, "The longer version.")
        # sent again from a page that still shows the question: neither filed nor shown again
        again = c.post(f"/mock/session/{ms.id}/answer", data={
            "answer": "The longer version.",
            "turn": practice.turn_id((await _row()).transcript[0])})
        _under_its_answer(again.text, TYPED, "The longer version.")
        c.post(f"/mock/session/{ms.id}/end")
        _under_its_answer(c.get(f"/mock/session/{ms.id}").text, TYPED, "The longer version.")
    row = await _row()
    kept = row.transcript[0]
    assert (kept["question"], kept["answer"]) == (first, TYPED)
    assert kept["draft"] == "The longer version."
    assert row.question_count == 1 and len(row.transcript) == 1
    assert len(model.sends) == 1 and "The longer version." not in model.sends[0]


async def test_an_edited_second_press_is_handed_back_when_its_feedback_fails(model):
    """The first press is accepted while the second is at work, and the second then fails."""
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        first, second = _Page(c, opp, ms.id), _Page(c, opp, ms.id)

        def accept():
            first.press("answer", "The first press.")
            model.fail = True

        model.act = accept
        second.press("answer", "The edited press.")
        assert ERROR in second.text and _box(second.text) == "The edited press."
    assert _answers(await _row()) == ["The first press."]


async def test_ending_with_an_empty_box_does_not_erase_the_stored_text(model):
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        page = _Page(c, opp, ms.id)
        page.press("answer", "The first answer.")
        old = _Page(c, opp, ms.id)
        model.fail = True
        page.press("answer", TYPED)
        assert _box(old.text) == ""
        old.press("end")
        assert TYPED in html.unescape(c.get(f"/mock/session/{ms.id}").text)


async def test_a_session_that_holds_only_kept_text_can_be_opened_and_is_not_counted(model):
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        page = _Page(c, opp, ms.id)
        page.press("skip", TYPED)
        page.press("end", "")
        shown = c.get(f"/prep/{opp}?tab=practice").text
        assert f'hx-get="/mock/session/{ms.id}"' in shown
        assert "Not enough sessions yet to show a trend (0 of 5)" in shown


def _store_old(ms: MockSession, waiting: bool) -> None:
    """The session as an earlier version stored it: its questions carry nothing but their text."""
    done = {"question": "What did you change?", "answer": "The rota.", "critique": None,
            "scores": {"structure": 4}, "unsupported_claims": []}
    waits = {"question": "What came of it?", "answer": None, "critique": None, "scores": None,
             "unsupported_claims": None}
    with sqlite3.connect(paths.db_path(), timeout=5) as con:
        con.execute(
            "update mock_session set transcript = ?, question_count = 1, ended_at = ?",
            (json.dumps([done, waits] if waiting else [done]), None if waiting else ms.started_at))
    con.close()


async def test_an_ended_session_stored_before_this_change_still_opens():
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        _store_old(ms, waiting=False)
        assert "The rota." in c.get(f"/mock/session/{ms.id}").text


async def test_an_open_session_stored_before_this_change_still_works(model):
    opp = await _role()
    with _client() as c:
        ms = await _started(c, opp)
        _store_old(ms, waiting=True)
        page = _Page(c, opp, ms.id)
        old = _Page(c, opp, ms.id)
        assert _asked(page.text) == "What came of it?"
        page.press("skip", TYPED)
        page.press("answer", "The next one.")
        old.press("answer", "Too late.")
        assert ERROR in old.text and _box(old.text) == "Too late."
    row = await _row()
    assert row.transcript[1]["question"] == "What came of it?"
    assert row.transcript[1]["draft"] == TYPED and _answers(row) == ["The rota.", "The next one."]


async def test_an_answer_that_works_is_stored_once_with_nothing_left_over(sm):
    """What must not change."""
    opp = await _seed_opp(sm)
    async with sm() as s:
        ms_id = (await practice.start_session(s, opp, "behavioral")).id
    assert await _submit(sm, _CapturingClient(), ms_id, "Once.") is None
    async with sm() as s:
        ms = await s.get(MockSession, ms_id)
    assert json.dumps(ms.transcript).count("Once.") == 1 and len(ms.transcript) == 2
