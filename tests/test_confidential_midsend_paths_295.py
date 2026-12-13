"""Issue #295 (#230 step 7b, D-ARCH-18), path by path: Confidential mode turned on while work
is with an online model stops every later request made under the plan that was read before it.

tests/test_confidential_midsend_295.py holds the rule on the guard's own repair and retry, with
the real settings route. This file drives the real send sites that make more than one request
under one plan, each on the real client over a mock transport (so the door runs):

  1. an import's corrective re-ask (the outline answer named an impossible line range);
  2. an import's later call (the outline was fine; the role call comes next);
  3. a model check's later item (the quick screen sends every gold role under one plan);
  4. a bench run's later item;
  5. scoring (tier 1 and tier 2): the repair is not sent, the task stays to be tried again, and
     the next try plans afresh and sends the employer as a code.

Each has its control: with no switch, every request goes exactly as before. All names and text
are invented. Nothing reaches the network.
"""

from __future__ import annotations

import json
import sqlite3

import httpx
import pytest
from sqlalchemy import select

from kestrel import errors, paths
from kestrel.db.models import Opportunity, Task
from kestrel.docs.imports import number_lines
from kestrel.llm.client import LLMClient
from kestrel.privacy import Employer, EmployerMap, contains_live_code
from tests.test_confidential_contract import (
    GOLD,
    RESUME,
    Bench,
    Import,
    QuickScreen,
    Tier1,
    Tier2,
    _settings,
)
from tests.test_confidential_sender import _db
from tests.test_contracts import (
    EMPLOYER,
    MODEL,
    SHOWN_AS,
    _lines_world,
    _set_confidential,
)

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

EMPTY = "{}"  # valid JSON that fits no schema here: the guard asks once more (its repair)


def _world(monkeypatch, *, confidential: bool) -> dict[str, int]:
    """The contract world (every tier online, online sending confirmed) with a current employer
    marked, and Confidential mode stored as `confidential`."""
    ids = _lines_world(monkeypatch)
    mapping = EmployerMap([Employer(EMPLOYER, SHOWN_AS)])

    async def marked(_session, **_kwargs):
        return mapping

    monkeypatch.setattr("kestrel.docs.current_employer.load_employer_map", marked)
    _set_confidential(confidential)
    return ids


def _turn_confidential_mode_on() -> None:
    """The stored setting, changed from another connection while a request is with the
    provider, as the settings route changes it (that route itself is pressed in
    tests/test_confidential_midsend_295.py)."""
    con = sqlite3.connect(paths.db_path())
    try:
        done = con.execute("UPDATE setting SET value = 'true' WHERE key = 'confidential_mode'")
        assert done.rowcount == 1
        con.commit()
    finally:
        con.close()


