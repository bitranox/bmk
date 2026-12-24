"""A project whose ``[tool.ci].os`` lists only Windows runners: its tests run on the Windows host alone."""

from __future__ import annotations

import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.helpers import _matrix
from bmk.adapters.stagerunner.helpers._parallel import PytestPlugins
from bmk.adapters.stagerunner.model import StageContext
from bmk.adapters.stagerunner.output import CapturingSink
from bmk.adapters.stagerunner.project import windows_only
from bmk.adapters.stagerunner.registry import PIPELINES, matrix_action
from bmk.adapters.stagerunner.venv import venv_python
from bmk.adapters.stagerunner.windows.gate import (
    SKIP_ENV,
    AgentRequest,
    AgentResult,
    AgentStage,
    BuildAgentRequest,
    CellTests,
    GateExit,
    IntegrationTestsAction,
    LocalTestsAction,
    RemoteOutcome,
    WindowsTests,
    WindowsTestsAction,
    windows_cell_tests,
)
from bmk.adapters.stagerunner.windows.settings import WindowsConfig, WindowsSettings, parse_windows_config
from bmk.domain.enums import ToolOutputFormat

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from bmk.adapters.stagerunner.output import OutputSink

_WINDOWS_ONLY = '["windows-latest"]'
_BOTH = '["ubuntu-latest", "windows-latest"]'
_TOOLS_PRESENT = shutil.which("uv") is not None and shutil.which("pyright") is not None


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


# --- coverage, integration tests and the version matrix on the Windows host --------------------


@dataclass
class _Probe:
    """Answers what the project's pytest loads without starting an interpreter."""

    plugins: PytestPlugins

    def __call__(self, python: str, /, *, env: Mapping[str, str], cwd: Path) -> PytestPlugins:
        return self.plugins


def _with_venv(project: Path) -> Path:
    """Give the project a venv the gate accepts as its interpreter's home."""
    python = venv_python(project / ".venv")
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    python.chmod(0o755)
    (project / ".venv" / "pyvenv.cfg").write_text("home = /nowhere\n", encoding="utf-8")
    return project


def _add(project: Path, toml: str) -> Path:
    with (project / "pyproject.toml").open("a", encoding="utf-8") as handle:
        handle.write(toml)
    return project


_COV = PytestPlugins(answered=True, xdist_loaded=True, cov_loaded=True)
_NO_COV = PytestPlugins(answered=True, xdist_loaded=True, cov_loaded=False)


def _gate(runner: _Runner, plugins: PytestPlugins, *, tests: WindowsTests = WindowsTests.UNIT) -> WindowsTestsAction:
    return WindowsTestsAction(runner=runner, probe=_Probe(plugins), on_windows=False, tests=tests)


@pytest.mark.os_agnostic
def test_the_coverage_floor_moves_to_windows_with_the_suite(tmp_path: Path) -> None:
    runner = _Runner()
    project = _add(
        _with_venv(_project(tmp_path, _WINDOWS_ONLY)),
        '[tool.coverage.run]\nsource = ["src/demo"]\n[tool.coverage.report]\nfail_under = 73\n',
    )

    assert _gate(runner, _COV)(_ctx(project, _config(tmp_path)), CapturingSink()) == GateExit.PASSED

    args = runner.requests[0].pytest_args
    assert "--cov=src/demo" in args
    assert "--cov-fail-under=73" in args
    assert "--no-cov" not in args


@pytest.mark.os_agnostic
def test_a_project_tested_on_linux_too_measures_no_coverage_on_windows(tmp_path: Path) -> None:
    runner = _Runner()

    _gate(runner, _COV)(_ctx(_with_venv(_project(tmp_path, _BOTH)), _config(tmp_path)), CapturingSink())

    args = runner.requests[0].pytest_args
    assert "--no-cov" in args
    assert not [arg for arg in args if arg.startswith("--cov")]


@pytest.mark.os_agnostic
def test_a_coverage_floor_nothing_can_measure_is_refused(tmp_path: Path) -> None:
    runner = _Runner()
    sink = CapturingSink()

    code = _gate(runner, _NO_COV)(_ctx(_with_venv(_project(tmp_path, _WINDOWS_ONLY)), _config(tmp_path)), sink)

    assert code == GateExit.CANNOT_RUN
    assert "pytest-cov" in sink.getvalue()
    assert runner.requests == []


@pytest.mark.os_agnostic
def test_a_floor_of_zero_needs_no_pytest_cov(tmp_path: Path) -> None:
    runner = _Runner()
    project = _add(_with_venv(_project(tmp_path, _WINDOWS_ONLY)), "[tool.coverage.report]\nfail_under = 0\n")

    assert _gate(runner, _NO_COV)(_ctx(project, _config(tmp_path)), CapturingSink()) == GateExit.PASSED


