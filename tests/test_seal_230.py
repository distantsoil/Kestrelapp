"""#230 step 7: the seal.

INVARIANT: no request carrying the person's text leaves for an online provider unless the plan
that read Confidential mode produced its seal, the repair and the retry included.

The rules (D-ARCH-16), and where each is held:
  1. Structure. Every call into the guard under kestrel/ passes `seal=`, a seal is made only by
     `SendPlan.seal`, a plan only by `plan_hosted_send`, and the few calls that change a seal
     or a plan (`reserved`, `as_written`) sit where they are listed. Read from the syntax tree.
  2. The guard. A refused plan's seal, or a seal that does not cover the messages handed over,
     returns the plan's refusal and the client is never called.
  3. The door. An inference request to an online provider whose messages carry a seal is sent
     only when that seal covers exactly those messages for a send that leaves the machine: a
     refused plan, a plan that decided the send stays on this computer, and messages changed
     after sealing send nothing. The repair is covered by its own new seal.
  4. The deeper read. Its approval is bound to the stored row its confirmation reserved: the row
     is read again before every request, and a row that is missing, no longer pending (the
     approval is spent), or holds another payload sends nothing.

The send matrix and the request bytes are not edited by this step: every request sent before is
sent the same way. Threat model: accidents by a future contributor (D-PROC-12); a seal is not a
secret. All names and text are invented. Nothing reaches the network.
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import select, update

from kestrel.config import HostedMode, get_settings, load_settings
from kestrel.db.models import FrontierTransmission
from kestrel.llm import egress
from kestrel.llm.client import ChatResult, LLMClient
from kestrel.llm.consent import EscalationApproval
from kestrel.llm.guard import run_guarded
from kestrel.llm.seal import Seal, SealedMessages, SealRefused, digest, seal_of
from kestrel.pipeline import _shared, tier3
from kestrel.pipeline._shared import HOSTED_REFUSAL, UNREADABLE_REFUSAL, SendPlan
from kestrel.privacy import Employer, EmployerMap
from tests.test_tier3 import _seed_opp

pytestmark = pytest.mark.usefixtures("_isolate_data_home")

ROOT = Path(__file__).resolve().parents[1]
KESTREL = ROOT / "kestrel"

EMPLOYER = "Invented Quillfeather Works"
KEY = "sk-or-v1-invented-seal-key-000000000000000000"
MODEL = "vendor/invented-seal-model"
ASK = [{"role": "system", "content": "Answer in JSON."},
       {"role": "user", "content": f"I run the night desk at {EMPLOYER}."}]

# ------------------------------------------------------------------------- 1. the structure
GUARD_CALLS = ("run_prompt", "run_guarded", "run_doc_select")
# (file, enclosing function, guard call, the value passed as seal=): the twelve entry points.
# The only None is the wrapper's branch for a client double that holds no settings and so
# cannot be routed anywhere online.
RESERVED = ("preview.seal.reserved(trans.id, _still_reserved(session, trans.id, "
            "preview.confirmation_token, preview.messages))")
ENTRY_POINTS = {
    ("kestrel/bench/check.py", "_quick_screen", "run_prompt", "seal.schema_as_written()"): 1,
    ("kestrel/bench/harness.py", "_run_item", "run_prompt", "seal"): 1,
    ("kestrel/docs/assess.py", "assess_master", "run_guarded", "seal"): 1,
    ("kestrel/docs/imports.py", "_ask", "run_prompt", "seal"): 1,
    ("kestrel/docs/select.py", "select_config", "run_doc_select", "seal"): 1,
    ("kestrel/llm/guard.py", "run_prompt", "run_guarded", "seal"): 1,
    ("kestrel/llm/guard.py", "run_doc_select", "run_guarded", "seal"): 1,
    ("kestrel/pipeline/_shared.py", "run_prompt_hosted", "run_prompt", "None"): 1,
    ("kestrel/pipeline/_shared.py", "run_prompt_hosted", "run_prompt", "seal"): 1,
    ("kestrel/pipeline/tier1.py", "handle_t1", "run_prompt", "seal"): 1,
    ("kestrel/pipeline/tier2.py", "handle_t2", "run_prompt", "seal"): 1,
    ("kestrel/pipeline/tier3.py", "transmit_escalation", "run_guarded", RESERVED): 1,
}
# (the name called, file, enclosing function) -> count: the only places each is called under
# kestrel/. `seal` is the plan's method; the guard's two functions only pass their parameter on.
ONLY_HERE = {
    ("Seal", "kestrel/pipeline/_shared.py", "seal"): 2,
    ("SealedMessages", "kestrel/llm/seal.py", "cover"): 1,
    ("encode_send", "kestrel/pipeline/_shared.py", "seal"): 1,
    ("HostedPlan", "kestrel/pipeline/_shared.py", "plan_hosted_send"): 6,
    ("SendPlan", "kestrel/pipeline/_shared.py", "as_written"): 1,
    ("as_written", "kestrel/docs/imports.py", "propose_import"): 1,
    ("reserved", "kestrel/pipeline/tier3.py", "transmit_escalation"): 1,
    ("schema_as_written", "kestrel/bench/check.py", "_quick_screen"): 1,
    ("seal", "kestrel/bench/check.py", "_quick_screen"): 1,
    ("seal", "kestrel/bench/harness.py", "_run_item"): 1,
    ("seal", "kestrel/docs/assess.py", "assess_master"): 1,
    ("seal", "kestrel/docs/imports.py", "_ask"): 1,
    ("seal", "kestrel/docs/select.py", "select_config"): 1,
    ("seal", "kestrel/pipeline/_shared.py", "run_prompt_hosted"): 1,
    ("seal", "kestrel/pipeline/tier1.py", "handle_t1"): 1,
    ("seal", "kestrel/pipeline/tier2.py", "handle_t2"): 1,
    ("seal", "kestrel/pipeline/tier3.py", "build_escalation_preview"): 1,
}
WATCHED = {name for name, _file, _fn in ONLY_HERE}


def _enclosing(tree: ast.AST) -> dict[ast.AST, str]:
    owner: dict[ast.AST, str] = {}

    def walk(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = (child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
                     else name)
            owner[child] = inner
            walk(child, inner)

    walk(tree, "<module>")
    return owner


def scan_source(rel: str, source: str) -> tuple[dict, dict]:
    """(guard calls with the seal each passes, calls of the watched names) in one module."""
    tree = ast.parse(source)
    owner = _enclosing(tree)
    entries: dict[tuple[str, str, str, str], int] = {}
    made: dict[tuple[str, str, str], int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        where = owner.get(node, "<module>")
        if name in GUARD_CALLS:
            passed = {k.arg: ast.unparse(k.value) for k in node.keywords}.get(
                "seal", "<no seal>")
            key = (rel, where, name, passed)
            entries[key] = entries.get(key, 0) + 1
        if name in WATCHED:
            made[(name, rel, where)] = made.get((name, rel, where), 0) + 1
    return entries, made


def scan_tree() -> tuple[dict, dict]:
    entries: dict = {}
    made: dict = {}
    for path in sorted(KESTREL.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        e, m = scan_source(rel, path.read_text(encoding="utf-8"))
        entries.update(e)
        made.update(m)
    return entries, made


def test_every_call_into_the_guard_passes_its_seal():
    entries, _made = scan_tree()
    extra = {k: v for k, v in entries.items() if ENTRY_POINTS.get(k) != v}
    missing = {k: v for k, v in ENTRY_POINTS.items() if entries.get(k) != v}
    assert not extra, (
        f"a call into the guard that is not a listed entry point with its seal: {extra}. Seal "
        "the messages with the plan that decided the send (SendPlan.seal) and pass seal=.")
    assert not missing, f"a listed entry point no longer calls the guard this way: {missing}"
    assert len(ENTRY_POINTS) == 12


def test_a_seal_and_a_plan_are_made_only_in_their_one_place():
    _entries, made = scan_tree()
    extra = {k: v for k, v in made.items() if ONLY_HERE.get(k) != v}
    missing = {k: v for k, v in ONLY_HERE.items() if made.get(k) != v}
    assert not extra, f"made or changed outside its one place: {extra}"
    assert not missing, f"no longer made where it is listed: {missing}"


def test_the_scanner_names_a_planted_send_and_a_planted_seal():
    planted = (
        "from kestrel.llm.guard import run_prompt\n"
        "from kestrel.llm.seal import Seal\n"
        "from kestrel.pipeline._shared import SendPlan, encode_send\n"
        "async def page(client, spec, messages, plan):\n"
        "    sent, book = encode_send(messages, plan.mapping)\n"
        "    own = Seal(external=True, refuse=None, broken='', digest='')\n"
        "    await run_prompt(client, spec, sent, reply_filter=book)\n"
        "    await run_prompt(client, spec, sent, seal=own)\n"
        "    return SendPlan(external=True).as_written()\n"
    )
    entries, made = scan_source("kestrel/web/pages/scratch.py", planted)
    site = ("kestrel/web/pages/scratch.py", "page")
    assert entries == {(*site, "run_prompt", "<no seal>"): 1, (*site, "run_prompt", "own"): 1}
    assert made == {("encode_send", *site): 1, ("Seal", *site): 1, ("SendPlan", *site): 1,
                    ("as_written", *site): 1}


# -------------------------------------------------------------------------------- the plans
def _map() -> EmployerMap:
    return EmployerMap([Employer(name=EMPLOYER, shown_as="a print workshop")])


def _online_plan() -> SendPlan:
    return SendPlan(external=True, mapping=_map())


def test_the_plan_seals_exactly_the_coded_messages():
    sent, seal = _online_plan().seal(ASK)
    assert EMPLOYER not in json.dumps(sent)
    assert seal.external is True and seal.refuse is None
    assert seal.digest == digest(sent)
    assert seal.problem(sent) is None
    assert seal.problem(ASK) == UNREADABLE_REFUSAL  # the uncoded text is not what was sealed
    assert seal.book.decode(sent[1]["content"]) == ASK[1]["content"]


def test_a_refused_plan_seals_nothing_for_sending():
    sent, seal = SendPlan(external=True, refuse=HOSTED_REFUSAL).seal(ASK)
    assert sent == ASK
    assert seal.problem(sent) == HOSTED_REFUSAL


def test_as_written_lifts_only_the_no_employer_refusal():
    lifted = SendPlan(external=True, refuse=HOSTED_REFUSAL).as_written()
    assert (lifted.external, lifted.refuse, bool(lifted.mapping)) == (True, None, False)
    other = SendPlan(external=True, refuse=UNREADABLE_REFUSAL)
    assert other.as_written() is other
    plain = _online_plan()
    assert plain.as_written() is plain


def test_the_old_names_are_the_plan():
    assert _shared.HostedPlan is SendPlan
    sent, book = _shared.encode_send(ASK, _map())
    assert EMPLOYER not in json.dumps(sent)
    assert book.decode(sent[1]["content"]) == ASK[1]["content"]


# -------------------------------------------------------------------------- 2. at the guard
class _Answer(BaseModel):
    ok: bool


class _Double:
    """A client double: records what the guard hands it. First reply invalid, then valid."""

    def __init__(self) -> None:
        self.settings = get_settings()
        self.calls: list[dict] = []

    async def complete(self, **kw) -> ChatResult:
        self.calls.append(kw)
        content = '{"nope": 1}' if len(self.calls) == 1 else '{"ok": true}'
        return ChatResult(content=content, prompt_tokens=1, completion_tokens=1, latency_ms=1,
                          model="m")


def _guard(client, messages, seal, **kw):
    return asyncio.run(run_guarded(client, tier="tier2", messages=messages, model_cls=_Answer,
                                   seal=seal, **kw))


def test_a_refused_plans_messages_handed_to_the_guard_are_not_sent():
    sent, seal = SendPlan(external=True, refuse=HOSTED_REFUSAL).seal(ASK)
    client = _Double()
    res = _guard(client, sent, seal)
    assert client.calls == []
    assert (res.ok, res.refused, res.egressed, res.error) == (False, True, False, HOSTED_REFUSAL)


def test_messages_the_seal_does_not_cover_are_not_sent():
    _sent, seal = _online_plan().seal(ASK)
    client = _Double()
    res = _guard(client, ASK, seal)  # the uncoded messages, with the coded ones' seal
    assert client.calls == []
    assert (res.ok, res.refused, res.error) == (False, True, UNREADABLE_REFUSAL)


def test_each_request_the_guard_makes_carries_its_own_seal():
    sent, seal = _online_plan().seal(ASK)
    client = _Double()
    res = _guard(client, sent, seal)
    assert res.ok is True and res.repaired is True
    first, repair = (c["messages"] for c in client.calls)
    assert first == sent and len(repair) == len(sent) + 2
    assert [type(m) for m in (first, repair)] == [SealedMessages, SealedMessages]
    assert seal_of(first).digest == digest(first) == seal.digest
    assert seal_of(repair).digest == digest(repair)
    assert seal_of(repair).digest != seal.digest  # the repair needed a new seal
    assert ["seal" in c for c in client.calls] == [False, False]  # no new keyword for a double


def test_a_caller_with_no_seal_hands_the_client_its_own_list():
    client = _Double()
    res = _guard(client, ASK, None)
    assert res.ok is True
    assert client.calls[0]["messages"] is ASK
    assert seal_of(client.calls[1]["messages"]) is None


# --------------------------------------------------------------------------- 3. at the door
def _online_settings():
    settings = load_settings()
    backend = settings.llm.backends["frontier"].model_copy(update={"api_key": KEY})
    settings.llm.backends["frontier"] = backend
    settings.llm.tiers["tier2"] = settings.llm.tiers["tier2"].model_copy(
        update={"backend": "frontier", "model": MODEL})
    settings.llm.hosted_mode = HostedMode(
        enabled=True, acknowledged_at="2026-10-01T00:00:00+00:00",
        acknowledged_terms=HostedMode().disclosure_terms())
    return settings


def _reply(content: str) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "invented", "model": MODEL,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1}})


class _Wire:
    """Every request the real client makes, answered with an invented reply."""

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.seen: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return _reply(self.replies.pop(0) if self.replies else '{"ok": true}')

    def bodies(self) -> list[list[dict]]:
        return [json.loads(r.content)["messages"] for r in self.seen]


def _through_the_guard(messages, seal, *replies):
    wire = _Wire(*replies)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handler)) as http:
            return await run_guarded(LLMClient(_online_settings(), http=http), tier="tier2",
                                     messages=messages, model_cls=_Answer, seal=seal)

    return asyncio.run(go()), wire


def _straight_to_the_client(messages, **kw):
    """One completion on the real client with these messages; (requests sent, what it raised)."""
    wire = _Wire()

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handler)) as http:
            try:
                await LLMClient(_online_settings(), http=http).complete(
                    tier="tier2", messages=messages, schema_name="seal_probe", **kw)
            except SealRefused as exc:
                return exc
        return None

    raised = asyncio.run(go())
    return len(wire.seen), raised


def _user_text(body: list[dict]) -> str:
    return "\n".join(m["content"] for m in body if m["role"] != "system")


def test_a_sealed_send_goes_out_coded_and_its_repair_too():
    sent, seal = _online_plan().seal(ASK)
    res, wire = _through_the_guard(sent, seal, f"I think you mean {EMPLOYER}.", '{"ok": true}')
    assert res.ok is True and res.repaired is True
    first, repair = wire.bodies()
    assert _user_text(first) == sent[1]["content"]
    assert len(repair) == len(first) + 2
    assert all(EMPLOYER.encode() not in r.content for r in wire.seen)


def test_the_door_refuses_a_plan_that_decided_the_send_stays_here():
    """KF-030: a plan made from other settings than the client that sends says "local" and
    read nothing; its seal does not let the online client send."""
    sent, seal = SendPlan().seal(ASK)
    assert seal.external is False
    res, wire = _through_the_guard(sent, seal)
    assert wire.seen == []
    assert (res.ok, res.refused, res.egressed, res.error) == (
        False, True, False, UNREADABLE_REFUSAL)


def test_the_door_refuses_a_refused_plans_seal_even_past_the_guard():
    sent, seal = SendPlan(external=True, refuse=HOSTED_REFUSAL).seal(ASK)
    count, raised = _straight_to_the_client(SealedMessages(sent, seal))
    assert count == 0
    assert isinstance(raised, SealRefused) and raised.refusal == HOSTED_REFUSAL


def test_the_door_refuses_messages_changed_after_they_were_sealed():
    sent, seal = _online_plan().seal(ASK)
    covered = seal.cover(sent)
    count, raised = _straight_to_the_client(covered)
    assert (count, raised) == (1, None)
    covered.append({"role": "user", "content": f"One more thing about {EMPLOYER}."})
    count, raised = _straight_to_the_client(covered)
    assert count == 0
    assert isinstance(raised, SealRefused) and raised.refusal == UNREADABLE_REFUSAL


def test_a_repair_that_is_not_covered_again_is_not_sent(monkeypatch):
    """The first attempt goes; a repair whose messages still travel under the first attempt's
    seal (the guard's own accident) is stopped at the door, and reads as a refusal."""
    sent, seal = _online_plan().seal(ASK)
    real = Seal.cover

    def stale(self, messages):
        covered = real(self, messages)
        return SealedMessages(covered, seal)  # always the first seal, never a new one

    monkeypatch.setattr(Seal, "cover", stale)
    res, wire = _through_the_guard(sent, seal, "not json", '{"ok": true}')
    assert len(wire.seen) == 1
    # The first request went, so the plan's refusal line (whose words say nothing was sent) is
    # not what is stored: the typed stop after a send is (D-UI-993 amendment 6).
    from kestrel import errors

    stop = errors.SendStop(errors.STOP_PLAN_REFUSED, True)
    assert (res.ok, res.refused, res.egressed, res.error, res.stop) == (
        False, True, True, stop.line, stop)
    assert "nothing was sent" not in errors.refused_send_words(res.error).lower()


def test_only_an_inference_request_hands_the_door_sealed_messages():
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(_Wire().handler)) as http:
            await egress.send(http, "https://openrouter.ai/api/v1/models", purpose="key_check",
                              method="GET", covered=list(ASK))

    with pytest.raises(egress.NoPurpose, match="only an inference request"):
        asyncio.run(go())


