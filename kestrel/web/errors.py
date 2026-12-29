"""Plain-language text for an exception that is about to be shown in a response.

Exception text can carry a file path, a URL or a key, so it is never put in a response. The
caller logs the real exception (structlog, with context) and shows this instead."""

from __future__ import annotations

import errno
import sqlite3
import time
import zipfile
from collections.abc import Iterable

import structlog
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from kestrel import error_codes
from kestrel.docs.stored_pdf import PageKeepsChanging
from kestrel.error_codes import get as get_code
from kestrel.errors import (
    ROBOTS_SENTENCE,
    RobotsDisallowed,
    UserFacingError,
    classify_model_failure,
    is_model_failure,
    plain_os_reason,
)

GENERIC = "an unexpected problem; the details are in the log"
DB_BUSY_MESSAGE = "Kestrel is busy saving something else. Nothing changed; try again in a moment."


def _generic(exc: BaseException) -> str:
    """The safe fallback: Kestrel's own sentence and a pointer to the log, never the type name."""
    return GENERIC


def plain_error(exc: BaseException) -> str:
    """A short, safe reason: a Kestrel-authored message as written (UserFacingError), the OS
    reason without its file name, else a generic sentence. Never the text of any other
    exception."""
    if isinstance(exc, UserFacingError):
        return str(exc)
    if is_model_failure(exc):
        return classify_model_failure(exc)[2]
    if isinstance(exc, OSError):
        return plain_os_reason(exc)
    if isinstance(exc, (zipfile.BadZipFile, zipfile.LargeZipFile)):
        return "the file is not a usable zip archive"
    if isinstance(exc, sqlite3.Error):
        return "the database could not be read"
    return _generic(exc)


# What an OS failure means in Kestrel's own words, by errno. A value, never a piece of the
# exception, so a path or a library message cannot ride along.
_OS_REASONS: dict[int, str] = {
    errno.EACCES: "permission was denied",
    errno.EPERM: "permission was denied",
    errno.ENOENT: "the file was not found",
    errno.ENOSPC: "there is no space left on the disk",
    errno.EROFS: "the disk is read-only",
    errno.EBUSY: "the file is in use by another program",
    errno.EISDIR: "a folder was found where a file was expected",
    errno.ENOTDIR: "a file was found where a folder was expected",
}
OS_DEFAULT = "a file could not be read or written"


def fixed_reason(exc: BaseException) -> str:
    """A reason for a failure that is one of Kestrel's own sentences and nothing else (D-SEC-4).

    Every return value is a string written in this file, picked by the exception's TYPE or errno.
    No text, argument or attribute of the exception is ever copied into the result, so a path,
    a URL or a key in the exception cannot reach a response, and a code scanner can follow that
    from the source to the page. Use it where a response is built straight from a failure and the
    exception is not one of Kestrel's own authored errors; `plain_error` stays for the places that
    must show an authored message. The exception itself goes to the log by the caller."""
    if is_model_failure(exc):
        return classify_model_failure(exc)[2]
    if isinstance(exc, RobotsDisallowed):
        return ROBOTS_SENTENCE
    if isinstance(exc, PageKeepsChanging):  # something was saved during every print
        return DB_BUSY_MESSAGE
    if isinstance(exc, PermissionError):
        return "permission was denied"
    if isinstance(exc, FileNotFoundError):
        return "the file was not found"
    if isinstance(exc, TimeoutError):
        return "it took too long"
    if isinstance(exc, ConnectionError):
        return "the network did not answer"
    if isinstance(exc, OSError):
        return _OS_REASONS.get(exc.errno or 0, OS_DEFAULT)
    if isinstance(exc, (zipfile.BadZipFile, zipfile.LargeZipFile)):
        return "the file is not a usable zip archive"
    if isinstance(exc, (sqlite3.Error, SQLAlchemyError)):
        return "the database could not be read"
    return GENERIC


LINE_SLOT = "{line}"  # in a sentence below: stands for one whole number, a YAML line


def authored_error(exc: BaseException, sentences: Iterable[str], fallback: str) -> str:
    """One of Kestrel's own sentences for an error whose messages are a short, closed list.

    `sentences` is the whole list the raising code can use (module constants next to the `raise`
    lines). The exception's text is only compared with that list to pick the entry to show; the
    result is always an entry of `sentences` or `fallback`, never a copy of the exception's text,
    so a message that is not on the list (a library's, or one built from an OS error) shows the
    fallback instead (D-SEC-4). The caller logs the exception.

    One entry may hold `{line}` once, for a message that names a line of a file ("... is not valid
    YAML (line 12)."). It matches a whole number of up to six digits in that place, and the result
    is the entry with that number written back from its digits: nothing else of the message can
    pass through."""
    text = str(exc)
    for sentence in sentences:
        if LINE_SLOT not in sentence:
            if text == sentence:
                return sentence
            continue
        head, tail = sentence.split(LINE_SLOT, 1)
        if text.startswith(head) and text.endswith(tail):
            digits = text[len(head):len(text) - len(tail)]
            if digits.isascii() and digits.isdigit() and len(digits) <= 6:
                return f"{head}{int(digits)}{tail}"
    return fallback


