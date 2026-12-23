"""#174 batch F (D-ERR-980 to D-ERR-984): every refusal Kestrel sends as data carries its registry
code next to its sentence. The sentence, the status and the headers are exactly as before; a JSON
answer only gains "code", a plain-text answer only gains the X-Error-Code header. Each coded
refusal leaves one rate-limited log line with the code and the route only, and the diagnostics
summary counts the codes seen recently from structured fields only. All text is invented."""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from kestrel.web import auth
from kestrel.web import errors as web_errors

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_key_and_log_limit():
    web_errors._last_logged.clear()
    yield
    auth.reset_cache()
    web_errors._last_logged.clear()


@pytest.fixture
def db():
    from kestrel.db import migrate
    from kestrel.db.engine import forget_engine

    migrate.run_migrations()
    yield
    forget_engine()


def _client(peer: str = "127.0.0.1") -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(
        build_app(worker=False),
        base_url="http://127.0.0.1",
        raise_server_exceptions=False,
        client=(peer, 12345),
    )


# --------------------------------------------------------------------------- the REST API
@pytest.mark.parametrize(
    ("method", "path", "kwargs", "status", "body"),
    [
        (
            "post",
            "/api/opportunities/ingest",
            {"content": b"not json"},
            400,
            {"error": "invalid JSON body", "code": "NET-005"},
        ),
        (
            "post",
            "/api/opportunities/ingest",
            {"json": {"url": 5}},
            400,
            {"error": "a field has the wrong type", "code": "NET-005"},
        ),
        (
            "post",
            "/api/opportunities/ingest",
            {"json": {}},
            400,
            {"error": "provide a url or text", "code": "NET-007"},
        ),
        (
            "post",
            "/api/opportunities/ingest",
            {
                "json": {"url": "https://www.linkedin.com/jobs/view/123"},
                "headers": {"X-Kestrel-Key": "any"},
            },
            422,
            {"error": "linkedin", "code": "NET-010"},
        ),
        (
            "post",
            "/api/opportunities/lookup",
            {"content": b"{"},
            400,
            {"error": "invalid JSON body", "code": "NET-005"},
        ),
        ("get", "/api/opportunities/987654", {}, 404, {"error": "not found", "code": "NET-008"}),
        (
            "get",
            "/api/pursuits?limit=many",
            {},
            400,
            {"error": "limit must be a whole number", "code": "NET-006"},
        ),
        (
            "post",
            "/api/opportunities/987654/override",
            {"content": b"{", "headers": {"content-type": "application/json"}},
            400,
            {"error": "invalid JSON body", "code": "NET-005"},
        ),
        (
            "post",
            "/api/opportunities/987654/override",
            {"json": [1]},
            400,
            {"error": "body must be an object", "code": "NET-005"},
        ),
        (
            "post",
            "/api/opportunities/987654/override",
            {"json": {"fit": "superb"}},
            422,
            {"error": "not a fit word: superb", "code": "NET-006"},
        ),
        (
            "post",
            "/api/opportunities/987654/override",
            {"json": {"mode": "override"}},
            400,
            {"error": "override requires a reason", "code": "NET-006"},
        ),
        (
            "post",
            "/api/opportunities/987654/override",
            {"json": {"reason": "too far"}},
            404,
            {"error": "not found", "code": "NET-008"},
        ),
        (
            "get",
            "/api/opportunities/100000000000000000000",
            {},
            404,
            {"detail": "not found", "code": "NET-008"},
        ),
    ],
)
def test_each_rest_refusal_keeps_its_answer_and_gains_its_code(
    db, method, path, kwargs, status, body
):
    with _client() as c:
        r = getattr(c, method)(path, **kwargs)
    assert r.status_code == status
    assert r.json() == body


def test_an_unknown_verdict_keeps_its_sentence_and_gains_its_code(db):
    with _client() as c:
        r = c.post(
            "/api/opportunities/987654/override", json={"operator_verdict": "maybe", "reason": "x"}
        )
    assert r.status_code == 422
    assert r.json()["code"] == "NET-006"
    assert r.json()["error"].startswith("operator_verdict must be one of ")