def test_a_plain_list_at_the_client_is_not_judged_by_the_seal():
    """What this step leaves as it was: a caller outside kestrel/ that hands the client a plain
    list (the request-bytes record does) sends as before. Every caller under kestrel/ reaches
    the client through the guard with a seal (the structure tests above)."""
    count, raised = _straight_to_the_client(list(ASK))
    assert (count, raised) == (1, None)


# ----------------------------------------------------------------------- 4. the deeper read
BAD = '{"nope": 1}'


def _deeper_read_client(http):
    return LLMClient(get_settings(), http=http)


async def _confirmed(sm, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    async with sm() as s:
        oid = await _seed_opp(s)
        preview = await tier3.build_escalation_preview(s, get_settings(), oid)
    return oid, preview


async def test_a_deeper_read_reads_its_reserved_row_before_every_request(sm, monkeypatch):
    oid, preview = await _confirmed(sm, monkeypatch)
    checks: list[int] = []
    real = tier3._still_reserved

    def counted(session, transmission_id, token, confirmed):
        inner = real(session, transmission_id, token, confirmed)

        async def check(messages):
            checks.append(len(messages))
            return await inner(messages)

        return check

    monkeypatch.setattr(tier3, "_still_reserved", counted)
    wire = _Wire(BAD, BAD)
    async with sm() as s, httpx.AsyncClient(transport=httpx.MockTransport(wire.handler)) as http:
        res = await tier3.transmit_escalation(
            s, _deeper_read_client(http), get_settings(), oid,
            confirmation_token=preview.confirmation_token)
    assert res.sent is True and res.quarantined is True
    assert len(wire.seen) == 2  # the attempt and its repair, as before this step
    assert checks == [len(preview.messages), len(preview.messages) + 2]
    assert wire.bodies()[0] == preview.messages


async def test_a_spent_reservation_stops_the_repair(sm, monkeypatch):
    """Single use: once the row is no longer pending, nothing more goes under its approval."""
    oid, preview = await _confirmed(sm, monkeypatch)
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        async with sm() as other:  # the row is recorded as sent while the reply is on its way
            await other.execute(update(FrontierTransmission).values(status="sent"))
            await other.commit()
        return _reply(BAD)

    async with sm() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await tier3.transmit_escalation(
            s, _deeper_read_client(http), get_settings(), oid,
            confirmation_token=preview.confirmation_token)
        row = (await s.execute(select(FrontierTransmission))).scalars().one()
    assert len(seen) == 1  # the repair was not sent
    assert res.error == tier3._already_sent(row.id, "sent")
    assert row.egressed is True


async def _door(sm, monkeypatch, *, approval_for=None, reserve=True, status="pending",
                payload=None, after=()):
    """One completion on the real client under a deeper read's seal, with a stored row in the
    given state; (requests sent, what the door raised)."""
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    token = "invented-confirmation-token"
    sent, seal = SendPlan(external=True).seal(ASK)
    wire = _Wire()
    async with sm() as s:
        oid = await _seed_opp(s)
        row = FrontierTransmission(
            opportunity_id=oid, provider="frontier", base_url="https://openrouter.ai/api/v1",
            model=MODEL, confidential=False, payload=sent if payload is None else payload,
            payload_sha256=token, prompt_tokens_estimate=1, status=status)
        s.add(row)
        await s.commit()
        if reserve:
            seal = seal.reserved(row.id, tier3._still_reserved(s, row.id, token, sent))
        approval = EscalationApproval(transmission_id=approval_for or row.id)
        raised = None
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handler)) as http:
            try:
                await _deeper_read_client(http).complete(
                    tier="frontier", messages=seal.cover([*sent, *after]),
                    schema_name="seal_probe", approval=approval)
            except SealRefused as exc:
                raised = exc
        return len(wire.seen), raised, row.id


