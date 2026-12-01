"""Spec-blind acceptance tests for issue #242, the script checks and the approval storage of
story-drafted resume lines (SPEC-MODULES 1.7, PROMPTS.md P18, D-DOC-961 to D-DOC-967).

INVARIANT: every line in a generated resume is the person's existing line word for word or a
story-drafted line the person approved; no unapproved or invented text reaches a resume, preview,
PDF or export.

Written from the spec and the agreed public interface only, before any implementation existed.
Each test imports the not-yet-built names inside its own body, so each fails on its own until the
build lands (a module-level skip would read as a pass). The threat model is accidents by a future
contributor; this test code is not a security boundary. Invented text only; nothing reaches the
network."""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import func, select

from tests import role_seed

# ---------------------------------------------------------------------------- invented texts
# One role section's existing lines. The longest is 72 characters, so the length limit for a
# draft in this section is 72 (SPEC-MODULES 1.7 step 4: the longest existing line, at most 220).
SECTION = [
    "Rebuilt the routing plan for the northern depots.",
    "Led weekly reviews of carrier on-time rates with the dispatch leads.",
    "Ran the depot handoff checklist for night and weekend crews each week.",
]
LONGEST = max(len(line) for line in SECTION)
RESUME = SECTION + ["Worked with Tobin Arkwright on the depot layout refresh."]
PERSON = RESUME + ["Proof point: the night crew handoff stopped losing pallets."]


def _check(text: str, cited: list[str], **kw):
    from kestrel.docs.story_lines import check_draft

    args = {"section_lines": SECTION, "resume_texts": RESUME, "person_texts": PERSON}
    args.update(kw)
    return check_draft(text, cited, **args)


# ================================================================== A. facts (drop, never shown)
CITED_COSTS = ["Cut freight costs 30% across the northern routes."]


def test_a_supported_draft_is_kept_as_the_positive_control():
    v = _check("Cut freight costs 30% across the northern routes.", CITED_COSTS)
    assert v.keep is True
    assert v.reason is None


def test_a_number_not_in_the_cited_sentences_drops_the_draft():
    v = _check("Cut freight costs 40% across the northern routes.", CITED_COSTS)
    assert v.keep is False
    assert v.reason == "fact"


@pytest.mark.parametrize(
    ("label", "draft"),
    [
        ("date", "Rebuilt the routing plan for the northern depots in 2021."),
        ("proper name", "Rebuilt the routing plan for the northern depots with Marisol Quenby."),
        ("job title", "Rebuilt the routing plan as Director of Logistics."),
        ("company", "Rebuilt the routing plan for Brightwater Freightways."),
        ("certification", "Rebuilt the routing plan as a Certified Supply Chain Professional."),
    ],
)
def test_a_detail_absent_from_the_cited_sentences_drops_the_draft(label, draft):
    cited = ["Rebuilt the routing plan for the northern depots."]
    # A section with longer lines, so only the fact check can be the reason.
    v = _check(draft, cited, section_lines=SECTION + ["x" * 200])
    assert v.keep is False
    assert v.reason == "fact"


def test_a_name_from_the_resume_but_not_the_cited_sentences_is_allowed():
    cited = ["Redrew the depot layout so pickers walked less."]
    draft = "Redrew the depot layout with Tobin Arkwright so pickers walked less."
    assert "Tobin Arkwright" in " ".join(RESUME)
    v = _check(draft, cited, section_lines=SECTION + ["x" * 200])
    assert v.keep is True
    assert v.reason is None


@pytest.mark.parametrize(
    ("cited", "draft"),
    [
        ("Managed a $500K annual freight budget across the depots.",
         "Managed a $500,000 annual freight budget across the depots."),
        ("Managed a $500,000 annual freight budget across the depots.",
         "Managed a $500K annual freight budget across the depots."),
    ],
)
def test_a_number_forms_match_by_value(cited, draft):
    v = _check(draft, [cited], section_lines=SECTION + ["x" * 200])
    assert v.keep is True
    assert v.reason is None


