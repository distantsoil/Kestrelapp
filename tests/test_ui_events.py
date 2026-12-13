"""D-DIAG-701, D-DIAG-702: local diagnostics events are short codes and numbers, never text.

INVARIANT: no posting text, resume text, name or key reaches kestrel.log or the diagnostics bundle
through any diagnostics event, from the page (POST /api/ui-event) or from server code. A string
field is one of a closed set or the word `other`. Invented text only; no network."""

from __future__ import annotations

import asyncio
import json
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import structlog
from fastapi.testclient import TestClient

from kestrel import logging_setup, paths, ui_events
from kestrel.services import diagnostics
from tests.test_diagnostics_key_leak import _prepare, downloads  # noqa: F401  (the fixture)
from tests.test_mac_menu_302_r1 import no_slow_request  # noqa: F401  (the fixture)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

POSTING = "Senior Quillwright at Zorblax Industries pays 187000 plus a dental plan"
RESUME = "Built the Frobnicator line and cut waste by thirty percent at Zorblax"
NAME = "SyntheticName"
KEY = "sk-or-v1-" + "0123456789abcdef" * 4
PATHLIKE = f"/{NAME}/synthetic-key\n"
LEAKS = (POSTING, RESUME, NAME, KEY, "Zorblax", "Quillwright", "Frobnicator", "synthetic-key",
         "0123456789abcdef")
SYNTHETIC = f"{POSTING}. {RESUME}. {NAME} {KEY}"


@pytest.fixture
def file_log():
    """A real kestrel.log under the isolated data home, removed again afterwards."""
    import logging

    logging_setup._configured = False
    before = list(logging.getLogger().handlers)
    logging_setup.configure_logging()
    yield paths.logs_dir() / "kestrel.log"
    root = logging.getLogger()
    for handler in list(root.handlers):
        if handler not in before:
            handler.close()
            root.removeHandler(handler)
    logging_setup._configured = False


@pytest.fixture
def client():
    from kestrel.web.app import build_app

    ui_events.reset_limiter()
    return TestClient(build_app(worker=False))


def _headers(c, **extra):
    base = str(c.base_url).rstrip("/")
    return {"Origin": base, ui_events.TOKEN_HEADER: ui_events.TOKEN, **extra}


def _post(c, name, fields, headers=None):
    return c.post("/api/ui-event", json={"name": name, "fields": fields},
                  headers=_headers(c) if headers is None else headers)


def _lines(file_log, event):
    return [ln for ln in file_log.read_text(encoding="utf-8").splitlines() if event in ln]


# --- behaviour -------------------------------------------------------------------------------
def test_an_allowed_page_event_logs_closed_values_and_a_route_template(client, file_log) -> None:
    r = _post(client, "htmx_error", {"kind": "response", "path": "/scan/start?x=1", "status": 500})
    assert r.status_code == 204
    line = _lines(file_log, "diag_htmx_error")[0]
    assert '"status": 500' in line and '"path": "/scan/start"' in line
    r = _post(client, "htmx_error", {"kind": "send", "path": f"/nothing/{NAME}", "status": 0})
    assert '"path": "other"' in _lines(file_log, "diag_htmx_error")[-1]


def test_a_dialog_in_the_list_is_kept_and_any_other_is_other(client, file_log) -> None:
    _post(client, "dialog_opened", {"dialog": "run-now-dialog"})
    _post(client, "dialog_closed", {"dialog": NAME, "reason": SYNTHETIC})
    out = _lines(file_log, "diag_dialog")
    assert '"dialog": "run-now-dialog"' in out[0]
    assert '"dialog": "other"' in out[1] and '"reason": "other"' in out[1]


def test_unknown_names_and_fields_and_wrong_types_are_400(client, file_log) -> None:
    for name, fields in (
        ("run_accepted", {"route": "scan_start"}),  # server-side only
        ("made_up", {}),
        ("viewport", {"width": 800, "name": "x"}),  # the field called name: was a 500
        ("viewport", {"width": "wide"}),
        ("viewport", {"width": True}),
        ("htmx_error", {"status": 5, "unknown": 1}),
    ):
        r = _post(client, name, fields)
        assert r.status_code == 400 and r.json() == {"error": "bad_event"}, (name, fields)
    assert client.post("/api/ui-event", content=b"{not json", headers=_headers(client)
                       ).status_code == 400
    assert client.post("/api/ui-event", json={"name": "viewport", "fields": {}, "extra": 1},
                       headers=_headers(client)).status_code == 400
    assert "diag_viewport" not in file_log.read_text(encoding="utf-8")


