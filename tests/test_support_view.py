"""Details for support on a role (#214 slice 1, D-PRIV-953).

The invariant: the fold shows a role's IDs and states only, to this computer only, and only while
the Settings switch is on; nothing in it is free text, a prompt, a reply, posting text or a key,
and its lines are built by the diagnostics zip's own row builders, so the two cannot drift.

Each rule below has its own test: another device is refused and reads nothing; the switch off
hides the fold and the route answers the plain not-found; a field outside the allowlist, a key, a
prompt or a free-text message never shows; confidential mode hides the current employer; the
Copy lines equal the zip's rows for the same role. All text is invented. Nothing reaches the
network."""

from __future__ import annotations

import asyncio
import json
import zipfile
from html import unescape

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from kestrel import paths
from kestrel.db import migrate
from kestrel.db.engine import make_async_engine
from kestrel.db.models import Evaluation, Opportunity, Quarantine, Setting, Task
from kestrel.errors import coded_record
from kestrel.llm.failure_kind import UNREADABLE, tag
from kestrel.services import diagnostics
from kestrel.web import auth, support_view
from kestrel.web.auth import LOCAL_ONLY_CHANGE

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

KEY = "s3cret-key-for-214"
LAN_PEER = "192.168.1.50"
CODE = "STA-001"  # a registered code (kestrel.error_codes)

TITLE = "Lead Kelp Cartographer"
ORG = "Brindlecove Instruments"
POSTING = "Posting body about tide charts and kelp beds."
PROMPT = "PROMPT-TEXT-sentinel: rate this posting about kelp."
REPLY = "RAW-REPLY-sentinel: the kelp role is a strong fit."
ERROR_TEXT = "FREE-TEXT-ERROR-sentinel quoting the posting"
BLOCKER_DETAIL = "BLOCKER-DETAIL-sentinel: pay below the floor"
SAVED_KEY = "sk-or-v1-abcdefghijklmnopqrstuvwxyz0123"
EMPLOYER = "Larkspur"  # one token, so only the redaction map can hide it
OTHER_MODEL = "other-role-model-sentinel"
NEVER = (TITLE, ORG, POSTING, PROMPT, REPLY, ERROR_TEXT, BLOCKER_DETAIL, SAVED_KEY, "sentinel")


async def _seed(*, model: str = "kestrel-tier2-test") -> dict[str, int]:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from kestrel.db.engine import forget_engine

    migrate.run_migrations()
    engine = make_async_engine(paths.db_path())
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        role = Opportunity(track="employment", opp_type="job_posting", title=TITLE, org_name=ORG,
                           description_md=POSTING, stage="t2_done")
        other = Opportunity(track="employment", opp_type="job_posting", title="Other role",
                            org_name="Other org", description_md="Other text.", stage="t2_done")
        s.add_all([role, other])
        await s.flush()
        s.add_all([
            Evaluation(
                opportunity_id=role.id, tier=2, track="employment", model=model,
                prompt_version="evaluate/v4", verdict="keep", score=3.8, weighted_score=3.6,
                needs_review=False, raw_response=REPLY,
                blockers=[{"kind": "comp", "detail": BLOCKER_DETAIL, "check": "contradicted",
                           "check_reason": "no_band"}],
                created_at="2026-01-05T10:00:00+00:00",
            ),
            Task(type="t2", status="failed", attempts=3, payload={"opportunity_id": role.id},
                 last_error=coded_record("Scoring stopped.", CODE, RuntimeError(ERROR_TEXT)),
                 updated_at="2026-01-05T10:05:00+00:00"),
            Quarantine(opportunity_id=role.id, tier=2, model=model, prompt=PROMPT,
                       raw_response=REPLY, error=tag(ERROR_TEXT, UNREADABLE), attempts=2,
                       created_at="2026-01-05T10:06:00+00:00"),
            Task(type="t2", status="failed", attempts=1, payload={"opportunity_id": other.id},
                 last_error="other failure", updated_at="2026-01-05T10:07:00+00:00"),
            Quarantine(opportunity_id=other.id, tier=2, model=OTHER_MODEL, prompt="x",
                       raw_response="y", error="z", attempts=1,
                       created_at="2026-01-05T10:08:00+00:00"),
        ])
        await s.commit()
        ids = {"role": role.id, "other": other.id}
    await engine.dispose()
    forget_engine()
    return ids


