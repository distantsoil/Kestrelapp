"""Today's model segment and the run notice follow ONE resolved setting (#240).

The owner saw "Model on this computer" beside an online model's name: the heading came from the
worker's last cycle and the name from the stored settings. Now the heading, the name and any
fallback notice come from the settings the run in flight uses (a mid-run switch to online
included), else the stored ones. And a change toward online while a run on the stored choice is
working says the run picks it up at the next role, not "applies to the next run"."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from kestrel import paths
from kestrel.config import HostedMode
from kestrel.db.engine import make_async_engine
from kestrel.db.models import Setting
from kestrel.services import run_notice
from kestrel.services.setting_overrides import load_settings_with_db
from kestrel.web import app as app_mod
from tests import today_seed

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

_MODEL = "vendor/invented-online-model"
ONLINE_PAUSED = (
    "Kestrel now names more of what it sends. Review and approve it to go back online. Until "
    "then, runs score on this computer."
)


def _db(fn):
    async def go():
        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                out = await fn(s)
                await s.commit()
                return out
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _online_rows(*, terms: Any = None) -> dict[str, Any]:
    rows: dict[str, Any] = {
        "llm.hosted_mode.enabled": True,
        "llm.hosted_mode.acknowledged_at": "2026-10-12T10:00:00+00:00",
        "llm.hosted_mode.acknowledged_terms": (
            HostedMode().disclosure_terms() if terms is None else terms
        ),
        "llm.mode": "hosted",
        "setup.run_choice": "hosted",
    }
    for tier in ("tier1", "tier2"):
        rows[f"llm.hosted_tiers.{tier}.backend"] = "frontier"
        rows[f"llm.hosted_tiers.{tier}.model"] = _MODEL
    return rows


def _store(rows: dict[str, Any]) -> None:
    async def go(s):
        for key, value in rows.items():
            await s.merge(Setting(key=key, value=value))

    _db(go)


def _strip() -> dict[str, str]:
    from kestrel.web.pages import today as page

    async def go(s):
        settings = await load_settings_with_db(s)
        return (await page.strip_context(s, "employment", settings))["model"]

    return _db(go)


@pytest.fixture
def clean(monkeypatch):
    asyncio.run(today_seed.seed())
    app_mod._release_run()
    yield
    app_mod._release_run()


def test_between_runs_the_heading_and_the_name_come_from_the_stored_choice(clean, monkeypatch):
    """The last cycle ran locally (the worker's recorded mode says local); the person has since
    re-confirmed online. The segment must not say "on this computer" beside the online model."""
    monkeypatch.setitem(app_mod._run_mode, "mode", "local")
    _store(_online_rows())
    seg = _strip()
    assert seg["title"] == "Online model, your key"
    assert _MODEL in seg["detail"]


def test_a_run_switched_to_online_mid_run_shows_online(clean, monkeypatch):
    monkeypatch.setitem(app_mod._run_mode, "mode", "local")
    local = _db(load_settings_with_db)
    app_mod._hold_run(local, None, True)
    assert _strip()["title"] == "Model on this computer"
    _store(_online_rows())
    app_mod._note_switch(_db(load_settings_with_db))
    seg = _strip()
    assert seg["title"] == "Online model, your key"
    assert _MODEL in seg["detail"]
    app_mod._note_switch(None)  # turned off again: back to the run's own
    seg = _strip()
    assert seg["title"] == "Model on this computer"
    assert _MODEL not in seg["detail"]


def test_a_stored_online_choice_that_fell_back_says_why_on_today(clean):
    _store(_online_rows(terms={"invented": "older terms"}))
    seg = _strip()
    assert seg["title"] == "Online models are paused"
    assert seg["tone"] == "warn"
    assert seg["detail"] == ONLINE_PAUSED
    assert seg["href"] == "/settings/hosted/review"
    assert "local and private" not in seg["detail"]


def test_approving_during_a_run_clears_the_paused_card_at_once(clean):
    """The run began before the approval and takes online up at its next role (D-UI-40514)."""
    _store(_online_rows(terms={"invented": "older terms"}))
    app_mod._hold_run(_db(load_settings_with_db), None, True)
    assert _strip()["title"] == "Online models are paused"
    _store(_online_rows())
    seg = _strip()
    assert seg["title"] == "Online model, your key"
    assert _MODEL in seg["detail"]


def _approve_then(change=None, *, follows: bool = True) -> dict[str, str]:
    """The card after an approval, and then `change`, during a run that began paused."""
    _store(_online_rows(terms={"invented": "older terms"}))
    app_mod._hold_run(_db(load_settings_with_db), None, follows)
    assert _strip()["title"] == "Online models are paused"
    _store(_online_rows() | (change or {}))
    return _strip()


@pytest.mark.parametrize("change", [
    {"llm.mode": "local", "setup.run_choice": "local"},
    {"llm.hosted_mode.enabled": False},
])
def test_online_turned_down_after_the_approval_reads_as_local(clean, change):
    seg = _approve_then(change)
    assert seg["title"] == "Model on this computer"
    assert seg["tone"] == ""
    assert "local and private" in seg["detail"]


def test_a_missing_model_after_the_approval_says_that_instead(clean):
    async def unassign(s):
        for key in ("llm.hosted_tiers.tier2.backend", "llm.hosted_tiers.tier2.model"):
            await s.delete(await s.get(Setting, key))

    _approve_then()
    _db(unassign)
    seg = _strip()
    assert seg["title"] == "Model on this computer"
    assert "no online model is assigned for tier2" in seg["detail"]


def test_choosing_both_after_the_approval_never_asks_to_approve_again(clean):
    # What the Both choice stores: the mode stays local (setup_state.set_run_mode).
    seg = _approve_then({"llm.mode": "local", "setup.run_choice": "both"})
    assert seg["title"] == "Model on this computer"
    assert "href" not in seg


def test_a_run_that_stays_local_says_so_after_the_approval(clean):
    seg = _approve_then(follows=False)
    assert seg["title"] == "Model on this computer"
    assert "local and private" in seg["detail"]
    assert _MODEL not in seg["detail"]


def test_online_turned_off_after_the_run_switched_reads_as_local(clean):
    assert _approve_then()["title"] == "Online model, your key"
    app_mod._note_switch(_db(load_settings_with_db))
    _store({"llm.hosted_mode.enabled": False})
    app_mod._note_switch(None)
    assert _strip()["title"] == "Model on this computer"
    assert _strip()["tone"] == ""


def test_another_reason_for_falling_back_keeps_its_own_words(clean):
    rows = _online_rows()
    for key in ("llm.hosted_tiers.tier2.backend", "llm.hosted_tiers.tier2.model"):
        del rows[key]
    _store(rows)
    seg = _strip()
    assert seg["title"] == "Model on this computer"
    assert seg["detail"].startswith("Online models could not be used, so this run scores on")
    assert "no online model is assigned for tier2" in seg["detail"]
    assert "href" not in seg


def test_the_strip_renders_the_fallback_with_its_full_text_on_hover(clean):
    from kestrel.web.deps import templates
    from kestrel.web.pages import today as page

    _store(_online_rows(terms={"invented": "older terms"}))

    async def go(s):
        settings = await load_settings_with_db(s)
        strip = await page.strip_context(s, "employment", settings)
        return {"track": "employment", "strip": strip, "retry": None, "scan_state": {},
                "scan_msg": None, "tour": False}

    html = templates().get_template("partials/td_strip.html").render(**_db(go))
    detail = html.split('data-testid="model-detail"')[1].split("</span>")[0]
    assert f'title="{ONLINE_PAUSED}"' in detail
    segment = html.split('data-seg="model"')[1].split("</div>")[0]
    assert 'href="/settings/hosted/review"' in segment
    assert "td-bad" in html.split('data-testid="model-detail"')[0].rsplit("<span", 1)[1]


# ---- the run notice ----------------------------------------------------------------------------
def test_a_change_toward_online_says_the_next_role(clean):
    local = _db(load_settings_with_db)
    _store(_online_rows())
    stored = _db(load_settings_with_db)
    assert run_notice.picks_up_online(local, stored, True)
    got = run_notice.toast_detail(local, to_online=True)
    assert got["message"] == (
        "This run uses online models from the next role. Stop the run if you do not want it "
        "to continue."
    )
    assert got["undoUrl"] == "/runs/stop"


def test_a_run_asked_to_be_local_keeps_the_next_run_wording(clean):
    local = _db(load_settings_with_db)
    _store(_online_rows())
    stored = _db(load_settings_with_db)
    assert not run_notice.picks_up_online(local, stored, False)


def test_a_stale_tick_is_not_announced_as_a_switch(clean):
    local = _db(load_settings_with_db)
    _store(_online_rows(terms={"invented": "older terms"}))
    stored = _db(load_settings_with_db)
    assert not run_notice.picks_up_online(local, stored, True)


# ---- Codex round 1, defect 3: the toast comes from the change being saved ------------------------
def test_the_save_that_turns_online_on_carries_the_notice_whatever_the_worker_did(clean):
    """A run on the stored choice is working on this computer. The person saves online on; the
    worker reaches its next role and switches BEFORE the save's response is built. The response
    must still carry the S2 notice: it is decided from the stored choice before and after the save,
    never from what the run card shows by then."""
    import json

    from fastapi.testclient import TestClient

    from kestrel.web.app import build_app

    local = _db(load_settings_with_db)
    app = build_app(worker=False)

    @app.post("/test-only/save-online")
    async def _save_online():  # the save, then the worker's switch, both before the response
        from fastapi.responses import HTMLResponse

        rows = _online_rows()

        async def go(s):
            for key, value in rows.items():
                await s.merge(Setting(key=key, value=value))
            await s.commit()
            return await load_settings_with_db(s)

        engine = make_async_engine(paths.db_path())
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as s:
                stored = await go(s)
        finally:
            await engine.dispose()
        app_mod._note_switch(stored)  # the worker's next role switched already
        return HTMLResponse("saved")

    with TestClient(app) as c:
        app_mod._hold_run(local, None, True)
        r = c.post("/test-only/save-online", headers={"HX-Request": "true"})
    assert r.status_code == 200
    header = r.headers.get("HX-Trigger") or ""
    assert header.startswith("{"), header
    got = json.loads(header).get(run_notice.EVENT)
    assert got is not None and got["message"] == run_notice.TO_ONLINE_MESSAGE


def test_this_run_only_local_on_the_runs_page_never_follows_the_stored_choice():
    """Codex round 1, defect 1, through the route: the This run only sheet always names its mode,
    so its run stays as asked, even when Local is also the saved choice."""
    from fastapi.testclient import TestClient

    from kestrel.services.setting_overrides import take_run_request
    from kestrel.web.app import build_app, run_follows_stored_choice
    from tests import runs_seed

    runs_seed.seed()
    with TestClient(build_app(worker=False)) as c:
        assert c.post("/runs/start", data={"mode": "local"}).status_code == 200
    request = _db(take_run_request)
    assert request.get("mode") == "local"
    assert not run_follows_stored_choice(request)