@pytest.mark.usefixtures("no_slow_request")
def test_bad_tokens_get_a_fixed_code_and_at_most_one_line_a_minute(client, file_log) -> None:
    base = str(client.base_url).rstrip("/")
    tokens = ["", "wrong", "é" * 40, "\u4e2d" * 30, "x" * 20_000, ui_events.TOKEN + "é"]
    codes = set()
    for i in range(500):
        tok = tokens[i % len(tokens)]
        try:
            r = client.post("/api/ui-event", json={"name": "viewport", "fields": {"width": 1}},
                            headers={"Origin": base, ui_events.TOKEN_HEADER: tok})
        except UnicodeEncodeError:
            continue  # a header the client itself cannot send
        codes.add((r.status_code, r.text))
    assert codes == {(403, '{"error":"refused"}')}
    text = file_log.read_text(encoding="utf-8")
    assert text.count("WARNING") <= 2 and "diag_event_failed" not in text
    assert "diag_viewport" not in text
    ui_events._window["start"] -= ui_events.RATE_WINDOW_S + 1
    ui_events.record("viewport", width=1)  # the minute turns over: one count line
    rejected = _lines(file_log, "diag_rejected")
    assert len(rejected) == 1 and '"rejected":' in rejected[0]
    for tok in tokens[1:4]:
        assert tok not in file_log.read_text(encoding="utf-8")


def test_a_name_inside_the_schema_path_is_other_and_the_note_enforces_it(file_log) -> None:
    from kestrel.web.pages import documents

    async def run() -> None:
        ui_events.reset_limiter()
        line = documents._ImportLog("propose")
        ui_events.note_import(field_path=f"roles.{NAME}.bullets", model=NAME, tier=KEY)
        assert line._notes["field_path"] == "other"
        line.done("error", "schema_failed", {})

    asyncio.run(run())
    row = _lines(file_log, "diag_import_stage")[0]
    assert '"field_path": "other"' in row and _leaks_in(row) == []


def test_the_leak_test_fails_when_the_schema_path_passes_through(file_log, monkeypatch) -> None:
    monkeypatch.setattr(ui_events, "_field_path", lambda value: value)
    ui_events.reset_limiter()
    ui_events.record("import_stage", field_path=f"roles.{NAME}.bullets")
    assert _leaks_in(file_log.read_text(encoding="utf-8")) != []


def test_a_failure_prints_nothing_of_the_request(client, file_log, capsys, monkeypatch) -> None:
    def boom(*_a, **_k):
        raise RuntimeError(SYNTHETIC)

    monkeypatch.setattr(ui_events, "sanitize", boom)
    r = _post(client, "viewport", {"width": 800})
    assert r.status_code == 400 and r.json() == {"error": "bad_event"}
    seen = capsys.readouterr()
    log_text = file_log.read_text(encoding="utf-8")
    for leak in LEAKS:
        assert leak not in seen.out + seen.err + log_text + r.text
    assert "RuntimeError" not in log_text  # no per-request line for any rejection path


def test_the_body_is_capped_while_it_streams(client, file_log) -> None:
    big = {"name": "viewport", "fields": {"width": 1, "pad": "9" * 5000}}
    assert client.post("/api/ui-event", json=big, headers=_headers(client)).status_code == 413

    def chunks():
        for _ in range(8):
            yield b"{" + b" " * 400

    r = client.post("/api/ui-event", content=chunks(), headers=_headers(client))
    assert r.status_code == 413


def test_another_port_a_missing_token_and_another_computer_are_refused(client, file_log) -> None:
    from kestrel.web.app import build_app

    base = str(client.base_url).rstrip("/")
    other_port = {**_headers(client), "Origin": base + ":9999"}
    assert _post(client, "viewport", {"width": 800}, headers=other_port).status_code == 403
    no_origin = {ui_events.TOKEN_HEADER: ui_events.TOKEN}
    assert _post(client, "viewport", {"width": 800}, headers=no_origin).status_code == 403
    no_token = {"Origin": base}
    assert _post(client, "viewport", {"width": 800}, headers=no_token).status_code == 403
    wrong = {"Origin": base, ui_events.TOKEN_HEADER: "wrong"}
    assert _post(client, "viewport", {"width": 800}, headers=wrong).status_code == 403
    remote = TestClient(build_app(worker=False), client=("203.0.113.9", 4000))
    assert _post(remote, "viewport", {"width": 800}, headers=_headers(remote)
                 ).status_code in (401, 403, 404)
    assert "diag_viewport" not in file_log.read_text(encoding="utf-8")


