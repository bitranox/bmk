"""The Linux build of one executable: one docker container per target, Nuitka inside it.

A Linux binary runs on the glibc it was linked against and every newer one, so each target is
built in an image of its glibc floor: a manylinux image for the oldest, a Debian ``python`` image
for the newest Debian stable. The project is mounted read-only; ``linux_build.sh`` (shipped next
to this module) copies it inside, syncs a venv from ``uv.lock`` with bmk's own uv binary, runs
Nuitka in onefile mode, smoke-tests the result with ``--version``, reads the glibc the container
really has, and copies the binary to the mounted output directory. Its last line is the verdict.

The build log streams to the caller's sink as it comes; only its last lines are kept, so memory
does not grow with a long build. The container runs under a known name and is removed after the
run whatever happened, because killing the ``docker`` client alone leaves the container running.

Contents:
    * :data:`BUILD_SCRIPT` - the container-side script.
    * :class:`LinuxBuildRequest` - one target's build.
    * :class:`LinuxBuildResult` - the binary and its facts, or why there is none.
    * :class:`DockerRun` - how a docker run is carried out (injectable).
    * :func:`image_for` / :func:`interpreter_for` - a target's image and its Python.
    * :func:`docker_argv` - the ``docker run`` command line.
    * :func:`parse_result` - the script's verdict line.
    * :func:`build_linux` - build one target.
    * :func:`docker_run` - the production :class:`DockerRun`.
"""

from __future__ import annotations

import collections
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Protocol

from bmk.domain.enums import ExeArch, ExeOS, LinuxBase

from ..bounded import Bounded, run_bounded

if TYPE_CHECKING:
    from collections.abc import Callable

    from bmk.domain.exe_target import ExeTarget

    from ..output import OutputSink
    from .settings import NuitkaSettings

__all__ = [
    "BUILD_SCRIPT",
    "DockerRun",
    "LinuxBuildRequest",
    "LinuxBuildResult",
    "build_linux",
    "docker_argv",
    "docker_run",
    "image_for",
    "interpreter_for",
    "parse_result",
]

#: The container-side build script, shipped as package data next to this module.
BUILD_SCRIPT = Path(__file__).resolve().parent / "linux_build.sh"

# The verdict is the script's LAST line; a file name with a path separator is never one of ours.
_RESULT = re.compile(r"BMK_NUITKA_RESULT glibc=([0-9]+\.[0-9]+) file=([A-Za-z0-9._+-]+)")
_TAIL_LINES = 40
_REMOVE_TIMEOUT_SECONDS = 60
_HASH_CHUNK = 1 << 20
_NO_RESULT = "the build ended without a result line"
# Where the container sees what bmk mounts; linux_build.sh uses the same paths.
_SRC, _OUT, _UV, _SCRIPT = "/src", "/out", "/usr/local/bin/bmk-uv", "/bmk/linux_build.sh"


class LinuxBuildRequest(NamedTuple):
    """One Linux target's build.

    Attributes:
        target: The target; must be a Linux x86_64 one.
        project_dir: The source tree to build, mounted read-only.
        out_dir: Where the binary lands; created when missing.
        name: The binary's file name (the console script's name).
        entry_point: The ``module:function`` the binary runs.
        container: The container's name, so it can be removed after a timeout or Ctrl-C.
        owner: ``uid:gid`` the binary is handed to, or empty to leave it as the container wrote it.
        nuitka_args: Extra Nuitka arguments, passed through verbatim.
    """

    target: ExeTarget
    project_dir: Path
    out_dir: Path
    name: str
    entry_point: str
    container: str
    owner: str = ""
    nuitka_args: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LinuxBuildResult:
    """A finished build: the binary and its facts, or the reason there is none.

    Attributes:
        ok: The binary was built, passed its smoke test and is at :attr:`path`.
        path: The binary, when ``ok``.
        glibc: The glibc the binary needs (``2.28``), when ``ok``.
        size: The binary's size in bytes, when ``ok``.
        sha256: The binary's SHA-256 in hex, when ``ok``.
        problem: Why the build failed, when not ``ok``.
        tail: The last lines of the build log, for a failure report.
    """

    ok: bool
    path: Path | None = None
    glibc: str = ""
    size: int = 0
    sha256: str = ""
    problem: str = ""
    tail: tuple[str, ...] = ()


