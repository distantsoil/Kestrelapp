"""Issue #216, D-STORY-216 and D-STORY-217: every sentence of a story draft is checked against the
person's own text (resume, proof points, notes), never against the model-written sketches; an
unsupported sentence is marked, never removed; a theme the supported sentences do not show is a
suggestion and does not count toward coverage. All text is invented."""

from __future__ import annotations

from kestrel.interview import story_grounding as g

# The person's own text, invented.
RESUME = [
    "Moved payroll to a new provider over two months.",
    "Helped test the new booking app before launch.",
    "Answered customer emails during the March outage.",
    "Wrote the monthly stock report for the warehouse.",
    "Missed the first go-live date when the data import failed, then recovered in a week.",
    "Hired and trained two new support agents.",
]


def _marked(field: str, text: str, person=RESUME) -> list[str]:
    return [
        f["phrase"] for f in g.check_story({field: text}, [], person) if f["kind"] == "suggestion"
    ]


# ----------------------------------------------------------------- A. inflated actions and scope
def test_inflated_actions_are_marked():
    for text in (
        "Designed the payroll migration strategy and negotiated the provider contract.",
        "Led user acceptance testing and owned the booking app launch plan.",
        "Coordinated the outage response across support and engineering.",
        "Built a reporting framework adopted by regional leadership.",
    ):
        assert _marked("action", text) == [text], text


def test_the_same_actions_are_not_marked_when_the_resume_states_them():
    own = [
        "Designed the payroll migration strategy and negotiated the provider contract.",
        "Led user acceptance testing and owned the booking app launch plan.",
    ]
    for text in own:
        assert _marked("action", text, person=own) == [], text


def test_a_sentence_close_to_one_resume_line_is_not_marked():
    assert _marked("action", "I moved payroll to a new provider in two months.") == []
    assert _marked("result", "I wrote the monthly stock report for the warehouse team.") == []


# ---------------------------------------------------------------------- B. posting leakage
def test_the_postings_words_are_marked():
    for text in (
        "This prepared me to open new clinics quickly.",
        "Partnered with franchise owners to align on quarterly targets.",
        "That work built a stronger safety culture across every site.",
    ):
        assert _marked("result", text) == [text], text


# ------------------------------------------------------------------- C. invented reflections
def test_invented_reflections_are_marked():
    for text in (
        "I learned to bring stakeholders in earlier.",
        "Next time I would set clearer milestones from day one.",
        "It taught me that data beats opinion in tough conversations.",
        "It changed how I delegate work to others.",
    ):
        assert _marked("reflection", text) == [text], text


def test_a_reflection_copied_from_a_note_is_not_marked():
    note = "Next time I would agree the report format before the first review."
    assert _marked("reflection", note, person=[*RESUME, note]) == []


# ---------------------------------------------------- E. invented people, reactions and causes
def test_invented_people_and_causes_are_marked():
    for text in (
        "The finance department pushed back on the timeline.",
        "That result won the trust of senior leadership.",
        "The old process was costing the business real money.",
        "My manager asked me to take the project over.",
    ):
        assert _marked("situation", text) == [text], text


# ------------------------------------------------------------------------ rule edges
def test_a_sentence_too_short_to_judge_is_not_marked():
    assert _marked("result", "It worked.") == []


def test_each_unsupported_sentence_is_marked_on_its_own_and_kept_as_written():
    text = "Moved payroll to a new provider over two months. Then I negotiated a better rate."
    flags = g.check_story({"action": text}, [], RESUME)
    assert flags == [
        {"kind": "suggestion", "field": "action", "phrase": "Then I negotiated a better rate."}
    ]


def test_with_no_text_of_the_persons_every_judged_sentence_is_marked():
    assert _marked("action", "Moved payroll to a new provider.", person=[]) == [
        "Moved payroll to a new provider."
    ]


def test_the_thresholds_are_the_recorded_ones():
    assert (g.MIN_SHARED, g.MIN_COVER) == (2, 0.5)
    assert g.stem("led") == g.stem("lead") and g.stem("migrated") == g.stem("migration")
    assert g.stem("managed") == g.stem("manage")
    # A final s that is part of the word stays (found by the spec-blind tests: "miss" was "mis").
    assert g.stem("miss") == g.stem("missed") == g.stem("misses") == g.stem("missing")
    assert g.stem("process") == g.stem("processes") and g.stem("focus") == g.stem("focuses")


def test_an_inflating_verb_needs_the_same_verb_in_the_matching_line():
    # Shares "payroll", "provider" and "months" with the first line, so the words alone pass.
    assert _marked("action", "Led the payroll provider move over two months.") == [
        "Led the payroll provider move over two months."
    ]
    assert _marked("action", "Moved the payroll provider over two months.") == []


# ------------------------------------------------------ the false-positive pin (D-STORY-216)
PARAPHRASES = [
    "I moved our payroll to a new provider over about two months.",
    "Payroll moved to a new provider, which took two months.",
    "I helped test the new booking app before it launched.",
    "I answered customer emails through the March outage.",
    "Every month I wrote the stock report for the warehouse.",
    "We missed the first go-live date when the data import failed.",
    "We recovered within a week after the import failed.",
    "I hired two new support agents and trained them.",
    "I trained the two support agents we hired.",
    "Customer emails during the outage were mine to answer.",
]


