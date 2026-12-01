"""About this install (#204 part 2, D-INST-33 to D-INST-36): the install ID, where it came from,
and its history on this computer, reached from About.

The page shows the short ID with Copy, what the ID is (H13, H14), and the history: the ID made, a
restore (as the backup gives it, H6 to H10), a backup made (the file name only, Q2) and a new ID
(H12). Show details holds the full value and the New install ID button (Q1, H15), which asks first
(H16) and posts to /about/install/new-id.

The invariant: the ID and its history never leave this computer unless the person copies them. A
browser on another device gets the page with "Shown on this computer only." and neither the ID nor
any history row (the rows name other IDs too); the New install ID post is local only. Nothing here
makes a request."""

from __future__ import annotations

import sqlite3
from typing import Any

import structlog
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy.exc import SQLAlchemyError

from kestrel.date_display import format_display
from kestrel.services import install_history, install_id
from kestrel.services.backup import counted
from kestrel.web.auth import LOCAL_ONLY, request_is_local
from kestrel.web.deps import sessionmaker, templates
from kestrel.web.install_id_view import AWAY

log = structlog.get_logger()
router = APIRouter()

PATH = "/about/install"
NEW_ID_PATH = "/about/install/new-id"
# The value the New install ID form carries: a post without it changes nothing (a stray or
# generic post never replaces the ID).
CONFIRM = "new"

UNKNOWN_DATE = "an unknown date"
UNKNOWN_VERSION = "an unknown version"
# H10: shown beside the history when it has a restore row.
FROM_BACKUP = "Details of a restored backup are shown as the backup gives them."
# H17: the toast after a new ID; kept in the page, which shows it once the post succeeds.
NEW_ID_MADE = "New install ID made."
NOT_CONFIRMED = "Nothing was changed. Use New install ID on About this install."


def _day(stamp: str | None) -> str:
    """The day in the person's date format (D-UI-109), or "an unknown date"."""
    return (format_display(stamp, "region", local=True) if stamp else "") or UNKNOWN_DATE


def _version(value: str | None) -> str:
    return value or UNKNOWN_VERSION


def entry(row: dict[str, Any]) -> dict[str, str]:
    """One history row as the page says it: `line`, and `sub` for a restore's counts (H9)."""
    kind = row["kind"]
    when = _day(row["at"])
    sub = ""
    if kind == install_history.MADE:
        line = f"Install ID made on {when} by Kestrel {_version(row.get('version'))}."
    elif kind == install_history.BACKUP:
        line = f"Backup made on {when}: {row['file_name']}."
    elif kind == install_history.NEW_ID:
        line = f"New install ID made on {when}. The previous one was {row['other_short']}."
    else:
        if row["source"] == "other":
            line = (f"Restored on {when} from {row['other_short']}, a backup made on "
                    f"{_day(row.get('backup_at'))} by Kestrel "
                    f"{_version(row.get('backup_version'))}.")
        elif row["source"] == "this":
            line = f"Restored on {when} from a backup of this install."
        else:
            line = f"Restored on {when} from a backup with no install ID."
        n, m = row.get("settings_count"), row.get("documents_count")
        if n is not None and m is not None:
            sub = (f"Restored: your data, {counted(n, 'settings file', 'settings files')} and "
                   f"{counted(m, 'document', 'documents')}.")
    return {"kind": kind, "line": line, "sub": sub}


async def _state(request: Request) -> dict[str, Any]:
    """The page's context: on this computer the ID, the Made on line and the history (newest
    first); on another device AWAY and nothing else."""
    if not request_is_local(request):
        return {"install_id": AWAY, "made": "", "history": [], "restored": False}
    try:
        async with sessionmaker()() as s:
            rec = await install_id.ensure(s)
            stored = await install_history.rows(s)
            await s.commit()
    except (SQLAlchemyError, sqlite3.Error, OSError) as exc:
        log.warning("install_history_read_failed", error_type=type(exc).__name__)
        return {"install_id": None, "made": "", "history": [], "restored": False}
    shown = install_history.with_made(stored, rec)
    made = next((r for r in shown if r["kind"] == install_history.MADE), None)
    view = install_id.view(rec)
    return {
        "install_id": view if view["full"] else None,
        "made": (f"Made on {_day(made['at'])} by Kestrel {_version(made.get('version'))}."
                 if made else ""),
        "history": [entry(r) for r in reversed(shown)],
        "restored": any(r["kind"] == install_history.RESTORED for r in shown),
    }


def _ctx(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "title": "About this install", "from_backup": FROM_BACKUP,
            "new_id_path": NEW_ID_PATH, "confirm": CONFIRM, "new_id_made": NEW_ID_MADE}


@router.get(PATH, response_class=HTMLResponse)
async def page(request: Request):
    return templates().TemplateResponse(request, "about_install.html",
                                        _ctx(await _state(request)))


@router.post(NEW_ID_PATH, response_class=HTMLResponse, dependencies=[LOCAL_ONLY])
async def new_id(request: Request, confirm: str = Form("")) -> Response:
    """New install ID (H15), after the confirm (H16): a fresh random ID, and a history row that
    names the old one (H12). Answers the page's body for the page to swap in."""
    if confirm != CONFIRM:
        return PlainTextResponse(NOT_CONFIRMED, status_code=400)
    async with sessionmaker()() as s:
        old, _new = await install_id.renew(s)
        await install_history.note_new_id(s, old, install_id.short_form(old["id"]))
        await s.commit()
    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(PATH, status_code=303)
    return templates().TemplateResponse(request, "partials/about_install_body.html",
                                        _ctx(await _state(request)))
