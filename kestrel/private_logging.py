"""Keep custom service addresses and credentials out of stdlib and app logs."""

from __future__ import annotations

import logging
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import httpx

_active: ContextVar[tuple[str, ...]] = ContextVar("private_connection", default=())
_installed = False
# Every saved address and key this process has used. A service removed or moved while a request
# is under way is still in that request's log line, so its old values stay private (D-UI-37606).
_used: set[str] = set()


def _values() -> set[str]:
    from kestrel.config import _dotenv_state

    saved: dict[str, str] = _dotenv_state["secrets"]  # type: ignore[assignment]
    # Every own service (issue 321): the first and each named one, address and key alike.
    _used.update(v for k, v in saved.items() if v and k.startswith("OTHER_SERVICE_")
                 and k.endswith(("URL_SECRET", "API_KEY")))
    values = _used | set(_active.get())
    for value in tuple(values):
        if value.lower().startswith(("https://", "http://")):
            values.update(_spellings(value))
    return values - {""}


@lru_cache(maxsize=64)
def _spellings(value: str) -> tuple[str, ...]:
    """The host, and the address and host in the one form requests are sent in: the store may
    hold an older spelling (a capital, a port, a letter outside ASCII)."""
    try:
        sent = httpx.URL(value)
        return (urlsplit(value).hostname or "", sent.host, sent.raw_host.decode("ascii"),
                str(sent).rstrip("/"))
    except (ValueError, httpx.InvalidURL):
        return ()  # A damaged private entry is still redacted in full.


def redact(text: str) -> str:
    for value in sorted(_values(), key=len, reverse=True):
        text = text.replace(value, "[private service]")
    return text


def install() -> None:
    """Redact before any handler (including third-party HTTP and exception logging). Asked each
    time settings with a service are built, so what they use is known before it can be removed."""
    global _installed
    _values()
    if _installed:
        return
    previous = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        record.msg, record.args = redact(record.getMessage()), ()
        if record.exc_info:
            record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)))
            record.exc_info = None
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return record

    logging.setLogRecordFactory(factory)
    _installed = True


@contextmanager
def private_values(*values: str) -> Iterator[None]:
    """Protect unsaved credentials during the operator's connection test too."""
    install()
    token = _active.set((*_active.get(), *values))
    try:
        yield
    finally:
        _active.reset(token)
