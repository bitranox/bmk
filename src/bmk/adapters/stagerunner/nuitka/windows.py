"""The Windows build of one executable: bmk's Windows agent, in its ``build`` mode, on the host.

The host is the one bmk's ``[windows]`` section names for the Windows test gate, reached the same
way: the agent is copied over scp, run over ssh, and given the share password and the request on
stdin. The source is a staged copy below the project's git directory on the share; the agent
copies it to its own disk, compiles it with Nuitka and MSVC, runs the executable once with
``--version`` and copies it back to the output directory, which this machine reads through its
own mount of the same share. For a folder build the agent packs the folder as one zip first, runs
the executable of an unpacked copy, and copies the zip back.

Contents:
    * :class:`WindowsBuildRequest` - one target's build.
    * :func:`plan_build_request` - the agent's request for it.
    * :func:`build_windows` - build one target and check what came back.
"""

from __future__ import annotations

import collections
from typing import TYPE_CHECKING, NamedTuple

from bmk.domain.enums import ExeArch, ExeOS

from ..windows.gate import AgentStage, BuildAgentRequest, RemoteOutcome, share_relative_path
from ..windows.settings import WindowsSettings
from .result import BuildResult, measure

if TYPE_CHECKING:
    from pathlib import Path

    from bmk.domain.exe_target import ExeTarget

    from ..output import OutputSink
    from ..windows.gate import RemoteRunner
    from .settings import NuitkaSettings

__all__ = ["WindowsBuildRequest", "build_windows", "plan_build_request"]

_TAIL_LINES = 40


class WindowsBuildRequest(NamedTuple):
    """One Windows target's build.

    Attributes:
        target: The target; must be a Windows x86_64 one.
        source_dir: The staged source, below ``windows.local_share_root``.
        out_dir: Where the executable comes back to, below ``windows.local_share_root``.
        name: The executable's name without ``.exe`` (the console script's name).
        entry_point: The ``module:function`` it runs.
        run_id: Names the agent's run directory and its copied script.
        nuitka_args: Extra Nuitka arguments, passed through verbatim.
        folder: The one folder inside the ``.zip`` that comes back; empty when the executable
            itself does.
    """

    target: ExeTarget
    source_dir: Path
    out_dir: Path
    name: str
    entry_point: str
    run_id: str
    nuitka_args: tuple[str, ...] = ()
    folder: str = ""

    @property
    def file(self) -> str:
        """The file the agent copies back to ``out_dir``."""
        return f"{self.name}.zip" if self.folder else f"{self.name}.exe"


def plan_build_request(
    request: WindowsBuildRequest, *, windows: WindowsSettings, nuitka: NuitkaSettings
) -> BuildAgentRequest:
    """The agent's request for ``request``.

    Raises:
        ValueError: The target has no Windows build path (only windows-x86_64 has one).
        WindowsRefusedError: The source or output directory is not on the share.
    """
    if request.target.os is not ExeOS.WINDOWS or request.target.arch is not ExeArch.X86_64:
        msg = f"no Windows build path for {request.target.name!r}: only windows-x86_64 is built on the Windows host"
        raise ValueError(msg)
    return BuildAgentRequest(
        run_id=request.run_id,
        share_unc=windows.share_unc,
        drive=windows.drive,
        user=windows.user,
        source_rel=share_relative_path(request.source_dir, windows),
        out_rel=share_relative_path(request.out_dir, windows),
        name=request.name,
        entry_point=request.entry_point,
        python=nuitka.python,
        nuitka_requirement=nuitka.requirement,
        nuitka_args=request.nuitka_args,
        folder=request.folder,
    )


class _TailSink:
    """Passes the agent's output on and keeps its last lines for a failure report."""

    def __init__(self, sink: OutputSink) -> None:
        self._sink = sink
        self._pending = ""
        self.tail: collections.deque[str] = collections.deque(maxlen=_TAIL_LINES)

    def write(self, text: str) -> None:
        self._sink.write(text)
        *lines, self._pending = (self._pending + text).split("\n")
        self.tail.extend(lines)

    def getvalue(self) -> str:
        return self._sink.getvalue()


def build_windows(
    request: WindowsBuildRequest,
    *,
    windows: WindowsSettings,
    nuitka: NuitkaSettings,
    runner: RemoteRunner,
    password: str,
    sink: OutputSink,
) -> BuildResult:
    """Build one Windows target on the host and check what came back.

    An executable left in ``out_dir`` by an earlier build is removed first, so a build that
    copies nothing back can never be mistaken for one that succeeded. The run is bounded by
    ``nuitka.timeout_seconds`` instead of the test gate's ``windows.timeout_seconds``.

    Args:
        request: The build.
        windows: bmk's ``[windows]`` section.
        nuitka: bmk's ``[nuitka]`` section.
        runner: The transport; ``SshRemoteRunner`` in production.
        password: The share password, from ``windows.password_file``.
        sink: Where the agent's output streams.

    Returns:
        The executable and its facts, or why the build failed with the log's last lines.

    Raises:
        ValueError: The target has no Windows build path.
        WindowsRefusedError: The source or output directory is not on the share.
    """
    agent_request = plan_build_request(request, windows=windows, nuitka=nuitka)
    bounded = WindowsSettings.model_validate({**windows.model_dump(), "timeout_seconds": nuitka.timeout_seconds})
    request.out_dir.mkdir(parents=True, exist_ok=True)
    exe = request.out_dir / request.file
    exe.unlink(missing_ok=True)
    log = _TailSink(sink)
    outcome = runner(bounded, agent_request, password=password, sink=log)
    tail = tuple(log.tail)
    problem = _problem(outcome, exe, host=outcome.host or windows.host, nuitka=nuitka)
    if problem:
        return BuildResult(ok=False, problem=problem, tail=tail)
    size, sha256 = measure(exe)
    return BuildResult(ok=True, path=exe, size=size, sha256=sha256, tail=tail)


def _problem(outcome: RemoteOutcome, exe: Path, *, host: str, nuitka: NuitkaSettings) -> str:
    """Why the build failed, or empty when it did not."""
    result = outcome.result
    if outcome.timed_out:
        limit = nuitka.timeout_seconds
        return f"no result from {host} within nuitka.timeout_seconds ({limit} s); the ssh session was killed"
    if result is None:
        return f"no result from {host}: " + (outcome.detail or f"transport exit {outcome.transport_rc}")
    if result.stage is not AgentStage.COPY or result.rc != 0:
        return f"{result.stage.value} failed on {host} (exit {result.rc}): {result.detail}"
    if not exe.is_file():
        return f"{host} reported the copy, but {exe} is not there"
    return ""