def test_one_limit_covers_the_page_and_the_server_and_a_drop_is_counted_once(
    client, file_log
) -> None:
    for _ in range(ui_events.RATE_EVENTS - 1):
        ui_events.record("viewport", width=800)
    assert _post(client, "viewport", {"width": 1}).status_code == 204  # the last one in
    assert _post(client, "viewport", {"width": 2}).status_code == 429
    ui_events.record("viewport", width=3)  # a server hook is limited too
    assert len(_lines(file_log, "diag_viewport")) == ui_events.RATE_EVENTS
    assert _lines(file_log, "diag_dropped") == []
    ui_events._window["start"] -= ui_events.RATE_WINDOW_S + 1  # the minute turns over
    ui_events.record("viewport", width=4)
    dropped = _lines(file_log, "diag_dropped")
    assert len(dropped) == 1 and '"dropped": 2' in dropped[0]


def test_every_tier_the_app_uses_is_logged_by_name_not_as_other(file_log) -> None:
    from kestrel.llm import profiles

    assert set(profiles.TIERS) <= ui_events.TIERS
    for tier in profiles.TIERS:
        ui_events.reset_limiter()
        ui_events.record("import_stage", tier=tier)
        assert f'"tier": "{tier}"' in _lines(file_log, "diag_import_stage")[-1]


def test_every_enumerated_list_matches_the_app_it_describes() -> None:
    from kestrel.web import routes_control
    from kestrel.web.pages import sources

    shown = set(routes_control._SCAN_OUTCOME_ENTRIES) | set(sources.RUN_OUTCOMES)
    assert shown - {"started", "ok"} <= ui_events.RUN_REFUSALS | {"started", "ok"}, (
        shown - ui_events.RUN_REFUSALS
    )
    templates = Path(paths.web_templates_dir())
    found = set()
    for path in templates.rglob("*.html"):
        for tag in re.findall(r"<dialog[^>]*>", path.read_text(encoding="utf-8")):
            found.update(re.findall(r'data-testid="([a-z0-9-]+)"', tag))
    assert found <= ui_events.DIALOGS, found - ui_events.DIALOGS


# --- the leak test ---------------------------------------------------------------------------
def _page_fields(name):
    table = ui_events.EVENTS[name]
    out = {}
    for key, kind in table.items():
        if isinstance(kind, tuple) and kind[0] == "int":
            out[key] = 7
        else:
            out[key] = f"/{NAME}/{KEY}\n{POSTING}" if kind == "path" else f"{NAME} {KEY} {POSTING}"
    return out


def _push_every_page_event(c) -> None:
    for name in sorted(ui_events.PAGE_EVENTS):
        ui_events.reset_limiter()
        r = _post(c, name, _page_fields(name))
        assert r.status_code == 204, (name, r.status_code, r.text)


def _push_every_server_event() -> None:
    every = {k for table in ui_events.EVENTS.values() for k in table}
    for name in ui_events.EVENTS:
        ui_events.reset_limiter()
        ui_events.record(name, **{k: SYNTHETIC for k in every})
        ui_events.record(name, **{k: f"{NAME} {KEY} {k}" for k in every})
        ui_events.record(name, **{k: PATHLIKE for k in every})


def _scan_hook_paths(c, monkeypatch) -> None:
    """The three paths of POST /scan/start that log: accepted, refused by the run choice, and
    refused as not local. Text in every field the form could read."""
    from kestrel.web import routes_control
    from kestrel.web.auth import LocalOnlyRefused

    form = {"model_choice": "usual", "model": SYNTHETIC, "online_approval": SYNTHETIC,
            "confirmed": SYNTHETIC, "next": SYNTHETIC, "note": KEY}
    ui_events.reset_limiter()
    c.post("/scan/start", data=form, headers={"HX-Request": "true"})
    ui_events.reset_limiter()
    c.post("/scan/start", data={**form, "model_choice": "pick"}, headers={"HX-Request": "true"})

    def not_local(_request, *_a):
        raise LocalOnlyRefused("no")

    monkeypatch.setattr(routes_control, "refuse_unless_local", not_local)
    ui_events.reset_limiter()
    c.post("/scan/start", data={**form, "model_choice": "other"}, headers={"HX-Request": "true"})


