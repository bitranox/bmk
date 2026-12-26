"""The Windows test gate: when it runs, what it asks the Windows host to do, and its verdict.

The suite runs on a Windows host against the SAME tree, read from the share this machine also
mounts: the host maps the share, syncs a venv of its own from ``uv.lock`` and runs pytest there.
Only pytest is run. The type check already covers Windows on this side (``make test`` runs pyright
once per platform ``[tool.ci].os`` declares, see ``project.pyright_runs``), and ruff, bandit,
pip-audit and import-linter give the same answer on any OS. Coverage is not measured on Windows when
the suite also runs on this side: that run enforces the floor.

In ``make test`` the gate is the last stage, after every Linux check, and runs only when
``[tool.ci].os`` lists a ``windows-*`` runner: silently skipped otherwise, skipped with one stderr
line under ``BMK_SKIP_WINDOWS=1``, and a loud refusal when Windows is listed but bmk's ``[windows]``
section is not configured. ``bmk test-windows`` runs it on request, whatever ``[tool.ci].os`` says.

A project whose ``[tool.ci].os`` lists nothing but ``windows-*`` runners is not tested on this side at
all (:class:`LocalTestsAction`), so this gate is its only test run: the skip is refused for it, and its
coverage floor is enforced on the Windows host. Its integration tests (:class:`IntegrationTestsAction`)
and the tests of every ``make test-all`` cell (:func:`windows_cell_tests`) run there too.

The transport is a :class:`RemoteRunner`, injected: bmk's own suite drives the gate with a fake one
and never opens an ssh connection.

Exit codes: 0 the suite passed on Windows, 1 tests failed there, 2 the gate could not run.
"""

from __future__ import annotations

import hashlib
import re
import sys
import threading
import uuid
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from bmk.domain.enums import PyrightPlatform, ToolOutputFormat
from bmk.domain.errors import RefusalError

from ..actions import ToolAction
from ..context import resolve_test_python
from ..helpers._coverage import CoverageConfig
from ..helpers._parallel import (
    ParallelProbe,
    ParallelSupport,
    PytestPlugins,
    marker_args,
    probe_parallel,
    resolve_test_workers,
    xdist_args,
)
from ..output import CapturingSink
from ..project import pyright_platforms, windows_only
from ..signals import interrupted
from ..venv import desired_python_minor, reinstall_project_flag, sync_extras

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from ..model import StageContext
    from ..output import OutputSink
    from .settings import WindowsConfig, WindowsSettings

__all__ = [
    "RESULT_MARKER",
    "SKIP_ENV",
    "AgentRequest",
    "AgentResult",
    "AgentStage",
    "BuildAgentRequest",
    "CellTests",
    "GateExit",
    "GateVerdict",
    "IntegrationTestsAction",
    "LocalTestsAction",
    "RemoteOutcome",
    "RemoteRunner",
    "WindowsRefusedError",
    "WindowsTests",
    "WindowsTestsAction",
    "plan_request",
    "read_password",
    "share_relative_path",
    "verdict",
    "windows_cell_tests",
    "windows_listed",
]

#: ``BMK_SKIP_WINDOWS=1`` skips the gate inside ``make test`` for one run.
SKIP_ENV = "BMK_SKIP_WINDOWS"
#: The one stdout line of the agent bmk parses; ``agent.ps1`` writes the same prefix.
RESULT_MARKER = "BMK-WINDOWS-RESULT "

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FAILED_TESTS = frozenset({1, 2, 5})  # failures, interrupted by collection errors, nothing collected
_NOT_A_NAME = re.compile(r"[^A-Za-z0-9._-]")
_SKIP_REFUSED = (
    f"{SKIP_ENV}=1 is refused: [tool.ci].os lists only windows runners, so skipping them would run no test at all"
)
_CONFIG_KEYS = "host, user, ssh_key, share_unc, local_share_root and password_file"