# ------------------------------------------------------------------ access refusals
def test_a_lan_device_with_no_key_yet_gets_net_002_and_the_same_detail(db):
    auth.set_cached_key(None)
    with _client("192.168.1.50") as c:
        r = c.get("/opportunities")
    assert r.status_code == 401
    assert r.json() == {
        "detail": "Kestrel requires the LAN shared secret: no shared secret has been generated "
        "yet; open Kestrel on the host machine and generate one under Settings > LAN",
        "code": "NET-002",
    }


def test_a_lan_device_with_a_wrong_key_gets_net_003_and_the_same_detail(db):
    auth.set_cached_key("right-key")
    with _client("192.168.1.50") as c:
        r = c.get("/opportunities", headers={"X-Kestrel-Key": "wrong"})
    assert r.status_code == 401
    assert r.json() == {
        "detail": "Kestrel requires the LAN shared secret: present it as the X-Kestrel-Key "
        "header, or open /auth?key=... once",
        "code": "NET-003",
    }


def test_the_auth_page_shows_net_003_under_its_sentence(db):
    auth.set_cached_key("right-key")
    with _client() as c:
        r = c.get("/auth?key=wrong")
    assert r.status_code == 401
    assert r.text == (
        "<h1>Kestrel</h1><p>That key is not valid for this instance.</p>"
        '<p><span class="k-err-code" data-testid="error-code">Code NET-003</span></p>'
    )


def test_a_local_only_refusal_keeps_its_plain_text_and_carries_net_001_in_the_header(db):
    auth.set_cached_key("right-key")
    with _client("192.168.1.50") as c:
        r = c.post("/api/quit", headers={"X-Kestrel-Key": "right-key"})
    assert r.status_code == 403
    assert r.text == "Only this computer can change this."
    assert r.headers["X-Error-Code"] == "NET-001"
    assert r.headers["Cache-Control"] == "no-store"


def test_another_website_is_refused_with_net_004(db):
    with _client() as c:
        r = c.post("/api/quit", headers={"Origin": "https://elsewhere.example"})
        g = c.get("/renders/new", headers={"Sec-Fetch-Site": "cross-site"})
    assert (r.status_code, r.json()) == (
        403,
        {"detail": "cross-origin request refused", "code": "NET-004"},
    )
    assert (g.status_code, g.json()) == (
        403,
        {"detail": "cross-site request refused", "code": "NET-004"},
    )


def test_an_extension_origin_without_a_usable_key_gets_net_002_or_net_003(db):
    origin = {"Origin": "chrome-extension://abcdefghijklmnop"}
    auth.set_cached_key(None)
    with _client() as c:
        none_yet = c.post("/api/opportunities/ingest", json={"text": "x"}, headers=origin)
    auth.set_cached_key("right-key")
    with _client() as c:
        wrong = c.post(
            "/api/opportunities/ingest",
            json={"text": "x"},
            headers={**origin, "X-Kestrel-Key": "wrong"},
        )
    assert none_yet.status_code == wrong.status_code == 403
    assert none_yet.json()["code"] == "NET-002"
    assert none_yet.json()["detail"].startswith("extension request refused: Kestrel has no")
    assert wrong.json()["code"] == "NET-003"
    assert wrong.json()["detail"].startswith("extension request refused: the X-Kestrel-Key")


# --------------------------------------------------------------------- the extension's API
def test_the_extension_api_keeps_its_word_and_message_and_gains_the_code(db):
    auth.set_cached_key(None)
    with _client() as c:
        not_set_up = c.get("/api/extension/config")
    auth.set_cached_key("right-key")
    with _client() as c:
        wrong = c.get("/api/extension/config", headers={"X-Kestrel-Key": "wrong"})
        key = {"X-Kestrel-Key": "right-key"}
        missing = c.get("/api/extension/roles/987654/summary", headers=key)
        switch = c.put("/api/extension/features", json={"toolbar_count": None}, headers=key)
        not_json = c.put("/api/extension/features", content=b"{", headers=key)
    assert not_set_up.status_code == 403
    assert not_set_up.json() == {
        "error": "not_set_up",
        "message": "Kestrel has no connection key yet. In Kestrel: Settings, Browser extension, "
        "Copy key.",
        "code": "NET-002",
    }
    assert wrong.json() == {
        "error": "wrong_key",
        "message": "Kestrel didn't accept that key. Copy it again from Settings, Browser "
        "extension.",
        "code": "NET-003",
    }
    assert missing.status_code == 404 and missing.json()["code"] == "NET-008"
    assert switch.json() == {
        "error": "bad_request",
        "message": "Each switch is true or false.",
        "code": "NET-006",
    }
    assert not_json.json() == {
        "error": "bad_request",
        "message": "The request was not JSON.",
        "code": "NET-005",
    }


