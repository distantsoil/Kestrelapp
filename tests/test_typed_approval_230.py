"""#230 step 6: the confirmed deeper read is approved by a typed value, not a bare flag.

The rules (D-ARCH-15):
  1. pipeline/tier3.transmit_escalation passes `approval=EscalationApproval(transmission_id=...)`
     naming the FrontierTransmission row it reserved; the guard threads it to the client on the
     first attempt and the repair.
  2. The client sends a deeper read online on that approval only; anything that is not an
     EscalationApproval raises TypeError before a request is built, and an approval names a
     stored row (a positive integer id).
  3. An approval is constructed in one place under kestrel/ (transmit_escalation), and no module
     under kestrel/ passes the old untyped `allow_external` keyword except the guard's own
     threading of it to the client. Both are read from the syntax tree.

The send matrix (tests/contracts/send_matrix.json) and the request bytes are not edited by this
step: every request sent before is sent the same way, only the approval's type changed.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import httpx
import pytest
import respx
from httpx import Response
from pydantic import BaseModel
from sqlalchemy import select

from kestrel.config import get_settings
from kestrel.db.models import FrontierTransmission
from kestrel.llm.client import ChatResult, ExternalBackendError, LLMClient
from kestrel.llm.consent import EscalationApproval, escalation_confirmed
from kestrel.llm.guard import run_guarded
from kestrel.llm.seal import SealRefused
from kestrel.pipeline import tier3
from kestrel.pipeline._shared import SendPlan
from tests.test_tier3 import _RecordingClient, _seed_opp

ROOT = Path(__file__).resolve().parents[1]
KESTREL = ROOT / "kestrel"

# (file, enclosing function) -> count. The only construction of an approval.
CONSTRUCTION_SITES = {("kestrel/pipeline/tier3.py", "transmit_escalation"): 1}
# (file, enclosing function, the value passed) -> count: the exact set of calls under kestrel/
# that pass the old untyped keyword. Only the guard forwards its own parameter to the client,
# twice (the first attempt and the repair), until #230 step 9 deletes the name (D-ARCH-15).
ALLOW_EXTERNAL_SITES = {("kestrel/llm/guard.py", "run_guarded", "allow_external"): 2}

_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
_ASK = [{"role": "user", "content": "invented text for a deeper read"}]


# ------------------------------------------------------------------ the structural rules (3)


def _enclosing(tree: ast.AST) -> dict[ast.AST, str]:
    """Each node mapped to the name of the innermost function around it ("<module>" if none)."""
    owner: dict[ast.AST, str] = {}

    def walk(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = (child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
                     else name)
            owner[child] = inner
            walk(child, inner)

    walk(tree, "<module>")
    return owner


def scan_source(rel: str, source: str) -> tuple[dict, dict, list[str]]:
    """(construction sites, allow_external keyword sites, renamed imports) in one module."""
    tree = ast.parse(source)
    owner = _enclosing(tree)
    built: dict[tuple[str, str], int] = {}
    flagged: dict[tuple[str, str], int] = {}
    renamed: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(
                f, ast.Attribute) else None
            key = (rel, owner.get(node, "<module>"))
            if name == "EscalationApproval":
                built[key] = built.get(key, 0) + 1
            for kw in node.keywords:
                if kw.arg == "allow_external":
                    site = (*key, ast.unparse(kw.value))
                    flagged[site] = flagged.get(site, 0) + 1
        elif isinstance(node, ast.ImportFrom | ast.Import):
            for alias in node.names:
                if alias.name.rsplit(".", 1)[-1] == "EscalationApproval" and alias.asname and (
                        alias.asname != "EscalationApproval"):
                    renamed.append(f"{rel}:{node.lineno} imports it as {alias.asname}")
    return built, flagged, renamed


def scan_tree() -> tuple[dict, dict, list[str]]:
    built: dict = {}
    flagged: dict = {}
    renamed: list[str] = []
    for path in sorted(KESTREL.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        b, f, r = scan_source(rel, path.read_text(encoding="utf-8"))
        built.update(b)
        flagged.update(f)
        renamed.extend(r)
    return built, flagged, renamed


def test_an_approval_is_made_only_where_the_confirmation_is_reserved():
    built, _flagged, renamed = scan_tree()
    extra = {k: v for k, v in built.items() if CONSTRUCTION_SITES.get(k) != v}
    missing = {k: v for k, v in CONSTRUCTION_SITES.items() if built.get(k) != v}
    assert not extra, f"EscalationApproval is built outside transmit_escalation: {extra}"
    assert not missing, f"transmit_escalation no longer builds its approval: {missing}"
    assert renamed == [], f"EscalationApproval imported under another name: {renamed}"


def test_no_module_passes_the_untyped_flag_except_the_guards_threading():
    _built, flagged, _renamed = scan_tree()
    assert flagged == ALLOW_EXTERNAL_SITES, (
        f"allow_external passed other than by the guard's forwarding: {flagged}")


def test_the_scanner_names_a_planted_construction_and_flag():
    """The scan above would see an accident in a new module, by file and function."""
    planted = (
        "from kestrel.llm.consent import EscalationApproval as Ok\n"
        "from kestrel.llm import consent\n"
        "async def page(client):\n"
        "    a = consent.EscalationApproval(transmission_id=1)\n"
        "    await client.complete(tier='frontier', messages=[], allow_external=True)\n"
    )
    built, flagged, renamed = scan_source("kestrel/web/pages/scratch.py", planted)
    assert built == {("kestrel/web/pages/scratch.py", "page"): 1}
    assert flagged == {("kestrel/web/pages/scratch.py", "page", "True"): 1}
    assert renamed == ["kestrel/web/pages/scratch.py:1 imports it as Ok"]


# ------------------------------------------------------------------- the approval itself (2)


@pytest.mark.parametrize("bad", [0, -3, True, "7", 7.0, None])
def test_an_approval_names_a_stored_row(bad):
    with pytest.raises(ValueError, match="names a stored transmission row"):
        EscalationApproval(transmission_id=bad)


def test_only_a_typed_approval_confirms_a_deeper_read():
    assert escalation_confirmed(EscalationApproval(transmission_id=4)) is True
    assert escalation_confirmed(None) is False
    assert escalation_confirmed(None, allow_external=True) is True  # the old name, until step 9
    for stand_in in (True, 1, {"transmission_id": 4}, "approved"):
        with pytest.raises(TypeError, match="must be an EscalationApproval"):
            escalation_confirmed(stand_in)


class _Subclass(EscalationApproval):
    pass


def _stand_ins() -> list[object]:
    """Things that look like an approval and are not one: each is refused at the client."""
    from unittest.mock import MagicMock, Mock

    return [_Subclass(transmission_id=4), Mock(spec=EscalationApproval),
            MagicMock(spec_set=EscalationApproval), Mock()]


def test_a_subclass_or_a_mock_is_not_an_approval():
    for stand_in in _stand_ins():
        with pytest.raises(TypeError, match="must be an EscalationApproval"):
            escalation_confirmed(stand_in)


def _post_count(**kw) -> tuple[int, BaseException | None]:
    """Requests that reached the (mocked) online service for one frontier completion with the
    shipped settings, in which online models are off."""

    async def go() -> tuple[int, BaseException | None]:
        with respx.mock(assert_all_called=False) as router:
            route = router.post(url__regex=r"https://openrouter\.ai/.*").mock(
                return_value=Response(200, json={
                    "choices": [{"message": {"content": '{"ok": true}'},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}))
            raised: BaseException | None = None
            async with httpx.AsyncClient() as http:
                try:
                    await LLMClient(get_settings(), http=http).complete(
                        tier="frontier", schema=_SCHEMA, schema_name="probe",
                        **{"messages": _ASK, **kw})
                except (ExternalBackendError, TypeError, SealRefused) as exc:
                    raised = exc
            return route.call_count, raised

    return asyncio.run(go())


def test_the_client_sends_a_deeper_read_on_its_approval_and_on_nothing_else(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented")
    assert get_settings().llm.hosted_mode.active is False  # online models off
    # #230 step 7 review round 1 (D-ARCH-16 addendum): an approval sends only with the seal
    # reserved as the row it names. Until then this line asserted that a bare approval sent one
    # request; a bare approval now sends nothing.
    sent, raised = _post_count(approval=EscalationApproval(transmission_id=9))
    assert sent == 0 and isinstance(raised, SealRefused)

    async def still_reserved(_messages):
        return None

    asked, seal = SendPlan(external=True).seal(_ASK)
    sent, raised = _post_count(approval=EscalationApproval(transmission_id=9),
                               messages=seal.reserved(9, still_reserved).cover(asked))
    assert (sent, raised) == (1, None)
    sent, raised = _post_count()
    assert sent == 0 and isinstance(raised, ExternalBackendError)
    sent, raised = _post_count(approval=True)
    assert sent == 0 and isinstance(raised, TypeError)
    sent, raised = _post_count(approval=None)
    assert sent == 0 and isinstance(raised, ExternalBackendError)


def test_the_client_sends_nothing_for_a_subclass_or_a_mock(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-invented")
    assert get_settings().llm.hosted_mode.active is False  # online models off
    results = [_post_count(approval=stand_in) for stand_in in _stand_ins()]
    assert [sent for sent, _ in results] == [0, 0, 0, 0]
    assert all(isinstance(raised, TypeError) for _, raised in results)


# ------------------------------------------------------------------------ the threading (1)


class _Model(BaseModel):
    ok: bool


class _BadThenGood:
    """A client whose first reply fails validation, so the guard makes its one repair."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self.calls: list[dict] = []

    async def complete(self, **kw) -> ChatResult:
        self.calls.append(kw)
        content = '{"nope": 1}' if len(self.calls) == 1 else '{"ok": true}'
        return ChatResult(content=content, prompt_tokens=1, completion_tokens=1, latency_ms=1,
                          model="m")