class AgentStage(str, Enum):
    """The step of the remote run a result reports on."""

    MAP = "map"  # mapping the share to a drive letter
    SETUP = "setup"  # reading the request, preparing directories, finding the project
    SYNC = "sync"  # uv sync of the VM-local venv from the lock
    PYTEST = "pytest"  # the suite itself
    PYTHON = "python"  # a build: installing the build's Python with uv
    BUILD = "build"  # a build: Nuitka compiling the executable
    SMOKE = "smoke"  # a build: the executable's --version run
    COPY = "copy"  # a build: copying the executable back to the share; rc 0 here is success


class WindowsTests(str, Enum):
    """Which tests a run on the Windows host is for."""

    UNIT = "unit"  # make test's suite, with the coverage floor when it runs nowhere else
    INTEGRATION = "integration"  # the integration lane: only the tests carrying that marker
    CELL = "cell"  # one Python version of make test-all, which measures no coverage


class GateExit(IntEnum):
    """The gate's exit code."""

    PASSED = 0
    TESTS_FAILED = 1
    CANNOT_RUN = 2


class AgentRequest(BaseModel):
    """What the agent is asked to do; sent to it as JSON on stdin, never on a command line.

    Attributes:
        run_id: Names the per-run directory and the copied script.
        share_unc: The share to map.
        drive: The drive letter to map it to.
        user: The account the share is mapped as.
        project_rel: The project directory below the share root, backslash-separated.
        venv_name: The persistent VM-local venv, one per project path (and per Python in ``make test-all``).
        sync_args: uv's arguments for the venv sync.
        pytest_args: pytest's arguments after ``-m pytest -p no:cacheprovider``.
        fresh: Delete the venv before syncing it.
        source_archive: The project as an archive beside the agent (see :mod:`.source_copy`); empty
            when the machine reads it from the share.
        mode: Tells the agent this is a test run.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["test"] = "test"
    run_id: str
    share_unc: str
    drive: str
    user: str
    project_rel: str
    venv_name: str
    sync_args: tuple[str, ...]
    pytest_args: tuple[str, ...]
    fresh: bool = False
    source_archive: str = ""


class BuildAgentRequest(BaseModel):
    """An executable build on the Windows host; sent like :class:`AgentRequest`.

    The source and the output directory both live on the share, below the project's git
    directory: the agent copies the source to its local run directory, builds there, and copies
    the executable back to ``out_rel``.

    Attributes:
        mode: Tells the agent this is a build.
        run_id: Names the per-run directory and the copied script.
        share_unc: The share to map.
        drive: The drive letter to map it to.
        user: The account the share is mapped as.
        source_rel: The staged source below the share root, backslash-separated.
        out_rel: Where the executable goes, below the share root, backslash-separated.
        name: The executable's name without ``.exe``.
        entry_point: The ``module:function`` it runs.
        python: The Python minor it is compiled on.
        nuitka_requirement: What the build installs as Nuitka (``nuitka>=4.4.1``).
        nuitka_args: Extra Nuitka arguments, passed through verbatim.
        folder: The one folder inside the zip the executable comes back in; empty when it comes
            back as a single ``.exe``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["build"] = "build"
    run_id: str
    share_unc: str
    drive: str
    user: str
    source_rel: str
    out_rel: str
    name: str
    entry_point: str
    python: str
    nuitka_requirement: str
    nuitka_args: tuple[str, ...] = ()
    folder: str = ""