async def test_the_door_sends_a_deeper_read_reserved_as_its_row(sm, monkeypatch):
    count, raised, _id = await _door(sm, monkeypatch)
    assert (count, raised) == (1, None)


async def test_an_approval_for_another_row_sends_nothing(sm, monkeypatch):
    count, raised, _id = await _door(sm, monkeypatch, approval_for=987654)
    assert count == 0
    assert isinstance(raised, SealRefused) and raised.refusal == UNREADABLE_REFUSAL


async def test_an_approval_with_a_seal_that_reserved_no_row_sends_nothing(sm, monkeypatch):
    count, raised, _id = await _door(sm, monkeypatch, reserve=False)
    assert count == 0
    assert isinstance(raised, SealRefused) and raised.refusal == UNREADABLE_REFUSAL


@pytest.mark.parametrize("status", ["sent", "failed", "quarantined"])
async def test_a_row_that_is_no_longer_pending_sends_nothing(sm, monkeypatch, status):
    count, raised, row_id = await _door(sm, monkeypatch, status=status)
    assert count == 0
    assert isinstance(raised, SealRefused)
    assert raised.refusal == tier3._already_sent(row_id, status)


async def test_a_row_holding_another_payload_sends_nothing(sm, monkeypatch):
    other = [{"role": "user", "content": "an invented, different payload"}]
    count, raised, _id = await _door(sm, monkeypatch, payload=other)
    assert count == 0
    assert isinstance(raised, SealRefused)
    assert raised.refusal == tier3.NOT_THE_CONFIRMED_PAYLOAD


