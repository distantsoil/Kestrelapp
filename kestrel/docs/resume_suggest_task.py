"""The suggested tailored resume task, by the name the acceptance tests and the spec use
(issue #242, SPEC-MODULES 1.7). The queue, its consent hold and the drain live in
kestrel.services.resume_suggest, the layer that may read settings and consent rules; this module
only names them, through one import of that module."""

from __future__ import annotations

from kestrel.services import resume_suggest as _impl

TASK_TYPE = _impl.TASK_TYPE
drain = _impl.drain
live_task = _impl.live_task
latest_task = _impl.latest_task
is_held = _impl.is_held
is_online = _impl.is_online

__all__ = ["TASK_TYPE", "drain", "is_held", "is_online", "latest_task", "live_task"]