class DockerRun(Protocol):
    """Runs ``argv`` (a ``docker run``), streaming each output line, bounded by ``timeout``."""

    def __call__(
        self, argv: list[str], *, container: str, timeout: float, on_line: Callable[[str], None]
    ) -> Bounded: ...


def image_for(target: ExeTarget, settings: NuitkaSettings) -> str:
    """The image a Linux target is built in.

    Raises:
        ValueError: The target has no Linux build path (Windows, or an arm64 target).

    Example:
        >>> from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
        >>> from bmk.domain.exe_target import ExeTarget
        >>> image_for(ExeTarget.parse("linux-x86_64-debian-bookworm"), NuitkaSettings())
        'python:3.15-slim-bookworm'
    """
    _require_linux_x86_64(target)
    if target.base is LinuxBase.DEBIAN:
        return f"python:{settings.python}-slim-{target.pin or settings.debian_newest}"
    if target.pin:
        return f"quay.io/pypa/manylinux_{target.pin}_x86_64"
    return settings.manylinux_image


def interpreter_for(target: ExeTarget, settings: NuitkaSettings) -> str:
    """The build Python's path inside the target's image.

    Raises:
        ValueError: The target has no Linux build path (Windows, or an arm64 target).

    Example:
        >>> from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
        >>> from bmk.domain.exe_target import ExeTarget
        >>> interpreter_for(ExeTarget.parse("linux-x86_64-manylinux"), NuitkaSettings())
        '/opt/python/cp315-cp315/bin/python3.15'
    """
    _require_linux_x86_64(target)
    if target.base is LinuxBase.DEBIAN:
        return f"/usr/local/bin/python{settings.python}"
    tag = settings.python.replace(".", "")
    return f"/opt/python/cp{tag}-cp{tag}/bin/python{settings.python}"


def docker_argv(request: LinuxBuildRequest, settings: NuitkaSettings, *, uv_binary: Path) -> list[str]:
    """The ``docker run`` command line for ``request``; no shell ever reads it.

    Args:
        request: The build.
        settings: bmk's ``[nuitka]`` section.
        uv_binary: The uv executable mounted into the container (it needs glibc 2.17 or newer).
    """
    argv = ["docker", "run", "--rm", "--name", request.container, "--platform", "linux/amd64"]
    argv += ["-v", f"{request.project_dir}:{_SRC}:ro", "-v", f"{request.out_dir}:{_OUT}"]
    argv += ["-v", f"{uv_binary}:{_UV}:ro", "-v", f"{BUILD_SCRIPT}:{_SCRIPT}:ro"]
    if request.owner:
        argv += ["-e", f"BMK_OWNER={request.owner}"]
    argv += [image_for(request.target, settings), "sh", _SCRIPT, interpreter_for(request.target, settings)]
    argv += [request.name, request.entry_point, settings.requirement, *request.nuitka_args]
    return argv


def parse_result(line: str) -> tuple[str, str] | None:
    """``(glibc, file)`` from the script's verdict line, or None for any other line.

    Example:
        >>> parse_result("BMK_NUITKA_RESULT glibc=2.41 file=tool")
        ('2.41', 'tool')
        >>> parse_result("Nuitka: done") is None
        True
    """
    match = _RESULT.fullmatch(line)
    return None if match is None else (match.group(1), match.group(2))


