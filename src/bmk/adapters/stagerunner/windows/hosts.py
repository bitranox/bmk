"""Which Windows machine a run goes to, when ``windows.hosts`` names several.

The machines may be somebody's workstations, so a run goes to the one nobody sits at: before each
run every machine is asked, in parallel, whether its screen is locked and how busy it is. A machine
that is busy is passed over, also when the only other one is in use: a fast machine somebody works
on is a smaller cost than a queue. Nothing here waits for a machine to become free, and nothing is
reserved, so runs started at the same moment may pick the same machine.

A machine that turns out not to work BEFORE the agent did anything there (the copy failed, the share
could not be mapped) hands the run to the next one. A run that started is never repeated elsewhere:
a red suite is the answer, not a reason to ask another machine.

:class:`HostPoolRunner` wraps the ssh transport, so the test gate, the integration tests, every
``make test-all`` cell and the executable builds all choose here, each run on its own.

Contents:
    * :class:`HostState` - what one machine answered.
    * :func:`rank_hosts` - the order to try the machines in.
    * :func:`probe_host` - ask one machine over ssh.
    * :class:`HostPoolRunner` - the :class:`~.gate.RemoteRunner` that chooses, then runs.
"""

from __future__ import annotations

import base64
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from ..bounded import run_bounded
from .gate import AgentStage
from .ssh_runner import SshRemoteRunner, ssh_options, ssh_target

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from ..output import OutputSink
    from .gate import AgentRequest, BuildAgentRequest, RemoteOutcome, RemoteRunner
    from .settings import WindowsSettings

__all__ = ["HostPoolRunner", "HostProbe", "HostState", "probe_host", "rank_hosts"]

_PROBE_TIMEOUT_SECONDS = 25
_FRIDAY = 4
_ANSWER = re.compile(r"BMK-HOST locked=([01]) cpu=([0-9]{1,3})")
# LogonUI draws the lock screen and the sign-in screen, so it runs exactly while nobody can be using
# the desktop. The idle time Windows keeps per session is not readable from an ssh session.
_PROBE_SCRIPT = """
$ProgressPreference = 'SilentlyContinue'
$locked = [int][bool](Get-Process -Name LogonUI -ErrorAction SilentlyContinue)
$cpu = [int](Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average
[Console]::Out.WriteLine("BMK-HOST locked=$locked cpu=$cpu")
"""


@dataclass(frozen=True, slots=True)
class HostState:
    """What one machine answered when asked.

    Attributes:
        host: The machine.
        problem: Why it cannot take a run; empty when it answered.
        locked: Its screen is locked or nobody is signed in, so nobody works on it.
        cpu: Its CPU load in percent.
    """

    host: str
    problem: str = ""
    locked: bool = False
    cpu: int = 0


class HostProbe(Protocol):
    """Asks one machine for its state (:func:`probe_host` in production); never raises."""

    def __call__(self, settings: WindowsSettings, host: str) -> HostState: ...


def rank_hosts(
    states: Sequence[HostState], *, busy_percent: int, workday_host: str, workday: bool
) -> tuple[HostState, ...]:
    """The machines that answered, best first.

    Free machines come before busy ones; among the free, a locked one before one in use, then
    ``workday_host`` on a workday, then the configured order. Busy machines follow, least loaded first.

    Example:
        >>> states = (HostState("a", locked=True, cpu=95), HostState("b", cpu=5))
        >>> [state.host for state in rank_hosts(states, busy_percent=80, workday_host="", workday=False)]
        ['b', 'a']
    """

    def key(state: HostState) -> tuple[bool, int, bool, bool]:
        busy = state.cpu >= busy_percent
        return (busy, state.cpu if busy else 0, not state.locked, not (workday and state.host == workday_host))

    return tuple(sorted((state for state in states if not state.problem), key=key))


