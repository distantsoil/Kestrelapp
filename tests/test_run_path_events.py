"""Item 125: every Run now entry point leaves requested, accepted or refused, codes only.

INVARIANT: a run-path line carries a route name, a mode, the usual/other choice, a refusal code
and what it waited on; never a model tag, a person's text or a server sentence. The Runs page
form and POST /api/run/now are the same path and must log the same codes.
"""

from __future__ import annotations

import structlog

from kestrel import ui_events
from tests.test_run_mode import _app_db, _fresh_app, _rows


def _diag(logs, event):
    return [e for e in logs if e.get("event") == f"diag_{event}"]


def _seed_hosted() -> None:
    from kestrel.db.models import Setting

    async def seed(s):
        for key, value in _rows().items():
            s.add(Setting(key=key, value=value))

    _app_db(seed)


def test_api_run_now_logs_the_request_the_applied_mode_and_the_wait(monkeypatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    client = _fresh_app()
    ui_events.reset_limiter()
    with structlog.testing.capture_logs() as logs:
        assert client.post("/api/run/now").status_code == 200
    requested = _diag(logs, "run_requested")
    accepted = _diag(logs, "run_accepted")
    assert requested and requested[-1]["route"] == "run_now"
    assert requested[-1]["mode"] == "local" and requested[-1]["choice"] == "usual"
    assert accepted and accepted[-1]["route"] == "run_now"
    assert accepted[-1]["mode"] == "local" and accepted[-1]["waits_on"] == "worker"
    assert accepted[-1]["queued"] == 1
    assert _diag(logs, "run_refused") == []


def test_a_hosted_request_without_the_tick_is_refused_as_not_confirmed(monkeypatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    client = _fresh_app()
    _seed_hosted()
    ui_events.reset_limiter()
    with structlog.testing.capture_logs() as logs:
        assert client.post("/api/run/now?mode=hosted").status_code == 400
    refused = _diag(logs, "run_refused")
    assert refused and refused[-1]["route"] == "run_now"
    assert refused[-1]["reason"] == "not_confirmed" and refused[-1]["mode"] == "hosted"


def test_an_unknown_mode_has_its_own_code_and_an_unapplied_mode_field(monkeypatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    client = _fresh_app()
    ui_events.reset_limiter()
    with structlog.testing.capture_logs() as logs:
        assert client.post("/api/run/now?mode=cloud").status_code == 400
    refused = _diag(logs, "run_refused")
    assert refused and refused[-1]["reason"] == "bad_mode"
    assert "mode" not in refused[-1]  # a mode the app never applies is not named


def test_a_mode_other_than_the_stored_one_from_a_remote_caller_is_local_only(monkeypatch) -> None:
    from kestrel.web import routes_control
    from kestrel.web.auth import LocalOnlyRefused

    def not_local(*_a, **_k):
        raise LocalOnlyRefused("no")

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(routes_control, "refuse_unless_local", not_local)
    client = _fresh_app()
    ui_events.reset_limiter()
    with structlog.testing.capture_logs() as logs:
        assert client.post("/api/run/now?mode=hosted").status_code == 403
    refused = _diag(logs, "run_refused")
    assert refused and refused[-1]["reason"] == "local_only"


def test_the_runs_page_form_logs_the_same_codes(monkeypatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    client = _fresh_app()
    ui_events.reset_limiter()
    with structlog.testing.capture_logs() as logs:
        assert client.post("/runs/now", data={"mode": "local"}).status_code == 200
    accepted = _diag(logs, "run_accepted")
    assert accepted and accepted[-1]["route"] == "run_now"
    assert accepted[-1]["mode"] == "local" and accepted[-1]["waits_on"] == "worker"

    _seed_hosted()
    ui_events.reset_limiter()
    with structlog.testing.capture_logs() as logs:
        assert client.post("/runs/now", data={"mode": "hosted"}).status_code == 400
    refused = _diag(logs, "run_refused")
    assert refused and refused[-1]["reason"] == "not_confirmed"
    assert refused[-1]["mode"] == "hosted"