def test_the_guard_passes_the_approval_on_the_first_attempt_and_the_repair():
    approval = EscalationApproval(transmission_id=12)
    client = _BadThenGood()
    res = asyncio.run(run_guarded(client, tier="frontier", messages=_ASK, model_cls=_Model,
                                  approval=approval))
    assert res.ok is True
    assert len(client.calls) == 2
    assert [c["approval"] for c in client.calls] == [approval, approval]
    assert [c["allow_external"] for c in client.calls] == [False, False]


def test_the_guard_passes_no_approval_keyword_when_none_was_given():
    client = _BadThenGood()
    asyncio.run(run_guarded(client, tier="frontier", messages=_ASK, model_cls=_Model))
    assert len(client.calls) == 2
    assert ["approval" in c for c in client.calls] == [False, False]


async def test_the_deeper_read_is_approved_by_its_reserved_row(sm, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    async with sm() as s:
        oid = await _seed_opp(s)
    settings = get_settings()
    async with sm() as s:
        preview = await tier3.build_escalation_preview(s, settings, oid)
    client = _RecordingClient(settings)
    async with sm() as s:
        res = await tier3.transmit_escalation(
            s, client, settings, oid, confirmation_token=preview.confirmation_token)
        assert res.sent is True
        rows = (await s.execute(select(FrontierTransmission))).scalars().all()
    assert len(rows) == 1
    assert len(client.calls) >= 1
    for call in client.calls:
        assert call["approval"] == EscalationApproval(transmission_id=rows[0].id)
        assert call["allow_external"] is False
