"""Spec-blind tests for the story sentence check (#216).

Written from the spec only, without reading the implementation or its own tests:
- PROMPTS.md P8, "Sentence check against the person's own text" (PROMPTS.md:1857-1868),
- SPEC-MODULES.md 3.1, "A draft marks what the person did not say" (SPEC-MODULES.md:546-552),
- the private decision log D-STORY-216, D-STORY-217, D-STORY-219,
- the #216 decision memo (failure classes A to E, the invariant).

Public interface used: story_grounding.check_story, story_grounding.suggested_themes and
coverage.theme_coverage. Every name, employer and sentence here is invented.
"""

from __future__ import annotations

from importlib.resources import files

from kestrel.db.models import Story
from kestrel.interview.coverage import theme_coverage
from kestrel.interview.story_grounding import check_story, suggested_themes

FIELDS = ("situation", "task", "action", "result", "reflection")


def _draft(**fields: str) -> dict[str, str]:
    draft = dict.fromkeys(FIELDS, "")
    draft.update(fields)
    return draft


def _suggestions(flags: list[dict[str, str]], field: str | None = None) -> list[dict[str, str]]:
    return [
        f for f in flags
        if f.get("kind") == "suggestion" and (field is None or f.get("field") == field)
    ]


def _theme_marks(flags: list[dict[str, str]]) -> list[dict[str, str]]:
    return [f for f in flags if f.get("kind") == "theme"]


def _names(flag: dict[str, str], sentence: str) -> bool:
    """The mark carries the sentence as written (PROMPTS.md:1865 "stored ... as written")."""
    core = sentence.rstrip(".!?")
    return any(isinstance(v, str) and core in v for v in flag.values())


def _is_marked(flags: list[dict[str, str]], field: str, sentence: str) -> bool:
    return any(_names(f, sentence) for f in _suggestions(flags, field))


# --- What is marked and what is not (PROMPTS.md:1859-1865) ----------------------------------


def test_every_field_is_checked_against_the_person_text():
    """PROMPTS.md:1859-1861: every sentence of situation, task, action, result and reflection is
    compared with the person's own text. With no text of theirs, each one is marked."""
    sentences = {
        "situation": "The regional warehouse shipped parcels late every winter.",
        "task": "Needed to rebuild the packing schedule before the holiday rush.",
        "action": "Rewrote the packing rota and trained seasonal staff.",
        "result": "Parcels left the warehouse within one working day.",
        "reflection": "Learned that small schedule changes beat big hiring drives.",
    }
    flags = check_story(_draft(**sentences), [], [])
    for field, sentence in sentences.items():
        assert _is_marked(flags, field, sentence), field


def test_a_sentence_stated_in_one_resume_line_is_not_marked():
    """PROMPTS.md:1862-1863: one line of the person's text shares at least 2 content stems and
    covers at least half of them, so the sentence is supported."""
    line = "Moved payroll to a new provider over two months for forty staff."
    draft = _draft(action="Moved payroll to a new provider over two months.")
    assert _suggestions(check_story(draft, [], [line])) == []


def test_the_person_text_includes_proof_points_and_notes_not_only_the_resume():
    """PROMPTS.md:1860-1861: the person's own text is their resume, proof points and notes. A
    sentence found only in a note is supported (person_texts is one flat list of their lines)."""
    note = "Interview note: I trained four new cashiers on the returns desk."
    draft = _draft(action="Trained four new cashiers on the returns desk.")
    assert _suggestions(check_story(draft, [], ["Cashier, corner hardware shop", note])) == []


def test_only_the_unsupported_sentence_of_a_field_is_marked():
    """PROMPTS.md:1859-1865: the check is per sentence, so a supported sentence next to an
    invented one stays unmarked."""
    line = "Answered customer emails during the booking system outage."
    kept = "Answered customer emails during the booking system outage."
    invented = "Coordinated the incident response across support and engineering teams."
    flags = check_story(_draft(action=f"{kept} {invented}"), [], [line])
    assert _is_marked(flags, "action", invented)
    assert not _is_marked(flags, "action", kept)
    assert len(_suggestions(flags, "action")) == 1


def test_two_shared_stems_covering_half_is_supported():
    """PROMPTS.md:1862-1863 boundary: 2 of 4 content stems shared is exactly half, supported."""
    flags = check_story(_draft(action="Sorted invoices, chased suppliers."), [],
                        ["Sorted invoices quickly."])
    assert _suggestions(flags) == []


