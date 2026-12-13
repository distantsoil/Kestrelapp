"""W6 (item 115, owner-approved 2026-12-04): the seven new registry rows say exactly the approved
words, the busy setup step shows one fixed sentence, and the code a class carries is the code a
surface that asks `error_code(exc)` shows. Invented text only; no network."""

from __future__ import annotations

import threading

import pytest

from kestrel import error_codes
from kestrel.errors import error_code
from kestrel.services import setup_state as ss

# code -> (title, meaning, fix), as approved. A title carries no final period (registry rule).
APPROVED: dict[str, tuple[str, str, str]] = {
    "ONL-007": (
        "Online models cannot run yet",
        "You asked for a run on an online model, but online models are not ready to run, so "
        "Kestrel sent nothing.",
        "Read the reason beside the code, finish that step under Settings, Online models, then "
        "try again.",
    ),
    "ONL-008": (
        "The online model list could not be shown",
        "Kestrel could not show the list of models for this online service.",
        "Check that a key is saved for the service under Settings, This computer, and that this "
        "computer is online. Then try again.",
    ),
    "ONL-009": (
        "The key was not saved",
        "Kestrel refused to save what you entered as a key, so nothing was stored.",
        "Paste the key again on one line, with no extra characters, and save it again.",
    ),
    "MDL-008": (
        "The built-in search model is missing or damaged",
        "The small model Kestrel uses on this computer to compare your text is missing or "
        "damaged. It always runs on this computer, even when you use an online model.",
        "Reinstall Kestrel, then try again.",
    ),
    "MDL-009": (
        "Another setup step is still running",
        "Kestrel runs one setup step at a time, and another was still running, so this one did "
        "not start.",
        "Wait for the running step to finish, then try again.",
    ),
    "NET-017": (
        "Your settings file was not changed",
        "Kestrel could not change your settings file safely, so it left the file as it was.",
        "Close and reopen Kestrel, then try again. If it keeps happening, save diagnostics from "
        "Settings and report it.",
    ),
    "DAT-008": (
        "Data file could not be checked",
        "Kestrel could not read the details of its data file, so the backup did not copy it.",
        "Check that the computer has free disk space and that Kestrel's data folder is where "
        "Kestrel made it, then try again. If it fails again, save diagnostics from Settings and "
        "report it.",
    ),
}


@pytest.mark.parametrize("code", sorted(APPROVED))
def test_the_new_row_says_exactly_the_approved_words(code):
    entry = error_codes.get(code)
    assert (entry.title, entry.meaning, entry.fix) == APPROVED[code]


def test_the_seven_new_codes_are_exactly_these():
    assert sorted(APPROVED) == [
        "DAT-008", "MDL-008", "MDL-009", "NET-017", "ONL-007", "ONL-008", "ONL-009"]


def test_a_busy_setup_step_shows_one_fixed_sentence_naming_no_action():
    # Two different running actions give the same words: the action's name never reaches a page.
    sentences = set()
    for name in ("verify", "pull-qwen-x"):
        ss.reset_actions()
        release = threading.Event()
        running = ss.start_action(name, lambda act, ev=release: ev.wait(10))
        try:
            with pytest.raises(ss.ActionBusy) as caught:
                ss.start_action("other", lambda act: None)
        finally:
            release.set()
            running.join(10)  # the thread has ended before the next step or the test's end
        sentences.add(str(caught.value))
        assert error_code(caught.value) == "MDL-009"
    assert sentences == {"Another setup step is still running"}
    ss.reset_actions()
