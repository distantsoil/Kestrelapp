"""A start that ends on an error nobody planned for shows the startup problem card with its
reason, never the loading page forever (D-ERR-39602). The reported case is a settings.yml that
does not load. No window, no network, no model; the data folder is the test's own."""

from __future__ import annotations

import traceback

import pytest
from pydantic import BaseModel, ValidationError
from structlog.testing import capture_logs

from kestrel import paths, startup_health
from kestrel.desktop import shell as sh
from tests.test_mcp_switch import _not_live  # noqa: F401 - autouse fixture, reused
from tests.test_startup_retry import (  # noqa: F401 - autouse fixtures, reused
    _clean_shell,
    _clean_startup_state,
    _off_the_ladder,
    _Rec,
)


@pytest.fixture
def rec(monkeypatch):
    out = _Rec()
    monkeypatch.setattr(sh, "_Splash", lambda win: out)
    monkeypatch.setattr(sh, "_write_marker", lambda **k: out.said.append(("marker", k)))
    return out


@pytest.fixture
def settings_file():
    """The person's own settings.yml, removed again whatever the test wrote into it."""
    path = paths.config_dir() / "settings.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    before = path.read_bytes() if path.exists() else None
    try:
        yield path
    finally:
        if before is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(before)


@pytest.mark.parametrize(("text", "cause"), [
    ("concurrency: [unclosed\n", "line "),  # a typing mistake: not valid YAML
    ("concurrency:\n  tier1: 400\n", "concurrency.tier1"),  # a value outside its limits
])
def test_a_settings_file_that_does_not_load_shows_the_card_and_names_the_file(
    rec, settings_file, text, cause
):
    settings_file.write_text(text, encoding="utf-8")

    sh._boot_steps(busy=False)

    assert len(rec.failed) == 1, rec.said
    reason, details, code = rec.failed[0]
    assert "settings.yml" in reason
    assert str(settings_file) in details and cause in details
    assert code == "health_never_up" and rec.error_codes == ["STA-006"]
    assert sh._boot_failed and not sh._started
    assert sh.server is None and sh.server_thread is None
    assert ("marker", {"failed": True}) in rec.said  # a relaunch defers to this window's card
    # Starting with optional features off reads the same file, so this never leads to that offer.
    assert startup_health.failed_starts() == 0


def test_the_card_for_a_settings_file_is_shown_again_on_every_try(rec, settings_file):
    settings_file.write_text("concurrency:\n  tier1: 400\n", encoding="utf-8")
    for _ in range(4):
        sh._boot_steps(busy=False)
    assert len(rec.failed) == 4
    assert {code for _r, _d, code in rec.failed} == {"health_never_up"}


def test_any_other_error_in_the_start_shows_the_card_too(rec, monkeypatch):
    def boom(splash, stop=None):
        startup_health.begin_start()
        raise RuntimeError("an invented failure")

    monkeypatch.setattr(sh, "_start_backend", boom)

    sh._boot_steps(busy=False)

    assert len(rec.failed) == 1
    reason, details, code = rec.failed[0]
    assert "settings.yml" not in reason and "RuntimeError" in details
    assert "an invented failure" not in reason + details  # the text of an error stays in the log
    assert code == "health_never_up" and rec.error_codes == ["STA-006"]
    assert sh._boot_failed and ("marker", {"failed": True}) in rec.said
    assert startup_health.failed_starts() == 1  # this one may be an optional feature: it counts


def test_an_error_after_the_server_is_up_stops_the_server_and_shows_the_card(rec, monkeypatch):
    stopped: list[bool] = []
    monkeypatch.setattr(sh, "_start_backend", lambda splash, stop=None: 1)
    monkeypatch.setattr(sh, "_stop_server", lambda: stopped.append(True))

    def boom() -> None:
        raise RuntimeError("an invented failure")

    monkeypatch.setattr(sh, "start_tray", boom)
    monkeypatch.setattr(sh, "IS_MACOS", False)

    sh._boot_steps(busy=False)

    assert len(rec.failed) == 1 and stopped == [True]
    assert not sh._started


def test_a_planned_startup_error_keeps_its_own_reason_and_code(rec, monkeypatch):
    """What must not change: a step that names its own problem is shown as before."""
    def refuse(splash, stop=None):
        raise sh.StartupError("no_port", "An invented reason.", "Invented details.")

    monkeypatch.setattr(sh, "_start_backend", refuse)

    sh._boot_steps(busy=False)

    assert rec.failed == [("An invented reason.", "Invented details.", "no_port")]
    assert rec.error_codes == ["STA-005"]


