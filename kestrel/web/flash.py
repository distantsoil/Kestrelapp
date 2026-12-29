"""One-line notices carried by a redirect as `?msg=<code>` (WP-08, #21).

The query string is attacker-controllable (a crafted LAN link), so the page never prints it. The
code is looked up here and the authored sentence is shown; an unknown code shows nothing.

A notice that reports a failure with an error code (#174) carries that code in its own entry, so
the sentence and the code are one decision (KF-038); the page shows it under the sentence."""

from __future__ import annotations

from typing import NamedTuple
from urllib.parse import quote

from fastapi.responses import RedirectResponse

from kestrel.error_codes import lookup


class Notice(NamedTuple):
    """A notice's sentence and, for a failure that has one, its error code."""

    text: str
    code: str | None = None


FLASH: dict[str, str | Notice] = {
    "reset_confirm_needed": "Nothing was cleared: type RESET in the box to confirm.",
    "reset_stopped": (
        "The reset stopped part way. Your backup is in the Kestrel-backups folder beside your "
        "data folder."
    ),
    "reset_not_run": "The reset could not run. Nothing was deleted. Try again in a minute.",
    # The codes of the errors these report (kestrel.services.reset ResetBusy, ResetBackupFailed
    # and SetupUnfinished); tests/test_error_code_surfaces.py holds them equal.
    "reset_busy": Notice(
        "Kestrel is busy with a run, a restore or another reset. Nothing was deleted. Try "
        "again in a minute.",
        "DAT-003",
    ),
    "reset_backup_failed": Notice(
        "The backup before the reset failed, so nothing was deleted.", "DAT-004"),
    # The reset cleared the data, then a setup step (or the onboarding restart) failed: #163 A5,
    # design F9, F11, F12. The code is kestrel.services.reset SetupUnfinished's.
    "reset_unfinished": Notice(
        "Your data was cleared, but Kestrel could not finish setting up again. Restart Kestrel. "
        "Your backup is in the Kestrel-backups folder beside your data folder.",
        "DAT-011",
    ),
    "reset_unfinished_files": Notice(
        "Kestrel cleared the database, but some files or setup steps could not be finished. "
        "Restart Kestrel. Your backup is in the Kestrel-backups folder beside your data folder.",
        "DAT-011",
    ),
    "reset_files_in_use": (
        "Kestrel was reset, but some files were in use and stayed. Close them and they can be "
        "deleted by hand."
    ),
    # A clear that was stopped, finished by this start (kestrel.services.unfinished).
    "reset_finished": "Clearing your data was interrupted. Kestrel has now finished it.",
    "mode_local": "Kestrel runs on local models. Steps 2 to 5 apply.",
    "mode_both": (
        "Local models for daily runs, an online set ready to switch to. Steps 2 to 7 apply."
    ),
    "mode_hosted": "Kestrel runs on online models.",
    "mode_hosted_pending": (
        "Online models will apply once step 6 is complete under Settings > This computer."
    ),
    "profile_recorded": "Hardware profile recorded.",
    "description_saved": (
        "Description saved. Kestrel will check it against your rules and score it."
    ),
    "description_hidden": "Unhide it first, then paste the description.",
    "description_short": "That is too short to score. Paste the whole posting.",
    "description_long": "That is too long to paste. Keep it under 50,000 characters.",
    "description_has": "This role already has its description.",
    "description_gone": "That role is gone.",
}


# The sentence of every notice, by its key.
FLASH_MESSAGES: dict[str, str] = {
    k: v.text if isinstance(v, Notice) else v for k, v in FLASH.items()
}

_KNOWN_CODES: dict[str, str] = {k: k for k in FLASH_MESSAGES}


def flash_text(code: str | None) -> str | None:
    """The authored sentence for a known code, else None (unknown codes are ignored silently)."""
    return FLASH_MESSAGES.get(code or "")


def flash_code(key: str | None) -> str | None:
    """The error code a known notice reports, from its own entry, when it is registered; else
    None (an unknown key, or a notice that is not a coded failure)."""
    entry = FLASH.get(key or "")
    code = entry.code if isinstance(entry, Notice) else None
    return code if code is not None and lookup(code) is not None else None


def flash_redirect(path: str, code: str, anchor: str = "") -> RedirectResponse:
    """A 303 to `path` carrying only a KNOWN code (an unknown one is dropped, so form input never
    rides into the URL); `anchor` is the fragment without its '#'."""
    # The URL carries the allowlist's own copy of the code, never the caller's string, so nothing
    # derived from form input reaches the redirect (CodeQL on #14).
    known = _KNOWN_CODES.get(code)
    query = f"?msg={quote(known)}" if known else ""
    return RedirectResponse(f"{path}{query}{'#' + anchor if anchor else ''}", status_code=303)
