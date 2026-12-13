"""The macOS menu bar's support entries (#302, D-UI-988).

A Mac user looks for support tools in the menu bar, and the only one there was the system
"About Kestrel" window, which shows the version and nothing else. These entries join the
Kestrel (application) menu, between that About and Services, and reach what the app already
has: the diagnostics save (POST /about/diagnostics/save, the same bundle the About page's
Save button writes), the Help page and the About page. No new endpoint, nothing sent anywhere.

macOS only. Off macOS `start_options` returns nothing, so webview.start is called exactly as
before and WinForms or GTK never grow a menu bar (pywebview 6.2.1 adds one to the window on
Windows whenever a menu is passed).

pywebview runs a menu action on a new thread of its own (cocoa.py MenuHandler,
handleMenuAction_), never on the main thread. Each action here hands its work to a daemon
thread at once, so a save that is still running never holds the process open at quit.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog

log = structlog.get_logger()

# OWNER-ONLY DRAFT WORDING: the owner signs these off at the merge card (#302).
SAVE_DIAGNOSTICS = "Save diagnostics file..."
OPEN_HELP = "Open Help"
OPEN_ABOUT = "Open About page"

# pywebview 6.2.1 cocoa.BrowserView._recreate_menus: the items of a Menu with this title are
# added to the application menu, between About and Services; any other title becomes a new
# menu of its own at the right of the bar.
APP_MENU = "__app__"

HELP_PATH = "/help"
ABOUT_PATH = "/about"
SAVE_PATH = "/about/diagnostics/save"
# The bundle is built in a thread on the server; a large log folder has taken seconds, never
# minutes. Past this the save is treated as failed and the About page opens instead.
SAVE_TIMEOUT_S = 120.0

# A file name longer than this cannot exist on macOS (APFS and HFS+ allow 255 UTF-16 units) and
# makes stat() raise ENAMETOOLONG instead of answering "no such file".
NAME_MAX = 255

_save_lock = threading.Lock()  # one save at a time: a second click while one runs does nothing


def start_options(
    macos: bool,
    *,
    ready: Callable[[], bool],
    open_page: Callable[[str], Any],
    save: Callable[[], Any],
) -> dict[str, Any]:
    """The keyword arguments webview.start takes for the menu: {} off macOS."""
    if not macos:
        return {}
    from webview.menu import Menu, MenuAction, MenuSeparator

    def action(fn: Callable[[], Any], name: str) -> Callable[[], None]:
        def run() -> None:
            if not ready():
                # The loading page is up (or a quit has begun): opening a page now would
                # replace it, so the click does nothing.
                log.info("mac_menu_not_ready", action=name)
                return
            threading.Thread(target=fn, name=f"mac-menu-{name}", daemon=True).start()

        run.__name__ = f"mac_menu_{name}"  # pywebview names the registered action after it
        return run

    items: list[Menu | MenuAction | MenuSeparator] = [
        MenuAction(SAVE_DIAGNOSTICS, action(save, "save")),
        MenuAction(OPEN_HELP, action(lambda: open_page(HELP_PATH), "help")),
        MenuAction(OPEN_ABOUT, action(lambda: open_page(ABOUT_PATH), "about")),
    ]
    return {"menu": [Menu(APP_MENU, items)]}


def _post_save(port: int) -> Any:
    """POST to the app's own save route on 127.0.0.1, directly. trust_env=False: httpx would
    otherwise send it through a proxy named in HTTP_PROXY or ALL_PROXY (it does not exempt
    loopback without NO_PROXY), and the request is for this computer only (#302 r1)."""
    import httpx

    with httpx.Client(trust_env=False, timeout=SAVE_TIMEOUT_S) as client:
        return client.post(f"http://127.0.0.1:{port}{SAVE_PATH}")


def _saved_file(response: Any) -> Path | None:
    """The file the save route just wrote, from its response headers: the folder as one of two
    fixed codes and the bare name, which must have the exact shape the route writes. That one
    file, in that one folder, must exist; anything else is no file. A file of the same name in
    the other folder is never taken for it (#302 r1)."""
    from kestrel import paths
    from kestrel.web.pages import about

    folders = {"downloads": paths.downloads_dir, "exports": paths.exports_dir}

    if getattr(response, "status_code", None) != 200:
        return None
    name = response.headers.get(about.SAVED_NAME_HEADER, "")
    if (
        not isinstance(name, str)
        or len(name) > NAME_MAX
        or about._SAVED_NAME.fullmatch(name) is None
    ):
        return None
    folder = folders.get(response.headers.get(about.SAVED_DIR_HEADER, ""))
    if folder is None:
        return None
    target = folder() / name
    return target if target.is_file() else None


def save_diagnostics(
    port: int,
    *,
    reveal: Callable[[Path], bool],
    open_page: Callable[[str], Any],
    post: Callable[[int], Any] = _post_save,
) -> str:
    """Save the diagnostics file through the About page's own route, then show it in Finder,
    selected, so the person sees where it went. When the save or the reveal does not work,
    the About page opens instead, where the same Save button says what happened. Returns a
    fixed outcome word for the log and the tests."""
    if not _save_lock.acquire(blocking=False):
        log.info("mac_menu_save", outcome="busy")
        return "busy"
    try:
        import httpx

        try:
            response = post(port)
        except (httpx.HTTPError, OSError) as exc:  # no answer, a timeout: fall back to About
            log.warning("mac_menu_save_post_failed", error_type=type(exc).__name__)
            response = None
        target = _saved_file(response) if response is not None else None
        if target is not None and reveal(target):
            outcome = "revealed"
        else:
            open_page(ABOUT_PATH)
            outcome = "about"
        log.info("mac_menu_save", outcome=outcome)
        return outcome
    finally:
        _save_lock.release()