def test_two_shared_stems_covering_less_than_half_is_marked():
    """PROMPTS.md:1862-1863: 2 shared stems of 6 is under half, so the sentence is marked."""
    sentence = "Sorted invoices, chased suppliers, filed receipts."
    flags = check_story(_draft(action=sentence), [], ["Sorted invoices quickly."])
    assert _is_marked(flags, "action", sentence)


def test_one_shared_stem_is_not_enough_even_at_half_cover():
    """PROMPTS.md:1862: at least 2 shared content stems. 1 of 2 covers half but is marked."""
    sentence = "Sorted invoices."
    flags = check_story(_draft(action=sentence), [], ["Sorted parcels."])
    assert _is_marked(flags, "action", sentence)


def test_support_comes_from_one_line_not_from_lines_stitched_together():
    """PROMPTS.md:1862 "one line of that text"; D-STORY-216 rejects the union of all lines. Each
    line covers a quarter; together they would cover half."""
    sentence = "Sorted invoices, chased suppliers, filed receipts, booked couriers."
    lines = ["Sorted invoices every morning.", "Chased suppliers by phone."]
    flags = check_story(_draft(action=sentence), [], lines)
    assert _is_marked(flags, "action", sentence)


def test_lines_inside_one_text_are_separate_lines():
    """PROMPTS.md:1862 "one line": a text holding two lines does not let a sentence borrow from
    both lines at once."""
    sentence = "Sorted invoices, chased suppliers, filed receipts, booked couriers."
    text = "Sorted invoices every morning.\nChased suppliers by phone."
    flags = check_story(_draft(action=sentence), [], [text])
    assert _is_marked(flags, "action", sentence)


def test_an_inflating_verb_must_be_in_the_supporting_line():
    """PROMPTS.md:1863-1864: an inflating verb (led, managed, designed, owned and the like) in the
    sentence must be in that line too, even when the rest is covered."""
    line = "Moved payroll to a new provider over two months."
    for verb in ("Led", "Managed", "Designed", "Owned"):
        sentence = f"{verb} the payroll move to a new provider over two months."
        flags = check_story(_draft(action=sentence), [], [line])
        assert _is_marked(flags, "action", sentence), verb


def test_an_inflating_verb_the_person_wrote_is_supported():
    """PROMPTS.md:1863-1864, false-positive floor: the same verb in the person's line passes."""
    for verb in ("Led", "Managed", "Designed", "Owned"):
        line = f"{verb} the payroll move to a new provider over two months."
        flags = check_story(_draft(action=line), [], [line])
        assert _suggestions(flags) == [], verb


def test_an_inflating_verb_matches_across_word_forms():
    """PROMPTS.md:1863 and D-STORY-216 (stems; "led meets lead"): managed against manage and led
    against lead are the same verb."""
    pairs = [
        ("Managed the payroll move to a new provider.",
         "I manage the payroll move to a new provider."),
        ("Led the payroll move to a new provider.",
         "I lead the payroll move to a new provider."),
    ]
    for sentence, line in pairs:
        assert _suggestions(check_story(_draft(action=sentence), [], [line])) == [], sentence


def test_a_sentence_with_fewer_than_two_content_stems_is_not_judged():
    """PROMPTS.md:1864-1865: fewer than 2 content stems is not judged, even with no text."""
    flags = check_story(_draft(result="Delivered.", reflection="It is so."), [], [])
    assert _suggestions(flags) == []


# --- Never removed, rewritten or re-asked (PROMPTS.md:1865-1866) -----------------------------


def test_check_story_never_changes_the_draft():
    """PROMPTS.md:1865-1866 and SPEC-MODULES.md:548-549: the sentence is kept as written; the
    check only returns marks and never edits the fields it reads."""
    draft = _draft(
        action="Designed the migration strategy and negotiated the vendor contract.",
        reflection="Next time I would set clearer milestones from day one.",
    )
    before = dict(draft)
    check_story(draft, ["failure"], ["Moved payroll to a new provider."])
    assert draft == before


def test_the_mark_holds_the_sentence_exactly_as_written():
    """PROMPTS.md:1865: stored as a suggestion mark, as written (case kept)."""
    sentence = "Built a Reporting Framework adopted by regional leadership"
    flags = check_story(_draft(result=sentence + "."), [], ["Wrote the monthly stock report."])
    marks = _suggestions(flags, "result")
    assert len(marks) == 1
    assert any(isinstance(v, str) and sentence in v for v in marks[0].values())


