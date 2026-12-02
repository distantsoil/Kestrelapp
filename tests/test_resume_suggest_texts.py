"""Issue #242: the owner-approved texts, pinned word for word (D-DOC-966 for S1 to S14; the
amendment to D-DOC-969, owner item 81, 2026-12-01, "Approve all as written", for the rest; the
"up to 5" wording from the owner's "Up to 5"). A change to any of them is a change the owner
did not approve. Reads source files only."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PARTIALS = ROOT / "kestrel" / "web" / "templates" / "partials"
SOURCES = [
    ROOT / "kestrel" / "web" / "pages" / "tailored_resume.py",
    ROOT / "kestrel" / "services" / "resume_suggest.py",
    ROOT / "kestrel" / "docs" / "story_lines.py",
    ROOT / "kestrel" / "analytics" / "run_summary.py",
    PARTIALS / "role_side.html",
    PARTIALS / "tailor_macros.html",
    *sorted(PARTIALS.glob("role_tailored*.html")),
]

OWNER_S1_S14 = [
    "Generate tailored resume",
    "Suggested lines from your stories",
    'Drafted from your story "{title}"',
    "Use this line",
    "Edit",
    "Not this",
    "Not on your resume until you use it.",
    "Drafting a tailored resume.",
    "Your tailored resume is ready to draft. Confirm what is sent first.",
    "Your tailored resume is ready.",
    "No story adds a new line for this role.",
    "Added to your resume lines.",
    "Kestrel won't suggest this line again.",
    "Drafting your tailored resume",
    "Story sentences",
    "From the posting",
]

OWNER_APPROVED_EXTRA = [
    "Your own lines, plus lines drafted from your stories",
    ", using your own credit. Kestrel picks your resume lines for ",
    " and drafts up to 5 new lines from your stories. Nothing is sent until you press the "
    "button, and nothing goes on your resume until you use it.",
    "Pick your resume lines",
    "Draft lines from your stories",
    "No accepted story to draft from, so no story sentence is sent.",
    "Your resume lines (",
    "You can close this and keep working. Your tailored resume opens from Documents when it is "
    "ready. Kestrel never sends it.",
    "Kestrel picks your own resume lines for this role and drafts up to 5 new lines from your "
    "accepted stories.",
    "You can close this and keep working.",
    "Generate on this computer",
    "Which resume should Kestrel tailor?",
    "Resume",
    "Continue",
    "Every line on it is your own. Suggested lines from your stories wait on the Tailor page "
    "until you use them.",
    "Generate again",
    "No tailored resume this time",
    "Drafting stopped before it finished. Try again.",
    "Drafting stopped partway. Generate it again to try once more.",
    "Kestrel needs a resume to tailor. Add one under Documents first.",
    "That role is gone.",
    "The sentences it came from",
    "Not added: this suggestion is no longer here.",
    "Not added: you turned this line down.",
    "Not added: type the line first.",
    "Not added: a line can be at most {MAX_LINE_CHARS} characters.",
    "Not added: it contains a stand-in code instead of a name.",
    "Not added: the resume section it was drafted for is gone.",
    "Not changed: this suggestion is no longer here.",
    "Not changed: this line is already on your resume.",
    "Nothing was changed.",
]


def _all_source() -> str:
    # Template text may be wrapped across lines; compare with whitespace runs folded.
    return " ".join(" ".join(p.read_text(encoding="utf-8") for p in SOURCES).split())


@pytest.mark.parametrize("text", OWNER_S1_S14 + OWNER_APPROVED_EXTRA)
def test_each_owner_approved_text_is_in_the_source_word_for_word(text):
    assert " ".join(text.split()) in _all_source(), text


def test_no_text_still_says_up_to_3():
    assert "up to 3 new lines" not in _all_source()


def test_the_waiting_note_is_word_for_word():
    from kestrel.web.pages.tailored_resume import WAITING_LOCAL

    assert WAITING_LOCAL == (
        "This was confirmed for an online model, and your models run on this computer now. "
        "Nothing was sent. Generate it here, or switch online models back on to send it as "
        "confirmed."
    )