# The response header that carries an error's code to a page that shows its own sentence (a
# fetch, or htmx's failure toast): kestrel-ui.js reads it and adds the code line under the toast.
CODE_HEADER = "X-Error-Code"


def code_headers(code: str | None) -> dict[str, str]:
    """The header naming `code`, or none: pass the code chosen with the sentence (KF-038)."""
    return {CODE_HEADER: code} if code else {}


_BLOCK_TAGS = frozenset({"div", "p", "li", "dd"})


def code_href(code: str | None) -> str | None:
    """The Help entry a shown code links to (`/help#sta-006`), or None when the code has no entry
    there: the article lists the live codes, so a retired or unknown code stays plain text."""
    if not code or code not in error_codes.CODES:
        return None
    return f"/help#{error_codes.anchor(code)}"


def code_tag(code: str | None, css: str, testid: str, tag: str = "span", link: bool = True):
    """The one markup for a code shown under an error's sentence: "Code MDL-003", a link to its
    Help entry when it has one (same tab, the page's own link style), else a plain `tag`. Class and
    test id stay what the surface already uses. `link=False` is for a code inside another link or
    button, or on a page the reader may not be allowed to open (the access refusal)."""
    from markupsafe import Markup

    if not code:
        return Markup("")
    href = code_href(code) if link else None
    text = f"Code {code}"
    # Markup(literal).format escapes every argument, so no value can add markup.
    if href is None:
        return Markup('<{} class="{}" data-testid="{}">{}</{}>').format(
            tag, css, testid, text, tag)
    # A surface that asked for a block tag keeps owning its line as a link (a plain anchor is
    # inline and would join the last line of the sentence above it).
    kind = "k-code-link k-code-link--block" if tag in _BLOCK_TAGS else "k-code-link"
    return Markup('<a class="{} {}" data-testid="{}" href="{}">{}</a>').format(
        css, kind, testid, href, text)


def code_html(code: str | None, link: bool = True) -> str:
    """The code line shown under an error's sentence in server-built markup, or "" when there is
    none. The same markup as the `ui.err_code` macro (templates/ui/macros.html)."""
    return str(code_tag(code, "k-err-code", "error-code", "span", link))


# ------------------------------------------------------------- coded refusals (#174 batch F)
# A refusal sent as data (the REST API, the extension's API, the MCP server, the LAN key check)
# carries its registry code next to its sentence, chosen in the same statement (KF-038,
# D-ERR-981). The sentence, the status and the headers stay exactly as they were; the answer only
# gains `"code"`. Each one also leaves one structured log line, `coded_refusal`, holding the code
# and the route and nothing from the request (D-ERR-982), at most once a minute per code and
# route, so a device knocking with the wrong key cannot fill the log.
REFUSAL_LOG_EVERY_S = 60.0
_monotonic = time.monotonic  # the module's own clock alias, patched by tests (D-TEST-2)
_last_logged: dict[tuple[str, str], float] = {}


def note_refusal(code: str, route: str) -> None:
    """Log one coded refusal (`error_code`, `route`), rate limited per code and route."""
    now = _monotonic()
    key = (code, route[:200])
    last = _last_logged.get(key)
    if last is not None and now - last < REFUSAL_LOG_EVERY_S:
        return
    _last_logged[key] = now
    structlog.get_logger(__name__).info("coded_refusal", error_code=code, route=key[1])


def coded(body: dict, code: str, route: str) -> dict:
    """`body` with its registered `code` added, the refusal noted. For an answer built as a dict
    (an MCP tool's reply, a JSON body the caller wraps itself)."""
    get_code(code)  # an unregistered code fails loudly (SPEC-INTERFACES 2.7)
    note_refusal(code, route)
    return {**body, "code": code}


def json_error(
    sentence: str, code: str, status: int, *, route: str, key: str = "error",
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """The JSON refusal `{key: sentence, "code": code}` with `status`, exactly the answer the
    route sent before except for the added code."""
    return JSONResponse(
        coded({key: sentence}, code, route), status_code=status, headers=headers
    )


def route_of(request: object) -> str:
    """The matched route's template ("/api/opportunities/{opp_id}"), never the path the request
    used, so a refusal's log line holds no id, query or other request content."""
    scope = getattr(request, "scope", None) or {}
    return str(getattr(scope.get("route"), "path", "") or "")