# --- Memo failure classes A to E, each with its false-positive floor -------------------------

RESUME = [
    "Office coordinator, Lantern Row Dental, 2019 to 2024",
    "Moved payroll to a new provider over two months.",
    "Helped test the new booking app before launch.",
    "Wrote the monthly stock report for the practice.",
]

CLASS_EXAMPLES = {
    "A inflated scope": (
        "action",
        "Designed the migration strategy, managed a cross-functional team and negotiated the "
        "vendor contract.",
    ),
    "A inflated ownership": ("action", "Led user acceptance testing and owned the launch plan."),
    "A inflated output": ("result", "Built a reporting framework adopted by regional leadership."),
    "B posting leakage": ("reflection", "This prepared me to open new clinics quickly."),
    "C invented reflection": ("reflection", "It taught me that data beats opinion in tough talks."),
    "E invented people": ("action", "The finance team pushed back on the timeline."),
    "E invented cause": ("result", "The old process was costing the business real money."),
}


def test_each_failure_class_is_marked_when_the_person_never_said_it():
    """PROMPTS.md:1862-1866 and SPEC-MODULES.md:546-549 (memo classes A, B, C, E): a sentence
    none of the person's text supports is marked."""
    for label, (field, sentence) in CLASS_EXAMPLES.items():
        flags = check_story(_draft(**{field: sentence}), [], RESUME)
        assert _is_marked(flags, field, sentence), label


def test_each_failure_class_is_not_marked_when_a_resume_line_states_it():
    """Same spec lines, false-positive floor: the identical sentence is supported once one of the
    person's lines states it."""
    for label, (field, sentence) in CLASS_EXAMPLES.items():
        flags = check_story(_draft(**{field: sentence}), [], [*RESUME, sentence])
        assert _suggestions(flags) == [], label


def test_a_posting_phrase_is_marked_because_sketches_are_not_a_source():
    """PROMPTS.md:1857-1861: the sketches carry posting words, so code checks the person's text
    only, never a sketch. A posting phrase that only a sketch repeats is marked."""
    posting_phrase = "Partnered with franchise owners to align on growth targets."
    flags = check_story(_draft(action=posting_phrase), [], RESUME)
    assert _is_marked(flags, "action", posting_phrase)


# --- The reflection rule (SPEC-MODULES.md:551-552, D-STORY-219) ------------------------------


def test_a_reflection_from_a_note_is_not_marked():
    """SPEC-MODULES.md:551-552: a reflection a note states is the person's own text."""
    note = "I learned to bring the dentists into scheduling changes earlier."
    flags = check_story(_draft(reflection=note), [], [*RESUME, note])
    assert _suggestions(flags) == []


def test_a_model_written_reflection_is_marked():
    """SPEC-MODULES.md:546-552 and PROMPTS.md:1860: a reflection is checked like every other
    field, so one no note states is marked."""
    reflection = "I learned to bring stakeholders into decisions much earlier."
    flags = check_story(_draft(reflection=reflection), [], RESUME)
    assert _is_marked(flags, "reflection", reflection)


def test_the_p8_prompt_tells_the_model_to_leave_the_reflection_empty():
    """D-STORY-219 and SPEC-MODULES.md:551-552: v4 writes a reflection only when a sketch or note
    states one, and no longer calls it what most candidates omit."""
    text = files("kestrel.llm").joinpath("prompts", "story_consolidate.v4.md").read_text("utf-8")
    assert "leave reflection empty" in text.lower()
    assert "never write one yourself" in text.lower()
    assert "most candidates omit" not in text.lower()


def test_an_empty_reflection_is_not_marked():
    """PROMPTS.md:1864-1865 and D-STORY-219: an empty field has no sentence to judge."""
    flags = check_story(_draft(action="Moved payroll to a new provider over two months."), [],
                        RESUME)
    assert _suggestions(flags, "reflection") == []


# --- Themes (PROMPTS.md:1866-1868, SPEC-MODULES.md:549-551, D-STORY-217) --------------------


def test_a_theme_with_no_cue_in_a_supported_sentence_is_a_theme_mark():
    """PROMPTS.md:1866-1867 and memo class D: failure on a story where everything went to plan."""
    draft = _draft(action="Moved payroll to a new provider over two months.")
    flags = check_story(draft, ["failure"], RESUME)
    assert suggested_themes(flags) == {"failure"}
    assert any(f.get("field") == "themes" for f in _theme_marks(flags))


