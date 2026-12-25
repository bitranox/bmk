"""The Windows test gate: when it runs, what it asks the host to do, and its verdict.

The transport is a recording fake injected at the ``RemoteRunner`` seam, so nothing here opens an
ssh connection; the real ssh transport is exercised against stub programs in
``test_windows_ssh_runner.py``.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.helpers._parallel import PytestPlugins
from bmk.adapters.stagerunner.model import StageContext
from bmk.adapters.stagerunner.output import CapturingSink
from bmk.adapters.stagerunner.registry import PIPELINES
from bmk.adapters.stagerunner.windows.gate import (
    SKIP_ENV,
    AgentRequest,
    AgentResult,
    AgentStage,
    BuildAgentRequest,
    GateExit,
    RemoteOutcome,
    WindowsTestsAction,
    verdict,
)
from bmk.adapters.stagerunner.windows.settings import WindowsConfig, WindowsSettings, parse_windows_config
from bmk.adapters.stagerunner.windows.ssh_runner import AGENT_SCRIPT
from bmk.domain.enums import ToolOutputFormat

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from bmk.adapters.stagerunner.output import OutputSink

_SECRET = "s3cr3t pass"
_BOM = chr(0xFEFF)


def _pyproject(*, os_list: str = '["ubuntu-latest", "windows-latest"]', dev: bool = True) -> str:
    extra = '\n[project.optional-dependencies]\ndev = ["pytest"]\n' if dev else ""
    return (
        '[project]\nname = "demo"\nversion = "1.0.0"\n'
        'classifiers = ["Programming Language :: Python :: 3.13", "Programming Language :: Python :: 3.14"]\n'
        f"{extra}\n[tool.ci]\nos = {os_list}\n"
    )


@dataclass
class _Share:
    """A share root, a project on it, the password file, and the [windows] config naming them."""

    root: Path
    project: Path
    config: WindowsConfig


def _share(tmp_path: Path, *, pyproject: str | None = None, password: str = f"{_SECRET}\n") -> _Share:
    root = tmp_path / "share"
    project = root / "projects" / "demo"
    project.mkdir(parents=True)
    (project / "pyproject.toml").write_text(pyproject or _pyproject(), encoding="utf-8")
    secret = tmp_path / "share-password.txt"
    secret.write_text(password, encoding="utf-8", newline="")
    config = parse_windows_config(
        {
            "host": "winbox",
            "user": "builder",
            "ssh_key": str(tmp_path / "key"),
            "share_unc": "\\\\fileserver\\projects",
            "local_share_root": str(root),
            "password_file": str(secret),
        }
    )
    assert config.settings is not None, config.problems
    return _Share(root, project, config)


def _ctx(
    project: Path,
    config: WindowsConfig,
    *,
    env: Mapping[str, str] | None = None,
    args: tuple[str, ...] = (),
) -> StageContext:
    return StageContext(
        project_dir=project,
        args=args,
        output_format=ToolOutputFormat.JSON,
        python_cmd=sys.executable,
        package_name="",
        env=dict(env or {}),
        show_warnings=False,
        windows=config,
    )


def _passed() -> RemoteOutcome:
    return RemoteOutcome(AgentResult(stage=AgentStage.PYTEST, rc=0))


@dataclass
class _Call:
    settings: WindowsSettings
    request: AgentRequest
    password: str


@dataclass
class _FakeRunner:
    """Records each call and answers with a fixed outcome."""

    outcome: RemoteOutcome = field(default_factory=_passed)
    calls: list[_Call] = field(default_factory=list[_Call])

    def __call__(
        self,
        settings: WindowsSettings,
        request: AgentRequest | BuildAgentRequest,
        *,
        password: str,
        sink: OutputSink,
    ) -> RemoteOutcome:
        assert isinstance(request, AgentRequest), "the test gate never sends a build request"
        self.calls.append(_Call(settings, request, password))
        sink.write("remote output line\n")
        return self.outcome


@dataclass
class _FakeProbe:
    """Answers the parallel-plugin question with a fixed reading and records the interpreter asked."""

    plugins: PytestPlugins
    asked: list[str] = field(default_factory=list[str])

    def __call__(self, python: str, /, *, env: Mapping[str, str], cwd: Path) -> PytestPlugins:
        self.asked.append(python)
        return self.plugins


@dataclass
class _Ran:
    code: int
    output: str


def _run(action: WindowsTestsAction, ctx: StageContext) -> _Ran:
    sink = CapturingSink()
    return _Ran(action(ctx, sink), sink.getvalue())


# --- the [windows] section ---------------------------------------------------------------------


@pytest.mark.os_agnostic
def test_an_absent_section_configures_nothing_and_refuses_nothing() -> None:
    assert parse_windows_config({}) == WindowsConfig()
    assert parse_windows_config(None) == WindowsConfig()


@pytest.mark.os_agnostic
def test_a_full_section_validates_with_defaults_and_home_expanded(tmp_path: Path) -> None:
    config = parse_windows_config(
        {
            "host": "winbox",
            "user": "builder",
            "ssh_key": "~/.ssh/id",
            "share_unc": "\\\\fileserver\\projects",
            "local_share_root": str(tmp_path),
            "password_file": "~/pw.txt",
        }
    )
    assert config.settings is not None
    assert config.settings.drive == "W:"
    assert config.settings.timeout_seconds == 3600
    assert "~" not in str(config.settings.ssh_key)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("override", "problem"),
    [
        ({"host": "-oProxyCommand=evil"}, "windows.host:"),
        ({"drive": "WW"}, "windows.drive:"),
        ({"share_unc": "/not/unc"}, "windows.share_unc:"),
        ({"local_share_root": "relative/dir"}, "windows.local_share_root:"),
        ({"timeout_seconds": 0}, "windows.timeout_seconds:"),
        ({"timeout_seconds": True}, "windows.timeout_seconds:"),
        ({"hots": "typo"}, "windows.hots:"),
    ],
)
def test_a_bad_value_is_refused_naming_its_key(tmp_path: Path, override: dict[str, object], problem: str) -> None:
    raw: dict[str, object] = {
        "host": "winbox",
        "user": "builder",
        "ssh_key": "k",
        "share_unc": "\\\\fileserver\\projects",
        "local_share_root": str(tmp_path),
        "password_file": "p",
        **override,
    }
    config = parse_windows_config(raw)
    assert config.settings is None
    assert any(line.startswith(problem) for line in config.problems), config.problems


_NAME_RULE = '(letters, digits and "._-", not starting with "." or "-")'
_WINDOWS_KEYS = (
    "host, hosts, workday_host, copy_hosts, busy_percent, user, ssh_key, share_unc, drive, "
    "local_share_root, password_file, timeout_seconds"
)
#: One bad value each, over a section that is otherwise valid, and the one line bmk prints for it.
_WINDOWS_REFUSALS: list[tuple[dict[str, object], str]] = [
    (
        {"host": "-oProxyCommand=evil"},
        f"windows.host: must be a host name such as \"winbox\" {_NAME_RULE}, not '-oProxyCommand=evil'",
    ),
    ({"user": "a b"}, f"windows.user: must be a user name such as \"builder\" {_NAME_RULE}, not 'a b'"),
    ({"host": "a" * 254}, "windows.host: must be at most 253 characters, not 254"),
    ({"host": True}, "windows.host: must be a string, not a boolean"),
    (
        {"share_unc": "/not/unc"},
        "windows.share_unc: must be a share as Windows names it, such as \"\\\\server\\share\", not '/not/unc'",
    ),
    ({"drive": "WW"}, "windows.drive: must be a drive letter and a colon such as \"W:\", not 'WW'"),
    ({"drive": 3}, "windows.drive: must be a string, not a number"),
    ({"ssh_key": 3}, "windows.ssh_key: must be a path, not a number"),
    # The refusal echoes the parsed path, which Windows renders with a backslash.
    (
        {"local_share_root": "relative/dir"},
        f"windows.local_share_root: must be an absolute path, got {str(PurePath('relative/dir'))!r}",
    ),
    ({"timeout_seconds": 0}, "windows.timeout_seconds: must be at least 1, not 0"),
    ({"timeout_seconds": 86_401}, "windows.timeout_seconds: must be at most 86400, not 86401"),
    ({"timeout_seconds": True}, "windows.timeout_seconds: must be a whole number, not a boolean"),
    ({"hots": "typo"}, f"windows.hots: unknown key (known here: {_WINDOWS_KEYS})"),
]
_WINDOWS_REFUSAL_IDS = [
    "host-an-option",
    "user-with-a-space",
    "host-too-long",
    "host-a-boolean",
    "share-not-unc",
    "drive-not-a-letter",
    "drive-a-number",
    "key-a-number",
    "root-relative",
    "timeout-zero",
    "timeout-past-a-day",
    "timeout-a-boolean",
    "unknown-key",
]


def _windows_problems(tmp_path: Path, override: dict[str, object]) -> tuple[str, ...]:
    raw: dict[str, object] = {
        "host": "winbox",
        "user": "builder",
        "ssh_key": "k",
        "share_unc": "\\\\fileserver\\projects",
        "local_share_root": str(tmp_path),
        "password_file": "p",
        **override,
    }
    config = parse_windows_config(raw)
    assert config.settings is None
    return config.problems


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("override", "line"), _WINDOWS_REFUSALS, ids=_WINDOWS_REFUSAL_IDS)
def test_every_refusal_of_the_section_is_one_line_in_bmk_s_words(
    tmp_path: Path, override: dict[str, object], line: str
) -> None:
    assert _windows_problems(tmp_path, override) == (line,)


@pytest.mark.os_agnostic
def test_a_section_missing_its_required_keys_names_each_one() -> None:
    assert parse_windows_config({"host": "winbox"}).problems == (
        "windows.user: must be set",
        "windows.ssh_key: must be set",
        "windows.share_unc: must be set",
        "windows.local_share_root: must be set",
        "windows.password_file: must be set",
    )


#: Phrases of the validation library's own messages and the name of bmk's private model.
_WINDOWS_LIBRARY_WORDS = (
    "Input should",
    "Input is not",
    "should match pattern",
    "Field required",
    "Extra inputs",
    "String should",
    "Value should",
    "Value error",
    "pathlib",
    "WindowsSettings",
)


@pytest.mark.os_agnostic
def test_no_refusal_of_the_section_carries_the_validation_library_s_words(tmp_path: Path) -> None:
    lines = [line for override, _ in _WINDOWS_REFUSALS for line in _windows_problems(tmp_path, override)]
    lines += parse_windows_config({"host": "winbox"}).problems

    assert len(lines) == len(_WINDOWS_REFUSALS) + 5
    assert [(line, word) for line in lines for word in _WINDOWS_LIBRARY_WORDS if word in line] == []


# --- when the gate runs inside make test ---------------------------------------------------------


@pytest.mark.os_agnostic
def test_a_project_that_lists_no_windows_runner_is_skipped_silently(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    share = _share(tmp_path, pyproject=_pyproject(os_list='["ubuntu-latest", "macos-latest"]'))
    runner = _FakeRunner()
    ran = _run(WindowsTestsAction(runner=runner), _ctx(share.project, share.config))
    assert (ran.code, ran.output, runner.calls) == (0, "", [])
    assert capsys.readouterr().err == ""


@pytest.mark.os_agnostic
def test_skip_env_skips_with_one_stderr_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    share = _share(tmp_path)
    runner = _FakeRunner()
    ran = _run(WindowsTestsAction(runner=runner), _ctx(share.project, share.config, env={SKIP_ENV: "1"}))
    assert (ran.code, runner.calls) == (0, [])
    assert capsys.readouterr().err.splitlines() == [f"bmk: Windows tests skipped ({SKIP_ENV}=1)"]


@pytest.mark.os_agnostic
def test_skip_env_zero_does_not_skip(tmp_path: Path) -> None:
    share = _share(tmp_path)
    runner = _FakeRunner()
    ran = _run(WindowsTestsAction(runner=runner), _ctx(share.project, share.config, env={SKIP_ENV: "0"}))
    assert (ran.code, len(runner.calls)) == (0, 1)


@pytest.mark.os_agnostic
def test_windows_listed_without_config_is_a_loud_refusal_naming_section_and_opt_out(tmp_path: Path) -> None:
    share = _share(tmp_path)
    runner = _FakeRunner()
    ran = _run(WindowsTestsAction(runner=runner), _ctx(share.project, WindowsConfig()))
    assert ran.code == GateExit.CANNOT_RUN
    assert runner.calls == []
    lines = ran.output.splitlines()
    assert len(lines) == 1
    assert "[windows]" in lines[0]
    assert f"{SKIP_ENV}=1" in lines[0]


@pytest.mark.os_agnostic
def test_a_refused_section_names_each_problem(tmp_path: Path) -> None:
    share = _share(tmp_path)
    config = parse_windows_config({"host": "winbox"})
    ran = _run(WindowsTestsAction(runner=_FakeRunner()), _ctx(share.project, config))
    assert ran.code == GateExit.CANNOT_RUN
    assert "windows.user: must be set" in ran.output


# --- bmk test-windows (standalone) ---------------------------------------------------------------


@pytest.mark.os_agnostic
def test_standalone_runs_even_when_no_windows_runner_is_listed_and_skip_is_set(tmp_path: Path) -> None:
    share = _share(tmp_path, pyproject=_pyproject(os_list='["ubuntu-latest"]'))
    runner = _FakeRunner()
    ran = _run(
        WindowsTestsAction(runner=runner, standalone=True), _ctx(share.project, share.config, env={SKIP_ENV: "1"})
    )
    assert (ran.code, len(runner.calls)) == (0, 1)


@pytest.mark.os_agnostic
def test_standalone_without_config_names_the_section_but_not_the_opt_out(tmp_path: Path) -> None:
    share = _share(tmp_path)
    ran = _run(WindowsTestsAction(runner=_FakeRunner(), standalone=True), _ctx(share.project, WindowsConfig()))
    assert ran.code == GateExit.CANNOT_RUN
    assert "bmk test-windows needs bmk's [windows] config" in ran.output
    assert SKIP_ENV not in ran.output


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("standalone", "fresh"), [(True, True), (False, False)])
def test_fresh_is_honoured_only_by_the_standalone_command(tmp_path: Path, standalone: bool, fresh: bool) -> None:
    share = _share(tmp_path)
    runner = _FakeRunner()
    _run(WindowsTestsAction(runner=runner, standalone=standalone), _ctx(share.project, share.config, args=("--fresh",)))
    assert runner.calls[0].request.fresh is fresh


# --- what the host is asked to do ----------------------------------------------------------------


@pytest.mark.os_agnostic
def test_the_request_names_the_project_on_the_share_and_a_per_path_venv(tmp_path: Path) -> None:
    share = _share(tmp_path)
    runner = _FakeRunner()
    action = WindowsTestsAction(runner=runner)
    _run(action, _ctx(share.project, share.config))
    _run(action, _ctx(share.project, share.config))
    first, second = runner.calls[0].request, runner.calls[1].request
    assert first.project_rel == "projects\\demo"
    assert (first.drive, first.share_unc, first.user) == ("W:", "\\\\fileserver\\projects", "builder")
    assert re.fullmatch(r"demo-[0-9a-f]{10}", first.venv_name)
    assert first.venv_name == second.venv_name
    assert first.run_id != second.run_id


@pytest.mark.os_agnostic
def test_another_checkout_of_the_same_project_gets_its_own_venv(tmp_path: Path) -> None:
    share = _share(tmp_path)
    other = share.root / "worktrees" / "demo"
    other.mkdir(parents=True)
    (other / "pyproject.toml").write_text(_pyproject(), encoding="utf-8")
    runner = _FakeRunner()
    _run(WindowsTestsAction(runner=runner), _ctx(share.project, share.config))
    _run(WindowsTestsAction(runner=runner), _ctx(other, share.config))
    assert runner.calls[0].request.venv_name != runner.calls[1].request.venv_name


@pytest.mark.os_agnostic
def test_the_sync_uses_the_lock_the_newest_classifier_and_the_dev_extra(tmp_path: Path) -> None:
    share = _share(tmp_path)
    runner = _FakeRunner()
    _run(WindowsTestsAction(runner=runner), _ctx(share.project, share.config))
    assert runner.calls[0].request.sync_args == (
        "sync",
        "--frozen",
        "--python",
        "3.14",
        "--no-default-groups",
        "--extra",
        "dev",
        "--reinstall-package=demo",
    )


@pytest.mark.os_agnostic
def test_no_dev_extra_means_no_extra_flag(tmp_path: Path) -> None:
    share = _share(tmp_path, pyproject=_pyproject(dev=False))
    runner = _FakeRunner()
    _run(WindowsTestsAction(runner=runner), _ctx(share.project, share.config))
    assert "--extra" not in runner.calls[0].request.sync_args


@pytest.mark.os_agnostic
def test_without_a_local_venv_the_run_is_serial_with_the_plain_marker_exclusion(tmp_path: Path) -> None:
    share = _share(tmp_path)
    runner = _FakeRunner()
    probe = _FakeProbe(PytestPlugins(xdist_loaded=True, cov_loaded=True))
    _run(WindowsTestsAction(runner=runner, probe=probe), _ctx(share.project, share.config))
    assert probe.asked == []
    assert runner.calls[0].request.pytest_args == ("-m", "not integration", "--tb=short", "-q")


@pytest.mark.os_agnostic
def test_the_local_venv_decides_markers_xdist_and_coverage_off(tmp_path: Path) -> None:
    share = _share(tmp_path)
    interpreter = tmp_path / "venv-python"
    interpreter.write_text("", encoding="utf-8")
    plugins = PytestPlugins(xdist_installed=True, xdist_loaded=True, cov_loaded=True, project_markexpr="slow")
    probe = _FakeProbe(plugins)
    runner = _FakeRunner()
    ctx = _ctx(share.project, share.config, env={"PIPAPI_PYTHON_LOCATION": str(interpreter)})
    _run(WindowsTestsAction(runner=runner, probe=probe), ctx)
    assert probe.asked == [str(interpreter)]
    assert runner.calls[0].request.pytest_args == (
        "-n",
        "auto",
        "--dist",
        "loadgroup",
        "-m",
        "(slow) and not (integration)",
        "--no-cov",
        "--tb=short",
        "-q",
    )


@pytest.mark.os_agnostic
def test_a_bad_worker_override_stops_the_gate_with_one_line(tmp_path: Path) -> None:
    share = _share(tmp_path)
    runner = _FakeRunner()
    ctx = _ctx(share.project, share.config, env={"BMK_TEST_WORKERS": "lots"})
    ran = _run(WindowsTestsAction(runner=runner), ctx)
    assert (ran.code, runner.calls) == (GateExit.CANNOT_RUN, [])
    assert "BMK_TEST_WORKERS" in ran.output


@pytest.mark.os_agnostic
def test_a_project_outside_the_share_root_is_refused_before_any_transport(tmp_path: Path) -> None:
    share = _share(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "pyproject.toml").write_text(_pyproject(), encoding="utf-8")
    runner = _FakeRunner()
    ran = _run(WindowsTestsAction(runner=runner), _ctx(outside, share.config))
    assert (ran.code, runner.calls) == (GateExit.CANNOT_RUN, [])
    assert "is not below windows.local_share_root" in ran.output


# --- the password -------------------------------------------------------------------------------


@pytest.mark.os_agnostic
@pytest.mark.parametrize("stored", [f"{_SECRET}\n", f"{_SECRET}\r\n", f"{_BOM}{_SECRET}", _SECRET])
def test_the_password_reaches_the_transport_byte_exact(tmp_path: Path, stored: str) -> None:
    share = _share(tmp_path, password=stored)
    runner = _FakeRunner()
    _run(WindowsTestsAction(runner=runner), _ctx(share.project, share.config))
    assert runner.calls[0].password == _SECRET


@pytest.mark.os_agnostic
@pytest.mark.parametrize("stored", ["", "\n", f"{_SECRET}\nsecond line\n"])
def test_a_password_file_that_is_not_one_line_is_refused_without_echoing_it(tmp_path: Path, stored: str) -> None:
    share = _share(tmp_path, password=stored)
    runner = _FakeRunner()
    ran = _run(WindowsTestsAction(runner=runner), _ctx(share.project, share.config))
    assert (ran.code, runner.calls) == (GateExit.CANNOT_RUN, [])
    assert "exactly one non-empty line" in ran.output
    assert _SECRET not in ran.output


@pytest.mark.os_agnostic
def test_a_missing_password_file_is_refused(tmp_path: Path) -> None:
    share = _share(tmp_path)
    assert share.config.settings is not None
    share.config.settings.password_file.unlink()
    ran = _run(WindowsTestsAction(runner=_FakeRunner()), _ctx(share.project, share.config))
    assert ran.code == GateExit.CANNOT_RUN
    assert "cannot read windows.password_file" in ran.output


# --- the verdict --------------------------------------------------------------------------------


def _pytest_result(rc: int) -> RemoteOutcome:
    return RemoteOutcome(AgentResult(stage=AgentStage.PYTEST, rc=rc))


def _stage_result(stage: AgentStage, rc: int) -> RemoteOutcome:
    return RemoteOutcome(AgentResult(stage=stage, rc=rc, detail="it broke"))


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("outcome", "code", "says"),
    [
        (_pytest_result(0), GateExit.PASSED, "PASSED"),
        (_pytest_result(1), GateExit.TESTS_FAILED, "FAILED"),
        (_pytest_result(2), GateExit.TESTS_FAILED, "FAILED"),
        (_pytest_result(5), GateExit.TESTS_FAILED, "FAILED"),
        (_pytest_result(4), GateExit.CANNOT_RUN, "pytest exited 4"),
        (_stage_result(AgentStage.SYNC, 2), GateExit.CANNOT_RUN, "sync failed: it broke"),
        (_stage_result(AgentStage.MAP, 86), GateExit.CANNOT_RUN, "map failed: it broke"),
        (_stage_result(AgentStage.SETUP, 1), GateExit.CANNOT_RUN, "setup failed: it broke"),
        (RemoteOutcome(None, 255, detail="ssh exited 255"), GateExit.CANNOT_RUN, "ssh exited 255"),
        (RemoteOutcome(None, 255), GateExit.CANNOT_RUN, "transport exit 255"),
        (RemoteOutcome(None, -9, timed_out=True, detail="no verdict within"), GateExit.CANNOT_RUN, "no verdict within"),
    ],
)
def test_the_verdict_maps_every_ending_to_one_of_three_codes(outcome: RemoteOutcome, code: GateExit, says: str) -> None:
    decided = verdict(outcome, host="winbox")
    assert decided.code == code
    assert says in decided.line
    assert "\n" not in decided.line


@pytest.mark.os_agnostic
def test_the_stage_returns_the_verdict_code_and_writes_its_line(tmp_path: Path) -> None:
    share = _share(tmp_path)
    runner = _FakeRunner(outcome=_pytest_result(1))
    ran = _run(WindowsTestsAction(runner=runner), _ctx(share.project, share.config))
    assert ran.code == GateExit.TESTS_FAILED
    assert ran.output.splitlines()[-2:] == ["remote output line", "Windows tests FAILED on winbox (pytest exit 1)"]


# --- the pipelines and the shipped agent ---------------------------------------------------------


@pytest.mark.os_agnostic
def test_make_test_ends_with_the_windows_stage_after_every_other() -> None:
    stages = PIPELINES["test"]
    last = max(stages, key=lambda stage: stage.order)
    assert last.name == "windows_tests"
    assert isinstance(last.action, WindowsTestsAction)
    assert all(stage.order < last.order for stage in stages if stage is not last)


@pytest.mark.os_agnostic
def test_test_windows_is_its_own_pipeline() -> None:
    (stage,) = PIPELINES["test_windows"]
    assert isinstance(stage.action, WindowsTestsAction)


@pytest.mark.os_agnostic
def test_the_agent_reads_only_fields_the_request_carries() -> None:
    """Python builds the request, PowerShell reads it: a field renamed on one side only reaches the
    agent as a missing property, which ``Set-StrictMode`` turns into a crash on the host."""
    script = AGENT_SCRIPT.read_text(encoding="utf-8")
    build = _ps_function(script, "Invoke-Build")
    rest = script.replace(build, "")
    read_by_build = set(re.findall(r"\$[Rr]equest\.(\w+)", build))
    read_by_rest = set(re.findall(r"\$[Rr]equest\.(\w+)", rest))
    assert read_by_build
    assert read_by_rest
    assert read_by_build <= set(BuildAgentRequest.model_fields)
    # The main block reads the shared fields of whichever request arrived, so they must be in both.
    assert read_by_rest <= set(AgentRequest.model_fields)
    shared = set(re.findall(r"\$request\.(\w+)", script[script.index("$runDir = $null") :]))
    assert shared <= set(AgentRequest.model_fields) & set(BuildAgentRequest.model_fields)


def _ps_function(script: str, name: str) -> str:
    """One PowerShell function of the agent, from its ``function`` line to the next top-level one."""
    start = script.index(f"function {name} {{")
    ends = [at for marker in ("\nfunction ", "\n$runDir = $null") if (at := script.find(marker, start + 1)) != -1]
    return script[start : min(ends)]


@pytest.mark.os_agnostic
def test_the_venv_slot_is_held_across_the_fresh_removal_the_sync_and_pytest() -> None:
    """Another run of the same checkout must not delete or re-sync the venv under this run's pytest;
    tests/test_windows_agent_venv_slots.py proves a held slot sends a second run to its own venv."""
    script = AGENT_SCRIPT.read_text(encoding="utf-8")
    gate = script[script.index("function Invoke-Gate {") : script.index("function Invoke-VenvGate {")]
    assert gate.index("Enter-VenvSlot") < gate.index("-Venv $slot.Venv") < gate.index("$slot.Held.Dispose()")
    assert "finally" in gate[gate.index("-Venv $slot.Venv") : gate.index("$slot.Held.Dispose()")]
    body = script[script.index("function Invoke-VenvGate {") :]
    assert body.index("FRESH - removing") < body.index("-FilePath 'uv'") < body.index("-FilePath $python")


@pytest.mark.os_agnostic
def test_the_agent_writes_the_marker_and_only_what_bmk_parses() -> None:
    script = AGENT_SCRIPT.read_text(encoding="utf-8")
    assert "'BMK-WINDOWS-RESULT '" in script
    payload = re.search(r"\[ordered\]@\{([^}]*)\}", script)
    assert payload is not None
    assert set(re.findall(r"(\w+) = \$", payload.group(1))) == set(AgentResult.model_fields)
    stages = set(re.findall(r"(?:stage = |-Stage )'(\w+)'", script))
    assert stages == {stage.value for stage in AgentStage}


@pytest.mark.os_agnostic
def test_the_venv_override_reaches_the_sync_but_not_the_tests() -> None:
    """Left set for pytest, UV_PROJECT_ENVIRONMENT redirects every uv call a test makes on a scratch
    project into the gate's own venv, and an ``--exact`` sync there strips the venv mid-run (bmk's
    own suite lost bmk, hypothesis and rtoml that way). The tests get the venv as make test's do."""
    script = _ps_function(AGENT_SCRIPT.read_text(encoding="utf-8"), "Invoke-VenvGate")
    set_at = script.index("$env:UV_PROJECT_ENVIRONMENT = $venv")
    sync_at = script.index("-FilePath 'uv'")
    removed_at = script.index("Remove-Item -LiteralPath 'Env:UV_PROJECT_ENVIRONMENT'")
    pytest_at = script.index("-FilePath $python")
    assert set_at < sync_at < removed_at < pytest_at
    assert script.count("UV_PROJECT_ENVIRONMENT = ") == 1
    for pin in (
        "$env:VIRTUAL_ENV = $venv",
        "$env:PIPAPI_PYTHON_LOCATION = $python",
        "$env:PATH = (Join-Path $venv 'Scripts')",
    ):
        assert removed_at < script.index(pin) < pytest_at


@pytest.mark.os_agnostic
def test_the_build_venv_override_is_gone_before_nuitka_runs() -> None:
    """A build's sync targets the run's venv; Nuitka and the smoke test must not inherit the override."""
    build = _ps_function(AGENT_SCRIPT.read_text(encoding="utf-8"), "Invoke-Build")
    set_at = build.index("$env:UV_PROJECT_ENVIRONMENT = $venv")
    removed_at = build.index("Remove-Item -LiteralPath 'Env:UV_PROJECT_ENVIRONMENT'")
    assert set_at < build.index("'sync', '--frozen'") < removed_at < build.index("-FilePath $python")