# ======================================================================================= B. length
def test_b_line_limit_is_the_longest_line_capped_at_220():
    from kestrel.docs.story_lines import MAX_LINE_CHARS, line_limit

    assert MAX_LINE_CHARS == 220
    assert line_limit(SECTION) == LONGEST
    assert line_limit(["a" * 50, "b" * 80, "c" * 10]) == 80
    assert line_limit(["x" * 300, "y" * 40]) == 220
    assert line_limit([]) == 220


def _words(n: int) -> str:
    """A draft of exactly n characters made only of words from the cited sentence."""
    base = "Rebuilt the routing plan for the northern depots "
    text = (base * (n // len(base) + 2))[:n]
    return text


def test_b_a_draft_longer_than_the_longest_section_line_is_dropped():
    cited = ["Rebuilt the routing plan for the northern depots."]
    v = _check(_words(LONGEST + 1), cited)
    assert v.keep is False
    assert v.reason == "length"


def test_b_a_draft_at_exactly_the_limit_is_not_dropped_for_length():
    cited = ["Rebuilt the routing plan for the northern depots."]
    draft = _words(LONGEST)
    v = _check(draft, cited)
    assert v.reason != "length"


def test_b_over_220_is_dropped_even_when_the_section_has_longer_lines():
    cited = ["Rebuilt the routing plan for the northern depots."]
    v = _check(_words(221), cited, section_lines=["z" * 300])
    assert v.keep is False
    assert v.reason == "length"
    at_cap = _check(_words(220), cited, section_lines=["z" * 300])
    assert at_cap.reason != "length"


def test_b_length_is_checked_before_facts_and_the_draft_is_never_cut():
    cited = ["Rebuilt the routing plan for the northern depots."]
    # Over the limit AND carrying an invented number: the first check (length) names it.
    draft = _words(LONGEST + 10) + " 95%"
    before = str(draft)
    v = _check(draft, cited)
    assert v.keep is False
    assert v.reason == "length"
    assert draft == before
    # A dropped draft has no kept, shortened form (the end-to-end proof that no prefix of an
    # overlong draft is ever stored is in tests/test_resume_suggest_specblind.py).
    assert v.keep is False


# ====================================================================================== C. repeats
def test_c_a_draft_equal_to_an_existing_section_line_is_dropped_as_a_repeat():
    cited = ["Rebuilt the routing plan for the northern depots."]
    v = _check("REBUILT the routing  plan for the Northern depots.", cited,
               section_lines=SECTION + ["x" * 200])
    assert v.keep is False
    assert v.reason == "repeat"


def test_c_a_draft_equal_to_a_refused_text_is_dropped_as_a_repeat():
    cited = ["Planned weekend depot shifts around the forecast."]
    refused = ["Planned weekend depot shifts around the forecast."]
    v = _check("planned weekend depot shifts  around the forecast.", cited,
               section_lines=SECTION + ["x" * 200], refused=refused)
    assert v.keep is False
    assert v.reason == "repeat"
    # Without the refusal the same draft is offered.
    fresh = _check("planned weekend depot shifts  around the forecast.", cited,
                   section_lines=SECTION + ["x" * 200])
    assert fresh.keep is True


# ======================================================================================== D. marks
def test_d_a_supported_draft_is_kept_with_no_mark():
    cited = ["Rebuilt the routing plan for the northern depots."]
    v = _check("Rebuilt the routing plan for the northern depots.", cited,
               section_lines=["x" * 200])
    assert v.keep is True
    assert v.reason is None
    assert v.marks == []


def test_d_an_unsupported_sentence_is_kept_with_a_suggestion_mark():
    cited = ["Rebuilt the routing plan for the northern depots."]
    draft = "Transformed depot culture through a bold and inspiring vision."
    v = _check(draft, cited, section_lines=["x" * 200])
    assert v.keep is True
    assert v.reason is None
    assert v.marks
    for mark in v.marks:
        assert mark["kind"] == "suggestion"
        assert "field" in mark
        assert isinstance(mark["phrase"], str) and mark["phrase"].strip()


# ======================================================================================= E. schema
STORIES = {"s-forecast": [1, 2, 3], "s-depot": [4, 5]}
SECTIONS = ["sec-north", "sec-south"]


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_e_line_schema_enums_come_exactly_from_its_inputs():
    from kestrel.llm.storyline import line_schema

    schema = line_schema(STORIES, SECTIONS)
    assert schema["required"] == ["lines"]
    lines = schema["properties"]["lines"]
    assert lines["type"] == "array"
    assert lines["maxItems"] == 5
    item = lines["items"]
    assert set(item["required"]) == {"story", "section", "sentences", "text"}
    props = item["properties"]
    assert sorted(props["story"]["enum"]) == sorted(STORIES)
    assert sorted(props["section"]["enum"]) == sorted(SECTIONS)
    assert sorted(props["sentences"]["items"]["enum"]) == [1, 2, 3, 4, 5]
    assert props["sentences"]["minItems"] == 1
    # Only the constrained-decoding subset (CLAUDE.md platform traps).
    banned = {"oneOf", "allOf", "anyOf", "patternProperties", "if", "then"}
    for node in _walk(schema):
        assert not banned & set(node), node


def test_e_line_schema_for_other_inputs_names_only_those():
    from kestrel.llm.storyline import line_schema

    schema = line_schema({"only": [7]}, ["one-section"])
    props = schema["properties"]["lines"]["items"]["properties"]
    assert props["story"]["enum"] == ["only"]
    assert props["section"]["enum"] == ["one-section"]
    assert props["sentences"]["items"]["enum"] == [7]
    assert "s-forecast" not in json.dumps(schema)


def _line(**over):
    line = {"story": "s-forecast", "section": "sec-north", "sentences": [1, 2],
            "text": "Rebuilt the weekly forecast."}
    line.update(over)
    return {"lines": [line]}


def test_e_parse_lines_returns_valid_drafts():
    from kestrel.llm.storyline import parse_lines

    out = parse_lines(_line(), stories=STORIES, sections=SECTIONS)
    assert len(out) == 1
    d = out[0]
    assert (d.story, d.section, list(d.sentences), d.text) == (
        "s-forecast", "sec-north", [1, 2], "Rebuilt the weekly forecast.")


@pytest.mark.parametrize(
    "over",
    [
        {"story": "s-invented"},
        {"section": "sec-invented"},
        {"sentences": [4]},  # a number sent, but for the other story
        {"sentences": [1, 5]},
        {"sentences": [99]},
    ],
)
def test_e_parse_lines_rejects_anything_not_sent(over):
    from kestrel.llm.storyline import StoryLineInvalid, parse_lines

    with pytest.raises(StoryLineInvalid):
        parse_lines(_line(**over), stories=STORIES, sections=SECTIONS)


# ============================================================ F, G, H. storage and the resume
DRAFT_TEXT = "Charted a quieter handoff plan for the overnight dock crew."
EDITED_TEXT = "Charted a calmer handoff plan for the overnight dock crew."


@pytest.fixture
def seeded():
    return asyncio.run(role_seed.seed_async())


async def _setup(ids) -> dict:
    """A render for the strong role on the seeded resume master, and one pending draft beside
    it in the first role section that has lines."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import DocRender, DocSection, DocSlot, Story, StoryLineDraft
    from kestrel.docs.catalog import default_config, load_catalog

    async with get_sessionmaker()() as s:
        catalog = await load_catalog(s, ids["master"])
        render = DocRender(opportunity_id=ids["strong"], doc_master_id=ids["master"],
                           config=default_config(catalog))
        s.add(render)
        section_id = (await s.execute(
            select(DocSection.id).join(DocSlot, DocSlot.doc_section_id == DocSection.id)
            .where(DocSection.doc_master_id == ids["master"]).order_by(DocSection.sort_order)
        )).scalars().first()
        story_id = (await s.execute(select(Story.id))).scalars().first()
        await s.flush()
        draft = StoryLineDraft(
            opportunity_id=ids["strong"], doc_render_id=render.id, story_id=story_id,
            doc_section_id=section_id, text=DRAFT_TEXT,
            cited=["Rebuilt the model."], marks=[], status="pending",
            prompt_version="story_line/v1",
        )
        s.add(draft)
        await s.commit()
        return {"render": render.id, "draft": draft.id, "section": section_id,
                "story": story_id}


async def _everything_printed(ids, render_id: int) -> dict[str, str]:
    """What the resume would show: the resolved lines, the HTML the PDF is made from, the render
    config and the selection schema's inputs."""
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import DocRender
    from kestrel.docs.catalog import load_catalog, resolve, schema_inputs
    from kestrel.docs.render import render_html

    async with get_sessionmaker()() as s:
        render = await s.get(DocRender, render_id)
        catalog = await load_catalog(s, ids["master"])
        doc = resolve(catalog, render.config or {})
        return {
            "lines": "\n".join(doc.bullet_texts()),
            "line_list": json.dumps(doc.bullet_texts()),
            "html": render_html(doc),
            "config": json.dumps(render.config),
            "schema": json.dumps(schema_inputs(catalog)),
        }


async def _pending_ids(render_id: int) -> list[int]:
    from kestrel.db.engine import get_sessionmaker
    from kestrel.docs.story_lines import pending

    async with get_sessionmaker()() as s:
        return [d.id for d in await pending(s, render_id)]


def test_f_a_pending_draft_is_never_on_the_resume(seeded):
    made = asyncio.run(_setup(seeded))
    assert asyncio.run(_pending_ids(made["render"])) == [made["draft"]]
    shown = asyncio.run(_everything_printed(seeded, made["render"]))
    for where, text in shown.items():
        assert DRAFT_TEXT not in text, where
        assert "quieter handoff" not in text, where


def test_f_after_approve_the_line_is_on_the_resume_byte_for_byte(seeded):
    from kestrel.db.engine import get_sessionmaker
    from kestrel.docs.story_lines import approve

    made = asyncio.run(_setup(seeded))

    async def go():
        async with get_sessionmaker()() as s:
            vid = await approve(s, made["draft"])
            await s.commit()
            return vid

    asyncio.run(go())
    shown = asyncio.run(_everything_printed(seeded, made["render"]))
    assert DRAFT_TEXT in json.loads(shown["line_list"])
    assert DRAFT_TEXT in shown["html"]
    assert asyncio.run(_pending_ids(made["render"])) == []


def test_f_after_refuse_the_line_is_absent_and_no_longer_pending(seeded):
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import DocVariant, StoryLineDraft
    from kestrel.docs.story_lines import refuse

    made = asyncio.run(_setup(seeded))

    async def go():
        async with get_sessionmaker()() as s:
            await refuse(s, made["draft"])
            await s.commit()
        async with get_sessionmaker()() as s:
            row = await s.get(StoryLineDraft, made["draft"])
            n = (await s.execute(select(func.count()).select_from(DocVariant)
                                 .where(DocVariant.text == DRAFT_TEXT))).scalar_one()
            return row.status, row.variant_id, n

    status, variant_id, n = asyncio.run(go())
    assert (status, variant_id, n) == ("refused", None, 0)
    assert asyncio.run(_pending_ids(made["render"])) == []
    shown = asyncio.run(_everything_printed(seeded, made["render"]))
    for where, text in shown.items():
        assert DRAFT_TEXT not in text, where


async def _catalog_rows(master_id: int):
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import DocSection, DocSlot, DocVariant

    async with get_sessionmaker()() as s:
        slots = (await s.execute(
            select(DocSlot.id, DocSlot.doc_section_id, DocSlot.key, DocSlot.sort_order,
                   DocSlot.optional, DocSlot.default_variant_key)
            .join(DocSection, DocSection.id == DocSlot.doc_section_id)
            .where(DocSection.doc_master_id == master_id))).all()
        variants = (await s.execute(
            select(DocVariant.id, DocVariant.doc_slot_id, DocVariant.key, DocVariant.text,
                   DocVariant.tags)
            .join(DocSlot, DocSlot.id == DocVariant.doc_slot_id)
            .join(DocSection, DocSection.id == DocSlot.doc_section_id)
            .where(DocSection.doc_master_id == master_id))).all()
        return {tuple(r) for r in slots}, {(r[0], r[1], r[2], r[3], json.dumps(r[4]))
                                           for r in variants}


@pytest.mark.parametrize("edited", [None, EDITED_TEXT])
def test_g_approve_adds_one_variant_in_a_new_optional_slot_with_the_exact_text(seeded, edited):
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import DocSlot, DocVariant, StoryLineDraft
    from kestrel.docs.story_lines import approve

    made = asyncio.run(_setup(seeded))
    slots_before, variants_before = asyncio.run(_catalog_rows(seeded["master"]))
    expected = DRAFT_TEXT if edited is None else edited

    async def go():
        async with get_sessionmaker()() as s:
            vid = await approve(s, made["draft"], edited)
            await s.commit()
        async with get_sessionmaker()() as s:
            v = await s.get(DocVariant, vid)
            slot = await s.get(DocSlot, v.doc_slot_id)
            in_slot = (await s.execute(select(func.count()).select_from(DocVariant)
                                       .where(DocVariant.doc_slot_id == slot.id))).scalar_one()
            d = await s.get(StoryLineDraft, made["draft"])
            return vid, v.text, slot.id, slot.doc_section_id, slot.optional, in_slot, d

    vid, text, slot_id, section_id, optional, in_slot, draft = asyncio.run(go())
    assert text == expected  # byte for byte
    assert text.encode("utf-8") == expected.encode("utf-8")
    assert section_id == made["section"]
    assert optional is True
    assert in_slot == 1
    assert draft.status == "approved"
    assert draft.variant_id == vid
    assert draft.story_id == made["story"]

    slots_after, variants_after = asyncio.run(_catalog_rows(seeded["master"]))
    assert slots_before <= slots_after
    assert {r[0] for r in slots_after - slots_before} == {slot_id}
    assert variants_before <= variants_after
    assert [r[0] for r in variants_after - variants_before] == [vid]


def test_g_an_edited_approval_prints_the_edit_and_never_the_original(seeded):
    from kestrel.db.engine import get_sessionmaker
    from kestrel.docs.story_lines import approve

    made = asyncio.run(_setup(seeded))

    async def go():
        async with get_sessionmaker()() as s:
            await approve(s, made["draft"], EDITED_TEXT)
            await s.commit()

    asyncio.run(go())
    shown = asyncio.run(_everything_printed(seeded, made["render"]))
    assert EDITED_TEXT in json.loads(shown["line_list"])
    assert EDITED_TEXT in shown["html"]
    for where, text in shown.items():
        assert DRAFT_TEXT not in text, where


def test_g_approving_twice_never_adds_a_second_variant(seeded):
    from kestrel.db.engine import get_sessionmaker
    from kestrel.db.models import DocVariant
    from kestrel.docs.story_lines import approve

    made = asyncio.run(_setup(seeded))

    async def go():
        async with get_sessionmaker()() as s:
            await approve(s, made["draft"])
            await s.commit()
        async with get_sessionmaker()() as s:
            try:
                await approve(s, made["draft"])
                await s.commit()
            except (ValueError, LookupError, RuntimeError):
                await s.rollback()
        async with get_sessionmaker()() as s:
            return (await s.execute(select(func.count()).select_from(DocVariant)
                                    .where(DocVariant.text == DRAFT_TEXT))).scalar_one()

    assert asyncio.run(go()) == 1


def test_h_a_refused_text_is_dropped_when_offered_again_for_the_same_story():
    from kestrel.docs.story_lines import check_draft

    cited = ["Rebuilt the model."]
    refused_text = "Rebuilt the model for the depots."
    v = check_draft(refused_text, cited, section_lines=["x" * 200], resume_texts=[],
                    person_texts=[], refused=[refused_text])
    assert v.keep is False
    assert v.reason == "repeat"
