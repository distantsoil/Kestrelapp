"""The import panel is shown in the click, not by a later timer (D-IMPORT-7).

The live browser file is not run while a ship is in progress. These tests read the
product script and the browser test. A timer around the insert fails the product read.
"""

from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_DELAYS = ("setTimeout", "setInterval", "requestAnimationFrame", "queueMicrotask")


def _brace_body(source: str, marker: str) -> str:
    start = source.index(marker)
    brace = source.index("{", start)
    depth = 0
    for index, ch in enumerate(source[brace:], brace):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[brace : index + 1]
    raise AssertionError(marker)


def test_the_click_turn_checks_visibility_not_dom_presence():
    """A node that merely exists can stay hidden until a timer. The click reads visibility."""
    text = (_ROOT / "tests" / "test_import_progress_browser.py").read_text(encoding="utf-8")
    start = text.index("def test_the_online_path_shows_the_processing_panel_in_the_click")
    rest = text[start:]
    nxt = rest.find("\ndef ", 1)
    body = rest if nxt < 0 else rest[:nxt]
    assert "getClientRects" in body
    assert "visibility" in body
    assert "!!document.querySelector" not in body


def test_a_timer_inserted_panel_is_not_the_click():
    """kestrel-ui.js inserts the panel from htmx:beforeRequest, before the handler returns.

    A timer around that call, or around the insert, is not the click.
    """
    source = (_ROOT / "kestrel/web/static/js/kestrel-ui.js").read_text(encoding="utf-8")
    listener = _brace_body(source, "addEventListener('htmx:beforeRequest'")
    call = listener.index("importProgress(area)")
    for word in _DELAYS:
        assert word not in listener[:call]
    progress = _brace_body(source, "function importProgress")
    panel = _brace_body(source, "function importPanel")
    called = progress.index("importPanel(area")
    inserted = panel.index("insertBefore")
    for word in _DELAYS:
        assert word not in progress[:called]
        assert word not in panel[:inserted]
    assert "box.hidden" not in progress
    assert "import-working" in progress
    assert progress.index("import-working") < progress.index("setInterval")