def test_fair_paraphrases_are_mostly_not_marked():
    marked = [p for p in PARAPHRASES if _marked("action", p)]
    # The recorded rate on this invented set is 0 of 10 (D-STORY-216). A change to the rule that
    # marks one of these must be recorded there, with its new rate.
    assert marked == [], marked


# --------------------------------------------------------------------------- themes
def test_a_theme_no_supported_sentence_shows_is_a_suggestion():
    flags = g.check_story(
        {"action": "Moved payroll to a new provider over two months."},
        ["failure", "technical_judgment"],
        RESUME,
    )
    assert {"kind": "theme", "field": "themes", "phrase": "failure"} in flags
    assert g.suggested_themes(flags) == {"failure", "technical_judgment"}


def test_a_theme_a_supported_sentence_shows_is_not_a_suggestion():
    flags = g.check_story(
        {"result": "Missed the first go-live date when the data import failed."},
        ["failure"],
        RESUME,
    )
    assert g.suggested_themes(flags) == set()


def test_a_theme_cue_in_an_unsupported_sentence_does_not_count():
    flags = g.check_story(
        {"result": "We failed the audit and lost the client."}, ["failure"], RESUME
    )
    assert g.suggested_themes(flags) == {"failure"}


def test_a_company_or_title_the_person_holds_is_context_not_a_claim():
    own = ["Operations Lead, Brightwater Freight", "Moved payroll to a new provider."]
    text = "At Brightwater Freight I moved payroll to a new provider."
    assert _marked("action", text, person=own) == []
    # Names the person never wrote still count against the sentence.
    assert (
        _marked(
            "action", "Corvane Systems hired Halden Mott to run the payroll provider.", person=own
        )
        != []
    )


# ------------------------------------------------------------- through consolidation (#216)
async def _leaky_build(sm, reply: dict):
    """A sketch that carries a posting phrase (the P2 model saw the posting), a reply that keeps
    it, and the person's own resume, which never says it."""
    from sqlalchemy import select

    from kestrel.config import get_settings
    from kestrel.db.models import Story
    from kestrel.interview.stories import consolidate_stories
    from tests.test_interview_stories import _add_eval, _seed_opp, _sketch
    from tests.test_story_plain_writing import DELTA_LINES, _Scripted, seed_person_lines

    await seed_person_lines(sm, DELTA_LINES)
    sketch = _sketch("Tell me about a turnaround.", "delta")
    sketch["star_r"]["reflection"] = "This prepared me to open new clinics quickly."
    opp = await _seed_opp(sm)
    await _add_eval(sm, opp, [sketch])
    client = _Scripted(reply)
    async with sm() as s:
        await consolidate_stories(s, client, get_settings())
    async with sm() as s:
        (story,) = (await s.execute(select(Story))).scalars().all()
    return client, story


async def test_a_posting_phrase_in_a_sketch_does_not_vouch_for_itself(sm):
    from tests.test_story_plain_writing import _reply

    leak = "This prepared me to open new clinics quickly."
    client, story = await _leaky_build(sm, _reply(reflection=leak))
    assert story.reflection == leak  # marked, never removed or rewritten
    assert {"kind": "suggestion", "field": "reflection", "phrase": leak} in story.style_flags
    assert len(client.calls) == 1  # a suggestion mark never asks the model again


async def test_a_suggested_theme_is_not_coverage_until_the_person_saves(sm):
    from kestrel.interview.coverage import theme_coverage
    from tests.test_story_plain_writing import _reply

    _, story = await _leaky_build(sm, _reply(themes=["turnaround", "failure"]))
    assert {"kind": "theme", "field": "themes", "phrase": "failure"} in story.style_flags
    async with sm() as s:
        report = await theme_coverage(s)
    assert "failure" in report.gaps and "turnaround" not in report.gaps
    async with sm() as s:
        from kestrel.db.models import Story

        row = await s.get(Story, story.id)
        row.operator_edited = True
        await s.commit()
        assert "failure" not in (await theme_coverage(s)).gaps


async def test_the_prompt_is_v4_and_asks_for_no_invented_reflection():
    from kestrel.interview.stories import PROMPT
    from kestrel.llm.prompts import load_prompt

    assert PROMPT == "story_consolidate/v4"
    system = load_prompt(PROMPT).system
    assert "If none does, leave reflection empty. Never write one yourself." in system
    assert "what most interviewers remember" not in system
    assert "what most interviewers remember" in load_prompt("story_consolidate/v3").system


def test_one_line_must_meet_every_condition_whatever_the_order_of_the_lines():
    # Review round 1: the best-overlap line was picked first and the verb checked only on it, so
    # the verdict flipped when the person's lines were listed the other way round.
    lines = ["Payroll reconciliation process improved", "Managed payroll reconciliation"]
    text = "Managed payroll reconciliation process."
    assert _marked("action", text, person=lines) == []
    assert _marked("action", text, person=list(reversed(lines))) == []
    # And no line that has the verb but too little of the rest makes it pass.
    assert _marked("action", "Managed the vendor audit and the budget.", person=lines) != []