class AgentResult(BaseModel):
    """The agent's verdict line, decoded.

    Attributes:
        stage: The step the run ended in.
        rc: That step's code (a Win32 error for ``map``, the tool's exit code otherwise).
        detail: What went wrong, when something did.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    stage: AgentStage
    rc: int
    detail: str = ""


@dataclass(frozen=True, slots=True)
class RemoteTests:
    """Which tests a run is for, and how; the default is ``make test``'s suite beside a local run.

    Attributes:
        tests: The tests to run.
        floor: Measure coverage on the Windows host and enforce the project's floor there.
        python: The Python to test on; None for the newest one the project declares.
        asked_here: The interpreter on this machine that says what the project's pytest loads; None
            for the project venv's.
    """

    tests: WindowsTests = WindowsTests.UNIT
    floor: bool = False
    python: str | None = None
    asked_here: Path | None = None


@dataclass(frozen=True, slots=True)
class RemoteOutcome:
    """What a remote run came back with.

    Attributes:
        result: The agent's verdict; None when no verdict line arrived.
        transport_rc: The exit code of the transport (ssh), or of the copy that failed.
        timed_out: The run outlived ``timeout_seconds`` and its process tree was killed.
        detail: The transport's own reason, for a run without a verdict.
        started: The agent was started on the host; False when it could not even be copied there.
        host: The machine the run went to; empty when the transport did not choose one.
    """

    result: AgentResult | None
    transport_rc: int = 0
    timed_out: bool = False
    detail: str = ""
    started: bool = True
    host: str = ""


class RemoteRunner(Protocol):
    """Runs the agent on the Windows host and returns what came back (``ssh_runner`` in production)."""

    def __call__(
        self, settings: WindowsSettings, request: AgentRequest | BuildAgentRequest, *, password: str, sink: OutputSink
    ) -> RemoteOutcome: ...


class WindowsRefusedError(Exception):
    """The Windows host cannot be asked; the message is the one line that says why.

    Raised for a project outside the share, for an unreadable password file and for a test setting
    that cannot be honoured there; the test gate and the executable build both report it as a refusal.
    """


def windows_listed(project_dir: Path) -> bool:
    """Whether ``[tool.ci].os`` lists a ``windows-*`` runner.

    Example:
        >>> from pathlib import Path
        >>> windows_listed(Path("does-not-exist"))
        False
    """
    return PyrightPlatform.WINDOWS in pyright_platforms(project_dir / "pyproject.toml")


def _left_to_windows(ctx: StageContext, *, on_windows: bool) -> bool:
    """Whether the Windows host is the only place this project's tests run.

    Never when bmk itself runs on Windows: the local run is then the Windows run.
    """
    return not on_windows and windows_only(ctx.project_dir / "pyproject.toml")


class LocalTestsAction(ToolAction):
    """A test stage on this machine that a Windows-only project leaves to the Windows host.

    Args:
        build_argv: The command that runs the tests here.
        on_windows: Whether bmk runs on Windows (injectable for tests).
    """

    def __init__(
        self, build_argv: Callable[[StageContext], list[str]], *, on_windows: bool = sys.platform == "win32"
    ) -> None:
        super().__init__(build_argv)
        self._on_windows = on_windows

    def __call__(self, ctx: StageContext, sink: OutputSink) -> int:
        if _left_to_windows(ctx, on_windows=self._on_windows):
            sink.write("bmk: [tool.ci].os lists only windows runners: the tests run on the Windows host only\n")
            return GateExit.PASSED
        return super().__call__(ctx, sink)

    def kept_here(self) -> ToolAction:
        """The same command, run on this machine whatever the project lists.

        For a pipeline whose overlay took the Windows stage out: leaving the suite to a stage that
        is not there would pass without running a test.
        """
        return ToolAction(self._build_argv)


def share_relative_path(project_dir: Path, settings: WindowsSettings) -> str:
    """The project directory below the share root, as the Windows side spells it.

    Raises:
        WindowsRefusedError: The project is not on the share, so the host cannot reach it.
    """
    root = settings.local_share_root.resolve()
    try:
        relative = project_dir.resolve().relative_to(root)
    except ValueError:
        msg = (
            f"{project_dir} is not below windows.local_share_root ({root}), so the Windows host cannot "
            f"reach it through {settings.share_unc}"
        )
        raise WindowsRefusedError(msg) from None
    return "\\".join(relative.parts)


def _venv_name(project_dir: Path, settings: WindowsSettings, project_rel: str, *, python: str | None) -> str:
    """One persistent venv per project PATH: two checkouts of one project never share a venv.

    A version cell of ``make test-all`` gets one per Python as well, or each cell would rebuild
    the venv the one before it left.
    """
    location = f"{settings.share_unc}\\{project_rel}".casefold()
    digest = hashlib.sha256(location.encode("utf-8")).hexdigest()[:10]
    version = f"-{python}" if python else ""
    return f"{_NOT_A_NAME.sub('_', project_dir.name)[:40]}-{digest}{version}"


def _sync_args(project_dir: Path, *, python: str | None) -> tuple[str, ...]:
    """``uv sync`` from the lock as it stands (this machine synced its own venv from it), on ``python``
    or else the newest classifier's, with the dev extra when the project declares one.

    The project itself is always installed anew: uv caches its editable install under the mapped drive
    path (``W:/...``), while the path file inside names the share, so after a change of
    ``windows.share_unc`` even a new venv would import from the old share name.
    """
    request = python or desired_python_minor(project_dir)
    interpreter = ("--python", request) if request else ()
    return (
        "sync",
        "--frozen",
        *interpreter,
        "--no-default-groups",
        *sync_extras(project_dir),
        *reinstall_project_flag(project_dir),
    )


_PARALLEL = frozenset({ParallelSupport.READY, ParallelSupport.XDIST_ONLY})


def _coverage_args(config: CoverageConfig, plugins: PytestPlugins, *, floor: bool) -> tuple[str, ...]:
    """Measure coverage and enforce the project's floor, or switch the project's own measuring off.

    A project whose pytest could not be asked still gets the coverage options: without pytest-cov
    pytest then refuses them loudly, where leaving them out would drop the floor unseen.

    Raises:
        WindowsRefusedError: The project sets a floor and its own pytest configuration measures nothing:
            pytest-cov is not loaded, or ``--no-cov`` is set.
    """
    if not floor or config.fail_under <= 0:
        return ("--no-cov",) if plugins.cov_loaded else ()
    if plugins.answered and not plugins.cov_loaded:
        msg = (
            f"the coverage floor of {config.fail_under} is measured on the Windows host for this project, which "
            "needs pytest-cov: add it to the dev extra, or set [tool.coverage.report] fail_under = 0"
        )
        raise WindowsRefusedError(msg)
    if plugins.project_no_cov:
        msg = (
            f"the coverage floor of {config.fail_under} is measured on the Windows host for this project, but its "
            "own pytest options pass --no-cov: remove that, or set [tool.coverage.report] fail_under = 0"
        )
        raise WindowsRefusedError(msg)
    # Without a source a bare --cov measures everything imported; the floor alone measures nothing.
    sources = [f"--cov={source}" for source in config.coverage_source] or ["--cov"]
    return (*sources, "--cov-report=term", f"--cov-fail-under={config.fail_under}")


def _pytest_args(ctx: StageContext, probe: ParallelProbe, run: RemoteTests) -> tuple[str, ...]:
    """The pytest arguments the same tests would get on this machine.

    What the project's pytest loads is asked of a venv on this machine synced from the same lock the
    Windows venv is: the project venv, or the cell's own in ``make test-all``, which syncs no other.
    The marker filter combines with the project's own ``-m`` and xdist is used when the project
    declares it, exactly as in the Linux run. Without a venv here the probe has no answer, and the
    run stays serial with the plain exclusion.

    Raises:
        WindowsRefusedError: ``BMK_TEST_WORKERS`` holds something that is no worker setting, or the
            coverage floor cannot be measured.
    """
    python = str(run.asked_here) if run.asked_here else resolve_test_python(ctx)
    plugins = probe(python, env=ctx.env, cwd=ctx.project_dir) if python else PytestPlugins(answered=False)
    config = CoverageConfig.from_pyproject(ctx.project_dir)
    coverage = _coverage_args(config, plugins, floor=run.floor)
    if run.tests is WindowsTests.INTEGRATION:  # the same selection as tools.integration_pytest_argv
        return ("-m", "integration", *coverage, "--tb=short", "-q", *ctx.args)
    try:
        workers = resolve_test_workers(config.workers, env=ctx.env)
    except RefusalError as exc:
        raise WindowsRefusedError(str(exc)) from None
    parallel = xdist_args(workers if plugins.support in _PARALLEL else "1", project=plugins)
    markers = marker_args(config.exclude_markers, project=plugins)
    verbosity = "-q" if ctx.output_format is ToolOutputFormat.JSON else config.pytest_verbosity
    return (*parallel, *markers, *coverage, "--tb=short", verbosity)


def plan_request(
    ctx: StageContext,
    settings: WindowsSettings,
    *,
    fresh: bool,
    probe: ParallelProbe = probe_parallel,
    run: RemoteTests = RemoteTests(),
) -> AgentRequest:
    """Everything the agent needs for one run of this project.

    Raises:
        WindowsRefusedError: The project is not on the share, or a test setting is refused.
    """
    project_rel = share_relative_path(ctx.project_dir, settings)
    return AgentRequest(
        run_id=uuid.uuid4().hex[:16],
        share_unc=settings.share_unc,
        drive=settings.drive,
        user=settings.user,
        project_rel=project_rel,
        venv_name=_venv_name(ctx.project_dir, settings, project_rel, python=run.python),
        sync_args=_sync_args(ctx.project_dir, python=run.python),
        pytest_args=_pytest_args(ctx, probe, run),
        fresh=fresh,
    )


def read_password(path: Path) -> str:
    """The share password: the file's one line, byte-exact apart from its line ending.

    Read as ``utf-8-sig`` with ``newline=""`` so an editor's BOM is not part of the secret and a
    carriage return inside it is not rewritten. The password is never echoed in any message.
    Opened through ``Path.open`` because ``Path.read_text`` takes ``newline`` only from Python
    3.13, and bmk supports 3.10.

    Raises:
        WindowsRefusedError: The file cannot be read, is empty, or holds more than one line.
    """
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"cannot read windows.password_file {path}: {type(exc).__name__}"
        raise WindowsRefusedError(msg) from None
    secret = text.removesuffix("\n").removesuffix("\r")
    if not secret or "\n" in secret or "\r" in secret:
        msg = f"windows.password_file {path} must hold exactly one non-empty line"
        raise WindowsRefusedError(msg)
    return secret


@dataclass(frozen=True, slots=True)
class GateVerdict:
    """The gate's exit code and the one line that says which of the three it is.

    Attributes:
        code: The exit code.
        line: The line saying why.
    """

    code: GateExit
    line: str


def verdict(outcome: RemoteOutcome, *, host: str) -> GateVerdict:
    """Decide the gate's exit code from what the remote run came back with.

    Example:
        >>> verdict(RemoteOutcome(AgentResult(stage=AgentStage.PYTEST, rc=0)), host="winbox").line
        'Windows tests PASSED on winbox'
    """
    result = outcome.result
    cannot = f"Windows gate could not run on {host}"
    if outcome.timed_out:
        return GateVerdict(GateExit.CANNOT_RUN, f"{cannot}: {outcome.detail}")
    if result is None:
        reason = outcome.detail or f"no verdict from the agent (transport exit {outcome.transport_rc})"
        return GateVerdict(GateExit.CANNOT_RUN, f"{cannot}: {reason}")
    if result.stage is not AgentStage.PYTEST:
        return GateVerdict(GateExit.CANNOT_RUN, f"{cannot}: {result.stage.value} failed: {result.detail}")
    if result.rc == 0:
        return GateVerdict(GateExit.PASSED, f"Windows tests PASSED on {host}")
    if result.rc in _FAILED_TESTS:
        return GateVerdict(GateExit.TESTS_FAILED, f"Windows tests FAILED on {host} (pytest exit {result.rc})")
    return GateVerdict(GateExit.CANNOT_RUN, f"{cannot}: pytest exited {result.rc} (internal or usage error)")


def _missing_config_line(config: WindowsConfig, *, standalone: bool, skippable: bool) -> str:
    """The one line naming the config to set (and, where ``make test`` accepts it, the opt-out)."""
    if config.problems:
        return f"bmk's [windows] config is refused: {'; '.join(config.problems)}"
    why = "bmk test-windows needs" if standalone else "[tool.ci].os lists a windows runner, so its tests need"
    tail = "" if standalone or not skippable else f", or skip the Windows tests for one run with {SKIP_ENV}=1"
    return f"{why} bmk's [windows] config: set {_CONFIG_KEYS} under [windows] in bmk's configuration{tail}"


def _skip_requested(ctx: StageContext) -> bool:
    return ctx.env.get(SKIP_ENV, "").strip().casefold() in _TRUTHY


class WindowsTestsAction:
    """The Windows gate as a stage: ``make test``'s last stage, or ``bmk test-windows``.

    Args:
        runner: The transport that runs the agent on the host.
        standalone: ``bmk test-windows`` - run whatever ``[tool.ci].os`` and ``BMK_SKIP_WINDOWS``
            say, and honour ``--fresh`` in the pipeline arguments.
        probe: Asks the project's pytest what it loads (injectable for tests).
        on_windows: Whether bmk runs on Windows (injectable for tests).
        tests: Which tests to run.
        needs_local_run: The pipeline has a stage that runs the suite here when bmk runs on Windows, so
            a Windows-only project needs no second run over ssh there.
    """

    def __init__(
        self,
        *,
        runner: RemoteRunner,
        standalone: bool = False,
        probe: ParallelProbe = probe_parallel,
        on_windows: bool = sys.platform == "win32",
        tests: WindowsTests = WindowsTests.UNIT,
        needs_local_run: bool = True,
    ) -> None:
        self.needs_local_run = needs_local_run
        self._runner = runner
        self._tests = tests
        self._standalone = standalone
        self._probe = probe
        self._on_windows = on_windows

    def without_local_run(self) -> WindowsTestsAction:
        """The same stage for a pipeline whose overlay took the local test stage out."""
        return WindowsTestsAction(
            runner=self._runner,
            standalone=self._standalone,
            probe=self._probe,
            on_windows=self._on_windows,
            tests=self._tests,
            needs_local_run=False,
        )

    def _settled_without_a_run(self, ctx: StageContext, sink: OutputSink, *, only_run: bool) -> GateExit | None:
        """The answer of a pipeline's stage that asks nothing of the host; None when it has to run."""
        if not windows_listed(ctx.project_dir):
            return GateExit.PASSED
        if not only_run and windows_only(ctx.project_dir / "pyproject.toml"):
            sink.write("bmk: this machine runs Windows: the pytest stage already ran the tests here\n")
            return GateExit.PASSED
        if not _skip_requested(ctx):
            return None
        if only_run:
            sink.write(f"Error: {_SKIP_REFUSED}\n")
            return GateExit.CANNOT_RUN
        sys.stderr.write(f"bmk: Windows tests skipped ({SKIP_ENV}=1)\n")
        return GateExit.PASSED

    def __call__(self, ctx: StageContext, sink: OutputSink) -> int:
        only_run = _left_to_windows(ctx, on_windows=self._on_windows and self.needs_local_run)
        settled = None if self._standalone else self._settled_without_a_run(ctx, sink, only_run=only_run)
        if settled is not None:
            return settled
        settings = ctx.windows.settings
        if settings is None:
            sink.write(
                f"Error: {_missing_config_line(ctx.windows, standalone=self._standalone, skippable=not only_run)}\n"
            )
            return GateExit.CANNOT_RUN
        run = RemoteTests(tests=self._tests, floor=only_run and self._tests is WindowsTests.UNIT)
        fresh = self._standalone and "--fresh" in ctx.args
        try:
            request = plan_request(ctx, settings, fresh=fresh, probe=self._probe, run=run)
            return _run_remote(request, settings, runner=self._runner, sink=sink)
        except WindowsRefusedError as exc:
            sink.write(_could_not_run(exc))
            return GateExit.CANNOT_RUN


