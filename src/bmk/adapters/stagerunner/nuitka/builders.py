"""The builder a run calls for each target: Linux targets in docker here, the Windows target on the host.

Contents:
    * :class:`DispatchingBuilder` - a :class:`~.run.TargetBuilder` over both build paths.
    * :class:`EntryBuilders` - a :class:`~.run.TargetBuilder` that hands each executable to its own builder.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from bmk.domain.enums import ExeOS

from ..windows.hosts import HostPoolRunner
from .linux import LinuxBuildRequest, build_linux, docker_run
from .result import BuildResult
from .windows import WindowsBuildRequest, build_windows

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from bmk.domain.exe_target import ExeTarget

    from ..output import OutputSink
    from ..windows.gate import RemoteRunner
    from ..windows.settings import WindowsSettings
    from .linux import DockerRun
    from .run import TargetBuilder
    from .settings import NuitkaSettings

__all__ = ["DispatchingBuilder", "EntryBuilders"]


@dataclass(frozen=True)
class DispatchingBuilder:
    """Builds a target on the path its operating system needs.

    Attributes:
        settings: bmk's ``[nuitka]`` section.
        run_id: Names the containers and the Windows agent's run directory.
        entry_point: The ``module:function`` every executable runs.
        nuitka_args: Extra Nuitka arguments from the project's table.
        folder: The one folder inside the executable's archive; empty builds a single file.
        sink: Where build output streams.
        uv_binary: The uv binary mounted into the Linux containers; None when there is none.
        owner: ``uid:gid`` a Linux binary is handed back to; empty to leave it to root.
        windows: bmk's ``[windows]`` section; None when it is not configured.
        password: The share password the Windows host maps the share with. Kept out of repr.
        docker: Runs one Linux build container.
        remote: Runs the agent on the Windows host.
    """

    settings: NuitkaSettings
    run_id: str
    entry_point: str
    sink: OutputSink
    nuitka_args: tuple[str, ...] = ()
    folder: str = ""
    uv_binary: Path | None = None
    owner: str = ""
    windows: WindowsSettings | None = None
    password: str = field(default="", repr=False)
    docker: DockerRun = docker_run
    remote: RemoteRunner = field(default_factory=HostPoolRunner)

    def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        """Build ``target`` from ``source_dir`` into ``out_dir``, the binary named ``name``."""
        if target.os is ExeOS.WINDOWS:
            return self._windows(target, source_dir=source_dir, out_dir=out_dir, name=name)
        return self._linux(target, source_dir=source_dir, out_dir=out_dir, name=name)

    def _windows(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        if self.windows is None:
            return BuildResult(ok=False, problem=f"{target.name}: bmk's [windows] section is not configured")
        request = WindowsBuildRequest(
            target=target,
            source_dir=source_dir,
            out_dir=out_dir,
            name=name,
            entry_point=self.entry_point,
            run_id=self.run_id,
            nuitka_args=self.nuitka_args,
            folder=self.folder,
        )
        return build_windows(
            request,
            windows=self.windows,
            nuitka=self.settings,
            runner=self.remote,
            password=self.password,
            sink=self.sink,
        )

    def _linux(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        if self.uv_binary is None:
            return BuildResult(ok=False, problem=f"{target.name}: no uv binary on PATH to mount into the container")
        out_dir.mkdir(parents=True, exist_ok=True)
        request = LinuxBuildRequest(
            target=target,
            project_dir=source_dir,
            out_dir=out_dir,
            name=name,
            entry_point=self.entry_point,
            container=f"bmk-nuitka-{self.run_id}-{target.name}",
            owner=self.owner,
            nuitka_args=self.nuitka_args,
            folder=self.folder,
        )
        return build_linux(request, self.settings, run=self.docker, uv_binary=self.uv_binary, sink=self.sink)


@dataclass(frozen=True)
class EntryBuilders:
    """Builds each executable of a run with the builder made for it (its entry point, its arguments).

    Attributes:
        by_entry: One builder per executable, keyed by the executable's entry; the run passes the
            entry as the binary's ``name``.
    """

    by_entry: Mapping[str, TargetBuilder]

    def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        """Build ``target`` for the executable named ``name`` with that executable's builder."""
        return self.by_entry[name](target, source_dir=source_dir, out_dir=out_dir, name=name)