class Provider:
    """The online provider: every request body the real client posts, answered by `answer`
    (request number from 1, the request's text -> reply text). `switch_at` is the request
    during which Confidential mode is turned on (0: never)."""

    def __init__(self, answer, *, switch_at: int = 0) -> None:
        self.answer, self.switch_at = answer, switch_at
        self.bodies: list[str] = []
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append("\n".join(
            str(m.get("content") or "") for m in json.loads(request.content)["messages"]))
        n = len(self.bodies)
        if n == self.switch_at:
            _turn_confidential_mode_on()
        return httpx.Response(200, json={
            "id": "invented", "model": MODEL,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant",
                                     "content": self.answer(n, request.content.decode())}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    def client(self) -> LLMClient:
        return LLMClient(_settings(), http=self.http)

    def named(self) -> list[bool]:
        return [EMPLOYER in body for body in self.bodies]


# ------------------------------------------------------------------------------ the import
def _line(text: str) -> int:
    return next(n for n, line in number_lines(RESUME).items() if text in line)


def _outline(*, impossible: bool = False) -> str:
    first, last = _line("Shift Lead"), _line("Ran the night shift")
    second, second_last = _line("Harbor Lane Freight"), _line("Planned 40 routes")
    # A header line that is not in the document is a reference error: the import asks again.
    no_such_line = [max(number_lines(RESUME)) + 90] if impossible else []
    return json.dumps({
        "summary_blocks": [],
        "roles": [
            {"header_lines": [_line("Shift Lead"), _line("2021 - Present"), *no_such_line],
             "first_line": first, "last_line": last, "company_label": EMPLOYER,
             "title": "Shift Lead", "start_date": "2021", "end_date": "Present"},
            {"header_lines": [second, _line("2016 - 2021")], "first_line": second,
             "last_line": second_last, "company_label": "Harbor Lane Freight",
             "title": "Planner", "start_date": "2016", "end_date": "2021"},
        ],
        "skill_groups": [],
    })


def _role_map(sent: str) -> str:
    """The answer to one role's call: the bullet line of the role that call shows."""
    text = "Ran the night shift" if "Ran the night shift" in sent else "Planned 40 routes"
    return json.dumps({"context_lines": [], "proof_points": [],
                       "bullets": [{"key": "work", "lines": [_line(text)], "optional": False,
                                    "tags": []}]})


def _is_the_outline_call(sent: str) -> bool:
    return "resume_outline" in sent


def _import(monkeypatch, tmp_path, answer, *, switch_at: int):
    ids = _world(monkeypatch, confidential=False)
    provider = Provider(answer, switch_at=switch_at)
    proposal = Import(ids, monkeypatch, tmp_path).drive(provider.client(), None)
    return proposal, provider


def _reasked(n: int, sent: str) -> str:
    if _is_the_outline_call(sent):
        return _outline(impossible=n == 1)
    return _role_map(sent)


def _mapped(n: int, sent: str) -> str:
    return _outline() if _is_the_outline_call(sent) else _role_map(sent)


def test_an_imports_reask_is_not_sent_after_the_switch(monkeypatch, tmp_path):
    proposal, provider = _import(monkeypatch, tmp_path, _reasked, switch_at=1)
    assert provider.named() == [True], (
        f"{len(provider.bodies)} requests were sent; the re-ask after the switch may not go")
    assert proposal.value is None and (
        "Confidential mode was turned on while this was sending, so Kestrel stopped it. "
        "Nothing more was sent.") in (proposal.error or "")


def test_an_imports_reask_goes_when_nothing_changed(monkeypatch, tmp_path):
    proposal, provider = _import(monkeypatch, tmp_path, _reasked, switch_at=0)
    # The outline, its re-ask, then one call for each role (the second role is another firm;
    # the two role calls go in no fixed order).
    assert provider.named()[:2] == [True, True] and sorted(provider.named()[2:]) == [False, True]
    assert "That answer was invalid" in provider.bodies[1]
    assert proposal.error is None


def test_an_imports_later_call_is_not_sent_after_the_switch(monkeypatch, tmp_path):
    proposal, provider = _import(monkeypatch, tmp_path, _mapped, switch_at=1)
    assert provider.named() == [True], (
        f"{len(provider.bodies)} requests were sent; the role calls after the switch may not go")
    assert proposal.value is None and proposal.error


def test_an_imports_later_calls_go_when_nothing_changed(monkeypatch, tmp_path):
    proposal, provider = _import(monkeypatch, tmp_path, _mapped, switch_at=0)
    # The outline, then one call for each role (the second role is another firm; the two role
    # calls go in no fixed order).
    assert provider.named()[0] is True and sorted(provider.named()[1:]) == [False, True]
    assert proposal.error is None


# ------------------------------------------------------------- the model check and the bench
TWO_ROLES = [GOLD[0], {**GOLD[0], "title": "Dispatcher"}]


def _triage(_n: int, _sent: str) -> str:
    return json.dumps({"verdict": "keep", "confidence": 0.9, "reason": "fits", "signals": []})


def _gold_site(cls, monkeypatch, tmp_path):
    ids = _world(monkeypatch, confidential=False)
    site = cls(ids, monkeypatch, tmp_path)
    (tmp_path / "goldset.employment.jsonl").write_text(
        "\n".join(json.dumps(r) for r in TWO_ROLES) + "\n", encoding="utf-8")
    monkeypatch.setattr(site, "gold", lambda: tmp_path)
    return site


@pytest.mark.parametrize("switch_at,requests", [(1, 1), (0, 2)],
                         ids=["after the switch", "nothing changed"])
def test_a_model_checks_later_item(switch_at, requests, monkeypatch, tmp_path):
    """Two gold roles under one plan, each answered at once. The switch is pressed while the
    first is with the provider: the second role is not sent."""
    site = _gold_site(QuickScreen, monkeypatch, tmp_path)
    provider = Provider(_triage, switch_at=switch_at)
    site.drive(provider.client(), _settings())
    assert provider.named() == [True] * requests


@pytest.mark.parametrize("switch_at,requests", [(2, 2), (0, 4)],
                         ids=["after the switch", "nothing changed"])
def test_a_bench_runs_later_item(switch_at, requests, monkeypatch, tmp_path):
    """Two gold roles under one plan, one at a time. No reply here fits the schema, so each
    role makes two requests. The switch is pressed during the first role's second request: the
    second role is not sent at all."""
    site = _gold_site(Bench, monkeypatch, tmp_path)
    held = _settings()
    held.concurrency.tier2 = 1
    provider = Provider(lambda _n, _sent: EMPTY, switch_at=switch_at)
    site.drive(provider.client(), held)
    assert provider.named() == [True] * requests


# --------------------------------------------- between the plan and the first request
def _switch_after_the_plan(monkeypatch) -> None:
    """Confidential mode is turned on right after the send's plan is made, before anything
    else the send site does: the gap in which tier 2 gathers its examples, pay notes and
    resume lines, and an import numbers and codes its lines."""
    from kestrel.pipeline import _shared, tier2

    real = _shared.plan_hosted_send

    async def plan_then_switch(*a, **kw):
        plan = await real(*a, **kw)
        if plan.external and not plan.refuse:
            _turn_confidential_mode_on()
        return plan

    monkeypatch.setattr(_shared, "plan_hosted_send", plan_then_switch)
    monkeypatch.setattr(tier2, "plan_hosted_send", plan_then_switch)


def test_tier_2_sends_nothing_when_the_switch_falls_between_its_plan_and_its_first_request(
        monkeypatch, tmp_path):
    ids = _world(monkeypatch, confidential=False)
    site = Tier2(ids, monkeypatch, tmp_path)
    site.prepare()
    provider = Provider(lambda _n, _sent: EMPTY)
    client, held = provider.client(), _settings()
    with monkeypatch.context() as gap:
        _switch_after_the_plan(gap)
        site.drive(client, held)
    assert provider.bodies == [], (
        f"posts={len(provider.bodies)} named={provider.named()}: the first request went on a "
        "plan made before the switch")
    task = _task(site.task_type)
    assert task.status == "pending"
    assert errors.stop_of(task.last_error) == errors.SendStop(errors.STOP_TURNED_ON, False)
    assert errors.shown_failure(task.last_error) == errors.REFUSED_CONFIDENTIAL_CHANGED

    async def due_now(s):
        (await s.get(Task, task.id)).retry_at = None

    _db(due_now)
    site.drive(client, held)  # the next try plans with Confidential mode on
    assert provider.bodies, "the next try sent nothing, so this proves nothing"
    assert not any(provider.named()) and all(contains_live_code(b) for b in provider.bodies)


def test_an_import_sends_nothing_when_the_switch_falls_between_its_plan_and_its_first_request(
        monkeypatch, tmp_path):
    ids = _world(monkeypatch, confidential=False)
    provider = Provider(_mapped)
    _switch_after_the_plan(monkeypatch)
    proposal = Import(ids, monkeypatch, tmp_path).drive(provider.client(), None)
    assert provider.bodies == [], f"posts={len(provider.bodies)} named={provider.named()}"
    assert proposal.value is None and (
        "Confidential mode was turned on while this was sending, so Kestrel stopped it. "
        "Nothing more was sent.") in (proposal.error or "")


# ----------------------------------------------------------------------------------- scoring
def _task(task_type: str) -> Task:
    async def go(s):
        return (await s.execute(select(Task).where(Task.type == task_type))).scalars().one()

    return _db(go)


@pytest.mark.parametrize("site_cls", [Tier1, Tier2], ids=["tier 1", "tier 2"])
def test_scoring_stops_its_repair_then_the_next_try_sends_the_employer_coded(
        site_cls, monkeypatch, tmp_path):
    ids = _world(monkeypatch, confidential=False)
    site = site_cls(ids, monkeypatch, tmp_path)
    site.prepare()
    provider = Provider(lambda _n, _sent: EMPTY, switch_at=1)
    client, held = provider.client(), _settings()

    site.drive(client, held)
    assert provider.named() == [True], "the repair after the switch was sent"

    # Nothing is decided about the role, and the task is still there to be tried again.
    task = _task(site.task_type)
    assert task.status == "pending"
    assert errors.stop_of(task.last_error) == errors.SendStop(errors.STOP_TURNED_ON, True)
    assert errors.shown_failure(task.last_error) == errors.REFUSED_CONFIDENTIAL_CHANGED

    async def stage(s):
        return (await s.get(Opportunity, ids["strong"])).stage

    assert _db(stage) == site.stage

    async def due_now(s):  # the wait before a retry is not what this test is about
        (await s.get(Task, task.id)).retry_at = None

    _db(due_now)
    site.drive(client, held)
    later = provider.bodies[1:]
    assert later, "the next try sent nothing, so this proves nothing"
    assert not any(EMPLOYER in body for body in later), "the next try named the employer"
    assert all(contains_live_code(body) for body in later)
