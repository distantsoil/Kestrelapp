"""Resume lines drafted from the person's stories (issue #242, SPEC-MODULES 1.7, D-DOC-961 to
D-DOC-967): the inputs a P18 call is given, the script checks every draft passes, and the
approval that turns a draft into the person's own line.

INVARIANT: every line in a generated resume is the person's existing `doc_variant.text`, byte for
byte, or a story-drafted line the person approved, stored as a new `doc_variant` with exactly the
approved text. A pending draft lives in `story_line_draft`, never in the catalog or a render's
config, so the selection schema, the preview, the PDF and every export cannot see it.

Every check is a script, never a model, in this order (step 4):
- length: no longer than the longest existing line in that section, never over 220 characters;
  a longer draft is dropped, never cut;
- facts: every number, date, proper name, job title, company and certification must be in the
  cited sentences (names may also come from the person's resume); a draft that fails is dropped
  and never shown, only counted (owner, item 81 Q1);
- wording: the #216 sentence check against the person's own text and the cited sentences marks
  an unsupported sentence; the draft is still offered (owner, item 81 Q2; marks never delete);
- repeats: a draft equal to an existing line or a refused draft for that story is dropped."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from kestrel.db.base import utcnow_iso
from kestrel.db.models import (
    DocRender,
    DocSection,
    DocSlot,
    DocVariant,
    SelectionOverride,
    StoryLineDraft,
)
from kestrel.interview.story_grounding import sentences as split_sentences
from kestrel.interview.story_grounding import stems

MAX_LINE_CHARS = 220
MAX_STORIES = 5  # owner, item 81, 2026-12-01: "Up to 5"
PENDING, APPROVED, REFUSED = "pending", "approved", "refused"
# A new optional slot for an approved line is hidden by default, so the line appears only where
# the person used it or a later selection picks it; older renders of the same document never
# change by themselves (D-DOC-968).
HIDDEN = "hide"
_STORY_FIELDS = ("situation", "task", "action", "result", "reflection")


# ======================================================================== refusals, worded
class LineGone(LookupError):
    """The draft or its section is gone. `sentence` is what the person reads."""

    def __init__(self, sentence: str) -> None:
        super().__init__(sentence)
        self.sentence = sentence


class LineNotUsed(ValueError):
    """The line cannot be used or changed as asked. `sentence` is what the person reads."""

    def __init__(self, sentence: str) -> None:
        super().__init__(sentence)
        self.sentence = sentence


NOTHING_CHANGED = "Nothing was changed."


def refusal(exc: BaseException) -> str:
    """Kestrel's own sentence for a refused Use or Not this, never an exception's text."""
    return getattr(exc, "sentence", None) or NOTHING_CHANGED


# ================================================================================ the checks
# The hard fact gate's own word lists (review round 1, finding 2). writing_check's named-detail
# helper treats months, title words and single capitalized words as ordinary prose, because the
# story draft only marks with it; a line that goes on a resume is dropped instead, so these are
# checked here as well, against the cited sentences (names also against the person's resume).
_MONTHS = frozenset("""
january february march april may june july august september october november december
jan feb mar apr jun jul aug sep sept oct nov dec q1 q2 q3 q4 h1 h2 fy
""".split())
_TITLE_WORDS = frozenset("""
analyst analysts manager managers director directors engineer engineers developer developers
consultant consultants specialist specialists coordinator coordinators associate associates
assistant assistants executive executives officer officers president vp svp evp avp ceo cto cfo
coo cio cmo cpo head chief principal senior junior intern interns architect architects
administrator administrators representative representatives supervisor supervisors scientist
scientists designer designers founder cofounder co-founder superintendent foreman technician
technicians
""".split())
_CERT_WORDS = frozenset("""
certified certification certifications certificate certificates licensed license licenses
licence accredited accreditation chartered credential credentials
""".split())
_WORD = re.compile(r"(?<![A-Za-z0-9$.,])[A-Za-z][A-Za-z0-9]*(?:['\u2019-][A-Za-z0-9]+)*")
_OPENERS = ".!?:;\n\r\u2022*"


_MONTH_VERBS = frozenset({"may", "march"})
_NUMBER_NEAR = re.compile(r"\d")


def _beside_number(text: str, m: re.Match[str]) -> bool:
    """A number is the word just before or just after the match ("4 may", "may 2021")."""
    before = text[:m.start()].rstrip().rsplit(" ", 1)[-1]
    after = text[m.end():].lstrip().split(" ", 1)[0]
    return bool(_NUMBER_NEAR.search(before) or _NUMBER_NEAR.search(after))


def _words_of(texts: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for t in texts:
        for m in _WORD.finditer(t or ""):
            w = re.sub(r"['\u2019]s$", "", m.group(0)).casefold()
            out.add(w)
            out.update(p for p in re.split(r"[-'\u2019]", w) if p)
    return out


def _known(word: str, pool: set[str]) -> bool:
    return any(v in pool for v in (word, word.rstrip("s"), word + "s", word + "es"))


def added_facts(text: str, cited: Sequence[str], resume_texts: Sequence[str]) -> list[str]:
    """Words in the draft that state a fact its cited sentences do not hold: a month or quarter,
    a job title word, a certification word (cited sentences only), or a capitalized word that is
    not opening a sentence (a name, a company, an acronym; the person's resume may hold it too).
    Read case-insensitively, so "Senior Analyst" and "senior analyst" are the same claim."""
    from_story = _words_of(cited)
    for_names = from_story | _words_of(resume_texts)
    found: list[str] = []
    for m in _WORD.finditer(text or ""):
        raw = re.sub(r"['\u2019]s$", "", m.group(0))
        key = raw.casefold()
        if key in _MONTHS and not _known(key, from_story) and (
                raw[:1].isupper() or key not in _MONTH_VERBS or _beside_number(text, m)):
            # A date in any case; lowercase "may" and "march" are verbs unless a number is
            # beside them ("4 may", "march 2021").
            found.append(raw)
        elif key in _TITLE_WORDS | _CERT_WORDS and not _known(key, from_story):
            found.append(raw)
        elif raw[:1].isupper() and raw != "I":
            before = text[:m.start()].rstrip(" \t\"'\u201c\u2018([")
            opening = not before or before[-1] in _OPENERS
            if not opening and not _known(key, for_names):
                found.append(raw)
    return found
@dataclass(frozen=True)
class Verdict:
    keep: bool
    reason: str | None = None  # "length", "fact" or "repeat" when dropped
    marks: list[dict[str, str]] = field(default_factory=list)


def line_limit(section_lines: Iterable[str]) -> int:
    """The longest existing line in the section, never more than MAX_LINE_CHARS."""
    longest = max((len(t) for t in section_lines if t), default=MAX_LINE_CHARS)
    return min(longest, MAX_LINE_CHARS)


def _norm(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def check_draft(
    text: str, cited: Sequence[str], *, section_lines: Sequence[str],
    resume_texts: Sequence[str], person_texts: Sequence[str], refused: Iterable[str] = (),
    existing: Iterable[str] = (),
) -> Verdict:
    """The script checks for one draft (module docstring). `cited` are the sentences it cites,
    `section_lines` the existing lines of its section, `resume_texts` the person's resume text
    (a name there is theirs), `person_texts` their own text for the wording check (resume lines,
    proof points, notes), `refused` the texts refused for this story and `existing` every other
    line of theirs. The text is returned untouched: nothing here cuts or rewrites it."""
    from kestrel.interview.story_grounding import check_story
    from kestrel.writing_check import ungrounded_details

    if len(text) > line_limit(section_lines):
        return Verdict(False, "length")
    if ungrounded_details({"text": text}, list(cited), name_sources=list(resume_texts)) or (
            added_facts(text, cited, resume_texts)):
        return Verdict(False, "fact")
    # The cited sentences are the person's own (an accepted story's unmarked sentences).
    marks = [
        {"kind": "suggestion", "field": "text", "phrase": f["phrase"]}
        for f in check_story({"action": text}, (), [*person_texts, *cited])
        if f.get("kind") == "suggestion"
    ]
    if _norm(text) in {_norm(t) for t in (*section_lines, *existing, *refused) if t}:
        return Verdict(False, "repeat", marks)
    return Verdict(True, None, marks)


# ================================================================================ the inputs
def story_sentences(story: Any) -> list[str]:
    """An accepted story's sentences in field order, leaving out every sentence that still
    carries a #216 suggestion mark (SPEC-MODULES 3.1): a marked sentence is Kestrel's wording,
    not the person's, so it is never sent and never grounds a line."""
    marked = {
        (str(f.get("field")), str(f.get("phrase")))
        for f in (getattr(story, "live_flags", None) or [])
        if isinstance(f, dict) and f.get("kind") == "suggestion"
    }
    out: list[str] = []
    for name in _STORY_FIELDS:
        for sent in split_sentences(str(getattr(story, name, "") or "")):
            if (name, sent) not in marked and sent not in out:
                out.append(sent)
    return out


def rank_stories(stories: Sequence[Any], posting: str, *, most: int = MAX_STORIES) -> list[Any]:
    """The stories that share the most content words with the posting, best first, at most
    `most`. Ties keep the story bank's order."""
    want = stems(posting)
    scored = [(len(stems(" ".join(story_sentences(st))) & want), i, st)
              for i, st in enumerate(stories)]
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [st for _n, _i, st in scored[:most]]


def number_sentences(per_story: Sequence[tuple[str, list[str]]]) -> dict[str, dict[int, str]]:
    """Numbers that run on across the stories of one call (1, 2, 3 for the first story, 4, 5 for
    the second), so a number names one sentence of one story."""
    out: dict[str, dict[int, str]] = {}
    n = 0
    for key, sents in per_story:
        numbered: dict[int, str] = {}
        for sent in sents:
            n += 1
            numbered[n] = sent
        out[key] = numbered
    return out


_SPACE = re.compile(r"\s+")


def stories_block(titles: dict[str, str], numbered: dict[str, dict[int, str]]) -> str:
    lines: list[str] = []
    for key, sents in numbered.items():
        lines.append(f"[{key}] {titles.get(key, '')}")
        lines += [f"  {n}. {_SPACE.sub(' ', s)}" for n, s in sents.items()]
    return "\n".join(lines)


# ============================================================================= drafts stored
async def pending(session: AsyncSession, render_id: int) -> list[StoryLineDraft]:
    """The render's drafts still waiting for the person, oldest first."""
    return list((await session.execute(
        select(StoryLineDraft).where(
            StoryLineDraft.doc_render_id == render_id, StoryLineDraft.status == PENDING)
        .order_by(StoryLineDraft.id)
    )).scalars())


async def refused_texts(session: AsyncSession, story_id: int) -> list[str]:
    return list((await session.execute(
        select(StoryLineDraft.text).where(
            StoryLineDraft.story_id == story_id, StoryLineDraft.status == REFUSED)
    )).scalars())


async def stories_with_a_line(session: AsyncSession) -> set[int]:
    """Stories that already gave an approved line (one story gives one line)."""
    return {sid for (sid,) in (await session.execute(
        select(StoryLineDraft.story_id).where(
            StoryLineDraft.status == APPROVED, StoryLineDraft.story_id.is_not(None))
    )).all()}


async def approve(
    session: AsyncSession, draft_id: int, edited: str | None = None
) -> int:
    """Use this line (or Edit, then save): in the caller's transaction, a new optional slot in the
    drafted section holding one `doc_variant` whose text is exactly what the person approved,
    the draft linked to it, and the draft's render picking it (marked stale; the route makes the
    PDF again after its commit). Writes rows and flushes; never commits, never makes a file.
    Approving an approved draft again adds nothing and returns its variant. Raises LookupError
    for a missing draft or section and ValueError for a refused draft or unusable text."""
    from kestrel.privacy import contains_live_code

    draft = await session.get(StoryLineDraft, draft_id)
    if draft is None:
        raise LineGone("Not added: this suggestion is no longer here.")
    if draft.status == APPROVED and draft.variant_id is not None:
        return draft.variant_id
    if draft.status != PENDING:
        raise LineNotUsed("Not added: you turned this line down.")
    text = draft.text if edited is None else edited  # exactly as approved, never trimmed
    if not text.strip():
        raise LineNotUsed("Not added: type the line first.")
    if len(text) > MAX_LINE_CHARS:
        raise LineNotUsed(f"Not added: a line can be at most {MAX_LINE_CHARS} characters.")
    if contains_live_code(text):  # D-PRIV-1 save boundary
        raise LineNotUsed("Not added: it contains a stand-in code instead of a name.")
    section = (await session.get(DocSection, draft.doc_section_id)
               if draft.doc_section_id is not None else None)
    if section is None:
        raise LineGone("Not added: the resume section it was drafted for is gone.")
    taken = set((await session.execute(
        select(DocSlot.key).join(DocSection, DocSection.id == DocSlot.doc_section_id)
        .where(DocSection.doc_master_id == section.doc_master_id)
    )).scalars())
    key, n = f"story{draft.id}", 1
    while key in taken:
        n += 1
        key = f"story{draft.id}_{n}"
    last = (await session.execute(
        select(func.max(DocSlot.sort_order)).where(DocSlot.doc_section_id == section.id)
    )).scalar_one_or_none()
    slot = DocSlot(doc_section_id=section.id, key=key, sort_order=(last or 0) + 1,
                   optional=True, default_variant_key=HIDDEN)
    session.add(slot)
    await session.flush()
    variant = DocVariant(doc_slot_id=slot.id, key="story", text=text, tags=[], derived=False)
    session.add(variant)
    await session.flush()
    render = (await session.get(DocRender, draft.doc_render_id)
              if draft.doc_render_id is not None else None)
    if render is not None and render.doc_master_id == section.doc_master_id:
        config = dict(render.config or {})
        config["slots"] = {**(config.get("slots") or {}), key: variant.key}
        config["stale"] = True
        render.config = config
        session.add(SelectionOverride(
            doc_render_id=render.id, opportunity_id=render.opportunity_id, slot_key=key,
            model_choice=HIDDEN, operator_choice=variant.key, model_choice_text=None,
            operator_choice_text=text,
        ))
    draft.status = APPROVED
    draft.variant_id = variant.id
    draft.updated_at = utcnow_iso()
    await session.flush()
    return variant.id


async def refuse(session: AsyncSession, draft_id: int) -> None:
    """Not this: the draft is refused and that text is never offered again for that story.
    Writes the row and flushes; the caller commits. An approved line is never touched."""
    draft = await session.get(StoryLineDraft, draft_id)
    if draft is None:
        raise LineGone("Not changed: this suggestion is no longer here.")
    if draft.status == APPROVED:
        raise LineNotUsed("Not changed: this line is already on your resume.")
    draft.status = REFUSED
    draft.updated_at = utcnow_iso()
    await session.flush()