def _could_not_run(exc: WindowsRefusedError) -> str:
    return f"Error: Windows gate could not run: {exc}\n"


def _run_remote(
    request: AgentRequest, settings: WindowsSettings, *, runner: RemoteRunner, sink: OutputSink
) -> GateExit:
    """Run one request on the host and report its verdict.

    Raises:
        WindowsRefusedError: The share password cannot be read.
    """
    password = read_password(settings.password_file)
    where = "one of windows.hosts" if settings.hosts else settings.host
    sink.write(f"bmk: running the test suite on {where} ({settings.drive}\\{request.project_rel})\n")
    outcome = runner(settings, request, password=password, sink=sink)
    decided = verdict(outcome, host=outcome.host or settings.host)
    sink.write(f"{decided.line}\n")
    return decided.code


class IntegrationTestsAction(ToolAction):
    """The integration lane: here, or on the Windows host for a project tested only there.

    Args:
        build_argv: The command that runs the integration tests on this machine.
        runner: The transport that runs the agent on the host.
        probe: Asks the project's pytest what it loads (injectable for tests).
        on_windows: Whether bmk runs on Windows (injectable for tests).
    """

    def __init__(
        self,
        build_argv: Callable[[StageContext], list[str]],
        *,
        runner: RemoteRunner,
        probe: ParallelProbe = probe_parallel,
        on_windows: bool = sys.platform == "win32",
    ) -> None:
        super().__init__(build_argv)
        self._on_windows = on_windows
        self._remote = WindowsTestsAction(
            runner=runner, probe=probe, on_windows=on_windows, tests=WindowsTests.INTEGRATION
        )

    def __call__(self, ctx: StageContext, sink: OutputSink) -> int:
        if _left_to_windows(ctx, on_windows=self._on_windows):
            return self._remote(ctx, sink)
        return super().__call__(ctx, sink)


