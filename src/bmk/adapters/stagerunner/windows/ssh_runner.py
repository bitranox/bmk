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
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from ..bounded import run_bounded
from .gate import RESULT_MARKER, AgentRequest, AgentResult, RemoteOutcome
from .source_copy import pack_project

if TYPE_CHECKING:
    from ..output import OutputSink
    from .gate import BuildAgentRequest
    from .settings import WindowsSettings

__all__ = ["AGENT_SCRIPT", "SshRemoteRunner", "parse_result_line", "ssh_options", "ssh_target"]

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
        self, settings: WindowsSettings, request: AgentRequest | BuildAgentRequest, *, password: str, sink: OutputSink
    ) -> RemoteOutcome:
        remote_name = f"bmk-windows-agent-{request.run_id}.ps1"
        sent = [remote_name]
        reported = False
        try:
            outcome = self._send_and_run(settings, request, sent, password=password, sink=sink)
            reported = outcome.result is not None
            if outcome.timed_out and len(sent) == 1:
                self._remove(settings, sent)
            return outcome
        finally:
            # Only an agent that reported back is known to have deleted the project's archive, which
            # can hold its .env. An interrupt between the steps ends here too.
            if len(sent) > 1 and not reported:
                self._remove(settings, sent)

    def _send_and_run(
        self,
        settings: WindowsSettings,
        request: AgentRequest | BuildAgentRequest,
        sent: list[str],
        *,
        password: str,
        sink: OutputSink,
    ) -> RemoteOutcome:
        """Copy the agent (``sent[0]``) and run it; a project archive is added to ``sent`` first."""
        remote_name = sent[0]
        if isinstance(request, AgentRequest) and settings.host in settings.copy_hosts:
            archive_name = f"bmk-windows-source-{request.run_id}.tar.gz"
            sent.append(archive_name)
            unsent = self._send_source(settings, request, archive_name, sink)
            if unsent is not None:
                return unsent
            request = request.model_copy(update={"source_archive": archive_name})
        copied = self._copy(settings, self.agent_script, remote_name, what="the agent", sink=sink)
        if copied is not None:
            return copied
        payload = base64.b64encode(request.model_dump_json().encode("utf-8")).decode("ascii")
        collector = _Collector(sink)
        command = f"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {remote_name}"
        ended = run_bounded(
            [self.ssh, *ssh_options(settings), ssh_target(settings), command],
            stdin_text=f"{password}\n{payload}\n",
            timeout=settings.timeout_seconds,
            on_line=collector,
        )
        if ended.timed_out:
            detail = (
                f"no verdict within windows.timeout_seconds ({settings.timeout_seconds} s); the ssh session was killed"
            )
            return RemoteOutcome(None, ended.rc, timed_out=True, detail=detail)
        detail = "" if collector.result is not None else _transport_detail(ended.rc, collector.tail)
        return RemoteOutcome(collector.result, ended.rc, detail=detail)

    def _send_source(
        self, settings: WindowsSettings, request: AgentRequest, archive_name: str, sink: OutputSink
    ) -> RemoteOutcome | None:
        """Pack the project and copy it over; an outcome when that failed, else None."""
        project_dir = settings.local_share_root.joinpath(*request.project_rel.split("\\"))
        with tempfile.TemporaryDirectory(prefix="bmk-windows-source-") as scratch:
            archive = Path(scratch) / "source.tar.gz"
            try:
                pack_project(project_dir, archive)
            except OSError as exc:
                return RemoteOutcome(None, detail=f"packing {project_dir} failed: {exc}", started=False)
            megabytes = archive.stat().st_size / 1_000_000
            sink.write(f"bmk: sending the project to {settings.host} ({megabytes:.1f} MB)\n")
            return self._copy(settings, archive, archive_name, what="the project", sink=sink)

    def _copy(
        self, settings: WindowsSettings, source: Path, remote_name: str, *, what: str, sink: OutputSink
    ) -> RemoteOutcome | None:
        """Copy ``source`` to the account's home directory; an outcome when that failed, else None."""
        lines: list[str] = []
        # A project's archive goes over a slow link: a second more for every 250 kB.
        allowance = source.stat().st_size // 250_000
        ended = run_bounded(
            [self.scp, *ssh_options(settings), str(source), f"{ssh_target(settings)}:{remote_name}"],
            stdin_text="",
            timeout=_COPY_TIMEOUT_SECONDS + allowance,
            on_line=lines.append,
        )
        if ended.rc == 0 and not ended.timed_out:
            return None
        for line in lines:
            sink.write(f"{line}\n")
        reason = "timed out" if ended.timed_out else f"exit {ended.rc}"
        return RemoteOutcome(None, ended.rc, detail=f"copying {what} with scp failed ({reason})", started=False)

    def _remove(self, settings: WindowsSettings, remote_names: list[str]) -> None:
        """Best-effort removal of what was copied for a run whose agent never reported back."""
        run_bounded(
            [self.ssh, *ssh_options(settings), ssh_target(settings), f"del /q {' '.join(remote_names)}"],
            stdin_text="",
            timeout=_CLEANUP_TIMEOUT_SECONDS,
            on_line=lambda _line: None,
        )


def ssh_options(settings: WindowsSettings) -> list[str]:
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


def ssh_target(settings: WindowsSettings) -> str:
    """``user@host`` of the configured machine."""
    return f"{settings.user}@{settings.host}"


def _transport_detail(rc: int, tail: list[str]) -> str:
    """Why a run ended without a verdict: ssh's exit code and its last line."""
    last = next((line for line in reversed(tail) if line.strip()), "")
    return f"ssh exited {rc} without a verdict from the agent" + (f": {last.strip()}" if last else "")
