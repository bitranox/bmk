"""``bmk build-exe``: build the working tree into executables, or list the targets this machine has.

The run is planned first (every refusal before anything builds), the share and the password are
checked when a Windows target is planned, and the build happens in a work directory below the
repository's git directory (``<git common dir>/bmk/nuitka``), which the Windows host reaches
through the share. A clean tree's builds are cached there too (:mod:`.cache`), so building the
same commit again copies them instead of compiling. The assets land in the output directory
(default ``dist/exe``); stdout gets the manifest: JSON by default, one line per file with
``--human``, where the build logs stream to stderr as well.

:func:`build_exe` returns 0 when every target built and 1 when one failed; anything refused
before a build starts is raised as a :class:`~bmk.domain.errors.RefusalError`, whose kind the CLI
turns into its exit code (a precondition: 2, as test-windows; a bad argument or configuration:
22 or 78).

Contents:
    * :class:`BuildExeOptions` - what the command line asked for.
    * :class:`Machine` - what this machine offers; :meth:`Machine.detect` reads it.
    * :class:`DiscardSink` - keeps no build output, for a caller that reports failures from the run.
    * :class:`TargetRequest`, :class:`BuildOutcome` - what one build run is asked for, and what it made.
    * :func:`build_targets` - plan and build: the core shared with a release's build stage.
    * :func:`build_exe` - run the command.
    * :func:`describe_targets` - the ``--list-targets`` lines.
"""

from __future__ import annotations

import shutil
import sys
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import pydantic_core

from bmk.domain.enums import ExeOS
from bmk.domain.errors import RefusalError
from bmk.domain.exe_target import ExeTarget

from ..helpers._testall_record import bmk_state_dir, clean_tree
from ..helpers._toml_config import load_pyproject_config
from ..output import PassthroughSink
from ..windows.gate import WindowsRefusedError, read_password, share_relative_path
from ..windows.settings import parse_windows_config
from .builders import DispatchingBuilder, EntryBuilders
from .cache import CachedBuilder, cache_key, prune_cache
from .linux import docker_run, image_for
from .plan import BuildPaths, BuildPlan, plan_build
from .run import RunReport, TargetBuilder, run_builds
from .settings import NuitkaSettings, parse_nuitka_settings

if sys.platform != "win32":  # the caller's ids exist only on POSIX; docker on Windows needs none
    from os import getgid, getuid

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..output import OutputSink, SupportsWrite
    from ..windows.settings import WindowsConfig, WindowsSettings
    from .linux import DockerRun
    from .plan import ExecutablePlan

__all__ = [
    "BuildExeOptions",
    "BuildOutcome",
    "DiscardSink",
    "Machine",
    "TargetRequest",
    "build_exe",
    "build_targets",
    "describe_targets",
]

_DEFAULT_OUT = Path("dist") / "exe"


class BuildExeOptions(NamedTuple):
    """What the command line asked for.

    Attributes:
        requested: ``--target`` names; empty builds the project table's list.
        entry: ``--entry``; empty takes the table's, else the first console script.
        out_dir: ``--out``; None means ``dist/exe`` in the project.
        human: ``--human``: text lines and streamed build logs instead of the JSON manifest.
    """

    requested: tuple[str, ...] = ()
    entry: str = ""
    out_dir: Path | None = None
    human: bool = False


class Machine(NamedTuple):
    """What this machine offers a build.

    Attributes:
        docker: docker is on PATH.
        uv_binary: The uv binary to mount into Linux containers; None when there is none.
        owner: ``uid:gid`` a Linux binary is handed back to; empty on Windows.
        builder: Replaces the production builder (tests); None builds for real.
        docker_runner: Runs one Linux build container; a test replaces it to see what each
            executable's build is asked for while the production builders stay in place.
    """

    docker: bool
    uv_binary: Path | None
    owner: str = ""
    builder: TargetBuilder | None = None
    docker_runner: DockerRun = docker_run

    @classmethod
    def detect(cls) -> Machine:
        """Read docker, uv and the caller's ids from this machine."""
        uv = shutil.which("uv")
        owner = "" if sys.platform == "win32" else f"{getuid()}:{getgid()}"
        return cls(docker=shutil.which("docker") is not None, uv_binary=Path(uv).resolve() if uv else None, owner=owner)


class DiscardSink:
    """A sink that keeps nothing: the caller reports each failure with the log tail the run keeps."""

    def write(self, text: str) -> None:
        del text

    def getvalue(self) -> str:
        return ""