async def test_a_row_that_is_not_stored_sends_nothing(sm, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    async with sm() as s:
        check = tier3._still_reserved(s, 424242, "invented-confirmation-token", ASK)
        assert await check(ASK) == tier3.NOT_THE_CONFIRMED_PAYLOAD


# ------------------------------------------------- review round 1 (D-ARCH-16 addendum)
async def test_a_typed_approval_with_no_seal_sends_nothing(monkeypatch):
    """An approval names a reserved row; one that arrives with plain messages (no seal, so no
    reservation to read) is not a confirmed deeper read."""
    from kestrel.llm.consent import ESCALATION_NOT_CONFIRMED

    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    wire = _Wire()
    raised = None
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handler)) as http:
        try:
            await _deeper_read_client(http).complete(
                tier="frontier", messages=list(ASK), schema_name="seal_probe",
                approval=EscalationApproval(transmission_id=9))
        except SealRefused as exc:
            raised = exc
    assert len(wire.seen) == 0
    assert isinstance(raised, SealRefused) and raised.refusal == ESCALATION_NOT_CONFIRMED


def test_a_reserved_seal_reads_its_row_even_when_the_approval_is_left_out():
    """The row check follows the request's seal, not the presence of an approval argument: a
    caller that forgets the approval while online models are on cannot skip it."""
    asked: list[int] = []

    async def spent(messages):
        asked.append(len(messages))
        return tier3._already_sent(7, "sent")

    sent, seal = SendPlan(external=True).seal(ASK)
    covered = seal.reserved(7, spent).cover(sent)
    count, raised = _straight_to_the_client(covered)  # tier2, online models on, no approval
    assert asked == [len(sent)]
    assert count == 0
    assert isinstance(raised, SealRefused)
    assert raised.refusal == tier3._already_sent(7, "sent")