@dataclass(frozen=True, slots=True)
class CellTests:
    """What the Windows host answered for one Python version.

    Attributes:
        code: The gate's exit code.
        output: Everything the run printed, its verdict line last.
    """

    code: GateExit
    output: str


def windows_cell_tests(
    ctx: StageContext,
    *,
    runner: RemoteRunner,
    probe: ParallelProbe = probe_parallel,
    on_windows: bool = sys.platform == "win32",
) -> Callable[[str | None, Path], CellTests] | None:
    """How a ``make test-all`` cell runs its tests on the Windows host; None when it runs them here.

    The returned function takes the cell's Python (None for a project that declares none) and the
    interpreter of the cell's venv on this machine. The cells call it from parallel threads and it
    lets one run through at a time: each run already spreads over the host's CPUs, which this
    machine's worker split knows nothing about. Once the run was interrupted, a cell still waiting
    starts nothing on the host.

    Args:
        ctx: The stage context of the ``test-all`` run.
        runner: The transport that runs the agent on the host.
        probe: Asks the project's pytest what it loads (injectable for tests).
        on_windows: Whether bmk runs on Windows (injectable for tests).

    Raises:
        WindowsRefusedError: No cell could run its tests: ``BMK_SKIP_WINDOWS`` is set, or bmk's
            ``[windows]`` section is not configured. Raised here, before any cell builds its venv.
    """
    if not _left_to_windows(ctx, on_windows=on_windows):
        return None
    if _skip_requested(ctx):
        raise WindowsRefusedError(_SKIP_REFUSED)
    settings = ctx.windows.settings
    if settings is None:
        raise WindowsRefusedError(_missing_config_line(ctx.windows, standalone=False, skippable=False))
    one_at_a_time = threading.Lock()

    def run(python: str | None, interpreter: Path) -> CellTests:
        sink = CapturingSink()
        tests = RemoteTests(tests=WindowsTests.CELL, python=python, asked_here=interpreter)
        try:
            with one_at_a_time:
                if interrupted():
                    return CellTests(GateExit.CANNOT_RUN, "bmk was interrupted: the Windows tests were not started\n")
                request = plan_request(ctx, settings, fresh=False, probe=probe, run=tests)
                code = _run_remote(request, settings, runner=runner, sink=sink)
        except WindowsRefusedError as exc:
            sink.write(_could_not_run(exc))
            code = GateExit.CANNOT_RUN
        return CellTests(code, sink.getvalue())

    return run
