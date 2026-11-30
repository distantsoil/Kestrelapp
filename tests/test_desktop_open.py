"""The desktop shell's side of Open in Kestrel (owner, item 74, D-EXT-996).

The extension asks the running app to show one of Kestrel's pages. The shell shows its window
(on macOS also unhiding the app, as show_window does) and navigates that window in place. The
window path registers the handler; the browser fallback registers none, so a request there opens
nothing (never a tab).

pywebview's Window.load_url waits for the window's shown event and then hands the load to the
GUI thread itself (pywebview 6.2.1: window.py _api_call; platforms/cocoa.py BrowserView.load_url
AppHelper.callAfter; winforms.py Invoke; gtk.py glib.idle_add). So the shell calls load_url
directly from the caller's worker thread; queueing it onto the macOS main thread instead would
make that thread wait on its own event.

No real window, AppKit or network here: every toolkit piece is a recording stand-in.
"""

from __future__ import annotations

import threading

import pytest

from kestrel.desktop import shell
from kestrel.web import desktop_bridge


class _Window:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object, str]] = []

    def show(self) -> None:
        self.calls.append(("show", None, threading.current_thread().name))

    def restore(self) -> None:
        self.calls.append(("restore", None, threading.current_thread().name))

    def load_url(self, url: str) -> None:
        self.calls.append(("load_url", url, threading.current_thread().name))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(shell, "window", None)
    monkeypatch.setattr(shell, "_hidden", True)
    monkeypatch.setattr(shell, "_port", 8770)
    desktop_bridge.set_open_handler(None)
    yield
    desktop_bridge.set_open_handler(None)


def _in_worker(fn, *args):
    out: dict[str, object] = {}

    def run() -> None:
        out["value"] = fn(*args)

    t = threading.Thread(target=run, name="open-worker")
    t.start()
    t.join(timeout=30)
    assert not t.is_alive()
    return out.get("value")


def test_open_shows_the_window_then_navigates_it_in_place(monkeypatch):
    win = _Window()
    monkeypatch.setattr(shell, "window", win)
    monkeypatch.setattr(shell, "IS_MACOS", False)
    assert _in_worker(shell.open_in_window, "/opportunities/7") is True
    names = [c[0] for c in win.calls]
    assert "show" in names and "load_url" in names
    assert names.index("show") < names.index("load_url")  # seen first, then moved
    loads = [c for c in win.calls if c[0] == "load_url"]
    assert [c[1] for c in loads] == ["http://127.0.0.1:8770/opportunities/7"]
    assert shell._hidden is False


def test_load_url_runs_on_the_callers_thread_not_queued_to_the_main_thread(monkeypatch):
    """On macOS the unhide goes to the main thread (AppKit), but load_url is pywebview's to
    dispatch: it is called on the worker thread that asked."""
    win = _Window()
    queued: list[object] = []
    monkeypatch.setattr(shell, "window", win)
    monkeypatch.setattr(shell, "IS_MACOS", True)
    monkeypatch.setattr(shell, "_unhide_app", lambda: queued.append("unhide"))
    monkeypatch.setattr(shell, "_activate_app", lambda: queued.append("activate"))
    assert _in_worker(shell.open_in_window, "/opportunities") is True
    # the macOS app unhide ran, as show_window does, and the activation after the load
    assert queued == ["unhide", "activate"]
    loads = [c for c in win.calls if c[0] == "load_url"]
    assert loads == [("load_url", "http://127.0.0.1:8770/opportunities", "open-worker")]


def test_no_window_opens_nothing(monkeypatch):
    monkeypatch.setattr(shell, "IS_MACOS", False)
    assert shell.open_in_window("/opportunities") is False


@pytest.mark.parametrize("bad", ["//example.test/", "/\\example.test", "http://example.test/",
                                 "", "/a\nb"])
def test_the_shell_refuses_a_path_that_is_not_kestrels(monkeypatch, bad):
    win = _Window()
    monkeypatch.setattr(shell, "window", win)
    monkeypatch.setattr(shell, "IS_MACOS", False)
    assert shell.open_in_window(bad) is False
    assert win.calls == []