@dataclass
class _Log:
    """Streams the build log to the sink and keeps only its last lines."""

    sink: OutputSink
    tail: collections.deque[str]

    def __call__(self, line: str) -> None:
        self.tail.append(line)
        if parse_result(line) is None:
            self.sink.write(f"{line}\n")


def build_linux(
    request: LinuxBuildRequest, settings: NuitkaSettings, *, run: DockerRun, uv_binary: Path, sink: OutputSink
) -> LinuxBuildResult:
    """Build one Linux target and check what came out.

    A binary left in ``out_dir`` by an earlier build is removed first, so a build that writes
    nothing can never be mistaken for one that succeeded.

    Args:
        request: The build.
        settings: bmk's ``[nuitka]`` section.
        run: How the docker run is carried out; :func:`docker_run` in production.
        uv_binary: The uv executable mounted into the container.
        sink: Where the build log streams.

    Returns:
        The binary and its facts, or why the build failed with the log's last lines.

    Raises:
        ValueError: The target has no Linux build path.
    """
    argv = docker_argv(request, settings, uv_binary=uv_binary)
    request.out_dir.mkdir(parents=True, exist_ok=True)
    binary = request.out_dir / request.name
    binary.unlink(missing_ok=True)
    log = _Log(sink, collections.deque(maxlen=_TAIL_LINES))
    ended = run(argv, container=request.container, timeout=settings.timeout_seconds, on_line=log)
    tail = tuple(log.tail)
    verdict = _last_line_result(tail)
    problem = _problem(ended, verdict, request, settings)
    if problem or verdict is None:
        return LinuxBuildResult(ok=False, problem=problem or _NO_RESULT, tail=tail)
    size, sha256 = _measure(binary)
    return LinuxBuildResult(ok=True, path=binary, glibc=verdict[0], size=size, sha256=sha256, tail=tail)


def docker_run(argv: list[str], *, container: str, timeout: float, on_line: Callable[[str], None]) -> Bounded:
    """The production :class:`DockerRun`: ``docker`` bounded by ``timeout``, its container removed after.

    ``docker rm -f`` runs whatever happened; on a normal end ``--rm`` already removed the
    container and the second removal is a harmless no-op.
    """
    try:
        return run_bounded(argv, stdin_text="", timeout=timeout, on_line=on_line)
    finally:
        run_bounded(
            ["docker", "rm", "-f", container],
            stdin_text="",
            timeout=_REMOVE_TIMEOUT_SECONDS,
            on_line=lambda _line: None,
        )


def _problem(
    ended: Bounded, verdict: tuple[str, str] | None, request: LinuxBuildRequest, settings: NuitkaSettings
) -> str:
    """Why the build failed, or empty when it did not."""
    if ended.timed_out:
        return f"no result within nuitka.timeout_seconds ({settings.timeout_seconds} s); the container was removed"
    if ended.rc != 0:
        return f"the build container exited {ended.rc}"
    if verdict is None:
        return _NO_RESULT
    file = verdict[1]
    if file != request.name:
        return f"the build reported the file {file!r}, expected {request.name!r}"
    if not (request.out_dir / file).is_file():
        return f"the build reported {file!r} but {request.out_dir / file} was not written"
    return ""


def _last_line_result(tail: tuple[str, ...]) -> tuple[str, str] | None:
    """The verdict on the log's last non-empty line; a verdict anywhere else does not count."""
    last = next((line for line in reversed(tail) if line.strip()), "")
    return parse_result(last)


def _measure(path: Path) -> tuple[int, str]:
    """The file's size and SHA-256, read in chunks so a large binary never sits in memory."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(_HASH_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _require_linux_x86_64(target: ExeTarget) -> None:
    """Refuse a target this module cannot build: only Linux x86_64 has a build path today."""
    if target.os is not ExeOS.LINUX or target.arch is not ExeArch.X86_64:
        msg = f"no Linux build path for {target.name!r}: only linux-x86_64 targets are built in docker"
        raise ValueError(msg)