def _import_and_setup_lines() -> None:
    from kestrel.web.pages import documents, setup

    ui_events.reset_limiter()
    proposal = SimpleNamespace(
        value=None, error=SYNTHETIC, model=SYNTHETIC, tier=SYNTHETIC, error_path=SYNTHETIC,
        prompt_tokens=SYNTHETIC, completion_tokens=SYNTHETIC,
    )
    line = documents._ImportLog("propose")
    ui_events.note_import(model=KEY, tier=NAME, field_path=f"roles.{NAME}", prompt_tokens=KEY)
    line.done("error", "schema_failed", {"markdown": RESUME, "filename": f"{NAME}.pdf"}, proposal)
    step = SimpleNamespace(key=SYNTHETIC, status="now", detail=SYNTHETIC)
    setup._last_step.update(key=None, polls=0)
    setup._log_setup_step(SimpleNamespace(steps=[step]))


def _leaks_in(text: str) -> list[str]:
    return [leak for leak in LEAKS if leak in text]


def _run_everything(c, monkeypatch) -> None:
    _push_every_page_event(c)
    _push_every_server_event()
    _scan_hook_paths(c, monkeypatch)
    _import_and_setup_lines()


def test_no_text_name_or_key_reaches_the_log_or_the_bundle_through_any_event(
    client, file_log, downloads, monkeypatch  # noqa: F811
) -> None:
    asyncio.run(_prepare())
    _run_everything(client, monkeypatch)
    logged = file_log.read_text(encoding="utf-8")
    for event in ("diag_viewport", "diag_import_stage", "diag_setup_step", "diag_run_requested",
                  "diag_run_accepted", "diag_run_refused", "diag_js_error", "diag_htmx_error"):
        assert event in logged, event  # something was logged on every path
    assert _leaks_in(logged) == []

    with structlog.testing.capture_logs() as captured:
        r = client.post("/about/diagnostics/save")
    assert r.status_code == 200 and "Saved to" in r.text, r.text[:300]
    archive = sorted(Path(paths.downloads_dir()).glob("kestrel-diagnostics-*.zip"))[-1]
    with zipfile.ZipFile(archive) as z:
        bundled = "".join(z.read(n).decode("utf-8", errors="replace") for n in z.namelist())
    assert "diag_viewport" in bundled
    assert _leaks_in(bundled) == []
    assert _leaks_in(json.dumps(captured, default=str)) == []


def test_the_leak_test_fails_when_an_enumerated_field_becomes_a_free_string(
    client, file_log, monkeypatch
) -> None:
    real = ui_events.clean_value

    def free_string(kind, value, app=None):
        if isinstance(kind, tuple) and kind[0] == "enum" and isinstance(value, str):
            return value  # the mutation: the closed set is gone
        return real(kind, value, app)

    monkeypatch.setattr(ui_events, "clean_value", free_string)
    _push_every_page_event(client)
    _push_every_server_event()
    assert _leaks_in(file_log.read_text(encoding="utf-8")) != []


def test_the_leak_test_fails_when_a_path_or_a_message_passes_through(
    client, file_log, monkeypatch
) -> None:
    monkeypatch.setattr(ui_events, "route_template", lambda path, app: path)
    monkeypatch.setitem(ui_events.EVENTS["js_error"], "error", ("raw",))
    real = ui_events.clean_value
    monkeypatch.setattr(
        ui_events, "clean_value",
        lambda kind, value, app=None: value if kind == ("raw",) else real(kind, value, app),
    )
    ui_events.reset_limiter()
    _post(client, "htmx_error", {"kind": "send", "path": f"/{NAME}/{KEY}", "status": 1})
    ui_events.reset_limiter()
    _post(client, "js_error", {"error": f"boom {POSTING}", "file": "x.js", "line": 1})
    assert _leaks_in(file_log.read_text(encoding="utf-8")) != []


def test_a_note_from_a_task_the_request_started_reaches_the_import_line(file_log) -> None:
    from kestrel.web.pages import documents

    async def run() -> None:
        ui_events.reset_limiter()
        line = documents._ImportLog("propose")

        async def inner() -> None:
            ui_events.note_import(
                model="qwen-test", tier="tier2", field_path="roles.2.bullets", prompt_tokens=900,
                completion_tokens=40,
            )

        await asyncio.create_task(inner())
        line.done("error", "schema_failed", {})

    asyncio.run(run())
    row = _lines(file_log, "diag_import_stage")[0]
    for needle in ('"field_path": "roles.2.bullets"', '"prompt_tokens": 900',
                   '"completion_tokens": 40', '"tier": "tier2"', '"model": "other"'):
        assert needle in row, needle  # a model outside the catalog is `other`


def test_the_bundle_readme_lists_the_new_events() -> None:
    readme = diagnostics.readme_text()
    assert "diag_" in readme and "other" in readme