def _switch(on: bool) -> None:
    """The Settings switch as a setting row, the way Settings saves it."""
    async def run():
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from kestrel.db.engine import forget_engine
        from kestrel.services import ui_state

        engine = make_async_engine(paths.db_path())
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            await ui_state.set_value(s, support_view.SETTING_KEY, on)
            await s.commit()
        await engine.dispose()
        forget_engine()

    asyncio.run(run())


def _client(peer: str = "127.0.0.1") -> TestClient:
    from kestrel.web.app import build_app

    return TestClient(build_app(worker=False), base_url="http://127.0.0.1",
                      raise_server_exceptions=False, client=(peer, 12345))


def _lines(html: str) -> str:
    pre = BeautifulSoup(html, "html.parser").select_one('[data-testid="support-text"]')
    assert pre is not None, html[:400]
    return unescape(pre.get_text())


@pytest.fixture(autouse=True)
def _reset_key():
    yield
    auth.reset_cache()


@pytest.fixture
def builds(monkeypatch) -> list[int]:
    """Every call that reads a role's rows for the view."""
    calls: list[int] = []
    real = support_view.build

    def spy(opp_id, *a, **k):
        calls.append(opp_id)
        return real(opp_id, *a, **k)

    monkeypatch.setattr(support_view, "build", spy)
    return calls


# ------------------------------------------------------------------ rule 1: this computer only
def test_another_device_is_refused_and_reads_nothing(builds):
    ids = asyncio.run(_seed())
    _switch(True)
    auth.set_cached_key(KEY)
    with _client(LAN_PEER) as c:
        h = {"X-Kestrel-Key": KEY}
        r = c.get(f"/opportunities/{ids['role']}/role/support", headers=h)
        assert r.status_code == 403 and r.text == LOCAL_ONLY_CHANGE
        tab = c.get(f"/opportunities/{ids['role']}", headers=h)
    assert tab.status_code == 200
    fold = BeautifulSoup(tab.text, "html.parser").select_one('[data-testid="support-details"]')
    assert fold is not None
    assert fold.select_one('[data-testid="support-away"]').get_text() == support_view.AWAY
    assert fold.select_one("[hx-get]") is None and "support-text" not in tab.text
    assert builds == []


def test_the_route_is_guarded_by_the_local_only_dependency():
    from kestrel.web.app import build_app
    from tests.test_contracts import _walk

    route = next(r for path, r in _walk(build_app(worker=False).routes)
                 if path == "/opportunities/{opp_id}/role/support")
    assert any(getattr(d.call, "kestrel_local_only", False) for d in route.dependant.dependencies)


# --------------------------------------------------------------- rule 2: off hides everything
def test_switch_off_hides_the_fold_and_the_route_is_the_plain_not_found(builds):
    ids = asyncio.run(_seed())
    with _client() as c:
        tab = c.get(f"/opportunities/{ids['role']}")
        r = c.get(f"/opportunities/{ids['role']}/role/support")
        unknown = c.get(f"/opportunities/{ids['role']}/role/no-such-view")
    assert tab.status_code == 200
    assert "Details for support" not in tab.text and "support-details" not in tab.text
    assert r.status_code == 404 == unknown.status_code
    assert r.text == unknown.text
    assert builds == []


def test_switch_on_shows_the_fold_on_this_computer(builds):
    ids = asyncio.run(_seed())
    _switch(True)
    with _client() as c:
        tab = c.get(f"/opportunities/{ids['role']}")
        r = c.get(f"/opportunities/{ids['role']}/role/support")
    fold = BeautifulSoup(tab.text, "html.parser").select_one('[data-testid="support-details"]')
    assert fold is not None and fold.name == "details" and not fold.has_attr("open")
    body = fold.select_one('[data-testid="support-body"]')
    assert body["hx-get"] == f"/opportunities/{ids['role']}/role/support"
    assert r.status_code == 200 and builds == [ids["role"]]
    assert BeautifulSoup(r.text, "html.parser").select_one('[data-testid="support-copy"]')


def test_no_such_role_is_the_plain_not_found():
    asyncio.run(_seed())
    _switch(True)
    with _client() as c:
        r = c.get("/opportunities/999999/role/support")
        unknown = c.get("/opportunities/999999/role/no-such-view")
    assert r.status_code == 404 and r.text == unknown.text