@pytest.mark.os_agnostic
def test_integration_tests_run_on_windows_with_only_their_marker_and_no_coverage(tmp_path: Path) -> None:
    runner = _Runner()
    project = _with_venv(_project(tmp_path, _WINDOWS_ONLY))

    code = _gate(runner, _COV, tests=WindowsTests.INTEGRATION)(_ctx(project, _config(tmp_path)), CapturingSink())

    assert code == GateExit.PASSED
    args = runner.requests[0].pytest_args
    assert args[args.index("-m") + 1] == "integration"
    assert args.count("-m") == 1
    assert "--no-cov" in args


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("os_list", "on_windows", "remote"),
    [(_WINDOWS_ONLY, False, True), (_WINDOWS_ONLY, True, False), (_BOTH, False, False)],
)
def test_the_integration_lane_goes_to_windows_only_for_a_windows_only_project(
    tmp_path: Path, os_list: str, on_windows: bool, remote: bool
) -> None:
    runner = _Runner()
    marker = tmp_path / "ran"
    action = IntegrationTestsAction(
        lambda _ctx: _marker_argv(marker), runner=runner, probe=_Probe(_COV), on_windows=on_windows
    )

    assert action(_ctx(_with_venv(_project(tmp_path, os_list)), _config(tmp_path)), CapturingSink()) == 0

    assert bool(runner.requests) is remote
    assert marker.exists() is not remote


@pytest.mark.os_agnostic
def test_each_matrix_cell_asks_windows_for_its_own_python_and_venv(tmp_path: Path) -> None:
    runner = _Runner()
    ctx = _ctx(_with_venv(_project(tmp_path, _WINDOWS_ONLY)), _config(tmp_path))
    cells = windows_cell_tests(ctx, runner=runner, probe=_Probe(_COV), on_windows=False)
    assert cells is not None

    assert cells("3.14").code == GateExit.PASSED
    assert cells("3.15t").code == GateExit.PASSED

    first, second = runner.requests
    assert first.sync_args[first.sync_args.index("--python") + 1] == "3.14"
    assert second.sync_args[second.sync_args.index("--python") + 1] == "3.15t"
    assert first.venv_name != second.venv_name


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("os_list", "on_windows"), [(_BOTH, False), (_WINDOWS_ONLY, True)])
def test_the_matrix_keeps_its_local_tests_for_every_other_project(
    tmp_path: Path, os_list: str, on_windows: bool
) -> None:
    ctx = _ctx(_project(tmp_path, os_list), _config(tmp_path))
    assert windows_cell_tests(ctx, runner=_Runner(), on_windows=on_windows) is None


@pytest.mark.os_agnostic
def test_a_matrix_cell_without_windows_config_cannot_run(tmp_path: Path) -> None:
    cells = windows_cell_tests(_ctx(_project(tmp_path, _WINDOWS_ONLY)), runner=_Runner(), on_windows=False)
    assert cells is not None

    answer = cells("3.15")

    assert answer.code == GateExit.CANNOT_RUN
    assert "[windows]" in answer.output


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("code", "status"),
    [
        (GateExit.PASSED, _matrix.CellStatus.PASSED),
        (GateExit.TESTS_FAILED, _matrix.CellStatus.FAIL),
        (GateExit.CANNOT_RUN, _matrix.CellStatus.ERROR),
    ],
)
def test_a_cell_reports_what_windows_answered(code: GateExit, status: _matrix.CellStatus) -> None:
    outcome = _matrix.windows_outcome(CellTests(code, "the reason\n"))
    assert outcome.status is status
    assert ("the reason" in outcome.detail) is (status is not _matrix.CellStatus.PASSED)


@pytest.mark.os_agnostic
def test_the_matrix_hands_the_windows_tests_to_every_cell(tmp_path: Path) -> None:
    project = _add(
        _project(tmp_path, _WINDOWS_ONLY),
        "",
    )
    text = (project / "pyproject.toml").read_text(encoding="utf-8")
    declared = 'classifiers = ["Programming Language :: Python :: 3.14", "Programming Language :: Python :: 3.15"]\n'
    (project / "pyproject.toml").write_text(text.replace("[tool.ci]", f"{declared}[tool.ci]"), encoding="utf-8")
    asked: list[str | None] = []

    def tests(python: str | None) -> CellTests:
        asked.append(python)
        return CellTests(GateExit.PASSED, "")

    def cell(
        _dir: Path,
        minor: str,
        *,
        quiet: bool,
        pytest_workers: str,
        run_tests: Callable[[str | None], CellTests] | None = None,
    ) -> _matrix.CellResult:
        assert run_tests is not None
        return _matrix.CellResult(minor, minor, _matrix.windows_outcome(run_tests(minor)).status)

    def prepare(_dir: Path, _minors: list[str], *, quiet: bool) -> None:
        return

    code = _matrix.main(project_dir=project, run_cell=cell, prepare_minors=prepare, env={}, run_tests=tests)

    assert code == 0
    assert sorted(python or "" for python in asked) == ["3.14", "3.15"]