class TargetRequest(NamedTuple):
    """Which targets to build, from which entry, into where.

    Attributes:
        requested: Target names; empty builds the project table's list.
        entry: A ``[project.scripts]`` name; empty takes the table's, else the first.
        out_dir: Where the assets land.
    """

    requested: tuple[str, ...]
    entry: str
    out_dir: Path


class BuildOutcome(NamedTuple):
    """What one build run planned and produced.

    Attributes:
        plan: The plan the run followed.
        report: The assets built and the targets that failed.
        tree: The clean tree's hash; empty when the tree was dirty.
    """

    plan: BuildPlan
    report: RunReport
    tree: str


def build_targets(
    project_dir: Path,
    request: TargetRequest,
    *,
    settings: NuitkaSettings,
    windows: WindowsConfig,
    machine: Machine,
    sink: OutputSink,
) -> BuildOutcome:
    """Plan and build the targets: the core of ``bmk build-exe`` and of a release's build stage.

    Args:
        project_dir: The project whose working tree is built.
        request: Which targets, which entry, and the output directory.
        settings: bmk's ``[nuitka]`` section.
        windows: bmk's ``[windows]`` section, or why it was refused.
        machine: What this machine offers.
        sink: Where build output streams.

    Returns:
        The plan, the run's report and the clean tree's hash.

    Raises:
        RefusalError: Anything refused before a build starts.
    """
    config = load_pyproject_config(project_dir / "pyproject.toml")
    tree = clean_tree(project_dir)
    paths = BuildPaths(
        docker=machine.docker and machine.uv_binary is not None,
        windows=windows.settings is not None,
        windows_refused=windows.problems,
    )
    plan = plan_build(
        config, requested=request.requested, entry=request.entry, dirty=tree is None, settings=settings, paths=paths
    )
    state = bmk_state_dir(project_dir)
    if state is None:
        raise RefusalError(f"build-exe builds a git repository's working tree; {project_dir} is not in one")
    work_root = state / "nuitka"
    password = _windows_password(plan, windows.settings, work_root)
    run_id = uuid.uuid4().hex[:12]

    def production(index: int, executable: ExecutablePlan) -> TargetBuilder:
        # Each executable's builder gets an id of its own: the id names the Linux container and
        # the Windows agent's run directory, so two executables of one target never share either.
        return machine.builder or DispatchingBuilder(
            settings=settings,
            run_id=f"{run_id}-{index}",
            entry_point=executable.entry_point,
            sink=sink,
            nuitka_args=executable.nuitka_args,
            folder=plan.folder(executable.entry),
            uv_binary=machine.uv_binary,
            owner=machine.owner,
            windows=windows.settings,
            password=password,
            docker=machine.docker_runner,
        )

    cache_root = work_root / "cache"
    builder = _entry_builders(plan, production, settings=settings, tree=tree, cache_root=cache_root)
    report = run_builds(
        plan, project_dir=project_dir, work_root=work_root, out_dir=request.out_dir, builder=builder, run_id=run_id
    )
    if tree is not None:
        prune_cache(cache_root, current_tree=tree)
    return BuildOutcome(plan=plan, report=report, tree=tree or "")


def build_exe(
    project_dir: Path,
    options: BuildExeOptions,
    *,
    sections: tuple[object, object],
    out: SupportsWrite,
    machine: Machine,
) -> int:
    """Build the planned targets and print the manifest.

    Args:
        project_dir: The project whose working tree is built.
        options: What the command line asked for.
        sections: bmk's raw ``[nuitka]`` and ``[windows]`` configuration sections.
        out: Where the manifest goes (stdout).
        machine: What this machine offers.

    Returns:
        0 when every target built, 1 when one failed.

    Raises:
        RefusalError: Anything refused before a build starts.
    """
    request = TargetRequest(
        requested=options.requested, entry=options.entry, out_dir=options.out_dir or project_dir / _DEFAULT_OUT
    )
    sink: OutputSink = PassthroughSink(sys.stderr) if options.human else DiscardSink()
    outcome = build_targets(
        project_dir,
        request,
        settings=parse_nuitka_settings(sections[0]),
        windows=parse_windows_config(sections[1]),
        machine=machine,
        sink=sink,
    )
    out.write(_render(outcome.plan, outcome.report, human=options.human))
    return 1 if outcome.report.failed else 0


