"""P18, the story line draft (issue #242, PROMPTS.md P18, SPEC-MODULES 1.7 step 3): the per-call
schema and the validation of a reply.

The schema is built from the call's own inputs: the story key is an enum of the stories sent, the
section an enum of the master's role sections, and each cited sentence an enum of every sentence
number sent (one enum across the stories, because a per-story enum would need `oneOf`, which
constrained decoding cannot use). Validation checks the same again, because a backend in
`json_object` mode has no grammar: an unknown key, or a sentence number that belongs to another
story, is a validation failure, never a silent default (hard rule 2). The text is never cut here:
the length rule belongs to the script checks (kestrel.docs.story_lines), which drop an overlong
draft whole. Pure functions; no model, database or network."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BaseModel, ValidationError, create_model, model_validator

from kestrel.llm.schemas import P18_MAX_LINES, P18Line, P18StoryLines, _cap, _max_items

PROMPT = "story_line/v1"
MAX_LINES = P18_MAX_LINES  # one constant for the reply cap (schemas.P18_MAX_LINES)
SCHEMA_MAX_CHARS = 220  # advisory to the model; the script's length rule is what drops


class StoryLineInvalid(ValueError):
    """A reply that names a story, section or sentence the call did not send."""


@dataclass(frozen=True)
class DraftLine:
    story: str
    section: str
    sentences: tuple[int, ...]
    text: str


def _numbers(stories: Mapping[str, Sequence[int]]) -> list[int]:
    return sorted({int(n) for nums in stories.values() for n in nums})


def line_schema(stories: Mapping[str, Sequence[int]], sections: Sequence[str]) -> dict[str, Any]:
    """The P18 JSON schema for one call, in the constrained-decoding subset (type, properties,
    required, enum, items): only the keys and numbers this call sent can be named."""
    return {
        "type": "object",
        "required": ["lines"],
        "properties": {
            "lines": {
                "type": "array",
                "maxItems": MAX_LINES,
                "items": {
                    "type": "object",
                    "required": ["story", "section", "sentences", "text"],
                    "properties": {
                        "story": {"type": "string", "enum": list(stories)},
                        "section": {"type": "string", "enum": list(sections)},
                        "sentences": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"type": "integer", "enum": _numbers(stories)},
                        },
                        "text": {"type": "string", "maxLength": SCHEMA_MAX_CHARS},
                    },
                },
            }
        },
    }


def problems(
    line: Mapping[str, Any], stories: Mapping[str, Sequence[int]], sections: Sequence[str]
) -> list[str]:
    """Why one reply line names something the call did not send (empty when it is valid)."""
    out: list[str] = []
    story = str(line.get("story") or "")
    if story not in stories:
        out.append(f"story {story!r} was not sent")
    if str(line.get("section") or "") not in sections:
        out.append(f"section {line.get('section')!r} is not one of the sections sent")
    cited = list(line.get("sentences") or [])
    if not cited:
        out.append("a line must cite at least one sentence")
    own = {int(n) for n in stories.get(story, ())}
    for n in cited:
        if not isinstance(n, int) or isinstance(n, bool) or n not in own:
            out.append(f"sentence {n!r} is not a sentence of story {story!r}")
    if not str(line.get("text") or "").strip():
        out.append("a line needs text")
    return out


def parse_lines(
    data: Mapping[str, Any] | BaseModel, *, stories: Mapping[str, Sequence[int]],
    sections: Sequence[str],
) -> list[DraftLine]:
    """The reply's lines, each checked against what was sent. Raises StoryLineInvalid on the
    first line that names anything else; nothing is defaulted or repaired here."""
    raw = data.model_dump() if isinstance(data, BaseModel) else dict(data)
    lines = raw.get("lines")
    if not isinstance(lines, list):
        raise StoryLineInvalid("the reply has no list of lines")
    out: list[DraftLine] = []
    for line in lines[:MAX_LINES]:
        if not isinstance(line, Mapping):
            raise StoryLineInvalid("a line is not an object")
        bad = problems(line, stories, sections)
        if bad:
            raise StoryLineInvalid("; ".join(bad))
        out.append(DraftLine(
            story=str(line["story"]), section=str(line["section"]),
            sentences=tuple(int(n) for n in line["sentences"]), text=str(line["text"]),
        ))
    return out


def model_for(
    stories: Mapping[str, Sequence[int]], sections: Sequence[str]
) -> type[BaseModel]:
    """P18 as a per-call model: a reply naming anything not sent fails validation, so the guard
    asks once to repair it and then quarantines it with the raw reply kept (hard rule 3)."""
    sent = {k: [int(n) for n in v] for k, v in stories.items()}
    keys = list(sections)

    class P18LineForCall(P18Line):
        @model_validator(mode="after")
        def sent_only(self):
            bad = problems(self.model_dump(), sent, keys)
            if bad:
                raise ValueError(
                    "; ".join(bad) + ". Use only the story keys, section keys and the sentence "
                    "numbers of that story as sent."
                )
            return self

    return create_model(
        "P18StoryLinesForCall", __base__=P18StoryLines,
        lines=(Annotated[list[P18LineForCall], _cap(MAX_LINES), _max_items(MAX_LINES)], ...),
    )


def validate_reply(
    content: Any, stories: Mapping[str, Sequence[int]], sections: Sequence[str]
) -> list[DraftLine]:
    """Validate an already-parsed reply object end to end (used by tests and callers that hold a
    dict): the per-call model, then the same checks again."""
    try:
        value = model_for(stories, sections).model_validate(content)
    except ValidationError as exc:
        raise StoryLineInvalid(str(exc)) from exc
    return parse_lines(value, stories=stories, sections=sections)
