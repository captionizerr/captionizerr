"""Stopping a job that is already running.

The worker runs each job inside `scope(event)`. Code that does slow or paid work calls `check()`
(before every model call) or `run()` (ffmpeg), wherever it sits in the call stack. Outside a scope,
e.g. in the web editor or the CLI, both behave as if this module didn't exist.
"""
from __future__ import annotations

import subprocess
import threading
from contextlib import contextmanager

POLL_S = 0.25           # how quickly a running ffmpeg notices the cancel
_local = threading.local()


class Cancelled(BaseException):
    """The user cancelled this job. A BaseException, so the many "this step is a bonus, carry on
    without it" handlers (`except Exception`) can't swallow it; only the worker catches it."""


@contextmanager
def scope(event: threading.Event):
    """Cancel requests for the job in this thread arrive through `event`."""
    before = getattr(_local, "event", None)
    _local.event = event
    try:
        yield
    finally:
        _local.event = before


def check() -> None:
    """Raise Cancelled if the job running in this thread was cancelled."""
    ev = getattr(_local, "event", None)
    if ev is not None and ev.is_set():
        raise Cancelled()


def run(args: list[str], check_code: bool = False, text: bool = False) -> subprocess.CompletedProcess:
    """subprocess.run with captured output and no stdin, killed at once when the job is cancelled."""
    check()
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=text) as p:
        try:
            while True:
                try:
                    out, err = p.communicate(timeout=POLL_S)
                    break
                except subprocess.TimeoutExpired:
                    check()
        except BaseException:
            p.kill()
            raise
    if check_code and p.returncode:
        raise subprocess.CalledProcessError(p.returncode, args, output=out, stderr=err)
    return subprocess.CompletedProcess(args, p.returncode, out, err)