def test_every_extension_word_maps_to_a_registered_code_and_refused_has_none():
    from kestrel import error_codes
    from kestrel.web.pages import extension_api

    for word, code in extension_api.WORD_CODES.items():
        assert error_codes.get(code).area == "NET", word
    assert "refused" not in extension_api.WORD_CODES


# ------------------------------------------------------------------------- the MCP server
def test_mcp_tool_refusals_carry_their_codes_and_an_organization_has_one_too(db):
    from fastmcp import Client

    from kestrel.mcp.server import build_mcp

    async def run() -> dict:
        async with Client(build_mcp()) as c:
            return {
                "opp": (await c.call_tool("get_opportunity", {"opportunity_id": 987654})).data,
                "ingest": (await c.call_tool("ingest_opportunity", {})).data,
                "scan": (await c.call_tool("trigger_scan", {"source_name": "Nowhere"})).data,
                "eval": (await c.call_tool("trigger_evaluation", {"opportunity_id": 987654})).data,
                "status": (
                    await c.call_tool(
                        "set_pursuit_status", {"pursuit_id": 987654, "status": "applied"}
                    )
                ).data,
                "note": (await c.call_tool("add_note", {"pursuit_id": 987654, "note": "x"})).data,
                "org": (await c.call_tool("get_org", {"org_id": 987654})).data,
            }

    got = asyncio.run(run())
    assert got["opp"] == {"error": "not found", "code": "MCP-001"}
    assert got["ingest"] == {"error": "provide a url or text", "code": "MCP-003"}
    assert got["scan"] == {"error": "no source named 'Nowhere'", "code": "MCP-004"}
    assert got["eval"] == got["status"] == got["note"] == {"error": "not found", "code": "MCP-001"}
    assert got["org"] == {"error": "not found", "code": "MCP-001"}
    from kestrel import error_codes

    assert error_codes.get("MCP-001").meaning == (
        "An MCP tool asked for a role, application or organization that is not in Kestrel."
    )


def test_the_mcp_key_check_codes_both_of_its_refusals():
    from starlette.testclient import TestClient as StarletteClient

    from kestrel.mcp.server import sse_app

    def post(headers=None):
        with StarletteClient(
            sse_app(bind_all=True),
            base_url="http://127.0.0.1",
            client=("192.168.1.50", 40000),
            raise_server_exceptions=False,
        ) as c:
            return c.post(
                "/messages/?session_id=abc", json={"jsonrpc": "2.0"}, headers=headers or {}
            )

    auth.set_cached_key(None)
    none_yet = post()
    auth.set_cached_key("mcp-secret")
    wrong = post({"X-Kestrel-Key": "wrong"})
    assert none_yet.status_code == wrong.status_code == 401
    assert none_yet.json()["code"] == "MCP-007"
    assert "no shared secret has been generated" in none_yet.json()["detail"]
    assert wrong.json()["code"] == "MCP-008"
    assert wrong.json()["detail"].endswith("present it as the X-Kestrel-Key header")