def test_the_window_path_registers_the_handler(monkeypatch):
    """A successful boot registers open_in_window beside the focus handler."""
    from kestrel.desktop import shell as sh

    class _Splash:
        def __init__(self, _win) -> None:
            pass

        def ready(self) -> None:
            pass

        def say(self, *a, **k) -> None:
            pass

    monkeypatch.setattr(sh, "_quitting", False)
    monkeypatch.setattr(sh, "_cancelling", False)
    monkeypatch.setattr(sh, "_started", False)
    monkeypatch.setattr(sh, "_splash_server", None)
    monkeypatch.setattr(sh, "_Splash", _Splash)
    monkeypatch.setattr(sh, "_start_backend", lambda splash, stop=None: 8770)
    monkeypatch.setattr(sh, "start_tray", lambda *a, **k: False)
    monkeypatch.setattr(sh, "IS_MACOS", False)
    assert desktop_bridge.can_open_in_window() is False
    sh._boot_steps(busy=False)
    assert desktop_bridge.can_open_in_window() is True
    win = _Window()
    monkeypatch.setattr(sh, "window", win)
    assert desktop_bridge.request_open("/help") is True
    assert ("load_url", "http://127.0.0.1:8770/help") in [(c[0], c[1]) for c in win.calls]


def test_the_browser_fallback_registers_no_open_handler(monkeypatch):
    """With no window there is nothing to show: the request answers opened false and the popup
    says so. It must never open a tab instead (owner: "Always open in the app; never a tab")."""
    seen: dict[str, object] = {}
    opened: list[str] = []

    def _quit() -> None:
        seen["can_open"] = desktop_bridge.can_open_in_window()

    monkeypatch.setattr(shell.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(shell, "start_tray", lambda *a, **k: False)
    monkeypatch.setattr(shell, "_tray_owns_loop", False)
    monkeypatch.setattr(shell, "_quitting", False)
    monkeypatch.setattr(shell, "server_thread", None)
    monkeypatch.setattr(shell, "do_quit", _quit)
    monkeypatch.setattr(shell, "_finish_quit", lambda: 0)
    shell._run_in_browser("http://127.0.0.1:8770")
    assert seen == {"can_open": False}
    assert desktop_bridge.request_open("/opportunities") is False
    assert opened == ["http://127.0.0.1:8770"]  # only the launch's own open


class _FakeAppKit:
    """The AppKit surface open_in_window uses, recording each call in order."""

    NSApplicationActivateIgnoringOtherApps = 2

    def __init__(self, log: list) -> None:
        self.log = log
        outer = self

        class _App:
            def isHidden(self) -> bool:
                return False

            def unhide_(self, _sender) -> None:
                outer.log.append("unhide")

            def activateIgnoringOtherApps_(self, flag) -> None:
                outer.log.append(("activateIgnoringOtherApps", flag))

        class _Running:
            def activateWithOptions_(self, options) -> None:
                outer.log.append(("activateWithOptions", options))

        self.NSApplication = type("NSApplication", (), {
            "sharedApplication": staticmethod(lambda: _App())})
        self.NSRunningApplication = type("NSRunningApplication", (), {
            "currentApplication": staticmethod(lambda: _Running())})


def test_on_macos_open_activates_the_app_after_the_load(monkeypatch):
    """Mac mini check (item 74): the first open after launch loaded the page but left the
    browser in front. On macOS open_in_window activates Kestrel, on the main thread (AppKit),
    after the load is handed to pywebview."""
    import sys

    log: list = []
    win = _Window()
    win.load_url = lambda url: log.append(("load_url", url))  # type: ignore[method-assign]
    monkeypatch.setitem(sys.modules, "AppKit", _FakeAppKit(log))
    monkeypatch.setattr(shell, "window", win)
    monkeypatch.setattr(shell, "IS_MACOS", True)
    queued: list = []
    monkeypatch.setattr(shell, "_on_tray_thread", lambda fn: queued.append(fn))
    assert _in_worker(shell.open_in_window, "/opportunities/3") is True
    assert ("load_url", "http://127.0.0.1:8770/opportunities/3") in log
    for fn in queued:  # what the main run loop would run, in order
        fn()
    activations = [e for e in log if isinstance(e, tuple) and e[0].startswith("activate")]
    assert activations == [("activateIgnoringOtherApps", True), ("activateWithOptions", 2)]
    assert log.index(activations[0]) > log.index(("load_url",
                                                  "http://127.0.0.1:8770/opportunities/3"))


def test_off_macos_open_never_touches_appkit(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def guard(name, *a, **k):
        if name.split(".")[0] in ("AppKit", "PyObjCTools", "Foundation"):
            raise AssertionError(f"{name} imported off macOS")
        return real_import(name, *a, **k)

    win = _Window()
    monkeypatch.setattr(shell, "window", win)
    monkeypatch.setattr(shell, "IS_MACOS", False)
    monkeypatch.setattr(builtins, "__import__", guard)
    assert shell.open_in_window("/help") is True