async def test_a_stored_payload_cut_short_stops_the_repair(sm, monkeypatch):
    """The stored row must still hold the whole confirmed payload, not only a start of it."""
    oid, preview = await _confirmed(sm, monkeypatch)
    assert len(preview.messages) == 2
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        async with sm() as other:  # the pending row loses its last message
            await other.execute(update(FrontierTransmission).values(
                payload=preview.messages[:1]))
            await other.commit()
        return _reply(BAD)

    async with sm() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        res = await tier3.transmit_escalation(
            s, _deeper_read_client(http), get_settings(), oid,
            confirmation_token=preview.confirmation_token)
    assert len(seen) == 1  # the repair was not sent
    assert res.error == tier3.NOT_THE_CONFIRMED_PAYLOAD


async def test_a_row_holding_only_a_start_of_the_payload_sends_nothing(sm, monkeypatch):
    sent, _seal = SendPlan(external=True).seal(ASK)
    count, raised, _id = await _door(sm, monkeypatch, payload=sent[:1])
    assert count == 0
    assert isinstance(raised, SealRefused)
    assert raised.refusal == tier3.NOT_THE_CONFIRMED_PAYLOAD


_REPLY = {"role": "assistant", "content": "an invented reply"}
_INSTRUCTION = {"role": "user", "content": "an invented instruction"}


async def test_the_repairs_two_messages_may_follow_the_confirmed_payload(sm, monkeypatch):
    count, raised, _id = await _door(sm, monkeypatch, after=(_REPLY, _INSTRUCTION))
    assert (count, raised) == (1, None)


async def test_anything_else_after_the_confirmed_payload_sends_nothing(sm, monkeypatch):
    count, raised, _id = await _door(sm, monkeypatch, after=(_INSTRUCTION,))
    assert count == 0
    assert isinstance(raised, SealRefused)
    assert raised.refusal == tier3.NOT_THE_CONFIRMED_PAYLOAD
