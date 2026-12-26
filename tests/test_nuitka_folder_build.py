"""What each build path is asked for, and expected to hand back, when the executable is a folder."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.bounded import Bounded
from bmk.adapters.stagerunner.nuitka.builders import DispatchingBuilder
from bmk.adapters.stagerunner.nuitka.command import BuildExeOptions, Machine, build_exe
from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
from bmk.adapters.stagerunner.output import CapturingSink, OutputSink
from bmk.adapters.stagerunner.windows.gate import (
    AgentRequest,
    AgentResult,
    AgentStage,
    BuildAgentRequest,
    RemoteOutcome,
)
from bmk.adapters.stagerunner.windows.settings import WindowsSettings
from bmk.domain.exe_target import ExeTarget

if TYPE_CHECKING:
    from collections.abc import Callable

_FOLDER = "mytool-1.2.3"
_PYPROJECT = """\
[project]
name = "mytool"
version = "1.2.3"
classifiers = ["Programming Language :: Python :: 3.15"]

[project.scripts]
mytool = "mytool.cli:main"

[tool.bmk.nuitka]
targets = ["linux-x86_64-manylinux"]
form = "folder"
"""


class _FakeDocker:
    """Stands in for ``docker run``: writes ``file`` and reports it as the build script would."""

    def __init__(self, file: str) -> None:
        self.file = file
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], *, container: str, timeout: float, on_line: Callable[[str], None]) -> Bounded:
        del container, timeout
        self.calls.append(argv)
        mounts = [argv[at + 1] for at, arg in enumerate(argv) if arg == "-v"]
        out_dir = Path(next(m for m in mounts if m.endswith(":/out")).removesuffix(":/out"))
        (out_dir / self.file).write_bytes(b"packed")
        on_line(f"BMK_NUITKA_RESULT glibc=2.28 file={self.file}")
        return Bounded(rc=0, timed_out=False)


class _FakeRemote:
    """Stands in for the Windows host: copies ``file`` back, or nothing when it is empty."""

    def __init__(self, file: str) -> None:
        self.file = file
        self.requests: list[BuildAgentRequest] = []

    def __call__(
        self,
        settings: WindowsSettings,
        request: AgentRequest | BuildAgentRequest,
        *,
        password: str,
        sink: OutputSink,
    ) -> RemoteOutcome:
        del password, sink
        assert isinstance(request, BuildAgentRequest)
        self.requests.append(request)
        if self.file:
            settings.local_share_root.joinpath(*request.out_rel.split("\\"), self.file).write_bytes(b"packed")
        return RemoteOutcome(AgentResult(stage=AgentStage.COPY, rc=0))


def _builder(root: Path, *, docker: _FakeDocker, remote: _FakeRemote, folder: str = _FOLDER) -> DispatchingBuilder:
    windows = WindowsSettings.model_validate(
        {
            "host": "winbox",
            "user": "builder",
            "ssh_key": str(root / "key"),
            "share_unc": "\\\\files\\projects",
            "local_share_root": str(root),
            "password_file": str(root / "pw"),
        }
    )
    return DispatchingBuilder(
        settings=NuitkaSettings(),
        run_id="r1",
        entry_point="mytool.cli:main",
        folder=folder,
        sink=CapturingSink(),
        uv_binary=root / "uv",
        windows=windows,
        docker=docker,
        remote=remote,
    )


@pytest.mark.os_agnostic
def test_the_container_is_told_the_folder_and_hands_back_a_tarball(tmp_path: Path) -> None:
    docker = _FakeDocker("mytool.tar.gz")
    build = _builder(tmp_path, docker=docker, remote=_FakeRemote(""))

    result = build(
        ExeTarget.parse("linux-x86_64-manylinux"), source_dir=tmp_path / "src", out_dir=tmp_path / "out", name="mytool"
    )

    assert (result.ok, result.problem, result.path) == (True, "", tmp_path / "out" / "mytool.tar.gz")
    assert f"BMK_FOLDER={_FOLDER}" in docker.calls[0]


@pytest.mark.os_agnostic
def test_a_onefile_container_is_told_no_folder(tmp_path: Path) -> None:
    docker = _FakeDocker("mytool")
    build = _builder(tmp_path, docker=docker, remote=_FakeRemote(""), folder="")

    result = build(
        ExeTarget.parse("linux-x86_64-manylinux"), source_dir=tmp_path / "src", out_dir=tmp_path / "out", name="mytool"
    )

    assert result.path == tmp_path / "out" / "mytool"
    assert not [arg for arg in docker.calls[0] if "BMK_FOLDER" in arg]


@pytest.mark.os_agnostic
def test_the_windows_agent_is_told_the_folder_and_copies_a_zip_back(tmp_path: Path) -> None:
    remote = _FakeRemote("mytool.zip")
    build = _builder(tmp_path, docker=_FakeDocker(""), remote=remote)

    result = build(
        ExeTarget.parse("windows-x86_64"), source_dir=tmp_path / "src", out_dir=tmp_path / "out", name="mytool"
    )

    assert (result.ok, result.problem, result.path) == (True, "", tmp_path / "out" / "mytool.zip")
    assert remote.requests[0].folder == _FOLDER


@pytest.mark.os_agnostic
@pytest.mark.parametrize("target", ["windows-x86_64", "linux-x86_64-manylinux"])
def test_an_archive_left_by_an_earlier_build_is_never_reported(tmp_path: Path, target: str) -> None:
    out = tmp_path / "out"
    out.mkdir()
    for name in ("mytool.zip", "mytool.tar.gz"):
        (out / name).write_bytes(b"old")

    class _SilentDocker(_FakeDocker):
        def __call__(
            self, argv: list[str], *, container: str, timeout: float, on_line: Callable[[str], None]
        ) -> Bounded:
            on_line("BMK_NUITKA_RESULT glibc=2.28 file=mytool.tar.gz")
            return Bounded(rc=0, timed_out=False)

    build = _builder(tmp_path, docker=_SilentDocker(""), remote=_FakeRemote(""))

    result = build(ExeTarget.parse(target), source_dir=tmp_path / "src", out_dir=out, name="mytool")

    assert not result.ok
    assert "was not written" in result.problem or "is not there" in result.problem


@pytest.mark.os_agnostic
def test_build_exe_builds_the_folder_the_table_asks_for_once(tmp_path: Path) -> None:
    """The whole command: the table's form reaches the container, the asset and the build cache."""
    project = tmp_path / "proj"
    (project / "src" / "mytool").mkdir(parents=True)
    (project / "src" / "mytool" / "cli.py").write_text("def main(): pass\n", encoding="utf-8")
    (project / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
    (project / ".gitignore").write_text("dist/\n", encoding="utf-8")
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    for args in (("init", "-q"), ("add", "-A"), (*identity, "commit", "-qm", "init")):
        subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)
    docker = _FakeDocker("mytool.tar.gz")
    machine = Machine(docker=True, uv_binary=project / "uv", docker_runner=docker)

    codes = [
        build_exe(project, BuildExeOptions(), sections=({}, {}), out=io.StringIO(), machine=machine) for _ in range(2)
    ]

    assert codes == [0, 0]
    assert [f"BMK_FOLDER={_FOLDER}" in argv for argv in docker.calls] == [True]
    built = [path.name for path in (project / "dist" / "exe").iterdir()]
    assert built == ["mytool-1.2.3-linux-x86_64-glibc2.28.tar.gz"]