# ---------------------------------------------------------------------------- the updater
@pytest.mark.parametrize("name", ["update_check_result.html", "about_update_result.html"])
def test_the_unreachable_update_answer_shows_upd_001_and_no_other_answer_does(name):
    from kestrel.web.deps import templates

    tpl = templates().env.get_template(f"partials/{name}")
    ctx = {
        "version": "9.9.9",
        "current": "1.0.0",
        "last_checked": "now",
        "download": {"url": "https://example.test", "label": "Download"},
    }
    down = tpl.render(outcome="unreachable", **ctx)
    assert "reach kestrelapp.co. Kestrel will try again later." in down
    assert ('<a class="k-err-code k-code-link" data-testid="error-code" href="/help#upd-001">'
            "Code UPD-001</a>") in down
    for outcome in ("available", "current"):
        assert "UPD-001" not in tpl.render(outcome=outcome, **ctx)


# ------------------------------------------------------------- the refusal log line (D-ERR-982)
def test_a_coded_refusal_logs_its_code_and_route_only_once_a_minute(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(web_errors, "_monotonic", lambda: clock[0])
    with capture_logs() as logs:
        web_errors.note_refusal("NET-003", "LAN key check")
        clock[0] += web_errors.REFUSAL_LOG_EVERY_S - 1
        web_errors.note_refusal("NET-003", "LAN key check")
        web_errors.note_refusal("NET-005", "LAN key check")
        clock[0] += 2
        web_errors.note_refusal("NET-003", "LAN key check")
    lines = [e for e in logs if e["event"] == "coded_refusal"]
    assert [(e["error_code"], e["route"]) for e in lines] == [
        ("NET-003", "LAN key check"),
        ("NET-005", "LAN key check"),
        ("NET-003", "LAN key check"),
    ]
    assert all(set(e) == {"event", "log_level", "error_code", "route"} for e in lines)


def test_a_route_is_the_template_never_the_path_with_its_id(db):
    with capture_logs() as logs, _client() as c:
        c.get("/api/opportunities/987654")
    (line,) = [e for e in logs if e["event"] == "coded_refusal"]
    assert line["route"] == "/api/opportunities/{opp_id}"


def test_an_unregistered_code_fails_loudly():
    with pytest.raises(KeyError):
        web_errors.json_error("x", "NET-999", 400, route="r")


# -------------------------------------------------------------- codes_seen (D-ERR-982, KF-077)
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _line(when: datetime, **fields) -> str:
    record = {"timestamp": when.isoformat(), "level": "info", **fields}
    return f"2026-11-20 12:00:00,000 INFO MainThread {json.dumps(record)}"


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE task (last_error TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE scrape_run (counts TEXT, started_at TEXT)")
    return conn


def test_codes_seen_counts_registered_codes_from_structured_fields_only():
    from kestrel.services.diagnostics import codes_seen

    recent, old = NOW - timedelta(days=1), NOW - timedelta(days=30)
    secret = "sk-invented-secret-value-123"
    log = "\n".join(
        [
            _line(recent, event="coded_refusal", error_code="NET-003", route="LAN key check"),
            _line(
                recent - timedelta(hours=1), event="coded_refusal", error_code="NET-003", key=secret
            ),
            _line(recent, event="x", error_code="NET-999"),  # not registered
            _line(recent, event="said NET-005 in words only"),  # free text is never read
            _line(old, event="coded_refusal", error_code="NET-008"),  # outside the window
            "2026-11-20 12:00:00,000 WARNING MainThread plain text MDL-003 {not json",
        ]
    ).encode()
    conn = _conn()
    conn.execute(
        "INSERT INTO task VALUES (?, ?)",
        ("The model stopped.\n[code] MDL-003\n[detail] boom", recent.isoformat()),
    )
    conn.execute(
        "INSERT INTO task VALUES (?, ?)",
        ("A sentence.\n[detail] [code] MDL-004", recent.isoformat()),
    )  # detail only
    conn.execute(
        "INSERT INTO scrape_run VALUES (?, ?)",
        (json.dumps({"error_code": "SRC-002"}), recent.isoformat()),
    )
    got = codes_seen(conn, [("kestrel.log", log)], now=NOW)
    assert got["window_days"] == 14
    assert [(c["code"], c["count"]) for c in got["codes"]] == [
        ("NET-003", 2),
        ("MDL-003", 1),
        ("SRC-002", 1),
    ]
    assert got["codes"][0]["last_seen"] == recent.isoformat(timespec="seconds")
    assert secret not in json.dumps(got)


def test_codes_seen_lists_at_most_the_cap_most_frequent_first(monkeypatch):
    from kestrel.services import diagnostics

    monkeypatch.setattr(diagnostics, "CODES_SEEN_MAX", 2)
    recent = NOW - timedelta(hours=2)
    log = "\n".join(
        [_line(recent, error_code="NET-005")] * 3
        + [_line(recent, error_code="NET-006")] * 2
        + [_line(recent, error_code="NET-007")]
    ).encode()
    got = diagnostics.codes_seen(None, [("kestrel.log", log)], now=NOW)
    assert [(c["code"], c["count"]) for c in got["codes"]] == [("NET-005", 3), ("NET-006", 2)]


def test_the_summary_carries_codes_seen():
    from kestrel.config import get_settings
    from kestrel.services import diagnostics

    out = diagnostics.summary(get_settings(), lambda text: text)
    assert set(out["codes_seen"]) == {"window_days", "codes"}


# ----------------------------------------------------------------------------- the sweep
SWEPT = [
    "kestrel/web/routes_api.py",
    "kestrel/web/app.py",
    "kestrel/web/auth.py",
    "kestrel/mcp/server.py",
    "kestrel/web/pages/extension_api.py",
]
# A dict with an "error" or "detail" key outside coded(...): each with its reason.
UNCODED = {
    (
        "kestrel/web/pages/extension_api.py",
        "_error",
    ): "builds the body it then passes through coded() with the word's code",
}


def _uncoded_dicts(rel: str) -> set[tuple[str, str]]:
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    found: set[tuple[str, str]] = set()

    def walk(node: ast.AST, func: str, inside_coded: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            inside_coded = inside_coded or name == "coded"
        if (
            isinstance(node, ast.Dict)
            and not inside_coded
            and any(
                isinstance(k, ast.Constant) and k.value in ("error", "detail") for k in node.keys
            )
        ):
            found.add((rel, func))
        for child in ast.iter_child_nodes(node):
            walk(child, func, inside_coded)

    walk(tree, "", False)
    return found


def test_no_refusal_in_the_swept_files_leaves_out_its_code():
    found = set().union(*(_uncoded_dicts(rel) for rel in SWEPT))
    assert found == set(UNCODED)


# ------------------------------------------------- round 1 review: the code follows the cause
def test_the_auth_page_with_no_key_yet_shows_net_002_under_the_same_sentence(db):
    auth.set_cached_key(None)
    with capture_logs() as logs, _client() as c:
        r = c.get("/auth?key=an-old-invented-key")
    assert r.status_code == 401
    assert r.text == (
        "<h1>Kestrel</h1><p>That key is not valid for this instance.</p>"
        '<p><span class="k-err-code" data-testid="error-code">Code NET-002</span></p>'
    )
    assert [e["error_code"] for e in logs if e["event"] == "coded_refusal"] == ["NET-002"]


def _seed_extension_role(**fields) -> int:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel import paths
    from kestrel.db.engine import make_async_engine
    from kestrel.db.models import Opportunity
    from kestrel.web.fit import EMPTY_POSTING_STAGE_REASON

    row = dict(
        track="employment", opp_type="job_posting", title="Invented Route Planner",
        org_name="Invented Harbor Works", url="https://jobs.example.test/role/1",
        stage="t1_pass", stage_reason=EMPTY_POSTING_STAGE_REASON,
        first_seen_at="2026-03-04T10:00:00.000000+00:00",
    )
    row.update(fields)

    async def go():
        eng = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(eng, expire_on_commit=False)() as s:
                opp = Opportunity(**row)
                s.add(opp)
                await s.commit()
                return opp.id
        finally:
            await eng.dispose()

    return asyncio.run(go())


_INVENTED_POSTING = " ".join(
    ["Plan delivery routes for an invented harbor and keep the shared schedules current."] * 8
)


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        # Already filled in: the sentence's own cause.
        ({"stage": "t2_done", "stage_reason": None, "description_md": "An invented body."},
         "NET-011"),
        # No description, but archived: the role cannot take one as it stands (NET-015).
        ({"archived_at": "2026-03-05T00:00:00Z"}, "NET-015"),
    ],
)
def test_a_role_not_waiting_is_coded_by_why_it_is_not_waiting(db, fields, code):
    auth.set_cached_key("right-key")
    opp_id = _seed_extension_role(**fields)
    with _client() as c:
        r = c.post(
            f"/api/extension/roles/{opp_id}/description",
            json={"text": _INVENTED_POSTING, "dry_run": False},
            headers={"X-Kestrel-Key": "right-key"},
        )
    assert r.status_code == 409
    assert r.json() == {
        "error": "has_description",
        "message": "That role already has a description, so nothing was changed.",
        "code": code,
    }


def test_an_extension_body_missing_a_required_value_is_net_006_and_an_unknown_field_net_005(db):
    auth.set_cached_key("right-key")
    key = {"X-Kestrel-Key": "right-key"}
    with _client() as c:
        missing = c.post("/api/extension/open", json={}, headers=key)
        extra = c.post("/api/extension/open", json={"path": "/", "other": 1}, headers=key)
    sentence = "The request had a field Kestrel doesn't take."
    assert (missing.status_code, missing.json()) == (
        400,
        {"error": "bad_request", "message": sentence, "code": "NET-006"},
    )
    assert (extra.status_code, extra.json()) == (
        400,
        {"error": "bad_request", "message": sentence, "code": "NET-005"},
    )


def _feed_failure(kind: str):
    import httpx

    def handler(request):
        if kind == "offline":
            raise httpx.ConnectError("invented offline", request=request)
        if kind == "status":
            return httpx.Response(404)
        if kind == "schema":
            return httpx.Response(200, json={"schema": "an-invented-schema"})
        return httpx.Response(200, content=b"{not json")

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    ("kind", "event"),
    [
        ("offline", "update_feed_failed"),
        ("status", "update_feed_status"),
        ("schema", "update_feed_schema"),
        ("invalid", "update_feed_invalid"),
    ],
)
def test_every_update_check_that_shows_couldnt_reach_logs_upd_001(kind, event):
    from kestrel.services import updater

    with capture_logs() as logs:
        feed, _etag, not_modified = asyncio.run(
            updater.fetch_feed("https://updates.example.test/feed.json", None,
                               transport=_feed_failure(kind))
        )
    assert feed is None and not not_modified  # the page shows "Couldn't reach" (UPD-001)
    (line,) = [e for e in logs if e["event"] == event]
    assert line["error_code"] == "UPD-001"


