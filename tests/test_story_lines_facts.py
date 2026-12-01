"""Issue #242 review round 1, finding 2: the hard fact gate drops a draft that adds a date, name,
job title, company or certification its cited sentences do not hold, written any way: a lowercase
title, a single capitalized name, a month beside a year that is there, an acronym. The same words
taken from the cited sentences, or a name from the person's resume, keep the draft. Pure
functions; invented text only."""

from __future__ import annotations

import pytest

SOURCE = ["Rebuilt the weekly model in March 2021."]
WIDE = ["x" * 200]


def _check(draft: str, cited=SOURCE, resume=()):
    from kestrel.docs.story_lines import check_draft

    return check_draft(draft, cited, section_lines=WIDE, resume_texts=list(resume),
                       person_texts=[])


@pytest.mark.parametrize("draft", [
    "Rebuilt the weekly model as senior operations analyst.",
    "Rebuilt the weekly model as Senior Operations Analyst.",
    "Rebuilt the weekly model for Microsoft.",
    "Rebuilt the weekly model in April 2021.",
    "Rebuilt the weekly model with AWS certification.",
    "Rebuilt the weekly model in 2022.",
    "Rebuilt the weekly model as a certified planner.",
    "Rebuilt the weekly model as team manager.",
])
def test_an_added_fact_in_any_spelling_drops_the_draft(draft):
    v = _check(draft)
    assert (v.keep, v.reason) == (False, "fact")


@pytest.mark.parametrize("draft", [
    "Rebuilt the weekly model in March 2021.",
    "Rebuilt the weekly model.",
    "In March 2021, rebuilt the weekly model.",
])
def test_the_cited_facts_themselves_keep_the_draft(draft):
    v = _check(draft)
    assert (v.keep, v.reason) == (True, None)


def test_a_title_or_name_in_the_cited_sentence_is_allowed_in_any_case():
    cited = ["As operations analyst at Brightwater, rebuilt the weekly model."]
    v = _check("Rebuilt the weekly model at Brightwater as Operations Analyst.", cited)
    assert (v.keep, v.reason) == (True, None)


def test_a_name_from_the_resume_is_allowed_but_a_title_from_it_is_not_needed_to_pass():
    v = _check("Rebuilt the weekly model for Brightwater.",
               resume=["Operations analyst, Brightwater Freight"])
    assert (v.keep, v.reason) == (True, None)


@pytest.mark.parametrize("draft", [
    "Rebuilt the weekly model in april 2021.",
    "Rebuilt the weekly model in sept 2021.",
    "Rebuilt the weekly model in may 2021.",
    "Rebuilt the weekly model on 4 may.",
    "Rebuilt the weekly model in q2 2021.",
])
def test_a_lowercase_date_not_in_the_cited_sentences_drops_the_draft(draft):
    """Review round 2, item 1: a month is a date in any case."""
    v = _check(draft)
    assert (v.keep, v.reason) == (False, "fact")


def test_a_lowercase_month_word_that_is_in_the_cited_sentence_is_kept():
    v = _check("Rebuilt the weekly model in march 2021.")
    assert (v.keep, v.reason) == (True, None)


def test_the_verbs_may_and_march_are_not_dates_without_a_number():
    cited = ["Rebuilt the weekly model so the crews could plan ahead."]
    for draft in ("Rebuilt the weekly model so crews may plan ahead.",
                  "Rebuilt the weekly model so the crews march ahead."):
        v = _check(draft, cited)
        assert v.reason != "fact", draft


def test_the_registered_p18_schema_allows_as_many_lines_as_the_per_call_one():
    """Review round 2, item 2: one constant caps the lines everywhere."""
    from kestrel.llm.schemas import P18StoryLines
    from kestrel.llm.storyline import MAX_LINES, line_schema, model_for

    assert MAX_LINES == 5
    assert line_schema({"s": [1]}, ["sec"])["properties"]["lines"]["maxItems"] == MAX_LINES
    registered = P18StoryLines.model_json_schema()["properties"]["lines"]
    assert registered["maxItems"] == MAX_LINES
    six = {"lines": [{"story": "s", "section": "sec", "sentences": [1], "text": f"Line {n}."}
                     for n in range(6)]}
    assert len(P18StoryLines.model_validate(six).lines) == MAX_LINES
    assert len(model_for({"s": [1]}, ["sec"]).model_validate(six).lines) == MAX_LINES
