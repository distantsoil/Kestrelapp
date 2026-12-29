"""The number of requests at once follows where a request really runs, and Models and Settings
name one number for Ollama (card DIS-136; D-LLM-38206 to D-LLM-38209).

The worker, its queue and its lease filters are the real ones; only the handler is a stand-in,
which counts how many tasks it holds at the same moment. Invented data, no network, no model."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any

import pytest
from bs4 import BeautifulSoup

from kestrel.config import load_settings
from kestrel.db.models import Task
from kestrel.llm import profiles
from kestrel.llm.profiles import Hardware
from kestrel.pipeline._shared import HandlerOutcome
from kestrel.pipeline.worker import TierStats, Worker
from kestrel.services import ollama_env as oe
from tests.test_score_again import _opp

LOCAL = "http://127.0.0.1:11434"
PICK = {"backend": "local", "model": "kestrel-tier3"}
ONLINE = {"backend": "frontier", "model": "vendor/invented"}
NETWORK = "http://192.168.50.7:11434"


def _card(profile: str, gb: float) -> None:
    profiles.save_active_profile(profile, "test", Hardware(
        os="windows", gpu_vendor="nvidia", vram_gb=gb, ram_gb=64.0))


def _online(tier: str, **concurrency: int) -> Any:
    """Settings with `tier` online, and the counts the person chose."""
    db: dict[str, Any] = {"llm": {"tiers": {tier: ONLINE}}}
    if concurrency:
        db["concurrency"] = concurrency
    return load_settings(db_overrides=db)


async def _peak(sm, settings: Any, task_type: str, payload: dict,
                want: int) -> tuple[int, set[str]]:
    """The most tasks the real drain held at once, and the models they were to run on. Tasks are
    held until `want` run together, so a slow start is not read as a lower count (D-TEST-40274),
    and a moment longer, so one too many still shows."""
    tier = {"t1": "tier1", "t2": "tier2"}[task_type]
    now, peak, models = 0, 0, set()
    together = asyncio.Event()

    async def handler(sm, client, s, *, opportunity_id, profiles, **kw):
        nonlocal now, peak
        now += 1
        peak = max(peak, now)
        models.add(s.llm.tiers[tier].model)
        if now >= want:
            together.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(together.wait(), 5)
        await asyncio.sleep(0.2)
        now -= 1
        return HandlerOutcome("t1_reject" if task_type == "t1" else "t2_done", 1)

    for _ in range(6):
        oid = await _opp(sm, stage="t0_pass" if task_type == "t1" else "t1_pass")
        async with sm() as s:
            s.add(Task(type=task_type, payload={"opportunity_id": oid, **payload}))
            await s.commit()
    stats = TierStats()
    await Worker(sm, SimpleNamespace(settings=settings), settings).drain_tier(
        task_type, getattr(settings.concurrency, tier), handler, stats)
    assert stats.completed == 6
    return peak, models


@pytest.mark.parametrize(("profile", "gb", "fits"), [("gpu_16gb", 16.0, 1), ("gpu_24gb", 24.0, 2)])
@pytest.mark.parametrize(("task_type", "payload"), [
    pytest.param("t2", {"model_override": PICK}, id="one-run"),
    pytest.param("t2", {"model_override": PICK, "rescore": True}, id="score-again"),
    pytest.param("t1", {"model_override": PICK, "rescore": True}, id="score-again-quick-screen"),
])
async def test_a_local_pick_runs_at_this_computers_count_while_the_step_is_online(
        sm, profile, gb, fits, task_type, payload):
    _card(profile, gb)
    tier = {"t1": "tier1", "t2": "tier2"}[task_type]
    settings = _online(tier)
    assert getattr(settings.concurrency, tier) == 4  # the online step's own count is unchanged
    assert await _peak(sm, settings, task_type, payload, fits) == (fits, {"kestrel-tier3"})


async def test_a_count_the_person_chose_is_kept_for_a_local_pick(sm):
    _card("gpu_16gb", 16.0)
    settings = _online("tier2", tier2=3)
    assert await _peak(sm, settings, "t2", {"model_override": PICK}, 3) == (3, {"kestrel-tier3"})


async def test_a_local_pick_on_a_computer_nothing_is_known_of_runs_as_before(sm):
    settings = _online("tier2")
    assert await _peak(sm, settings, "t2", {"model_override": PICK}, 4) == (4, {"kestrel-tier3"})


# ------------------------------------------------------------------ Ollama on another computer
def _on_network(**db: Any) -> Any:
    return load_settings(db_overrides={
        "llm": {"backends": {"local": {"base_url": f"{NETWORK}/v1"}},
                "ollama_native_url": NETWORK}, **db})


@pytest.mark.parametrize(("profile", "gb"), [("gpu_16gb", 16.0), ("gpu_24gb", 24.0)])
def test_this_computers_limit_does_not_slow_ollama_on_another_one(profile, gb):
    _card(profile, gb)
    s = _on_network()
    assert (s.concurrency.tier1, s.concurrency.tier2, s.concurrency.embed) == (4, 2, 4)
    assert _speed(s)[0] == "4"


async def test_a_pick_on_ollama_elsewhere_runs_at_the_profiles_own_count(sm):
    _card("gpu_16gb", 16.0)
    s = load_settings(db_overrides={"llm": {
        "backends": {"local": {"base_url": f"{NETWORK}/v1"}}, "ollama_native_url": NETWORK,
        "tiers": {"tier2": ONLINE}}})
    assert await _peak(sm, s, "t2", {"model_override": PICK}, 2) == (2, {"kestrel-tier3"})


# ------------------------------------------------------------- one number on Models and Settings
def _speed(settings: Any) -> tuple[str, str, str | None]:
    """(the number, the whole note, the flag) on the Speed card of Models."""
    from kestrel.web.deps import templates
    from kestrel.web.pages.models_ui import speed_view

    html = templates().get_template("partials/models_speed.html").render(**speed_view(settings))
    page = BeautifulSoup(html, "html.parser")
    note = page.select_one('[data-testid="mo-speed-parallel"]')
    over = page.select_one('[data-testid="mo-speed-over"]')
    return (note.strong.get_text(), note.get_text(" ", strip=True),
            over.get_text(strip=True) if over else None)


class _Unset(oe.Backend):
    def owned(self) -> dict[str, str | None]:
        return dict.fromkeys(oe.NAMES)

    def commands(self, values: dict) -> list[str]:
        return []


@pytest.mark.parametrize(("online", "chosen", "number"), [
    pytest.param(True, {}, "1", id="rating-online"),
    pytest.param(False, {}, "1", id="all-local"),
    pytest.param(False, {"tier1": 4}, "1", id="chosen-above"),
    pytest.param(True, {"tier2": 6}, "1", id="chosen-online"),
])
def test_models_names_the_number_settings_offers(monkeypatch, online, chosen, number):
    _card("gpu_16gb", 16.0)
    monkeypatch.setattr(oe, "_override", [_Unset(mechanism="test", where="here")])
    s = _online("tier2", **chosen) if online else load_settings(
        db_overrides={"concurrency": chosen} if chosen else None)
    offered = next(r for r in oe.assess(s, None, LOCAL).rows if r.name == oe.PARALLEL).target
    shown, note, _over = _speed(s)
    assert (shown, offered) == (number, number)
    assert "at least" not in note and "wait in line" not in note


@pytest.mark.parametrize(("online", "chosen", "flag"), [
    pytest.param(False, {"tier1": 4}, True, id="quick-screen-here"),
    pytest.param(False, {}, False, id="nothing-chosen"),
    pytest.param(True, {"tier2": 4}, False, id="rating-online"),
])
def test_a_chosen_count_above_what_fits_is_kept_and_flagged(online, chosen, flag):
    _card("gpu_16gb", 16.0)
    s = _online("tier2", **chosen) if online else load_settings(
        db_overrides={"concurrency": chosen} if chosen else None)
    assert {k: getattr(s.concurrency, k) for k in chosen} == chosen
    assert _speed(s)[2] == (
        "4 is more than this computer's models fit at once; the most is 1."
        if flag else None)


# ------------------------------------------------------------ what the counts here do not say
def _pick_notes(settings: Any) -> list[str]:
    """The notes on the Speed card about a model picked for one run."""
    from kestrel.web.deps import templates
    from kestrel.web.pages.models_ui import speed_view

    html = templates().get_template("partials/models_speed.html").render(**speed_view(settings))
    return [p.get_text(" ", strip=True) for p in BeautifulSoup(html, "html.parser").select(
        '[data-testid="mo-speed-pick"]')]


@pytest.mark.parametrize(("profile", "gb", "fits"), [("gpu_16gb", 16.0, 1), ("gpu_24gb", 24.0, 2)])
def test_a_count_chosen_for_an_online_step_says_what_a_local_pick_does(profile, gb, fits):
    """The step does not run here, but a local model picked for one run uses its count
    (test_a_count_the_person_chose_is_kept_for_a_local_pick), so the card says so."""
    _card(profile, gb)
    s = _online("tier2", tier2=6)
    assert _speed(s)[2] is None
    assert _pick_notes(s) == [
        "Rating is set to 6. A local model you pick for one run or for Score again uses that too, "
        f"and this computer's models fit {fits} at once."]


def test_the_quick_screen_note_names_only_score_again():
    """A model picked for one run reaches Rating, never Quick screen (D-UI-72)."""
    _card("gpu_16gb", 16.0)
    assert _pick_notes(_online("tier1", tier1=6)) == [
        "Quick screen is set to 6. A local model you pick for Score again uses that too, and this "
        "computer's models fit 1 at once."]


@pytest.mark.parametrize(("online", "chosen"), [
    pytest.param(True, {}, id="nothing-chosen"),  # a local pick runs at this computer's count
    pytest.param(True, {"tier2": 1}, id="fits"),
    pytest.param(False, {"tier2": 6}, id="runs-here"),  # flagged as a count of this computer
])
def test_no_note_about_a_pick_where_there_is_nothing_to_say(online, chosen):
    _card("gpu_16gb", 16.0)
    s = _online("tier2", **chosen) if online else load_settings(
        db_overrides={"concurrency": chosen})
    assert _pick_notes(s) == []


def test_ollama_at_a_network_name_does_not_get_this_computers_limit():
    """A name is never looked up, so nothing says it is this computer (kestrel.netloc)."""
    _card("gpu_16gb", 16.0)
    named = "http://invented-box:11434"
    s = load_settings(db_overrides={"llm": {
        "backends": {"local": {"base_url": f"{named}/v1"}}, "ollama_native_url": named}})
    assert (s.concurrency.tier1, s.concurrency.tier2, s.concurrency.embed) == (4, 2, 4)
    assert oe.parallel_need(s) == (4, None)
    assert _speed(s)[2] is None


@pytest.mark.parametrize(("chosen", "sentence"), [
    ({}, "Not set. Ollama then chooses how many requests to run at once; Kestrel sends up to 1."),
    ({"tier1": 4}, "Not set. Ollama then chooses how many requests to run at once; Kestrel sends "
                   "up to 4, and this computer's models fit 1."),
])
def test_a_value_not_set_says_why_kestrel_offers_the_number(monkeypatch, chosen, sentence):
    """What Ollama does with no value differs between versions (D-UI-37611), so no count is
    claimed for it, and an offer below the person's own count names the reason."""
    _card("gpu_16gb", 16.0)
    monkeypatch.setattr(oe, "_override", [_Unset(mechanism="test", where="here")])
    s = load_settings(db_overrides={"concurrency": chosen} if chosen else None)
    row = next(r for r in oe.assess(s, None, LOCAL).rows if r.name == oe.PARALLEL)
    assert (row.verdict, row.target, row.sentence) == ("unset", "1", sentence)


# ------------------------------------------------------------------------------ the value 0
def test_zero_is_ollamas_own_default_so_nothing_waits_for_one_request():
    row = oe.judge(oe.PARALLEL, "0", 1, 1)
    assert (row.verdict, row.target) == ("ok", None)
    assert "Below" not in row.sentence and "some wait" not in row.sentence


def test_zero_is_never_given_a_number_kestrel_cannot_know():
    """What 0 means differs between Ollama versions, so the sentence claims no count."""
    assert oe.judge(oe.PARALLEL, "0", 1, 1).sentence == (
        "0 lets Ollama choose how many requests to run at once.")


def test_zero_is_still_low_where_kestrel_sends_more():
    row = oe.judge(oe.PARALLEL, "0", 2, 2)
    assert (row.verdict, row.target) == ("low", "2")