def test_a_theme_with_its_cue_in_a_supported_sentence_is_not_marked():
    """PROMPTS.md:1866 and D-STORY-217 (fail, miss, mistake, late, setback cue failure)."""
    line = "Missed the first payroll deadline by a week after the provider switch."
    flags = check_story(_draft(result=line), ["failure"], [*RESUME, line])
    assert _theme_marks(flags) == []
    assert suggested_themes(flags) == set()


def test_a_cue_in_an_unsupported_sentence_does_not_support_the_theme():
    """PROMPTS.md:1866 "in a supported sentence"; D-STORY-217: an invented sentence cannot vouch
    for its own theme."""
    invented = "Missed a major client deadline and lost the whole account."
    flags = check_story(_draft(result=invented), ["failure"], RESUME)
    assert _is_marked(flags, "result", invented)
    assert "failure" in suggested_themes(flags)


def test_each_unsupported_theme_is_marked_and_supported_ones_are_not():
    """PROMPTS.md:1866-1867: themes are judged one at a time."""
    line = "Missed the first payroll deadline by a week after the provider switch."
    flags = check_story(_draft(result=line), ["failure", "conflict", "team_building"],
                        [*RESUME, line])
    assert suggested_themes(flags) == {"conflict", "team_building"}


def test_a_theme_on_an_empty_draft_is_marked():
    """PROMPTS.md:1866-1867 edge: no sentences means no supported sentence, so a theme is marked."""
    flags = check_story(_draft(), ["failure"], RESUME)
    assert suggested_themes(flags) == {"failure"}
    assert _suggestions(flags) == []


def test_no_themes_means_no_theme_marks():
    """PROMPTS.md:1866: only the draft's own themes are judged."""
    flags = check_story(_draft(action="Designed the whole migration strategy alone."), [], [])
    assert _theme_marks(flags) == []


def test_suggested_themes_reads_only_theme_marks():
    """D-STORY-217: suggested_themes names the theme marks; suggestion marks and nothing at all
    give no themes."""
    assert suggested_themes(None) == set()
    assert suggested_themes([]) == set()
    flags = check_story(_draft(action="Designed the whole migration strategy alone."), [], [])
    assert _suggestions(flags)
    assert suggested_themes(flags) == set()


async def test_a_suggested_theme_does_not_count_toward_coverage(sm):
    """PROMPTS.md:1867-1868 and SPEC-MODULES.md:549-551: a suggested theme on a draft the person
    has not saved does not close the gap."""
    draft = _draft(action="Moved payroll to a new provider over two months.")
    flags = check_story(draft, ["failure"], RESUME)
    assert suggested_themes(flags) == {"failure"}
    async with sm() as s:
        s.add(Story(title="Payroll move", themes=["failure"], is_canonical=True,
                    operator_edited=False, style_flags=flags, **draft))
        await s.commit()
    async with sm() as s:
        report = await theme_coverage(s)
    assert "failure" in report.gaps


async def test_a_suggested_theme_counts_once_the_person_saves_the_story(sm):
    """PROMPTS.md:1867-1868 "until the person saves the story" and SPEC-MODULES.md:550-551: a
    saved (operator_edited) story's theme counts."""
    draft = _draft(action="Moved payroll to a new provider over two months.")
    flags = check_story(draft, ["failure"], RESUME)
    async with sm() as s:
        s.add(Story(title="Payroll move", themes=["failure"], is_canonical=True,
                    operator_edited=True, style_flags=flags, **draft))
        await s.commit()
    async with sm() as s:
        report = await theme_coverage(s)
    assert "failure" not in report.gaps


async def test_a_supported_theme_counts_on_an_unsaved_draft(sm):
    """PROMPTS.md:1866-1868: a theme with a cue in a supported sentence is not a mark and counts
    on a draft the person has not saved yet."""
    line = "Missed the first payroll deadline by a week after the provider switch."
    draft = _draft(result=line)
    flags = check_story(draft, ["failure"], [*RESUME, line])
    async with sm() as s:
        s.add(Story(title="Late payroll", themes=["failure"], is_canonical=True,
                    operator_edited=False, style_flags=flags, **draft))
        await s.commit()
    async with sm() as s:
        report = await theme_coverage(s)
    assert "failure" not in report.gaps