def test_with_no_window_an_unexpected_error_ends_the_start_and_frees_the_lock(monkeypatch):
    aborted: list[tuple[str, str]] = []

    def boom(splash, stop=None):
        raise RuntimeError("an invented failure")

    monkeypatch.setattr(sh, "_configure_logging", lambda: None)
    monkeypatch.setattr(sh, "acquire_single_instance", lambda: True)
    monkeypatch.setattr(sh, "_write_marker", lambda **k: None)
    monkeypatch.setattr(sh, "set_app_identity", lambda: None)
    monkeypatch.setattr(sh, "_import_webview", lambda: None)
    monkeypatch.setattr(sh, "_start_backend", boom)
    monkeypatch.setattr(
        sh, "abort_start", lambda reason, code="": aborted.append((reason, code)) or 1)

    assert sh.run_desktop() == 1
    assert aborted == [("health_never_up", "STA-006")]


_VALUE = "an-invented-private-value"


def _refused_value() -> ValidationError:
    class Invented(BaseModel):
        seats: int

    with pytest.raises(ValidationError) as caught:
        Invented(seats=_VALUE)
    return caught.value


def test_a_refused_value_from_outside_settings_yml_stays_out_of_the_log(rec, monkeypatch):
    """The log names the field and the kind of error, never what the person typed."""
    error = _refused_value()

    def boom(splash, stop=None):
        raise error

    monkeypatch.setattr(sh, "_start_backend", boom)
    with capture_logs() as logs:
        sh._boot_steps(busy=False)

    assert len(rec.failed) == 1 and _VALUE not in repr(rec.failed)
    assert _VALUE not in repr(logs)
    entry = next(e for e in logs if e["event"] == "startup_unplanned_error")
    assert entry["error_type"] == "ValidationError"
    assert entry["fields"] == ["seats"] and entry["kinds"] == ["int_parsing"]


def test_a_refused_value_in_the_setup_check_stays_out_of_the_log(monkeypatch):
    error = _refused_value()

    def boom(quick=True):
        raise error

    monkeypatch.setattr("kestrel.doctor.run_doctor", boom)
    with capture_logs() as logs:
        sh.run_preflight()

    assert _VALUE not in repr(logs)
    entry = next(e for e in logs if e["event"] == "preflight_error")
    assert entry["fields"] == ["seats"] and entry["error_type"] == "ValidationError"


def test_any_other_error_still_logs_its_text(rec, monkeypatch):
    """What must not change: an error that is not a refused value keeps its text in the log."""
    def boom(splash, stop=None):
        raise RuntimeError("an invented failure")

    monkeypatch.setattr(sh, "_start_backend", boom)
    with capture_logs() as logs:
        sh._boot_steps(busy=False)

    entry = next(e for e in logs if e["event"] == "startup_unplanned_error")
    assert entry["error"] == "an invented failure" and entry["error_type"] == "RuntimeError"


def _because_of_a_refused_value() -> Exception:
    try:
        raise RuntimeError("could not start") from _refused_value()
    except RuntimeError as exc:
        return exc


def _while_handling_a_refused_value() -> Exception:
    try:
        try:
            raise _refused_value()
        except ValidationError:
            raise KeyError("server")  # noqa: B904 - the chain by context is the case
    except KeyError as exc:
        return exc


def _everything_logged(logs: list) -> str:
    text = repr(logs)
    for entry in logs:
        if isinstance(entry.get("exc_info"), BaseException):
            text += "".join(traceback.format_exception(entry["exc_info"]))
    return text


@pytest.mark.parametrize("make", [_because_of_a_refused_value, _while_handling_a_refused_value])
def test_a_refused_value_behind_another_error_stays_out_of_the_log(rec, monkeypatch, make):
    """The traceback of an error prints the errors behind it, and with them the value."""
    error = make()

    def boom(splash, stop=None):
        raise error

    monkeypatch.setattr(sh, "_start_backend", boom)
    with capture_logs() as logs:
        sh._boot_steps(busy=False)

    assert _VALUE not in _everything_logged(logs) and _VALUE not in repr(rec.failed)
    entry = next(e for e in logs if e["event"] == "startup_unplanned_error")
    assert entry["error_type"] == type(error).__name__
    assert entry["behind_it"] == "ValidationError" and entry["fields"] == ["seats"]
    assert "error" not in entry and "exc_info" not in entry


def test_a_settings_file_that_is_not_valid_yaml_is_logged_by_type_only(rec, settings_file):
    settings_file.write_text(f"concurrency: [{_VALUE}\n", encoding="utf-8")
    with capture_logs() as logs:
        sh._boot_steps(busy=False)

    assert _VALUE not in _everything_logged(logs) and _VALUE not in repr(rec.failed)
    entry = next(e for e in logs if e["event"] == "startup_settings_unreadable")
    assert sorted(entry) == ["error_type", "event", "fields", "kinds", "log_level"]
    assert entry["fields"] == [] and entry["error_type"].endswith("Error")
