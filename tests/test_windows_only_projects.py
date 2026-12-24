"""A project whose ``[tool.ci].os`` lists only Windows runners: its tests run on the Windows host alone."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.model import StageContext
from bmk.adapters.stagerunner.output import CapturingSink
from bmk.adapters.stagerunner.project import windows_only
from bmk.adapters.stagerunner.registry import PIPELINES
from bmk.adapters.stagerunner.windows.gate import (
    SKIP_ENV,
    AgentRequest,
    AgentResult,
    AgentStage,
    BuildAgentRequest,
    GateExit,
    LocalTestsAction,
    RemoteOutcome,
    WindowsTestsAction,
)
from bmk.adapters.stagerunner.windows.settings import WindowsConfig, WindowsSettings, parse_windows_config
from bmk.domain.enums import ToolOutputFormat

if TYPE_CHECKING:
    from pathlib import Path

    from bmk.adapters.stagerunner.output import OutputSink

_WINDOWS_ONLY = '["windows-latest"]'
_BOTH = '["ubuntu-latest", "windows-latest"]'


@dataclass
class _Runner:
    """Records every request and answers that the suite passed."""

    requests: list[AgentRequest] = field(default_factory=list[AgentRequest])

    def __call__(
        self,
        settings: WindowsSettings,
        request: AgentRequest | BuildAgentRequest,
        *,
        password: str,
        sink: OutputSink,
    ) -> RemoteOutcome:
        assert isinstance(request, AgentRequest)
        self.requests.append(request)
        return RemoteOutcome(AgentResult(stage=AgentStage.PYTEST, rc=0))


def _project(tmp_path: Path, os_list: str) -> Path:
    project = tmp_path / "share" / "demo"
    project.mkdir(parents=True)
    (project / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "1.0.0"\n[tool.ci]\nos = {os_list}\n', encoding="utf-8"
    )
    return project


def _config(tmp_path: Path) -> WindowsConfig:
    secret = tmp_path / "password.txt"
    secret.write_text("secret\n", encoding="utf-8")
    return parse_windows_config(
        {
            "host": "winbox",
            "user": "builder",
            "ssh_key": str(tmp_path / "key"),
            "share_unc": "\\\\fileserver\\projects",
            "local_share_root": str(tmp_path / "share"),
            "password_file": str(secret),
        }
    )


def _ctx(project: Path, config: WindowsConfig | None = None, *, env: dict[str, str] | None = None) -> StageContext:
    return StageContext(
        project_dir=project,
        args=(),
        output_format=ToolOutputFormat.JSON,
        python_cmd=sys.executable,
        package_name="",
        env=env or {},
        show_warnings=False,
        windows=config or WindowsConfig(),
    )


def _marker_argv(marker: Path) -> list[str]:
    """A stand-in for the pytest stage's command that leaves a trace when it runs."""
    return [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("os_list", "expected"),
    [
        (_WINDOWS_ONLY, True),
        ('["windows-2025", "Windows-latest"]', True),
        (_BOTH, False),
        ('["ubuntu-latest"]', False),
        ("[]", False),
        ('["windows-latest", "self-hosted"]', False),
        ('["windows-latest", 7]', False),
        ('"windows-latest"', False),
    ],
)
def test_only_a_list_of_nothing_but_windows_runners_counts(tmp_path: Path, os_list: str, expected: bool) -> None:
    assert windows_only(_project(tmp_path, os_list) / "pyproject.toml") is expected


@pytest.mark.os_agnostic
def test_a_missing_pyproject_is_not_windows_only(tmp_path: Path) -> None:
    assert windows_only(tmp_path / "pyproject.toml") is False


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("os_list", "on_windows", "runs"),
    [(_WINDOWS_ONLY, False, False), (_WINDOWS_ONLY, True, True), (_BOTH, False, True), ("[]", False, True)],
)
def test_the_local_suite_is_left_out_only_where_the_windows_host_runs_it(
    tmp_path: Path, os_list: str, on_windows: bool, runs: bool
) -> None:
    marker = tmp_path / "ran"
    action = LocalTestsAction(lambda _ctx: _marker_argv(marker), on_windows=on_windows)
    sink = CapturingSink()

    assert action(_ctx(_project(tmp_path, os_list)), sink) == 0

    assert marker.exists() is runs
    assert ("tests run on the Windows host only" in sink.getvalue()) is not runs


@pytest.mark.os_agnostic
def test_skipping_windows_is_refused_when_no_other_test_run_is_left(tmp_path: Path) -> None:
    runner = _Runner()
    sink = CapturingSink()
    action = WindowsTestsAction(runner=runner, on_windows=False)

    code = action(_ctx(_project(tmp_path, _WINDOWS_ONLY), _config(tmp_path), env={SKIP_ENV: "1"}), sink)

    assert code == GateExit.CANNOT_RUN
    assert f"{SKIP_ENV}=1 is refused" in sink.getvalue()
    assert runner.requests == []


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("os_list", "on_windows"), [(_BOTH, False), (_WINDOWS_ONLY, True)])
def test_skipping_windows_still_works_when_the_suite_ran_here(tmp_path: Path, os_list: str, on_windows: bool) -> None:
    runner = _Runner()
    action = WindowsTestsAction(runner=runner, on_windows=on_windows)

    code = action(_ctx(_project(tmp_path, os_list), _config(tmp_path), env={SKIP_ENV: "1"}), CapturingSink())

    assert code == GateExit.PASSED
    assert runner.requests == []


@pytest.mark.os_agnostic
def test_a_missing_config_does_not_offer_the_skip_that_would_be_refused(tmp_path: Path) -> None:
    sink = CapturingSink()

    code = WindowsTestsAction(runner=_Runner(), on_windows=False)(_ctx(_project(tmp_path, _WINDOWS_ONLY)), sink)

    assert code == GateExit.CANNOT_RUN
    assert "[windows]" in sink.getvalue()
    assert SKIP_ENV not in sink.getvalue()


@pytest.mark.os_agnostic
def test_make_test_uses_the_action_that_knows_windows_only_projects() -> None:
    stage = next(stage for stage in PIPELINES["test"] if stage.name == "pytest")
    assert isinstance(stage.action, LocalTestsAction)
