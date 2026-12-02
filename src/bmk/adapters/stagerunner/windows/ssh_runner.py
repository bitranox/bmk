"""The real transport of the Windows gate: copy ``agent.ps1`` over scp, run it over ssh.

The Windows side's default shell is cmd.exe, which mangles an inline PowerShell command before
PowerShell parses it, so the agent is a file: copied under a per-run name, run with ``-File``, and
deleted by itself when it ends. Everything variable reaches it on ssh's STDIN - the share password
first, then the request - so neither ever appears on a command line, in a process listing or a log.

Each ssh run is bounded by ``windows.timeout_seconds``: ssh starts in a session of its own and, when
the bound passes, the whole session is killed (ssh's own children too), never only the direct child.

Contents:
    * :data:`AGENT_SCRIPT` - the shipped agent.
    * :class:`SshRemoteRunner` - the :class:`~.gate.RemoteRunner` used in production.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import os
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from .. import signals
from .gate import RESULT_MARKER, AgentResult, RemoteOutcome

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..output import OutputSink
    from .gate import AgentRequest
    from .settings import WindowsSettings

__all__ = ["AGENT_SCRIPT", "SshRemoteRunner", "parse_result_line"]

#: The PowerShell agent, shipped as package data next to this module.
AGENT_SCRIPT = Path(__file__).resolve().parent / "agent.ps1"
_COPY_TIMEOUT_SECONDS = 120
_CLEANUP_TIMEOUT_SECONDS = 30


def parse_result_line(line: str) -> AgentResult | None:
    """The agent's verdict from its marker line, or None for any other line.

    A marker line that does not decode is treated as no verdict rather than trusted halfway.

    Example:
        >>> parse_result_line("collected 3 items") is None
        True
        >>> payload = base64.b64encode(b'{"stage":"pytest","rc":1,"detail":""}').decode()
        >>> parse_result_line(RESULT_MARKER + payload).rc
        1
    """
    if not line.startswith(RESULT_MARKER):
        return None
    try:
        payload = base64.b64decode(line[len(RESULT_MARKER) :].strip(), validate=True)
        return AgentResult.model_validate_json(payload)
    except (binascii.Error, ValueError, ValidationError):
        return None


@dataclass(frozen=True, slots=True)
class _Bounded:
    """How a bounded child process ended."""

    rc: int
    timed_out: bool


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    """Kill ``proc`` and everything it started: ssh and scp spawn children of their own."""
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


def _run_bounded(argv: list[str], *, stdin_text: str, timeout: float, on_line: Callable[[str], None]) -> _Bounded:
    """Run ``argv``, feed it ``stdin_text``, hand every output line to ``on_line``, bound it by ``timeout``.

    The child runs in its own session so the timeout can take its whole process tree down.
    stdin is closed right after the text, so nothing on the far side waits for more input.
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
        return _Bounded(rc=proc.wait(), timed_out=fired.is_set())
    finally:
        timer.cancel()
        _kill_tree(proc)
        proc.wait()
        signals.unregister(proc)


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


@dataclass
class _Collector:
    """Streams the agent's lines to the sink and keeps its verdict and the transport's last words."""

    sink: OutputSink
    result: AgentResult | None = None
    tail: list[str] = field(default_factory=list[str])

    def __call__(self, line: str) -> None:
        parsed = parse_result_line(line)
        if parsed is not None:
            self.result = parsed
            return
        self.sink.write(f"{line}\n")
        self.tail = [*self.tail[-4:], line]


@dataclass(frozen=True, slots=True)
class SshRemoteRunner:
    """Runs the agent on the Windows host through the system's ``ssh`` and ``scp``.

    Attributes:
        ssh: The ssh program.
        scp: The scp program.
        agent_script: The PowerShell agent to copy.
    """

    ssh: str = "ssh"
    scp: str = "scp"
    agent_script: Path = AGENT_SCRIPT

    def __call__(
        self, settings: WindowsSettings, request: AgentRequest, *, password: str, sink: OutputSink
    ) -> RemoteOutcome:
        remote_name = f"bmk-windows-agent-{request.run_id}.ps1"
        copied = self._copy(settings, remote_name, sink)
        if copied is not None:
            return copied
        payload = base64.b64encode(request.model_dump_json().encode("utf-8")).decode("ascii")
        collector = _Collector(sink)
        command = f"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {remote_name}"
        ended = _run_bounded(
            [self.ssh, *_options(settings), _target(settings), command],
            stdin_text=f"{password}\n{payload}\n",
            timeout=settings.timeout_seconds,
            on_line=collector,
        )
        if ended.timed_out:
            self._remove(settings, remote_name)
            detail = (
                f"no verdict within windows.timeout_seconds ({settings.timeout_seconds} s); the ssh session was killed"
            )
            return RemoteOutcome(None, ended.rc, timed_out=True, detail=detail)
        detail = "" if collector.result is not None else _transport_detail(ended.rc, collector.tail)
        return RemoteOutcome(collector.result, ended.rc, detail=detail)

    def _copy(self, settings: WindowsSettings, remote_name: str, sink: OutputSink) -> RemoteOutcome | None:
        """Copy the agent under its per-run name; an outcome when that failed, else None."""
        lines: list[str] = []
        ended = _run_bounded(
            [self.scp, *_options(settings), str(self.agent_script), f"{_target(settings)}:{remote_name}"],
            stdin_text="",
            timeout=_COPY_TIMEOUT_SECONDS,
            on_line=lines.append,
        )
        if ended.rc == 0 and not ended.timed_out:
            return None
        for line in lines:
            sink.write(f"{line}\n")
        what = "timed out" if ended.timed_out else f"exit {ended.rc}"
        return RemoteOutcome(None, ended.rc, detail=f"copying the agent with scp failed ({what})")

    def _remove(self, settings: WindowsSettings, remote_name: str) -> None:
        """Best-effort removal of the copied agent after a killed run, which could not delete itself."""
        _run_bounded(
            [self.ssh, *_options(settings), _target(settings), f"del /q {remote_name}"],
            stdin_text="",
            timeout=_CLEANUP_TIMEOUT_SECONDS,
            on_line=lambda _line: None,
        )


def _options(settings: WindowsSettings) -> list[str]:
    """Key-only, never-prompting ssh options: a rejected key must fail, not wait for a password."""
    return [
        "-o",
        "BatchMode=yes",
        "-o",
        "PreferredAuthentications=publickey",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=30",
        "-i",
        str(settings.ssh_key),
    ]


def _target(settings: WindowsSettings) -> str:
    return f"{settings.user}@{settings.host}"


def _transport_detail(rc: int, tail: list[str]) -> str:
    """Why a run ended without a verdict: ssh's exit code and its last line."""
    last = next((line for line in reversed(tail) if line.strip()), "")
    return f"ssh exited {rc} without a verdict from the agent" + (f": {last.strip()}" if last else "")
