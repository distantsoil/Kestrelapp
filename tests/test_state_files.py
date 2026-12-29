"""runtime.json and window.json are replaced whole (D-UI-39904): a kill during the write leaves the
file that was there."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from kestrel import paths
from kestrel.desktop import shell
from kestrel.web import serve


class _Killed(BaseException):
    """The process ended here."""


WRITERS = {
    "runtime": (paths.runtime_json, lambda n: serve.write_runtime(n, os.getpid())),
    "marker": (paths.runtime_json, lambda n: shell._write_marker(port=n)),
    "window": (paths.window_state_json, lambda n: shell._update_window_state(port=n)),
}


@pytest.fixture(params=sorted(WRITERS))
def written(request):
    """One writer after a first, whole write: (the file, the writer)."""
    where, write = WRITERS[request.param]
    write(4321)
    assert json.loads(where().read_text(encoding="utf-8"))["port"] == 4321
    return where(), write


def test_a_kill_during_the_write_keeps_the_whole_earlier_file(written, monkeypatch):
    target, write = written
    real = Path.write_text

    def half(self, data, *a, **k):
        real(self, data[: len(data) // 2], *a, **k)
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(Path, "write_text", half)
        with pytest.raises(_Killed):
            write(8765)
    assert json.loads(target.read_text(encoding="utf-8"))["port"] == 4321
    write(8765)  # the next start writes over whatever the kill left
    assert json.loads(target.read_text(encoding="utf-8"))["port"] == 8765
    assert [p.name for p in target.parent.glob(target.name + "*")] == [target.name]


def test_a_reader_holding_the_file_for_a_moment_does_not_lose_the_write(written, monkeypatch):
    """Windows refuses a replace while another process has the file open."""
    target, write = written
    real, refused = os.replace, []

    def busy_twice(src, dst):
        if len(refused) < 2:
            refused.append(dst)
            raise PermissionError(13, "in use")
        real(src, dst)

    monkeypatch.setattr(os, "replace", busy_twice)
    write(8765)
    assert len(refused) == 2
    assert json.loads(target.read_text(encoding="utf-8"))["port"] == 8765


def test_a_file_held_open_past_the_wait_is_written_in_place(written, monkeypatch):
    """Another program reads the file for longer than the tries take: the start still goes on."""
    target, write = written
    tries: list[str] = []

    def never(_src, dst):
        tries.append(dst)
        raise PermissionError(13, "in use")

    monkeypatch.setattr(os, "replace", never)
    write(8765)
    assert len(tries) > 1, "the whole-file replace is tried first"
    assert json.loads(target.read_text(encoding="utf-8"))["port"] == 8765
    assert [p.name for p in target.parent.glob(target.name + "*")] == [target.name]
