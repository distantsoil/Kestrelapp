"""tests/port_block.py: ports for tests come from the run's leased block (D-GATE-982).

The gate launcher (scripts/gate_launcher.py) leases a block of loopback ports outside every
platform's ephemeral range to one run and exports it as KESTREL_GATE_PORTS=START-END. A test
that needs a free port takes it from that block, split between xdist workers, so another run on
the same machine, or the OS handing out ephemeral ports, cannot take the port between the test
freeing it and using it. Outside the launcher it falls back to an ephemeral port.
"""

from __future__ import annotations

import socket

import pytest

from tests import port_block


def test_no_block_means_no_lease():
    assert port_block.leased_block({}) is None


@pytest.mark.parametrize(
    "text",
    ["", "abc", "30000", "30010-30000", "0-10", "30000-70000", "30000-30000-1", " 30000-30010"],
)
def test_a_malformed_block_is_refused_not_guessed(text):
    with pytest.raises(ValueError, match="KESTREL_GATE_PORTS"):
        port_block.leased_block({port_block.ENV: text})


def test_a_block_is_inclusive_at_both_ends():
    assert port_block.leased_block({port_block.ENV: "30000-30009"}) == range(30000, 30010)


def test_workers_get_disjoint_slices_that_cover_the_block():
    block = range(30000, 30100)
    slices = [port_block.worker_slice(block, f"gw{i}", 4) for i in range(4)]
    seen = [p for s in slices for p in s]
    assert len(seen) == len(set(seen)) == 100
    assert set(seen) == set(block)


def test_a_serial_run_owns_the_whole_block():
    block = range(30000, 30100)
    assert port_block.worker_slice(block, None, None) == block


def test_more_workers_than_ports_is_refused():
    with pytest.raises(ValueError, match="workers"):
        port_block.worker_slice(range(30000, 30003), "gw0", 4)


def test_a_worker_id_outside_the_count_is_refused():
    with pytest.raises(ValueError, match="gw7"):
        port_block.worker_slice(range(30000, 30100), "gw7", 4)


def _free_window(n: int) -> range:
    """n consecutive ports that bind right now: inside this worker's own slice of the run's
    lease when there is one (so another run's tests never meet them), else outside the
    ephemeral ranges."""
    import os

    lease = port_block.leased_block(os.environ)
    if lease is not None:
        mine = port_block.worker_slice(
            lease, os.environ.get("PYTEST_XDIST_WORKER"), port_block.worker_count(os.environ)
        )
        starts = range(mine.start, mine.stop - n + 1)
    else:
        starts = range(24000, 31000, 50)
    for start in starts:
        window = range(start, start + n)
        socks = []
        try:
            for port in window:
                s = socket.socket()
                socks.append(s)
                s.bind(("127.0.0.1", port))
        except OSError:
            continue
        finally:
            for s in socks:
                s.close()
        return window
    pytest.fail(f"no free window of {n} loopback ports")


def test_free_port_takes_a_port_from_the_leased_slice(monkeypatch):
    window = _free_window(8)
    monkeypatch.setenv(port_block.ENV, f"{window.start}-{window.stop - 1}")
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER_COUNT", raising=False)
    got = {port_block.free_port() for _ in range(4)}
    assert got <= set(window)
    assert len(got) == 4  # successive calls move on, so two callers do not share a port


def test_free_port_steps_over_a_taken_port_in_the_slice(monkeypatch):
    window = _free_window(3)
    monkeypatch.setenv(port_block.ENV, f"{window.start}-{window.stop - 1}")
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setattr(port_block, "_cursor", iter(range(1000)).__next__)
    with socket.socket() as held:
        held.bind(("127.0.0.1", window.start))
        assert port_block.free_port() != window.start


def test_a_full_slice_fails_loudly_instead_of_leaving_the_block(monkeypatch):
    window = _free_window(2)
    monkeypatch.setenv(port_block.ENV, f"{window.start}-{window.stop - 1}")
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    with socket.socket() as a, socket.socket() as b:
        a.bind(("127.0.0.1", window.start))
        b.bind(("127.0.0.1", window.start + 1))
        with pytest.raises(RuntimeError, match="no free port"):
            port_block.free_port()


def test_without_a_lease_free_port_is_an_ephemeral_port(monkeypatch):
    monkeypatch.delenv(port_block.ENV, raising=False)
    port = port_block.free_port()
    assert 1024 <= port <= 65535
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))  # it was free a moment ago and nobody in the test took it
        assert s.getsockname() == ("127.0.0.1", port)


def test_candidates_stay_inside_the_slice(monkeypatch):
    window = _free_window(10)
    monkeypatch.setenv(port_block.ENV, f"{window.start}-{window.stop - 1}")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    monkeypatch.setenv("PYTEST_XDIST_WORKER_COUNT", "2")
    mine = port_block.worker_slice(window, "gw1", 2)
    got = list(port_block.candidates())
    assert sorted(got) == list(mine)