# --- Paraphrase and false-positive limits ------------------------------------------------------


def test_word_form_paraphrase_is_not_marked():
    """PROMPTS.md:1862 "content stems" and D-STORY-216 (one suffix off): plural, tense and
    -ing forms of the person's words are the same stems."""
    line = "Trains new cashiers and checks the returns."
    sentence = "Trained a new cashier and checked returns."
    assert _suggestions(check_story(_draft(action=sentence), [], [line])) == []


def test_a_paraphrase_with_no_shared_words_is_marked():
    """Memo option A, named false-positive limit: a fair paraphrase with no shared content stems
    ("cut wait times" against "reduced queue length") is marked. A mark costs the person a
    second; the person keeps it."""
    sentence = "Cut customer wait times at the counter."
    flags = check_story(_draft(result=sentence), [], ["Reduced queue length during lunch."])
    assert _is_marked(flags, "result", sentence)


# --- Edge cases the spec implies ---------------------------------------------------------------


def test_empty_draft_and_empty_text_give_no_marks():
    """PROMPTS.md:1859-1865: nothing to judge, nothing to mark."""
    assert check_story(_draft(), [], []) == []
    assert check_story({}, [], []) == []


def test_empty_and_blank_person_texts_support_nothing():
    """PROMPTS.md:1862: a blank line shares no stems with any sentence."""
    sentence = "Moved payroll to a new provider over two months."
    flags = check_story(_draft(action=sentence), [], ["", "   ", "\n\n"])
    assert _is_marked(flags, "action", sentence)


def test_case_does_not_change_support():
    """PROMPTS.md:1862 content stems: matching ignores case in either direction."""
    line = "moved payroll to a new provider over two months."
    sentence = "MOVED PAYROLL TO A NEW PROVIDER OVER TWO MONTHS."
    assert _suggestions(check_story(_draft(action=sentence), [], [line])) == []
    assert _suggestions(check_story(_draft(action=line), [], [sentence])) == []


def test_punctuation_does_not_change_support():
    """PROMPTS.md:1862 content stems: brackets, commas, quotes and hyphens are not words."""
    line = "Moved payroll to a new provider over two months"
    sentence = 'Moved payroll ("to a new provider") over two-months!'
    assert _suggestions(check_story(_draft(action=sentence), [], [line])) == []


def test_numbers_alone_are_not_content_stems():
    """D-STORY-216 (content stems are words of 3 or more letters): a sentence of numbers only has
    fewer than 2 content stems and is not judged; numbers are the named-detail check's job."""
    flags = check_story(_draft(result="2023: 40%, 1,200 units."), [], [])
    assert _suggestions(flags) == []


def test_the_sentence_check_does_not_judge_a_number_change():
    """D-STORY-216: stems are words, so a number differing from the line does not decide support
    here (the separate named-detail check owns numbers, which this change keeps)."""
    line = "Cut packing errors by 20 percent in 2022."
    sentence = "Cut packing errors by 35 percent in 2022."
    assert _suggestions(check_story(_draft(result=sentence), [], [line])) == []


def test_very_long_input_is_checked_sentence_by_sentence():
    """PROMPTS.md:1859-1865 at scale: many sentences against many lines still marks exactly the
    unsupported ones."""
    supported = "Moved payroll to a new provider over two months."
    invented = "Negotiated the vendor contract with the board directly."
    action = " ".join([supported] * 300 + [invented])
    lines = [f"Stocked shelf {n} in aisle {n} every morning." for n in range(2000)]
    lines.append(supported)
    flags = check_story(_draft(action=action), [], lines)
    marks = _suggestions(flags, "action")
    assert marks
    assert all(_names(m, invented) for m in marks)


def test_one_very_long_sentence_is_judged_whole():
    """PROMPTS.md:1862-1863: a long sentence whose words the line mostly holds is supported, and
    the same sentence against an unrelated line is marked."""
    words = " ".join(
        f"{chr(97 + i % 26)}{chr(97 + i // 26 % 26)}{chr(97 + i // 676)}worth" for i in range(400)
    )
    sentence = f"Counted {words}."
    assert _suggestions(check_story(_draft(action=sentence), [], [sentence])) == []
    flags = check_story(_draft(action=sentence), [], ["Answered the phones."])
    assert _is_marked(flags, "action", sentence)