@pytest.mark.os_agnostic
def test_the_integration_command_uses_the_action_that_knows_windows_only_projects() -> None:
    (stage,) = PIPELINES["test_integration"]
    assert isinstance(stage.action, IntegrationTestsAction)


@pytest.mark.os_agnostic
def test_a_matrix_cell_refuses_the_skip_that_would_leave_no_test_run(tmp_path: Path) -> None:
    runner = _Runner()
    ctx = _ctx(_with_venv(_project(tmp_path, _WINDOWS_ONLY)), _config(tmp_path), env={SKIP_ENV: "1"})
    cells = windows_cell_tests(ctx, runner=runner, probe=_Probe(_COV), on_windows=False)
    assert cells is not None

    answer = cells("3.15")

    assert answer.code == GateExit.CANNOT_RUN
    assert SKIP_ENV in answer.output
    assert not runner.requests


class _OverlapRunner(_Runner):
    """Holds each run until a second one has arrived, or shortly, and remembers whether two overlapped."""

    def __init__(self) -> None:
        super().__init__()
        self.overlapped = False
        self._meeting = threading.Barrier(2)

    def __call__(
        self,
        settings: WindowsSettings,
        request: AgentRequest | BuildAgentRequest,
        *,
        password: str,
        sink: OutputSink,
    ) -> RemoteOutcome:
        try:
            self._meeting.wait(timeout=0.5)
            self.overlapped = True
        except threading.BrokenBarrierError:
            self._meeting.reset()
        return super().__call__(settings, request, password=password, sink=sink)


@pytest.mark.os_agnostic
def test_matrix_cells_reach_the_windows_host_one_at_a_time(tmp_path: Path) -> None:
    runner = _OverlapRunner()
    ctx = _ctx(_with_venv(_project(tmp_path, _WINDOWS_ONLY)), _config(tmp_path))
    cells = windows_cell_tests(ctx, runner=runner, probe=_Probe(_COV), on_windows=False)
    assert cells is not None

    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(cells, ["3.14", "3.15"]))

    assert [answer.code for answer in answers] == [GateExit.PASSED, GateExit.PASSED]
    assert len(runner.requests) == 2
    assert not runner.overlapped


def _real_project(tmp_path: Path, *, classifiers: str, body: str) -> Path:
    """A project uv can install, tested only on Windows."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "cell-demo"\nversion = "1.0.0"\nrequires-python = ">=3.10"\n'
        f'classifiers = [{classifiers}]\n[project.optional-dependencies]\ndev = ["pytest"]\n'
        '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["cell_demo"]\n'
        '[tool.pytest.ini_options]\nmarkers = ["integration: long-running"]\n'
        f"[tool.ci]\nos = {_WINDOWS_ONLY}\n",
        encoding="utf-8",
    )
    (tmp_path / "cell_demo").mkdir()
    (tmp_path / "cell_demo" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_it.py").write_text(body, encoding="utf-8")
    return tmp_path


_VERSION = f"{sys.version_info.major}.{sys.version_info.minor}"
_CLASSIFIER = f'"Programming Language :: Python :: {_VERSION}"'


@pytest.mark.os_agnostic
@pytest.mark.local_only
@pytest.mark.skipif(not _TOOLS_PRESENT, reason="needs uv + pyright")
@pytest.mark.parametrize(("classifiers", "asked_for"), [(_CLASSIFIER, _VERSION), ("", None)])
def test_e2e_a_cell_takes_the_windows_answer_and_never_runs_the_tests_here(
    tmp_path: Path, classifiers: str, asked_for: str | None
) -> None:
    """The test fails on this machine, so the cell passes only when nothing ran it here."""
    project = _real_project(tmp_path, classifiers=classifiers, body="def test_it() -> None:\n    assert False\n")
    asked: list[str | None] = []

    def tests(python: str | None) -> CellTests:
        asked.append(python)
        return CellTests(GateExit.PASSED, "")

    assert _matrix.main(project_dir=project, quiet=True, run_tests=tests) == 0
    assert asked == [asked_for]


@pytest.mark.os_agnostic
@pytest.mark.local_only
@pytest.mark.skipif(not _TOOLS_PRESENT, reason="needs uv + pyright")
@pytest.mark.skipif(sys.platform == "win32", reason="on Windows the cells run their tests locally")
def test_e2e_test_all_without_a_windows_host_fails_and_names_the_section(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The test passes on this machine, so a green cell would mean it ran here."""
    project = _real_project(tmp_path, classifiers=_CLASSIFIER, body="def test_it() -> None:\n    assert True\n")

    assert matrix_action(_ctx(project)) != 0
    assert "[windows]" in capsys.readouterr().err
