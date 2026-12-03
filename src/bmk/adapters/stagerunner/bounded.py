"""A child process bounded by a timeout, its output streamed line by line.

The Windows gate's ssh and scp runs and the executable builds (docker, ssh) share one shape: a
child that can run for many minutes, whose output the user should see as it comes, and that must
not outlive its time limit or a Ctrl-C. The child starts in a session of its own, so the limit
takes down everything it started, not only the direct child.

Contents:
    * :class:`Bounded` - how the child ended.
    * :func:`run_bounded` - run one child under those rules.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import signals

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["Bounded", "run_bounded"]


@dataclass(frozen=True, slots=True)
class Bounded:
    """How a bounded child process ended.

    Attributes:
        rc: The child's exit code (negative for a signal on POSIX).
        timed_out: The time limit passed and the child's process tree was killed.
    """

    rc: int
    timed_out: bool


def run_bounded(argv: list[str], *, stdin_text: str, timeout: float, on_line: Callable[[str], None]) -> Bounded:
    """Run ``argv``, feed it ``stdin_text``, hand every output line to ``on_line``, bound it by ``timeout``.

    stdout and stderr arrive merged, in order, each line without its line ending. stdin is
    closed right after the text, so nothing on the far side waits for more input.

    Args:
        argv: The program and its arguments; never run through a shell.
        stdin_text: Written to the child's stdin, then stdin is closed.
        timeout: Seconds until the child's whole process tree is killed.
        on_line: Called with each output line as it arrives; nothing is buffered here.

    Returns:
        The exit code and whether the time limit fired.
    """
    proc = subprocess.Popen(  # noqa: S603 - argv list, never shell=True
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    fired = threading.Event()

    def expire() -> None:
        fired.set()
        _kill_tree(proc)

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    signals.register(proc)
    timer.start()
    try:
        _feed(proc, stdin_text)
        if proc.stdout is not None:
            for line in proc.stdout:
                on_line(line.rstrip("\r\n"))
        return Bounded(rc=proc.wait(), timed_out=fired.is_set())
    finally:
        timer.cancel()
        _kill_tree(proc)
        proc.wait()
        signals.unregister(proc)


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    """Kill ``proc`` and everything it started: ssh, scp and docker spawn children of their own."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
        subprocess.run(  # noqa: S603 - fixed argv, absolute program
            [str(taskkill), "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False
        )
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)


def _feed(proc: subprocess.Popen[str], text: str) -> None:
    """Write ``text`` to the child's stdin and close it; a child that already left is not an error."""
    if proc.stdin is None:
        return
    try:
        proc.stdin.write(text)
        proc.stdin.close()
    except OSError:
        # The child exited before reading (ssh refused the connection): its own output and exit
        # code say why, which is what the caller reports.
        pass