def test_an_update_check_page_that_fails_outright_logs_upd_001(db, monkeypatch):
    from kestrel.services import updater

    async def broken(*_a, **_k):
        raise RuntimeError("invented failure")

    monkeypatch.setattr(updater, "check_now", broken)
    with capture_logs() as logs, _client() as c:
        r = c.post("/updates/check", data={"surface": "about"})
    assert "Code UPD-001" in r.text
    (line,) = [e for e in logs if e["event"] == "update_check_ui_failed"]
    assert line["error_code"] == "UPD-001"


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"stage": "t2_done", "stage_reason": None, "description_md": "An invented body."},
         "NET-011"),
        ({"archived_at": "2026-03-05T00:00:00Z"}, "NET-015"),
    ],
)
def test_a_role_that_stops_waiting_during_the_save_is_coded_by_why(db, monkeypatch, fields, code):
    # The first check is made to pass, as if the role was still waiting when it was read; the
    # claim then finds it no longer waiting, which is what a racing save or archive does.
    from kestrel.services import extension as ext

    auth.set_cached_key("right-key")
    opp_id = _seed_extension_role(**fields)
    monkeypatch.setattr(ext, "is_waiting", lambda _opp: True)
    with _client() as c:
        r = c.post(
            f"/api/extension/roles/{opp_id}/description",
            json={"text": _INVENTED_POSTING, "dry_run": False},
            headers={"X-Kestrel-Key": "right-key"},
        )
    assert r.status_code == 409
    assert r.json() == {
        "error": "has_description",
        "message": "That role already has a description, so nothing was changed.",
        "code": code,
    }