def _entry_builders(
    plan: BuildPlan,
    production: Callable[[int, ExecutablePlan], TargetBuilder],
    *,
    settings: NuitkaSettings,
    tree: str | None,
    cache_root: Path,
) -> EntryBuilders:
    """One builder per executable; for a clean tree each reads and fills its own cache entry."""
    builders: dict[str, TargetBuilder] = {}
    for index, executable in enumerate(plan.executables):
        builder = production(index, executable)
        if tree is not None:
            key = cache_key(
                tree,
                settings=settings,
                entry=executable.entry,
                entry_point=executable.entry_point,
                nuitka_args=executable.nuitka_args,
                folder=plan.folder(executable.entry),
            )
            builder = CachedBuilder(builder, entry_dir=cache_root / key)
        builders[executable.entry] = builder
    return EntryBuilders(builders)


def _windows_password(plan: BuildPlan, windows: WindowsSettings | None, work_root: Path) -> str:
    """The share password when a Windows target is planned, after checking the host can reach the work root."""
    if windows is None or not any(target.os is ExeOS.WINDOWS for target in plan.targets):
        return ""
    try:
        share_relative_path(work_root, windows)
        return read_password(windows.password_file)
    except WindowsRefusedError as exc:
        raise RefusalError(f"the Windows build cannot run: {exc}") from None


def _render(plan: BuildPlan, report: RunReport, *, human: bool) -> str:
    """The manifest: JSON, or one text line per asset and per failure.

    ``entry`` is the first executable's entry, as it was when a run built only one; ``entries``
    lists every executable's, and each asset and failure names its own.
    """
    several = len(plan.executables) > 1
    if human:
        lines = [
            f"built   {asset.target.name:<32} {asset.path}  ({asset.size} bytes, sha256 {asset.sha256})"
            for asset in report.built
        ]
        for failure in report.failed:
            lines.append(f"FAILED  {failure.label(several=several):<32} {failure.problem}")
            lines.extend(f"        | {line}" for line in failure.tail)
        return "".join(f"{line}\n" for line in lines)
    document = {
        "ok": not report.failed,
        "entry": plan.executables[0].entry,
        "entries": [executable.entry for executable in plan.executables],
        "version": plan.version,
        "dirty": plan.dirty,
        "assets": [
            {
                "entry": a.entry,
                "target": a.target.name,
                "file": str(a.path),
                "glibc": a.glibc,
                "size": a.size,
                "sha256": a.sha256,
            }
            for a in report.built
        ],
        "failed": [
            {"entry": f.entry, "target": f.target.name, "problem": f.problem, "tail": list(f.tail)}
            for f in report.failed
        ],
    }
    return pydantic_core.to_json(document, indent=2).decode("utf-8") + "\n"


def describe_targets(sections: tuple[object, object], machine: Machine) -> str:
    """The ``--list-targets`` text: every target form, what it builds on, and whether it can build here.

    Args:
        sections: bmk's raw ``[nuitka]`` and ``[windows]`` configuration sections.
        machine: What this machine offers.

    Returns:
        One line per target form.

    Raises:
        ConfigurationError: The ``[nuitka]`` section is refused.
    """
    settings: NuitkaSettings = parse_nuitka_settings(sections[0])
    windows = parse_windows_config(sections[1]).settings
    linux_ready = "yes" if machine.docker and machine.uv_binary is not None else "no: needs docker and uv on PATH"
    windows_ready = (
        f"yes: host {', '.join(dict.fromkeys((*windows.hosts, windows.host)))}"
        if windows is not None
        else "no: needs bmk's [windows] section"
    )
    rows = [
        ("windows-x86_64", "the [windows] host, MSVC", windows_ready),
        ("linux-x86_64-manylinux", image_for(ExeTarget.parse("linux-x86_64-manylinux"), settings), linux_ready),
        ("linux-x86_64-manylinux_2_<N>", "quay.io/pypa/manylinux_2_<N>_x86_64", linux_ready),
        ("linux-x86_64-debian", image_for(ExeTarget.parse("linux-x86_64-debian"), settings), linux_ready),
        ("linux-x86_64-debian-<codename>", f"python:{settings.python}-slim-<codename>", linux_ready),
        ("<os>-aarch64[-<base>]", "-", "no: aarch64 builds are not available yet"),
    ]
    header = f"Executables are compiled on Python {settings.python} with nuitka{settings.nuitka}.\n"
    return header + "".join(f"{name:<32} {base:<44} {ready}\n" for name, base, ready in rows)
