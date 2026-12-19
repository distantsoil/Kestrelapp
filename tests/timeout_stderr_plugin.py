"""pytest-timeout's thread method on an xdist worker, made to say why the worker died.

The thread method (the default on Windows) writes its "Timeout" banner and every thread's stack
to the worker's terminal writer, which is stdout, then calls os._exit(1). execnet points an xdist
worker's stdout at the null device, so CI showed only "[gw2] node down: Not properly terminated"
and "worker 'gw2' crashed" with no reason (PR 180 run 50176904176). This replaces that timer on
workers only: the same limit, the same exit, but the banner, the test's captured output and every
thread's stack go to stderr, which reaches the CI log. Loaded by tests/conftest.py.
"""

from __future__ import annotations

import faulthandler
import os
import sys
import threading

import pytest

_TIMER = pytest.StashKey[threading.Timer]()


def _report_and_exit(item, settings) -> None:
    try:
        capman = item.config.pluginmanager.getplugin("capturemanager")
        out = err = ""
        if capman:  # restores the real stderr, as pytest-timeout does before it writes
            capman.suspend_global_capture(item)
            out, err = capman.read_global_capture()
        worker = item.config.workerinput.get("workerid", "?")
        sys.stderr.write(
            f"\n++++ Timeout: {item.nodeid} ran past {settings.timeout} s on worker {worker}; "
            "pytest-timeout ends this worker ++++\n"
        )
        if out:
            sys.stderr.write(f"~~~~ captured stdout ~~~~\n{out}\n")
        if err:
            sys.stderr.write(f"~~~~ captured stderr ~~~~\n{err}\n")
        sys.stderr.flush()
        faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        sys.stderr.write("++++ end of timeout report ++++\n")
        sys.stderr.flush()
    finally:
        os._exit(1)


@pytest.hookimpl(optionalhook=True)
def pytest_timeout_set_timer(item, settings):
    if settings.method != "thread" or not hasattr(item.config, "workerinput"):
        return None  # pytest-timeout's own timer: its output is visible there
    timer = threading.Timer(settings.timeout, _report_and_exit, (item, settings))
    timer.name = f"timeout {item.nodeid}"
    timer.daemon = True
    item.stash[_TIMER] = timer
    timer.start()
    return True


@pytest.hookimpl(optionalhook=True)
def pytest_timeout_cancel_timer(item):
    timer = item.stash.get(_TIMER, None)
    if timer is None:
        return None  # not ours: pytest-timeout cancels its own
    timer.cancel()
    timer.join()
    del item.stash[_TIMER]
    return True