def probe_host(settings: WindowsSettings, host: str, *, ssh: str = "ssh") -> HostState:
    """Ask ``host`` over ssh whether its screen is locked and how loaded it is."""
    asked = settings.model_copy(update={"host": host})
    # Encoded, because the host's cmd.exe would otherwise take the pipes and quotes apart.
    encoded = base64.b64encode(_PROBE_SCRIPT.encode("utf-16-le")).decode("ascii")
    command = f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}"
    lines: list[str] = []
    try:
        ended = run_bounded(
            [ssh, *ssh_options(asked), ssh_target(asked), command],
            stdin_text="",
            timeout=_PROBE_TIMEOUT_SECONDS,
            on_line=lines.append,
        )
    except OSError as exc:
        return HostState(host, problem=f"{ssh} cannot be started: {type(exc).__name__}")
    for line in lines:
        answer = _ANSWER.fullmatch(line.strip())
        if answer is not None:
            return HostState(host, locked=answer[1] == "1", cpu=int(answer[2]))
    if ended.timed_out:
        return HostState(host, problem=f"no answer within {_PROBE_TIMEOUT_SECONDS} s")
    last = next((line.strip() for line in reversed(lines) if line.strip()), "no output")
    return HostState(host, problem=f"ssh exited {ended.rc}: {last}")


def _to_stderr(line: str) -> None:
    sys.stderr.write(line)
    sys.stderr.flush()


def _why(state: HostState, *, busy_percent: int) -> str:
    use = "locked, nobody works on it" if state.locked else "in use"
    load = "busy, " if state.cpu >= busy_percent else ""
    return f"{use}, {load}CPU {state.cpu} %"


def _never_started(outcome: RemoteOutcome) -> bool:
    """Whether the run ended before the agent touched the project, so another machine may take it."""
    return not outcome.started or (outcome.result is not None and outcome.result.stage is AgentStage.MAP)


@dataclass(frozen=True, slots=True)
class HostPoolRunner:
    """Chooses a machine from ``windows.hosts`` for each run and hands the run to ``runner``.

    Without ``hosts`` it adds nothing: the run goes to ``windows.host``.

    Attributes:
        runner: The transport that runs the agent on one machine.
        probe: Asks one machine for its state.
        now: The local time, for ``workday_host``.
        warn: Takes each warning line. Not the stage's sink: that one is shown only when the run
            fails, and a machine that is down has to be reported on a green run as well.
    """

    runner: RemoteRunner = field(default_factory=SshRemoteRunner)
    probe: HostProbe = probe_host
    now: Callable[[], datetime] = datetime.now
    warn: Callable[[str], None] = _to_stderr

    def __call__(
        self, settings: WindowsSettings, request: AgentRequest | BuildAgentRequest, *, password: str, sink: OutputSink
    ) -> RemoteOutcome:
        if not settings.hosts:
            return self._run_on(settings.host, settings, request, password=password, sink=sink)
        outcome: RemoteOutcome | None = None
        for host, why in self._candidates(settings):
            sink.write(f"bmk: Windows machine {host} ({why})\n")
            outcome = self._run_on(host, settings, request, password=password, sink=sink)
            if not _never_started(outcome):
                return outcome
            detail = outcome.result.detail if outcome.result is not None else outcome.detail
            self.warn(f"bmk: WARNING: Windows machine {host} could not take the run: {detail}\n")
        if outcome is None:  # pragma: no cover - _candidates always ends with windows.host
            msg = "no Windows machine to run on"
            raise RuntimeError(msg)
        return outcome

    def _candidates(self, settings: WindowsSettings) -> list[tuple[str, str]]:
        """The machines to try with the reason for each, ``windows.host`` last; unreachable ones reported."""
        with ThreadPoolExecutor(max_workers=len(settings.hosts)) as pool:
            asked = [pool.submit(self.probe, settings, host) for host in settings.hosts]
            states = [answer.result() for answer in asked]
        for state in states:
            if state.problem:
                self.warn(f"bmk: WARNING: Windows machine {state.host} is not available: {state.problem}\n")
        ranked = rank_hosts(
            states,
            busy_percent=settings.busy_percent,
            workday_host=settings.workday_host,
            workday=self.now().weekday() <= _FRIDAY,
        )
        candidates = [(state.host, _why(state, busy_percent=settings.busy_percent)) for state in ranked]
        if not ranked:
            self.warn(f"bmk: WARNING: none of windows.hosts answered; the run goes to {settings.host}\n")
        if settings.host not in settings.hosts:
            candidates.append((settings.host, "windows.host, the last resort"))
        return candidates or [(settings.host, "none of windows.hosts answered")]

    def _run_on(
        self,
        host: str,
        settings: WindowsSettings,
        request: AgentRequest | BuildAgentRequest,
        *,
        password: str,
        sink: OutputSink,
    ) -> RemoteOutcome:
        chosen = settings.model_copy(update={"host": host})
        return replace(self.runner(chosen, request, password=password, sink=sink), host=host)
