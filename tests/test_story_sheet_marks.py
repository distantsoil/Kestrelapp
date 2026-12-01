"""Issue #216, D-STORY-220 and D-STORY-221: the story sheet shows every field of a draft (task and
reflection included), the sentence and theme marks of the check against the person's own text,
and the eight themes to keep or remove; Save clears only the marks of what the form carried. All
text is invented."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import make_async_engine, reset_engine
from kestrel.db.models import Story
from kestrel.interview.coverage import theme_coverage

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

SUGGESTION = (
    "Kestrel's suggestion: this is not in your resume, proof points or notes. "
    "Keep it, change it or remove it."
)
THEME_SUGGESTION = (
    "Suggested: nothing in the story shows this yet. "
    "It counts toward coverage once you keep it and save."
)
LEAK = "This prepared me to open new clinics quickly."
INFLATED = "Then I negotiated a better rate."

_FLAGS = [
    {"kind": "suggestion", "field": "action", "phrase": INFLATED},
    {"kind": "suggestion", "field": "reflection", "phrase": LEAK},
    {"kind": "theme", "field": "themes", "phrase": "failure"},
    {"kind": "question", "field": "", "phrase": "Who asked for the change?"},
]


def _client() -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False))


def _sm() -> async_sessionmaker:
    return async_sessionmaker(make_async_engine(paths.db_path()), expire_on_commit=False)


async def _draft(*, edited: bool = False, flags=None) -> int:
    await reset_engine()
    migrate.run_migrations()
    async with _sm()() as s:
        story = Story(
            title="Payroll move",
            is_canonical=True,
            operator_edited=edited,
            situation="Payroll ran on an old provider.",
            task="Move it without a missed run.",
            action=f"Moved payroll to a new provider over two months. {INFLATED}",
            result="Every run since has been on time.",
            reflection=LEAK,
            themes=["technical_judgment", "failure"],
            style_flags=list(_FLAGS if flags is None else flags),
        )
        s.add(story)
        await s.commit()
        return story.id


async def _get(sid: int) -> Story:
    async with _sm()() as s:
        return await s.get(Story, sid)


def _sheet(c: TestClient, sid: int) -> str:
    return c.get(f"/stories/sheet?from=bank&story={sid}").text


# --------------------------------------------------------------------------- the sheet shows
async def test_the_sheet_shows_task_and_reflection_with_their_words():
    sid = await _draft()
    with _client() as c:
        html = _sheet(c, sid)
    assert 'name="task"' in html and "Move it without a missed run." in html
    assert 'name="reflection"' in html and LEAK in html
    assert "What did you need to do?" in html
    assert "What did you learn, or do differently now?" in html


async def test_each_unsupported_sentence_is_marked_where_it_stands_with_the_approved_words():
    sid = await _draft()
    with _client() as c:
        html = _sheet(c, sid)
    marks = re.findall(
        r'data-testid="pp-suggestion-mark" data-kind="suggestion" '
        r'data-field="(\w+)"',
        html,
    )
    assert marks == ["action", "reflection"]
    shown = SUGGESTION.replace("'", "&#39;")  # as the page escapes it
    assert f"&ldquo;{INFLATED}&rdquo; {shown}" in html
    assert f"&ldquo;{LEAK}&rdquo; {shown}" in html


async def test_the_theme_picker_shows_all_eight_with_the_suggested_one_marked():
    sid = await _draft()
    with _client() as c:
        html = _sheet(c, sid)
    assert "Themes this story answers" in html and 'name="themes_shown"' in html
    assert len(re.findall(r'name="themes" value="(\w+)"', html)) == 8
    assert re.search(r'value="failure" checked', html)
    assert re.search(r'value="technical_judgment" checked', html)
    assert not re.search(r'value="conflict" checked', html)
    assert 'pp-tpick__chip is-suggested" data-testid="pp-theme-failure"' in html
    assert 'pp-tpick__chip" data-testid="pp-theme-technical_judgment"' in html
    assert THEME_SUGGESTION in html


async def test_the_persons_own_story_shows_no_suggestion_marks():
    sid = await _draft(edited=True)
    with _client() as c:
        html = _sheet(c, sid)
    assert 'data-testid="pp-suggestion-mark"' not in html
    assert 'data-testid="pp-theme-suggestion"' not in html
    assert "is-suggested" not in html


# ------------------------------------------------------------------------------------ save
def _full_form(**over) -> dict:
    form = {
        "from": "bank",
        "situation": "Payroll ran on an old provider.",
        "task": "Move it without a missed run.",
        "action": "Moved payroll to a new provider over two months.",
        "result": "Every run since has been on time.",
        "reflection": "",
        "themes_shown": "1",
        "themes": ["technical_judgment"],
    }
    form.update(over)
    return form


async def test_save_keeps_the_ticked_themes_and_clears_the_marks_the_form_carried():
    sid = await _draft()
    with _client() as c:
        c.post(f"/stories/{sid}", data=_full_form())
    saved = await _get(sid)
    assert saved.operator_edited is True
    assert saved.themes == ["technical_judgment"]
    assert saved.style_flags == []
    assert saved.reflection == ""


async def test_a_suggested_theme_the_person_keeps_counts_after_save():
    sid = await _draft()
    async with _sm()() as s:
        assert "failure" in (await theme_coverage(s)).gaps
    with _client() as c:
        c.post(f"/stories/{sid}", data=_full_form(themes=["technical_judgment", "failure"]))
    assert (await _get(sid)).themes == ["technical_judgment", "failure"]
    async with _sm()() as s:
        assert "failure" not in (await theme_coverage(s)).gaps


async def test_save_keeps_the_marks_of_fields_the_form_did_not_carry():
    sid = await _draft()
    with _client() as c:
        c.post(f"/stories/{sid}", data={"from": "bank", "situation": "Payroll was slow."})
    saved = await _get(sid)
    assert saved.situation == "Payroll was slow."
    assert saved.themes == ["technical_judgment", "failure"]  # no picker, so themes untouched
    assert saved.style_flags == [
        {**f, "kept": True} for f in _FLAGS if f["field"] in ("action", "reflection", "themes")
    ]


async def test_a_theme_outside_the_eight_is_never_saved():
    sid = await _draft()
    with _client() as c:
        c.post(f"/stories/{sid}", data=_full_form(themes=["failure", "not_a_theme"]))
    assert (await _get(sid)).themes == ["failure"]


# ------------------------------------------------------------------------ Profile story list
async def test_the_profile_story_list_says_a_drafts_theme_is_suggested():
    sid = await _draft()
    from kestrel.web.deps import templates

    story = await _get(sid)
    html = (
        templates()
        .env.get_template("partials/profile_stories_list.html")
        .render(stories=[story], building=False, build_route="/x", notes_count=0)
    )
    assert 'data-testid="pf-theme-suggested">failure &middot; suggested</span>' in html
    assert ">technical judgment</span>" in html


async def test_a_partial_save_keeps_its_marks_shown_and_the_theme_out_of_coverage():
    # Review round 1 (KF-038): the kept marks must still show and still hold the theme out of
    # coverage, read from the same stored marks.
    sid = await _draft()
    with _client() as c:
        c.post(f"/stories/{sid}", data={"from": "bank", "situation": "Payroll was slow."})
        html = _sheet(c, sid)
    saved = await _get(sid)
    assert saved.operator_edited is True
    async with _sm()() as s:
        assert "failure" in (await theme_coverage(s)).gaps
    marks = re.findall(
        r'data-testid="pp-suggestion-mark" data-kind="suggestion" '
        r'data-field="(\w+)"',
        html,
    )
    assert marks == ["action", "reflection"]
    assert 'pp-tpick__chip is-suggested" data-testid="pp-theme-failure"' in html
    assert THEME_SUGGESTION in html
    from kestrel.web.deps import templates

    listing = (
        templates()
        .env.get_template("partials/profile_stories_list.html")
        .render(stories=[saved], building=False, build_route="/x", notes_count=0)
    )
    assert 'data-testid="pf-theme-suggested">failure &middot; suggested</span>' in listing
    # Saving the whole sheet then clears them, and the kept theme counts.
    with _client() as c:
        c.post(f"/stories/{sid}", data=_full_form(themes=["failure"]))
    assert (await _get(sid)).style_flags == []
    async with _sm()() as s:
        assert "failure" not in (await theme_coverage(s)).gaps


def test_the_six_approved_strings_render_exactly_as_approved():
    # The owner approved these six, word for word (item 77, "Approve all six"); a change to any of
    # them is a new owner decision, not an edit.
    from kestrel.web.deps import templates

    words = templates().env.get_template("partials/pp_story_text.html").module
    assert words.SUGGESTION == (
        "Kestrel's suggestion: this is not in your resume, proof points or notes. "
        "Keep it, change it or remove it."
    )
    assert words.THEME_SUGGESTION == (
        "Suggested: nothing in the story shows this yet. "
        "It counts toward coverage once you keep it and save."
    )
    assert words.TASK_LABEL == "What did you need to do?"
    assert words.TASK_PLACEHOLDER == "Leadership asked me for one weekly view."
    assert words.REFLECTION_LABEL == "What did you learn, or do differently now?"
    assert words.REFLECTION_PLACEHOLDER == (
        "Next time I would agree the report format before the first review."
    )
    assert words.THEMES_LABEL == "Themes this story answers"
    assert words.SUGGESTED_CHIP == "suggested"


async def test_the_bank_card_and_the_coverage_tile_read_the_same_kept_theme_mark():
    # Review round 2 (KF-038): after a Situation-only save the coverage said Failure has no story
    # while the bank card showed "failure" as a plain chip on the story.
    sid = await _draft()
    with _client() as c:
        c.post(f"/stories/{sid}", data={"from": "bank", "situation": "Payroll was slow."})
        bank = c.get("/stories").text
    card = bank[bank.index(f'id="story-{sid}"') :]
    card = card[: card.index("pp-scard__used")]
    assert 'data-testid="pp-card-suggested">failure &middot; suggested</span>' in card
    assert '<span class="k-tag">technical judgment</span>' in card
    async with _sm()() as s:
        assert "failure" in (await theme_coverage(s)).gaps
    # Once the whole sheet is saved with the theme kept, the chip is plain and the tile counts it.
    with _client() as c:
        c.post(f"/stories/{sid}", data=_full_form(themes=["failure"]))
        bank = c.get("/stories").text
    card = bank[bank.index(f'id="story-{sid}"') :]
    card = card[: card.index("pp-scard__used")]
    assert "pp-card-suggested" not in card and '<span class="k-tag">failure</span>' in card
