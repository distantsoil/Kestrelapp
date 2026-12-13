"""Free loopback ports for tests, from the run's leased block when there is one (D-GATE-982).

scripts/gate_launcher.py leases a block of ports to one gate run (a lease file plus a bind probe)
and exports it as KESTREL_GATE_PORTS=START-END, both ends included. The block lies outside the
ephemeral ranges of Windows (49152 and up), Linux (32768 to 60999) and macOS (49152 and up), so
the OS never hands one of its ports to another process, and no other gate run holds it. Each
xdist worker uses its own slice. A test that frees a port and then serves on it can therefore
lose it only to itself.

Without a lease (a developer's own pytest run) a port comes from the OS as before, and a test
that frees one keeps its own bounded retry.
"""

from __future__ import annotations

import itertools
import os
import socket
from collections.abc import Iterator, Mapping

ENV = "KESTREL_GATE_PORTS"
_cursor = itertools.count().__next__  # successive calls in one worker move on through the slice


def leased_block(environ: Mapping[str, str]) -> range | None:
    """The leased block, or None when no lease was exported. A malformed value raises: a gate
    that exported a lease the tests cannot read is a broken gate, never a reason to guess."""
    text = environ.get(ENV)
    if text is None:
        return None
    parts = text.split("-")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"{ENV}={text!r} is not START-END")
    start, end = int(parts[0]), int(parts[1])
    if not 1024 <= start <= end <= 65535:
        raise ValueError(f"{ENV}={text!r} is not a port range between 1024 and 65535")
    return range(start, end + 1)


def worker_count(environ: Mapping[str, str]) -> int | None:
    count = environ.get("PYTEST_XDIST_WORKER_COUNT")
    return int(count) if count and count.isdigit() else None


def worker_slice(block: range, worker: str | None, count: int | None) -> range:
    """This worker's part of the block: gwN of `count` workers gets the N-th equal slice; a run
    without xdist owns the whole block."""
    if not worker or not count:
        return block
    index = int(worker[2:]) if worker.startswith("gw") and worker[2:].isdigit() else -1
    if not 0 <= index < count:
        raise ValueError(f"worker {worker!r} is not one of {count} workers")
    size = len(block) // count
    if size < 1:
        raise ValueError(f"{len(block)} leased ports cannot be split between {count} workers")
    start = block.start + index * size
    stop = block.stop if index == count - 1 else start + size
    return range(start, stop)


def _bindable(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def candidates(environ: Mapping[str, str] | None = None) -> Iterator[int]:
    """Every port of this worker's slice once, starting at the next cursor position; without a
    lease, the 60 ports from the OS's next ephemeral port up (the old behavior)."""
    env = os.environ if environ is None else environ
    block = leased_block(env)
    if block is None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            base = probe.getsockname()[1]
        yield from range(base, min(base + 60, 65536))
        return
    mine = worker_slice(block, env.get("PYTEST_XDIST_WORKER"), worker_count(env))
    first = _cursor() % len(mine)
    for offset in range(len(mine)):
        yield mine[(first + offset) % len(mine)]


def free_port(environ: Mapping[str, str] | None = None) -> int:
    """A loopback port that binds now: from this worker's slice of the lease, else from the OS."""
    env = os.environ if environ is None else environ
    if leased_block(env) is None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]
    for port in candidates(env):
        if _bindable(port):
            return port
    raise RuntimeError(f"no free port in this worker's slice of {ENV}={env.get(ENV)!r}")
