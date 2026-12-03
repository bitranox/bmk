"""The Windows build of an executable: the request the agent gets, and the verdict on what came back."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.nuitka.result import measure
from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
from bmk.adapters.stagerunner.nuitka.windows import WindowsBuildRequest, build_windows, plan_build_request
from bmk.adapters.stagerunner.output import CapturingSink, OutputSink
from bmk.adapters.stagerunner.windows.gate import (
    AgentRequest,
    AgentResult,
    AgentStage,
    BuildAgentRequest,
    RemoteOutcome,
    WindowsRefusedError,
)
from bmk.adapters.stagerunner.windows.settings import WindowsSettings
from bmk.domain.exe_target import ExeTarget

if TYPE_CHECKING:
    from pathlib import Path

_NUITKA = NuitkaSettings(timeout_seconds=5400)


def _windows(root: Path) -> WindowsSettings:
    return WindowsSettings.model_validate(
        {
            "host": "winbox",
            "user": "builder",
            "ssh_key": str(root / "key"),
            "share_unc": "\\\\files\\projects",
            "local_share_root": str(root),
            "password_file": str(root / "pw"),
            "timeout_seconds": 600,
        }
    )


def _request(root: Path, *, target: str = "windows-x86_64") -> WindowsBuildRequest:
    work = root / "proj" / ".git" / "bmk" / "nuitka" / "work-r1"
    return WindowsBuildRequest(
        target=ExeTarget.parse(target),
        source_dir=work / "src",
        out_dir=work / "out",
        name="mytool",
        entry_point="mytool.cli:main",
        run_id="r1",
        nuitka_args=("--lto=no",),
    )


@pytest.mark.os_agnostic
def test_the_agent_request_names_both_directories_as_the_share_sees_them(tmp_path: Path) -> None:
    planned = plan_build_request(_request(tmp_path), windows=_windows(tmp_path), nuitka=_NUITKA)

    assert planned == BuildAgentRequest(
        run_id="r1",
        share_unc="\\\\files\\projects",
        drive="W:",
        user="builder",
        source_rel="proj\\.git\\bmk\\nuitka\\work-r1\\src",
        out_rel="proj\\.git\\bmk\\nuitka\\work-r1\\out",
        name="mytool",
        entry_point="mytool.cli:main",
        python="3.15",
        nuitka_requirement="nuitka>=4.4.1",
        nuitka_args=("--lto=no",),
    )


@pytest.mark.os_agnostic
def test_a_work_directory_outside_the_share_is_refused(tmp_path: Path) -> None:
    with pytest.raises(WindowsRefusedError, match="local_share_root"):
        plan_build_request(_request(tmp_path / "elsewhere"), windows=_windows(tmp_path / "share"), nuitka=_NUITKA)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("target", ["linux-x86_64-debian", "windows-aarch64"])
def test_a_target_without_a_windows_build_path_is_refused(tmp_path: Path, target: str) -> None:
    with pytest.raises(ValueError, match=f"no Windows build path for {target!r}"):
        plan_build_request(_request(tmp_path, target=target), windows=_windows(tmp_path), nuitka=_NUITKA)


class _FakeRunner:
    """Stands in for the ssh transport: writes lines, optionally the exe, returns as told."""

    def __init__(self, outcome: RemoteOutcome, *, lines: tuple[str, ...] = (), exe: bytes | None = None) -> None:
        self.outcome = outcome
        self.lines = lines
        self.exe = exe
        self.calls: list[tuple[WindowsSettings, AgentRequest | BuildAgentRequest, str]] = []

    def __call__(
        self,
        settings: WindowsSettings,
        request: AgentRequest | BuildAgentRequest,
        *,
        password: str,
        sink: OutputSink,
    ) -> RemoteOutcome:
        self.calls.append((settings, request, password))
        for line in self.lines:
            sink.write(f"{line}\n")
        if self.exe is not None:
            assert isinstance(request, BuildAgentRequest)
            out = settings.local_share_root.joinpath(*request.out_rel.split("\\"))
            out.mkdir(parents=True, exist_ok=True)
            (out / f"{request.name}.exe").write_bytes(self.exe)
        return self.outcome


def _done() -> RemoteOutcome:
    return RemoteOutcome(AgentResult(stage=AgentStage.COPY, rc=0))


def _build(tmp_path: Path, runner: _FakeRunner) -> object:
    return build_windows(
        _request(tmp_path),
        windows=_windows(tmp_path),
        nuitka=_NUITKA,
        runner=runner,
        password="pw",
        sink=CapturingSink(),
    )


@pytest.mark.os_agnostic
def test_a_successful_build_reports_the_copied_executable(tmp_path: Path) -> None:
    runner = _FakeRunner(_done(), lines=("Nuitka: done",), exe=b"MZ")

    result = build_windows(
        _request(tmp_path),
        windows=_windows(tmp_path),
        nuitka=_NUITKA,
        runner=runner,
        password="pw",
        sink=CapturingSink(),
    )

    expected = tmp_path / "proj" / ".git" / "bmk" / "nuitka" / "work-r1" / "out" / "mytool.exe"
    assert result.ok, result.problem
    assert (result.path, result.glibc) == (expected, "")
    assert (result.size, result.sha256) == measure(expected)
    assert result.tail == ("Nuitka: done",)


@pytest.mark.os_agnostic
def test_the_build_runs_under_the_nuitka_time_limit_with_the_password(tmp_path: Path) -> None:
    runner = _FakeRunner(_done(), exe=b"MZ")

    _build(tmp_path, runner)

    settings, request, password = runner.calls[0]
    assert settings.timeout_seconds == _NUITKA.timeout_seconds
    assert (settings.host, isinstance(request, BuildAgentRequest), password) == ("winbox", True, "pw")


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("outcome", "exe", "reason"),
    [
        (RemoteOutcome(None, transport_rc=255, detail="ssh exited 255"), None, "ssh exited 255"),
        (RemoteOutcome(None, timed_out=True, detail="x"), None, "nuitka.timeout_seconds (5400 s)"),
        (RemoteOutcome(AgentResult(stage=AgentStage.BUILD, rc=1, detail="nuitka exited 1")), None, "build failed"),
        (RemoteOutcome(AgentResult(stage=AgentStage.SMOKE, rc=3, detail="v")), b"MZ", "smoke failed"),
        (RemoteOutcome(AgentResult(stage=AgentStage.PYTEST, rc=0)), b"MZ", "pytest"),
        (RemoteOutcome(AgentResult(stage=AgentStage.COPY, rc=1, detail="denied")), b"MZ", "copy failed"),
        (_done(), None, "is not there"),
    ],
    ids=["transport", "timeout", "build", "smoke-even-with-a-file", "wrong-stage", "copy-even-with-a-file", "no-file"],
)
def test_a_failed_build_says_why(tmp_path: Path, outcome: RemoteOutcome, exe: bytes | None, reason: str) -> None:
    result = build_windows(
        _request(tmp_path),
        windows=_windows(tmp_path),
        nuitka=_NUITKA,
        runner=_FakeRunner(outcome, exe=exe),
        password="pw",
        sink=CapturingSink(),
    )

    assert not result.ok
    assert reason in result.problem
    assert "winbox" in result.problem


@pytest.mark.os_agnostic
def test_a_stale_executable_from_an_earlier_build_is_never_reported(tmp_path: Path) -> None:
    out = _request(tmp_path).out_dir
    out.mkdir(parents=True)
    (out / "mytool.exe").write_bytes(b"OLD")

    result = build_windows(
        _request(tmp_path),
        windows=_windows(tmp_path),
        nuitka=_NUITKA,
        runner=_FakeRunner(_done()),
        password="pw",
        sink=CapturingSink(),
    )

    assert not result.ok
    assert "is not there" in result.problem