# ------------------------------------------------------------------------ rule 3: allowlist
def test_the_allowlist_is_exactly_this():
    assert support_view.FIELDS == {
        "header": ("version", "role"),
        "role": ("id", "stage", "set_aside_by"),
        "evaluation": ("tier", "model", "prompt", "verdict", "score", "weighted_score",
                       "needs_review", "created_at"),
        "blocker": ("kind", "check", "reason"),
        "task": ("id", "type", "status", "attempts", "flags", "updated_at", "code"),
        "quarantine": ("id", "tier", "model", "attempts", "created_at", "kind", "code"),
        "settings": ("run_mode", "confidential_mode", "scoring_prompt", "tier1_model",
                     "tier2_model", "tier3_model"),
    }


def test_the_lines_hold_ids_and_states_only():
    ids = asyncio.run(_seed())
    _switch(True)
    with _client() as c:
        text = _lines(c.get(f"/opportunities/{ids['role']}/role/support").text)
    for needle in NEVER:
        assert needle not in text, needle
    assert OTHER_MODEL not in text  # another role's rows never show
    assert text.count("\nTask ") == 1 and text.count("\nQuarantine ") == 1
    assert f"code {CODE}" in text  # the code of a failure, never its message
    assert "kind unreadable" in text  # the typed kind of a quarantined reply
    assert "Blocker check: kind comp, check contradicted, reason no_band" in text
    assert "attempts 3" in text and "prompt evaluate/v4" in text


def test_a_field_added_to_a_builder_row_never_shows(monkeypatch):
    """A builder that one day returns more (the prompt, the reply, a key, the message text, a
    title) shows none of it: the view is rebuilt from FIELDS, never copied from the row."""
    ids = asyncio.run(_seed())
    _switch(True)
    extra = {"prompt": PROMPT, "raw_response": REPLY, "api_key": SAVED_KEY,
             "message": ERROR_TEXT, "title": TITLE, "org": ORG, "detail": BLOCKER_DETAIL}

    def widen(fn, key):
        def wrapped(*a, **k):
            out = fn(*a, **k)
            for row in out[key]:
                row.update(extra)
                for ev in row.get("evaluations", []):
                    ev.update(extra)
            return out
        return wrapped

    monkeypatch.setattr(diagnostics, "task_rows", widen(diagnostics.task_rows, "recent"))
    monkeypatch.setattr(diagnostics, "quarantine_rows", widen(diagnostics.quarantine_rows, "rows"))
    monkeypatch.setattr(diagnostics, "role_rows", widen(diagnostics.role_rows, "rows"))
    with _client() as c:
        text = _lines(c.get(f"/opportunities/{ids['role']}/role/support").text)
    assert "Task " in text and "Quarantine " in text and "Scoring pass 1" in text
    for needle in NEVER:
        assert needle not in text, needle


def test_the_view_keeps_only_allowlisted_keys_whatever_a_builder_returns():
    """The rebuilt rows themselves (not only the printed lines) carry FIELDS and nothing else."""
    from kestrel.config import get_settings

    extra = {"prompt_text": PROMPT, "raw_response": REPLY, "api_key": SAVED_KEY,
             "last_error": ERROR_TEXT, "title": TITLE}
    rows = {
        "roles": {"rows": [{"id": 7, "stage": "t2_done", "stage_reason": None, **extra,
                            "evaluations": [{"tier": 2, "model": "m1", **extra}]}]},
        "tasks": {"recent": [{"id": 3, "opportunity_id": 7, "type": "t2", **extra}]},
        "quarantine": {"rows": [{"id": 4, "opportunity_id": 7, "tier": 2, "error": "x",
                                 **extra}]},
        "blockers": [[{"kind": "comp", "check": "upheld", "reason": None, **extra}]],
    }
    view = support_view.project(7, rows, get_settings(), diagnostics.make_scrubber(None))
    fields = support_view.FIELDS
    assert set(view["role"]) == set(fields["role"])
    assert set(view["settings"]) == set(fields["settings"])
    (ev,) = view["evaluations"]
    assert set(ev) == {*fields["evaluation"], "blockers"}
    assert set(ev["blockers"][0]) == set(fields["blocker"])
    assert set(view["tasks"][0]) == set(fields["task"])
    assert set(view["quarantine"][0]) == set(fields["quarantine"])
    assert not any(needle in repr(view) for needle in NEVER)


