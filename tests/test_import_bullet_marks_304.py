"""#304, two gaps from a live resume import (invented resume text only).

1. A line holding two bullet marks ("- A • B") stayed one bullet. It is now two lines
   before the model sees it, so each is its own bullet, still the resume's own words.
2. The model put a bullet line into the role's context line, where the review does not show it:
   it was in neither the bullet list nor the unplaced list. A line with a list mark is a bullet,
   so it becomes its own bullet.

Invariant: every bullet is the resume's own text apart from the split at a bullet mark, and no
line of the input is silently lost."""

from __future__ import annotations

import asyncio
import json
import re

from kestrel.docs.imports import number_lines, propose_import
from kestrel.llm.client import ChatResult

PDF_FORM = """# Dana Sample
dana@example.com
## Experience
Operations Lead, Ferncroft Parts, Akron, OH 2018 - 2023
- Supervised 14 loaders and drivers at a regional depot
- Cut late deliveries 30% • Opened a second cross-dock
- Rebuilt the cycle count process
"""
PASTE_FORM = PDF_FORM.replace("\n- ", "\n• ")

_ROW = re.compile(r"^\[(\d+)\] (.*)$", re.M)


class _Fake:
    """One role from line 4 to the last line. The role map answers every marked line shown to it
    as its own bullet, or, with `context_bullet`, puts the first bullet into the context."""

    def __init__(self, md: str, context_bullet: bool = False):
        self.last = max(number_lines(md))
        self.context_bullet = context_bullet

    async def complete(self, *, tier, messages, schema=None, schema_name="", **kw):
        if "outline" in schema_name:
            return ChatResult(content=json.dumps({
                "summary_blocks": [], "skill_groups": [],
                "roles": [{"header_lines": [4], "first_line": 4, "last_line": self.last,
                           "company_label": "Ferncroft Parts", "title": "Operations Lead",
                           "start_date": "2018", "end_date": "2023"}]}), model="fake")
        marked = [int(n) for n, t in _ROW.findall(messages[-1]["content"])
                  if int(n) > 4 and t.lstrip()[:1] in "-•"]
        context = marked[:1] if self.context_bullet else []
        bullets = [{"key": f"b{n}", "lines": [n], "optional": False, "tags": []}
                   for n in marked if n not in context]
        return ChatResult(content=json.dumps(
            {"context_lines": context, "bullets": bullets, "proof_points": []}), model="fake")


def _bullets(md: str, **kw) -> tuple[list[str], object]:
    prop = asyncio.run(propose_import(_Fake(md, **kw), md, source_format="pdf"))
    assert prop.error is None
    return [v.text for s in prop.value.roles[0].slots for v in s.variants], prop


EXPECTED = ["Supervised 14 loaders and drivers at a regional depot", "Cut late deliveries 30%",
            "Opened a second cross-dock", "Rebuilt the cycle count process"]


def test_a_line_with_two_bullet_marks_is_two_lines():
    for md in (PDF_FORM, PASTE_FORM):
        texts = list(number_lines(md).values())
        assert len(texts) == 8
        assert texts[5].endswith("Cut late deliveries 30%")
        assert texts[6] == "• Opened a second cross-dock"


def test_two_bullets_on_one_line_import_as_two_bullets_in_the_resumes_own_words():
    for md in (PDF_FORM, PASTE_FORM):
        texts, prop = _bullets(md)
        assert texts == EXPECTED
        assert all(t in md for t in texts)
        assert prop.flags.clean
        assert prop.flags.unplaced == []


def test_a_bullet_the_model_put_in_the_context_line_becomes_a_bullet():
    texts, prop = _bullets(PDF_FORM, context_bullet=True)
    assert texts == EXPECTED
    assert prop.value.roles[0].context_line == ""
    assert prop.flags.unplaced == []


def test_a_header_or_prose_line_with_a_middle_dot_is_not_split():
    md = "Ferncroft Parts • Akron, OH • 2018 - 2023\nRan a depot • and more\n"
    assert list(number_lines(md).values()) == md.splitlines()


def test_an_indented_bullet_stays_one_line_with_its_indent():
    assert list(number_lines("  • A\n\t▪ B • C\n").values()) == ["  • A", "\t▪ B", "• C"]


def test_a_very_long_gap_inside_a_bullet_does_not_stall_the_import():
    # Quadratic matching takes minutes on this line; the split must stay linear in its length.
    gap = " " * 200_000
    assert list(number_lines(f"- A{gap}B{gap}• C").values()) == [f"- A{gap}B", "• C"]
