"""The one mark of an online send on its queued task (D-QUEUE-40021).

`task.payload["send_started"]` says whether the task's text may have left this computer:
- true: a request went out and its result is not saved. A quit or crash now cut the send off.
- "ended": something went out earlier, and that send is over (answered or held, or
  a scoring or model check request that failed).
- false: the task has run and nothing has left.
- missing: a row from before the mark, or one no worker has taken (`may_have_sent`).

`TaskQueue.lease` puts the leased task here, and the doorway (kestrel/llm/egress.py) sets the mark
immediately before a request to an external backend. It lives in this layer because the doorway
may not import the queue."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

KEY = "send_started"
ENDED = "ended"
# Work one press asked for. Cut off after its text left, it is closed and the person is asked
# again. Scoring and the model check keep their run's approval and resume (D-QUEUE-40023).
ASKS_AGAIN = frozenset({
    "title_suggestions", "build_stories", "interview_questions", "org_research", "org_contacts",
    "follow_up", "org_summary",
})
# Every kind the queue marks. The cover letter and the tailored resume clear their own mark.
KINDS = ASKS_AGAIN | {"t1", "t2", "bench"}
NO_ANSWER = "it stopped before it finished"  # it left, and no answer came back (D-QUEUE-40025)
STOPPED = f"{NO_ANSWER} (Kestrel was closed or crashed)"
# A row this close to its creation was never leased, held or retried: those writes move
# updated_at. The two stamps of a new row are taken one after the other.
UNTOUCHED_S = 1.0


class SendMark:
    """The leased task's mark. `write` stores a value on the row (None removes the key) and is
    False when the lease is no longer ours."""

    def __init__(
        self, task_id: int, write: Callable[[Any], Awaitable[bool]], before: Any
    ) -> None:
        self.task_id, self._write, self._before = task_id, write, before
        self._lock = asyncio.Lock()
        self._out = 0  # requests of this lease that left, or may have
        self._on = False
        self.unanswered = False  # a request of this lease left, or may have, and got no answer

    async def sending(self) -> bool:
        """Set the mark before a request. False: the task is not ours, so nothing may be sent."""
        async with self._lock:
            if not self._on:
                if not await self._write(True):
                    return False
                self._on = True
            self._out += 1
            return True

    async def not_sent(self) -> None:
        """That request never left. The mark goes back unless another one did."""
        async with self._lock:
            self._out -= 1
            if self._out == 0:
                # Not written back (a locked database): the row keeps the careful answer.
                with contextlib.suppress(SQLAlchemyError):
                    await self._write(self._before)
                    self._on = False


# The task leased in this context, None between tasks. A child asyncio task inherits it.
LEASED: ContextVar[SendMark | None] = ContextVar("kestrel_send_mark", default=None)


def ended(task_id: int) -> bool:
    """The lease of `task_id` is over: a later request in this context is not that task's. True
    when one of its requests got no answer. A run that writes its own last status calls this where
    the run ends; the queue's own calls do it for every other."""
    mark = LEASED.get()
    if mark is None or mark.task_id != task_id:
        return False
    LEASED.set(None)
    return mark.unanswered


def may_have_sent(task: Any) -> bool:
    """Whether the task's text may have left this computer. True when Kestrel cannot know."""
    mark = (task.payload or {}).get(KEY)
    if mark is not None:
        return bool(mark)
    if task.attempts:
        return True
    try:
        made, touched = (datetime.fromisoformat(t) for t in (task.created_at, task.updated_at))
        return abs((touched - made).total_seconds()) >= UNTOUCHED_S
    except (TypeError, ValueError):
        return True


def unsent_words(text: str, task: Any) -> str:
    """`text` without its "Nothing was sent." when `task`'s text may have left this computer
    before (D-QUEUE-40024). The rest of the sentence, why it waits, stays."""
    if task is None or not may_have_sent(task):
        return text
    return text.replace("Nothing was sent. ", "").replace(" Nothing was sent.", "")


def cut_off(task: Any) -> bool:
    """Whether the queue closed the task because its send was cut off or got no answer."""
    return (task is not None and task.status == "dead"
            and task.last_error in (STOPPED, NO_ANSWER))