# ------------------------------------------------------------------ rule 4: confidential mode
def test_confidential_mode_hides_the_current_employer(monkeypatch):
    from kestrel.config import get_settings
    from kestrel.web.pages import about

    ids = asyncio.run(_seed(model=f"{EMPLOYER}-tuned"))
    base = get_settings()
    # A model name shows only when this computer names it (D-PRIV-959): the planted model is
    # this computer's online tier 2 model, which the settings line does not print.
    hosted = {**base.llm.hosted_tiers,
              "tier2": base.llm.tiers["tier2"].model_copy(update={"model": f"{EMPLOYER}-tuned"})}
    settings = base.model_copy(update={
        "confidential_mode": True,
        "ui": base.ui.model_copy(update={"support_details": True}),
        "llm": base.llm.model_copy(update={"hosted_tiers": hosted}),
    })

    async def effective():
        return settings, {EMPLOYER: "FirmA"}, False

    monkeypatch.setattr(about, "_effective", effective)
    with _client() as c:
        text = _lines(c.get(f"/opportunities/{ids['role']}/role/support").text)
    assert EMPLOYER not in text
    assert text.count("model FirmA-tuned") == 2  # the scoring pass's and the quarantine row's
    assert "confidential mode yes" in text


# ------------------------------------------------------------- rule 5: the zip's own builder
def test_the_copy_lines_are_the_zips_rows_for_the_same_role(tmp_path, monkeypatch):
    from kestrel import doctor as doctor_mod
    from kestrel.config import get_settings

    def _no_doctor(*, quick: bool = False):
        raise RuntimeError("doctor skipped in this test")

    monkeypatch.setattr(doctor_mod, "run_doctor", _no_doctor)
    ids = asyncio.run(_seed())
    _switch(True)
    with _client() as c:
        shown = _lines(c.get(f"/opportunities/{ids['role']}/role/support").text)
    settings = get_settings()
    paths.ensure_dirs()
    archive = diagnostics.build_bundle(settings, out_dir=tmp_path / "bundle")
    with zipfile.ZipFile(archive) as zf:
        roles = json.loads(zf.read("roles.json"))
        tasks = json.loads(zf.read("summary.json"))["tasks"]
        quarantine = json.loads(zf.read("quarantine.json"))
    conn = diagnostics._connect()
    try:
        blockers = support_view._blockers(conn, ids["role"])
    finally:
        conn.close()
    rows = {"roles": roles, "tasks": tasks, "quarantine": quarantine, "blockers": blockers}
    from_zip = support_view.copy_text(
        support_view.project(ids["role"], rows, settings, diagnostics.make_scrubber(None)))
    assert shown == from_zip
    assert f"code {CODE}" in shown  # the coded task is in both, from one builder


# ------------------------------------------------------------------- the Settings switch
def test_the_switch_is_on_settings_and_saves(builds):
    asyncio.run(_seed())
    with _client() as c:
        page = c.get("/settings")
        switch = BeautifulSoup(page.text, "html.parser").select_one(
            '[data-testid="st-support-switch"]')
        assert switch is not None and switch["data-st-key"] == support_view.SETTING_KEY
        assert not switch.has_attr("checked")  # off by default
        saved = c.post("/settings/ui", json={"key": support_view.SETTING_KEY, "value": True})
        assert saved.json()["ok"] is True
        page = c.get("/settings")
    switch = BeautifulSoup(page.text, "html.parser").select_one(
        '[data-testid="st-support-switch"]')
    assert switch.has_attr("checked")
    assert builds == []  # Settings never reads a role's rows


def test_the_switch_help_names_the_role_tab_and_the_run_panel():
    asyncio.run(_seed())
    with _client() as c:
        page = c.get("/settings")
    row = BeautifulSoup(page.text, "html.parser").select_one('[data-testid="st-support"]')
    assert row.select_one(".st-dsm").get_text(strip=True) == (
        "Adds IDs and states to each role's Evaluation tab and each run's details panel, "
        "on this computer only.")


def test_the_setting_row_is_the_one_the_switch_writes():
    asyncio.run(_seed())
    _switch(True)

    async def read():
        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from kestrel.db.engine import forget_engine

        engine = make_async_engine(paths.db_path())
        async with async_sessionmaker(engine)() as s:
            row = (await s.execute(select(Setting).where(
                Setting.key == support_view.SETTING_KEY))).scalar_one()
            value = row.value
        await engine.dispose()
        forget_engine()
        return value

    assert asyncio.run(read()) is True
