"""The seal (#230 step 7, D-ARCH-16): the proof that one send was decided by the plan that read
Confidential mode.

Invariant: no request carrying the person's text leaves for an online provider unless the plan
that read Confidential mode produced its seal, the repair and the retry included.

How it holds:
- A `Seal` is made in one place, `pipeline._shared.SendPlan.seal`, from the plan's own decision
  (does the send leave the machine, is it refused) and from the exact messages it coded. It
  carries a digest of those messages.
- Every call into the guard passes its seal (`seal=`). The guard refuses a refused plan's seal,
  or one that does not cover the messages it was handed, before the client is called at all.
- Each request the guard makes (the first attempt, a retry, the repair) is covered again
  through `Seal.cover`: what the guard added is coded with the plan's code book and the result
  gets a new seal for exactly those messages. The messages and their seal travel to the client
  as one value (`SealedMessages`), so the client cannot be handed one without the other and a
  client double with a fixed signature keeps working.
- At the door (`egress.send`, an inference request to an external backend) the seal is checked
  against the messages the request body was built from: a refused plan, a plan that decided
  the send stays on this computer, messages that changed after they were sealed, or a deeper
  read whose reservation no longer holds all raise `SealRefused` and nothing is sent.

Messages that reach the client with no seal at all are not judged here: only callers outside
kestrel/ (tests that call the client or the guard directly) do that, and
tests/test_seal_230.py holds every call into the guard in kestrel/ to passing one. The threat
model is accidents by a future contributor (D-PROC-12): a seal is not a secret and nothing here
is hardened against someone building one on purpose.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any


class SealRefused(Exception):  # noqa: N818 - the name says what happened
    """The door refused a request its seal does not cover; nothing was sent. `refusal` is the
    reason in the send plan's own words. Deliberately not a ValueError or an httpx error, so no
    caller reads it as a provider's answer or a failed connection."""

    def __init__(self, refusal: str, why: str) -> None:
        super().__init__(f"{refusal} ({why}); nothing was sent")
        self.refusal = refusal
        self.why = why


def digest(messages: list[dict]) -> str:
    """What a seal covers: these messages, in this order, byte for byte."""
    text = json.dumps(list(messages), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Reservation:
    """The stored row a confirmed deeper read was reserved as (`transmission_id`), and the
    fresh read of that row (`check`): given the messages about to go, it answers None while the
    row still reserves exactly that payload, else the refusal."""

    transmission_id: int
    check: Callable[[list[dict]], Awaitable[str | None]]


@dataclass(frozen=True)
class Seal:
    """One plan's decision for one exact list of messages.

    external: the plan decided this send leaves the machine (it read Confidential mode).
    refuse: the plan refused the send; nothing covered by this seal may go anywhere.
    broken: the plan's words for a send its seal does not cover.
    digest: the messages this seal covers.
    book: the code book the messages were coded with (kestrel.privacy.CodeBook), or None.
    reservation: set only for a confirmed deeper read (pipeline/tier3.transmit_escalation).
    codes_schema: the guard also codes the request's schema with the book (D-PRIV-804). False
        only for the model check's quick screen, whose requests stay as they were (D-ARCH-17).
    """

    external: bool
    refuse: str | None
    broken: str
    digest: str
    book: Any = None
    reservation: Reservation | None = None
    codes_schema: bool = True

    def problem(self, messages: list[dict]) -> str | None:
        """Why these messages may not be handed on under this seal, or None: the plan refused,
        or they are not the messages it sealed."""
        if self.refuse:
            return self.refuse
        if digest(messages) != self.digest:
            return self.broken
        return None

    def cover(self, messages: list[dict]) -> SealedMessages:
        """The messages one request sends, with a new seal for exactly them. What the caller
        added since the plan sealed (the guard's quoted reply, its error, its loop rule) is
        coded with the plan's code book first; messages that are coded already do not change."""
        encode = getattr(self.book, "encode_messages", None)
        sent = encode(messages) if encode is not None else messages
        return SealedMessages(sent, replace(self, digest=digest(sent)))

    def schema_as_written(self) -> Seal:
        """This seal for a caller whose request schema goes as written, as it did before the
        seal: the model check's quick screen only (D-ARCH-17). Replies are restored and checked
        and the repair is coded as for any seal."""
        return replace(self, codes_schema=False)

    def reserved(
        self, transmission_id: int, check: Callable[[list[dict]], Awaitable[str | None]],
    ) -> Seal:
        """This seal bound to the stored row its confirmation reserved: every request under it
        reads the row again first (`check`)."""
        return replace(self, reservation=Reservation(transmission_id, check))

    async def check(self, messages: list[dict], *, approval: Any = None) -> None:
        """The door's question, immediately before an inference request to an external backend:
        raises SealRefused unless this seal covers `messages` for a send that leaves the
        machine. A seal reserved as a stored row has that row read again for every request
        under it, whether or not the caller passed an approval. `approval` is the request's
        EscalationApproval when it is a confirmed deeper read: it must name that same row."""
        if self.refuse:
            raise SealRefused(self.refuse, "the send plan refused this send")
        if not self.external:
            raise SealRefused(self.broken, "the send plan decided this send stays on this "
                                           "computer, and it is going to an online provider")
        if digest(messages) != self.digest:
            raise SealRefused(self.broken, "the messages changed after the send plan sealed them")
        held = self.reservation
        if approval is not None and (
            held is None or held.transmission_id != getattr(approval, "transmission_id", None)
        ):
            raise SealRefused(self.broken, "the approval does not name the request this seal "
                                           "was reserved for")
        if held is not None:
            gone = await held.check(messages)
            if gone is not None:
                raise SealRefused(gone, "the reserved request no longer holds")


class SealedMessages(list):
    """The messages of one request and the seal that covers them, as one value. A plain list to
    everything that reads messages; `seal_of` gives the seal back."""

    seal: Seal

    def __init__(self, messages: list[dict], seal: Seal) -> None:
        super().__init__(messages)
        self.seal = seal


def seal_of(messages: object) -> Seal | None:
    """The seal these messages travel with, or None for a plain list (a caller outside
    kestrel/ that built no plan). The type is checked exactly, as an approval's is."""
    return messages.seal if type(messages) is SealedMessages else None


async def check_at_the_door(messages: list[dict], *, approval: Any = None) -> None:
    """`Seal.check` for the messages a request body was built from, when they carry a seal.
    An approval that arrives with no seal has no reserved row to be read against, so it is not
    a confirmed deeper read: nothing is sent."""
    seal = seal_of(messages)
    if seal is not None:
        await seal.check(messages, approval=approval)
    elif approval is not None:
        from kestrel.llm.consent import ESCALATION_NOT_CONFIRMED

        raise SealRefused(ESCALATION_NOT_CONFIRMED,
                          "the approval came with no seal reserved for its request")
