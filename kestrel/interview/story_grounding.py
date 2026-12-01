"""Sentence grounding for story drafts (issue #216, D-STORY-216, D-STORY-217). Pure functions, no
model, no database, no network.

A story draft is written by a model from sketches another model wrote (P2 Block F), and those
sketches had the job posting in front of them. So the sketches are never a source here: every
sentence of a draft is compared with the person's OWN text only (their resume, proof points and
interview notes). A sentence no single line of that text supports is marked as Kestrel's
suggestion. It is never deleted, rewritten or re-asked: a mark costs the person a second, while
a wrongly accepted line goes into an interview (hard rule 4 direction).

The rule, per sentence of situation, task, action, result and reflection:
- content stems: lowercase words of three or more letters that are not function words, cut by a
  crude stemmer (one suffix off, then the first six letters, then a final "e" off);
- supported: one source line shares at least MIN_SHARED stems with the sentence and covers at
  least MIN_COVER of the sentence's stems;
- an inflating verb (led, managed, designed ...) in the sentence must also be in that line;
- a capitalized word (not the first) that is in the person's text is context, not a claim, and
  is left out of the sentence's stems (a company or title they hold);
- a sentence with fewer than MIN_SHARED stems is too short to judge and is not marked.

A theme is supported when one of its cue stems is in a supported sentence; otherwise it gets a
"theme" mark and does not count toward coverage until the person keeps it (coverage.py)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

MIN_SHARED = 2
MIN_COVER = 0.5
_STEM_LEN = 6

FIELDS = ("situation", "task", "action", "result", "reflection")

# The words the person sees with these marks live once in
# web/templates/partials/pp_story_text.html (D-STORY-220).

_STOP = frozenset(
    """
the and but for nor yet with without into onto from over under after before during while when
then than once since until because though also still now later early first next last finally
however this that these those its our ours your yours their theirs his her hers him them they
she was were been being are has have had having did does doing done can could would should will
shall may might must not any each every both either neither some many most more less few only
just even again very much such own same other another all who whom whose which what why how
where there here about above below between through across against among around per via
off out away back down upon onto too lot lots thing things way ways able
""".split()
)

# Irregular forms to their base, so "led" meets "lead" and "built" meets "build".
_IRREGULAR = {
    "led": "lead",
    "built": "build",
    "drove": "drive",
    "driven": "drive",
    "ran": "run",
    "oversaw": "oversee",
    "overseen": "oversee",
    "wrote": "write",
    "written": "write",
    "began": "begin",
    "begun": "begin",
    "took": "take",
    "taken": "take",
    "made": "make",
    "brought": "bring",
    "taught": "teach",
    "chose": "choose",
    "chosen": "choose",
    "grew": "grow",
    "grown": "grow",
    "won": "win",
    "lost": "lose",
    "sold": "sell",
    "spoke": "speak",
    "thought": "think",
    "found": "find",
    "kept": "keep",
    "met": "meet",
}
_SUFFIXES = ("ings", "ing", "ed", "es", "s", "ly")
_KEEP_S = ("ss", "us", "is")

_INFLATING_WORDS = (
    "lead",
    "manage",
    "direct",
    "design",
    "own",
    "spearhead",
    "coordinate",
    "negotiate",
    "oversee",
    "drive",
    "launch",
    "build",
    "architect",
    "champion",
    "orchestrate",
    "head",
)

# Cue words per theme. A theme is shown by the story only when one of these is in a sentence the
# person's own text supports.
_THEME_CUES: dict[str, tuple[str, ...]] = {
    "conflict": (
        "disagree",
        "disagreement",
        "conflict",
        "dispute",
        "objection",
        "tension",
        "argue",
        "argument",
        "pushback",
        "clash",
        "friction",
    ),
    "failure": (
        "fail",
        "failure",
        "miss",
        "mistake",
        "wrong",
        "lose",
        "setback",
        "late",
        "overran",
        "overrun",
        "broke",
        "slip",
        "regret",
    ),
    "influence_without_authority": (
        "persuade",
        "convince",
        "influence",
        "lobby",
        "peer",
        "authority",
        "rally",
        "win",
    ),
    "turnaround": (
        "turnaround",
        "recover",
        "recovery",
        "rescue",
        "decline",
        "struggle",
        "reverse",
        "restore",
        "revive",
        "failing",
        "troubled",
    ),
    "prioritization": (
        "prioritize",
        "priority",
        "priorities",
        "tradeoff",
        "deadline",
        "backlog",
        "compete",
        "competing",
        "triage",
        "defer",
        "postpone",
    ),
    "difficult_stakeholder": (
        "stakeholder",
        "complaint",
        "complain",
        "escalate",
        "escalation",
        "demanding",
        "unhappy",
        "frustrate",
        "difficult",
        "angry",
        "upset",
        "resist",
    ),
    "technical_judgment": (
        "architecture",
        "evaluate",
        "choose",
        "compare",
        "approach",
        "technical",
        "migrate",
        "migration",
        "prototype",
        "test",
        "option",
    ),
    "team_building": (
        "hire",
        "recruit",
        "onboard",
        "mentor",
        "coach",
        "train",
        "grow",
        "culture",
        "morale",
    ),
}

_WORD = re.compile(r"[a-z]+")
_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+|\s*[•;]\s*")


def stem(word: str) -> str:
    """A crude, fixed stem: irregular base, one suffix off, the first letters, no final e."""
    w = _IRREGULAR.get(word, word)
    for suf in _SUFFIXES:
        # A final s is part of the word in "miss", "focus" or "analysis", not a plural.
        if suf == "s" and w.endswith(_KEEP_S):
            continue
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[: -len(suf)]
            break
    w = w[:_STEM_LEN]
    if len(w) > 3 and w.endswith("e"):
        w = w[:-1]
    return w


def stems(text: str) -> set[str]:
    words = _WORD.findall((text or "").lower().replace("’", "'").replace("'s ", " "))
    return {stem(w) for w in words if len(w) >= 3 and w not in _STOP}


INFLATING = frozenset(stem(w) for w in _INFLATING_WORDS)
THEME_CUES = {t: frozenset(stem(w) for w in ws) for t, ws in _THEME_CUES.items()}


def sentences(text: str) -> list[str]:
    return [p.strip() for p in _SPLIT.split(text or "") if p and p.strip()]


def source_lines(person_texts: Iterable[str]) -> list[set[str]]:
    """Every line of the person's own text, as stem sets (empty lines dropped)."""
    out: list[set[str]] = []
    for t in person_texts:
        for line in sentences(str(t or "")):
            s = stems(line)
            if s:
                out.append(s)
    return out


