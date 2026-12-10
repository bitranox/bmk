"""The builder a run calls per target: Linux targets go to docker, the Windows target to the host."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.bounded import Bounded
from bmk.adapters.stagerunner.nuitka.builders import DispatchingBuilder, EntryBuilders
from bmk.adapters.stagerunner.nuitka.result import BuildResult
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

    from bmk.adapters.stagerunner.nuitka.run import TargetBuilder


class _FakeDocker:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str]] = []

    def __call__(self, argv: list[str], *, container: str, timeout: float, on_line: Callable[[str], None]) -> Bounded:
        self.calls.append((argv, container))
        mounts = [argv[at + 1] for at, arg in enumerate(argv) if arg == "-v"]
        out_dir = Path(next(m for m in mounts if m.endswith(":/out")).removesuffix(":/out"))
        (out_dir / "mytool").write_bytes(b"ELF")
        on_line("BMK_NUITKA_RESULT glibc=2.28 file=mytool")
        return Bounded(rc=0, timed_out=False)


class _FakeRemote:
    def __init__(self) -> None:
        self.calls: list[tuple[BuildAgentRequest, str]] = []

    def __call__(
        self,
        settings: WindowsSettings,
        request: AgentRequest | BuildAgentRequest,
        *,
        password: str,
        sink: OutputSink,
    ) -> RemoteOutcome:
        assert isinstance(request, BuildAgentRequest)
        self.calls.append((request, password))
        out = settings.local_share_root.joinpath(*request.out_rel.split("\\"))
        (out / f"{request.name}.exe").write_bytes(b"MZ")
        return RemoteOutcome(AgentResult(stage=AgentStage.COPY, rc=0))


def _windows(root: Path) -> WindowsSettings:
    return WindowsSettings.model_validate(
        {
            "host": "winbox",
            "user": "builder",
            "ssh_key": str(root / "key"),
            "share_unc": "\\\\files\\projects",
            "local_share_root": str(root),
            "password_file": str(root / "pw"),
        }
    )


def _builder(tmp_path: Path, docker: _FakeDocker, remote: _FakeRemote) -> DispatchingBuilder:
    return DispatchingBuilder(
        settings=NuitkaSettings(),
        run_id="r1",
        entry_point="mytool.cli:main",
        nuitka_args=("--lto=no",),
        sink=CapturingSink(),
        uv_binary=tmp_path / "uv",
        owner="1000:1000",
        windows=_windows(tmp_path),
        password="secret-pw",
        docker=docker,
        remote=remote,
    )


@pytest.mark.os_agnostic
def test_a_linux_target_is_built_in_its_own_named_container(tmp_path: Path) -> None:
    docker, remote = _FakeDocker(), _FakeRemote()
    out = tmp_path / "work" / "out"
    out.mkdir(parents=True)

    result = _builder(tmp_path, docker, remote)(
        ExeTarget.parse("linux-x86_64-manylinux"), source_dir=tmp_path / "work" / "src", out_dir=out, name="mytool"
    )

    assert (result.ok, result.glibc, result.path) == (True, "2.28", out / "mytool")
    argv, container = docker.calls[0]
    assert container == "bmk-nuitka-r1-linux-x86_64-manylinux"
    assert "--lto=no" in argv
    assert "BMK_OWNER=1000:1000" in argv
    assert remote.calls == []


@pytest.mark.os_agnostic
def test_the_windows_target_goes_to_the_host_with_the_password(tmp_path: Path) -> None:
    docker, remote = _FakeDocker(), _FakeRemote()
    work = tmp_path / "work"

    result = _builder(tmp_path, docker, remote)(
        ExeTarget.parse("windows-x86_64"), source_dir=work / "src", out_dir=work / "out", name="mytool"
    )

    assert (result.ok, result.path) == (True, work / "out" / "mytool.exe")
    request, password = remote.calls[0]
    assert (request.source_rel, request.nuitka_args, password) == ("work\\src", ("--lto=no",), "secret-pw")
    assert docker.calls == []


@pytest.mark.os_agnostic
def test_the_password_never_shows_in_the_builder_repr(tmp_path: Path) -> None:
    assert "secret-pw" not in repr(_builder(tmp_path, _FakeDocker(), _FakeRemote()))


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("target", "missing", "reason"),
    [("windows-x86_64", "windows", "[windows]"), ("linux-x86_64-debian", "uv_binary", "uv")],
)
def test_a_missing_build_path_is_a_failed_result_not_a_crash(
    tmp_path: Path, target: str, missing: str, reason: str
) -> None:
    builder = _builder(tmp_path, _FakeDocker(), _FakeRemote())
    builder = replace(builder, **{missing: None})

    result = builder(ExeTarget.parse(target), source_dir=tmp_path / "src", out_dir=tmp_path / "out", name="mytool")

    assert not result.ok
    assert reason in result.problem


def _labelled(label: str, calls: list[tuple[str, str]]) -> TargetBuilder:
    def build(target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        del source_dir, out_dir
        calls.append((label, name))
        return BuildResult(ok=False, problem=f"{label} {target.name}")

    return build


@pytest.mark.os_agnostic
def test_each_executable_goes_to_the_builder_made_for_it(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    builder = EntryBuilders({"mytool": _labelled("console", calls), "mytoolw": _labelled("window", calls)})
    target = ExeTarget.parse("windows-x86_64")

    problems = [builder(target, source_dir=tmp_path, out_dir=tmp_path, name=n).problem for n in ("mytoolw", "mytool")]

    assert problems == ["window windows-x86_64", "console windows-x86_64"]
    assert calls == [("window", "mytoolw"), ("console", "mytool")]
