"""The arguments of a confirmed deeper read, for a test that calls the client or the guard itself.

A request reaches an online service outside Hosted mode only with an `EscalationApproval` and the
seal reserved as the same row (#230 steps 6 and 7). pipeline/tier3.transmit_escalation is the one
place the app makes them; these two functions make the same pair for an invented row, so a test
of what happens after the send does not have to seed and confirm a role first.
"""

from __future__ import annotations

from typing import Any

from kestrel.llm.consent import EscalationApproval
from kestrel.pipeline._shared import SendPlan

ROW = 9  # an invented transmission row


async def _still_reserved(_messages: list[dict]) -> None:
    return None


def approved_guard(messages: list[dict]) -> dict[str, Any]:
    """`messages`, `seal` and `approval` for `run_guarded`."""
    sent, seal = SendPlan(external=True).seal(messages)
    return {"messages": sent, "seal": seal.reserved(ROW, _still_reserved),
            "approval": EscalationApproval(transmission_id=ROW)}


def approved_call(messages: list[dict]) -> dict[str, Any]:
    """`messages` (carrying their seal) and `approval` for `LLMClient.complete`."""
    args = approved_guard(messages)
    return {"messages": args["seal"].cover(args["messages"]), "approval": args["approval"]}