def is_supported(sentence_stems: set[str], lines: list[set[str]]) -> bool | None:
    """True when one line supports the sentence (it shares MIN_SHARED stems, covers MIN_COVER of
    them and holds every inflating verb), False when none does, None when the sentence is too
    short to judge."""
    if len(sentence_stems) < MIN_SHARED:
        return None
    verbs = sentence_stems & INFLATING
    # One line must meet every condition at once, so the verdict never depends on line order.
    return any(
        len(shared) >= MIN_SHARED
        and len(shared) / len(sentence_stems) >= MIN_COVER
        and verbs <= line
        for line in lines
        for shared in (sentence_stems & line,)
    )


_CAPITAL = re.compile(r"[A-Za-z]+")


def _known_names(sentence: str, pool: set[str]) -> set[str]:
    """Stems of capitalized words (not the first word) that are in the person's text: a company,
    a title or a person they named is context for the sentence, not a claim it makes. The
    named-detail check already covers names (writing_check.ungrounded_names)."""
    out: set[str] = set()
    for i, m in enumerate(_CAPITAL.finditer(sentence)):
        word = m.group(0)
        if i and word[:1].isupper() and len(word) >= 3:
            st = stem(word.lower())
            if st in pool:
                out.add(st)
    return out


def check_story(
    fields: Mapping[str, str], themes: Iterable[str], person_texts: Iterable[str]
) -> list[dict[str, str]]:
    """Marks for a story draft: one {"kind": "suggestion", "field", "phrase"} per sentence the
    person's text does not support (the phrase is the sentence as written), then one
    {"kind": "theme", "field": "themes", "phrase": theme} per theme no supported sentence shows."""
    lines = source_lines(person_texts)
    pool: set[str] = set().union(*lines) if lines else set()
    flags: list[dict[str, str]] = []
    shown: set[str] = set()
    for field in FIELDS:
        for sent in sentences(str(fields.get(field) or "")):
            s = stems(sent) - _known_names(sent, pool)
            verdict = is_supported(s, lines)
            if verdict is False:
                flags.append({"kind": "suggestion", "field": field, "phrase": sent})
            elif verdict is True:
                shown |= s
    for theme in dict.fromkeys(str(t) for t in themes):
        cues = THEME_CUES.get(theme)
        if cues is not None and not (cues & shown):
            flags.append({"kind": "theme", "field": "themes", "phrase": theme})
    return flags


def live_marks(flags: Iterable[object] | None, *, operator_edited: bool) -> list[dict]:
    """The stored marks that still apply (D-STORY-220): all of a draft's; on a story the person
    saved, only those a save kept because its form did not carry their field."""
    marks = [f for f in (flags or []) if isinstance(f, dict)]
    return [f for f in marks if f.get("kept")] if operator_edited else marks


def suggested_themes(flags: Iterable[Mapping[str, object]] | None) -> set[str]:
    """The themes a draft's marks hold as suggestions (not yet kept by the person)."""
    return {
        str(f.get("phrase"))
        for f in (flags or [])
        if isinstance(f, Mapping) and f.get("kind") == "theme"
    }
