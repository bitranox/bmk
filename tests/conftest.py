"""Shared pytest fixtures for CLI and module-entry tests.

Centralizes test infrastructure following clean architecture principles:
- All shared fixtures live here
- Tests import fixtures implicitly via pytest's conftest discovery
- Fixtures use descriptive names that read as plain English
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

import lib_cli_exit_tools
import lib_log_rich.runtime
import pytest
import rich_click.rich_click
from click.testing import CliRunner, Result
from lib_layered_config import Config
from uv_stub import StubUv

from bmk.adapters.stagerunner.helpers._parallel import WORKERS_ENV
from bmk.adapters.stagerunner.output_format_env import OUTPUT_FORMAT_VARIABLE

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from lib_layered_config.domain.config import SourceInfo

    from bmk.adapters.memory.email import EmailSpy
    from bmk.composition import AppServices

_COVERAGE_BASENAME = ".coverage.bmk"


def _purge_stale_coverage_files(cov_path: Path) -> None:
    """Delete leftover SQLite database and journal files from crashed runs.

    A prior crash can leave ``-journal``, ``-wal``, or ``-shm`` sidecar
    files next to the coverage database.  SQLite interprets those as an
    incomplete transaction and may raise ``database is locked`` on the
    next open.

    Note:
        We use an explicit suffix list rather than glob (``cov_path.parent.glob(f"{cov_path.name}*")``)
        because glob could match unrelated files sharing the same prefix. The SQLite WAL-mode
        sidecar suffixes are well-documented and stable across versions.
    """
    for suffix in ("", "-journal", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            Path(str(cov_path) + suffix).unlink()


def pytest_configure(config: pytest.Config) -> None:
    """Redirect the coverage database to a **local** temp directory.

    coverage.py stores trace data in a SQLite database.  SQLite requires
    POSIX file-locking semantics that network mounts (SMB / NFS) do not
    reliably provide, and stale journal files from a previous crash can
    trigger *"database is locked"* on Python 3.14's free-threaded build.

    This hook runs **before** ``pytest-cov``'s ``pytest_sessionstart``
    creates the ``Coverage()`` object, so the ``COVERAGE_FILE`` value is
    picked up regardless of how pytest is invoked (CI, ``make test``,
    bare ``pytest --cov``).
    """
    if "COVERAGE_FILE" not in os.environ:
        cov_path = Path(tempfile.gettempdir()) / _COVERAGE_BASENAME
        _purge_stale_coverage_files(cov_path)
        os.environ["COVERAGE_FILE"] = str(cov_path)


_PLATFORM_MARKERS = ("os_windows", "os_macos", "os_linux", "os_posix")


def _platform_marker_matches(marker_name: str) -> bool:
    """Return whether the current host satisfies a platform-scoping marker."""
    if marker_name == "os_windows":
        return os.name == "nt"
    if marker_name == "os_macos":
        return sys.platform == "darwin"
    if marker_name == "os_linux":
        return sys.platform.startswith("linux")
    if marker_name == "os_posix":
        return os.name == "posix"
    return True


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip platform-scoped tests whose marker does not match the host platform.

    Markers like ``os_posix`` / ``os_windows`` declare that a test needs that
    platform's semantics; running it elsewhere is meaningless and can wedge the
    session (a POSIX-only SIGINT test interrupts pytest on Windows). A test with
    several platform markers runs if any of them matches (OR semantics).
    """
    for item in items:
        restricting = [name for name in _PLATFORM_MARKERS if name in item.keywords]
        if restricting and not any(_platform_marker_matches(name) for name in restricting):
            reason = "requires " + " or ".join(name.removeprefix("os_") for name in restricting)
            item.add_marker(pytest.mark.skip(reason=reason))


def _load_dotenv() -> None:
    """Load .env file when it exists for integration test configuration."""
    from dotenv import load_dotenv

    env_file = Path(__file__).parent.parent / ".env"
    if env_file.exists():
        load_dotenv(env_file)


_load_dotenv()

ANSI_ESCAPE_PATTERN = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
CONFIG_FIELDS: tuple[str, ...] = tuple(field.name for field in fields(type(lib_cli_exit_tools.config)))


def _remove_ansi_codes(text: str) -> str:
    """Return *text* stripped of ANSI escape sequences."""
    return ANSI_ESCAPE_PATTERN.sub("", text)


def _snapshot_cli_config() -> dict[str, object]:
    """Capture every attribute from ``lib_cli_exit_tools.config``."""
    return {name: getattr(lib_cli_exit_tools.config, name) for name in CONFIG_FIELDS}


def _restore_cli_config(snapshot: dict[str, object]) -> None:
    """Reapply a configuration snapshot captured by ``_snapshot_cli_config``."""
    for name, value in snapshot.items():
        setattr(lib_cli_exit_tools.config, name, value)


@pytest.fixture
def cli_runner() -> CliRunner:
    """Provide a fresh CliRunner per test.

    Click 8.x provides separate result.stdout and result.stderr attributes.
    Use result.stdout for clean output (e.g., JSON parsing) to avoid
    async log messages from stderr contaminating the output.

    Returns:
        CliRunner: A fresh Click test runner instance.

    Example:
        def test_help(cli_runner: CliRunner) -> None:
            result = cli_runner.invoke(cli, ["--help"])
            assert result.exit_code == 0
    """
    return CliRunner()


def _restore_logging_state(handlers: list[logging.Handler], level: int, propagate: bool) -> None:
    """Shut down a live lib_log_rich runtime and put the root logger back as it was.

    ``runtime.shutdown()`` alone is not enough: production ``init_logging`` also attaches a
    stdlib handler to the root logger and raises its level, and shutting the runtime down
    undoes neither, so a later test's stdlib warnings would be swallowed.
    """
    if lib_log_rich.runtime.is_initialised():
        lib_log_rich.runtime.shutdown()
    root = logging.getLogger()
    root.handlers[:] = handlers
    root.setLevel(level)
    root.propagate = propagate


@pytest.fixture(autouse=True)
def isolated_logging_state() -> Iterator[Callable[[], None]]:
    """Reset the process-global logging state after every test.

    The lib_log_rich runtime and the stdlib root logger are process-global. Once a command
    (under the production or the testing composition) starts a runtime, it would otherwise
    stay live for every later test, so a test would pass or fail by what ran before it rather
    than by its own setup. The root logger is snapshotted before the test and restored after,
    together with shutting the runtime down.

    Yields:
        The same restore step, so a test can apply it mid-test and assert its effect.
    """
    root = logging.getLogger()
    handlers, level, propagate = list(root.handlers), root.level, root.propagate

    def _restore() -> None:
        _restore_logging_state(handlers, level, propagate)

    yield _restore
    _restore()


#: The width every test's CLI output is rendered at. Wider than the 80 columns the assertions were
#: written against, so a message that fits one line there cannot wrap on a narrower runner.
_CLI_OUTPUT_WIDTH = 120


@pytest.fixture(autouse=True)
def deterministic_cli_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test the same uncoloured, fixed-width CLI output, on any machine and in CI.

    rich-click decides colour and width once, when it is imported, into module globals that each
    command reads again when it formats an error; an environment variable changed per test arrives
    after that import and changes nothing, so the globals are reset here:

    - ``FORCE_TERMINAL`` comes from FORCE_COLOR, PY_COLORS or GITHUB_ACTIONS, and GitHub sets
      GITHUB_ACTIONS on every runner, so CI output was coloured and local output was not.
    - ``WIDTH`` and ``MAX_WIDTH`` come from the terminal, which is 79 columns on the Windows
      runners and 80 elsewhere, so an error box wrapped its message on Windows only.

    rich itself reads FORCE_COLOR whenever a ``Console`` is built, which happens per command, so
    removing the variable for the test reaches it. A console built at import time is out of reach
    of all of this: lib_layered_config's default display console is one, so the
    ``display_config`` tests still see colour when FORCE_COLOR is exported for the whole run.
    """
    monkeypatch.setattr(rich_click.rich_click, "FORCE_TERMINAL", None)
    monkeypatch.setattr(rich_click.rich_click, "WIDTH", _CLI_OUTPUT_WIDTH)
    monkeypatch.setattr(rich_click.rich_click, "MAX_WIDTH", _CLI_OUTPUT_WIDTH)
    monkeypatch.delenv("FORCE_COLOR", raising=False)


@pytest.fixture(autouse=True)
def default_output_format(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with bmk's own default output format, whatever format runs the suite.

    ``make test-human`` hands ``BMK_OUTPUT_FORMAT=text`` to this pytest. A stage then streams its
    output past the ``CliRunner``, so a test reading a stage's line from the result would find it
    under ``make test`` only. A test about the format sets the variable itself.
    """
    monkeypatch.delenv(OUTPUT_FORMAT_VARIABLE, raising=False)


@pytest.fixture(autouse=True)
def serial_inner_test_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every pytest a test starts run serially, unless the test asks otherwise.

    bmk's own venv has pytest-xdist, so a test driving the coverage helper or a test-all cell would
    otherwise start a parallel run of its own - inside a suite that make test already runs across
    every CPU - and the tests pinning the serial command would see the parallel one instead. A test
    about parallel runs sets ``BMK_TEST_WORKERS`` itself.
    """
    monkeypatch.setenv(WORKERS_ENV, "1")


# Pinned pytest + pytest-xdist pairs for the tests about parallel runs. bmk's own venv cannot be the
# working pair: its pytest is whatever the last resolve picked (the scheduled CI resolves the latest
# releases), and pytest 9.2.0 with pytest-xdist 3.8.0 drops xdist's groups (pytest-xdist #1386), so
# bmk rightly plans a serial run there. A test that needs a parallel run measured against such an
# interpreter fails, and one asserting that grouped tests never overlap passes without running in
# parallel at all. Each pair below is exact for the packages the probe judges.
GROUP_HONOURING_PYTEST = ("pytest==9.1.1", "pytest-xdist==3.8.0", "pytest-cov==7.1.0")
GROUP_DROPPING_PYTEST = ("pytest==9.2.0", "pytest-xdist==3.8.0", "pytest-cov==7.1.0")


def _pinned_pytest_venv(tmp_path_factory: pytest.TempPathFactory, name: str, requirements: tuple[str, ...]) -> str:
    """Build a venv on this test run's interpreter holding ``requirements``, and return its python.

    Built with uv outside any project, so no ``[tool.uv]`` cooldown keeps an exact pin out.
    """
    if shutil.which("uv") is None:
        pytest.skip("needs uv to build the venv")
    root = tmp_path_factory.mktemp(name)
    venv = root / "venv"
    subprocess.run(["uv", "venv", "-q", "--python", sys.executable, str(venv)], cwd=root, check=True)
    python = str(venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    subprocess.run(["uv", "pip", "install", "-q", "--python", python, *requirements], cwd=root, check=True)
    return python


@pytest.fixture(scope="session")
def groups_honouring_python(tmp_path_factory: pytest.TempPathFactory) -> str:
    """An interpreter with pytest-xdist and pytest-cov whose pytest keeps ``xdist_group``: parallel runs work."""
    return _pinned_pytest_venv(tmp_path_factory, "groups-honoured", GROUP_HONOURING_PYTEST)


@pytest.fixture(scope="session")
def groups_dropping_python(tmp_path_factory: pytest.TempPathFactory) -> str:
    """An interpreter with the measured broken pair: pytest 9.2.0 and pytest-xdist 3.8.0."""
    return _pinned_pytest_venv(tmp_path_factory, "groups-dropped", GROUP_DROPPING_PYTEST)


# A push from a linked worktree exports the repository-scoping ones to git hooks, and git
# reads them before the cwd: a fixture's ``git init`` would then write into the launching
# repository. The pathspec ones (git exports them for ``git --literal-pathspecs``) change
# what a ``*.sh`` pathspec matches.
_GIT_REPO_SCOPING_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_LITERAL_PATHSPECS",
    "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
)


@pytest.fixture
def git_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Make ``tmp_path`` a fresh git repository and return a runner for git in it.

    The repository-scoping ``GIT_*`` variables are removed for the whole test, so
    both the fixture's git calls and the code under test answer for ``tmp_path``.

    Returns:
        A function taking git arguments (``run_git("add", "build.sh")``) that runs
        them in ``tmp_path`` and raises on a non-zero exit.

    Example:
        def test_x(tmp_path: Path, git_project: Callable[..., None]) -> None:
            (tmp_path / "build.sh").write_text("# build")
            git_project("add", "build.sh")
    """
    for name in _GIT_REPO_SCOPING_VARS:
        monkeypatch.delenv(name, raising=False)

    def run_git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    run_git("init", "-q")
    run_git("config", "user.email", "tester@example.com")
    run_git("config", "user.name", "Tester")
    return run_git


@pytest.fixture
def production_factory() -> Callable[[], AppServices]:
    """Provide the production services factory for tests.

    Use this when invoking CLI commands that don't need custom injection.
    Returns the ``build_production`` factory which wires real adapters.

    Returns:
        Callable[[], AppServices]: Factory returning production-wired AppServices.

    Example:
        def test_info(cli_runner: CliRunner, production_factory: Callable[[], AppServices]) -> None:
            result = cli_runner.invoke(cli, ["info"], obj=production_factory)
            assert result.exit_code == 0
    """
    from bmk.composition import build_production

    return build_production


def _layer_config_file(target: str, redirected_root: Path) -> Path:
    """Return where ``target``'s ``config.toml`` lives under ``redirected_root``, its directory created.

    The location is asked of lib_layered_config, which shares it between its deploy and its reader,
    because the layout under the root differs per OS.
    """
    from lib_layered_config import deploy_config_paths

    from bmk import __init__conf__
    from bmk.adapters.config.loader import get_default_config_path

    paths = deploy_config_paths(
        get_default_config_path(),
        vendor=__init__conf__.LAYEREDCONF_VENDOR,
        app=__init__conf__.LAYEREDCONF_APP,
        slug=__init__conf__.LAYEREDCONF_SLUG,
        targets=[target],
    )
    config_file = next(path for path in paths if path.name == "config.toml")
    # Refuse before anything writes: without the redirect this is a real system or user directory,
    # and the elevated Windows runner would let a write through.
    assert config_file.is_relative_to(redirected_root.resolve()), config_file
    config_file.parent.mkdir(parents=True)
    return config_file


@pytest.fixture
def app_layer_config_file(system_layers_in_tmp_path: Path) -> Path:
    """Return where the app layer's ``config.toml`` lives under the redirect, its directory created."""
    return _layer_config_file("app", system_layers_in_tmp_path)


@pytest.fixture
def user_layer_config_file(user_layer_in_tmp_path: Path) -> Path:
    """Return where the user layer's ``config.toml`` lives under the redirect, its directory created."""
    return _layer_config_file("user", user_layer_in_tmp_path)


@pytest.fixture
def strip_ansi() -> Callable[[str], str]:
    """Return a helper that strips ANSI escape sequences from a string.

    Useful for comparing CLI output that may contain rich formatting
    (colors, bold, etc.) against expected plain text.

    Returns:
        Callable[[str], str]: Function that removes ANSI codes from input.

    Example:
        def test_output(cli_runner: CliRunner, strip_ansi: Callable[[str], str]) -> None:
            result = cli_runner.invoke(cli, ["info"])
            plain = strip_ansi(result.output)
            assert "version" in plain
    """

    def _strip(value: str) -> str:
        return _remove_ansi_codes(value)

    return _strip


@pytest.fixture
def managed_traceback_state() -> Iterator[None]:
    """Reset traceback flags to a known baseline and restore after the test.

    Combines the responsibilities of the former ``isolated_traceback_config``
    (reset to clean state) and ``preserve_traceback_state`` (snapshot/restore)
    into a single fixture.  Use this whenever a test reads or mutates the
    global ``lib_cli_exit_tools.config`` traceback flags.

    Yields:
        None: Test runs with isolated traceback state.

    Example:
        def test_traceback_flag(managed_traceback_state: None) -> None:
            lib_cli_exit_tools.config.traceback = True
            # State automatically restored after test
    """
    lib_cli_exit_tools.reset_config()
    lib_cli_exit_tools.config.traceback = False
    lib_cli_exit_tools.config.traceback_force_color = False
    snapshot = _snapshot_cli_config()
    try:
        yield
    finally:
        _restore_cli_config(snapshot)


@pytest.fixture
def clear_config_cache() -> Iterator[None]:
    """Clear the get_config lru_cache before each test.

    Note: Only clears before, not after, to avoid errors when the function
    has been monkeypatched during the test (losing cache_clear method).

    Yields:
        None: Test runs with cleared config cache.

    Example:
        def test_config_reload(clear_config_cache: None) -> None:
            config1 = get_config()
            # Cache was cleared, so this is a fresh load
    """
    from bmk.adapters.config import loader as config_mod

    config_mod.get_config.cache_clear()
    yield


@pytest.fixture
def config_factory() -> Callable[[dict[str, Any]], Config]:
    """Create real Config instances from test data dicts.

    Builds actual ``lib_layered_config.Config`` objects without filesystem I/O.
    The second argument (empty dict) represents no source provenance info.

    Returns:
        Callable[[dict[str, Any]], Config]: Factory that creates Config from dict.

    Example:
        def test_email_section(config_factory: Callable[[dict[str, Any]], Config]) -> None:
            config = config_factory({"email": {"smtp_hosts": ["smtp.test.com:587"]}})
            assert config.get("email.smtp_hosts") == ["smtp.test.com:587"]
    """

    def _factory(data: dict[str, Any]) -> Config:
        return Config(data, {})

    return _factory


@pytest.fixture
def source_info_factory() -> Callable[[str, str, str | None], SourceInfo]:
    """Create SourceInfo dicts for provenance-tracking tests.

    Reduces coupling to the SourceInfo TypedDict structure.  If
    ``lib_layered_config`` adds or renames keys, only this factory
    needs updating.

    Returns:
        Callable[[str, str, str | None], SourceInfo]: Factory creating SourceInfo dicts.

    Example:
        def test_provenance(source_info_factory: Callable[..., SourceInfo]) -> None:
            info = source_info_factory("email.smtp_hosts", "user", "/home/user/.config/...")
            assert info["layer"] == "user"
    """

    def _factory(key: str, layer: str, path: str | None = None) -> SourceInfo:
        return {"layer": layer, "path": path, "key": key}

    return _factory


@pytest.fixture
def email_ready_config(config_factory: Callable[[dict[str, Any]], Config]) -> Config:
    """Create a Config pre-loaded with standard email settings for tests.

    Provides a reusable email configuration with smtp_hosts, from_address,
    and recipients so email tests do not repeat the same setup boilerplate.
    Combine with ``inject_config`` to wire into the CLI path.

    Returns:
        Config: Pre-configured Config with valid email settings.

    Example:
        def test_email(inject_config, email_ready_config: Config) -> None:
            factory = inject_config(email_ready_config)
            result = cli_runner.invoke(cli, ["send-notification", ...], obj=factory)
    """
    return config_factory(
        {
            "email": {
                "smtp_hosts": ["smtp.test.com:587"],
                "from_address": "sender@test.com",
                "recipients": ["recipient@test.com"],
                "subject_prefix": "[TEST] ",
            }
        }
    )


@pytest.fixture
def inject_config(
    clear_config_cache: None,
) -> Callable[[Config], Callable[[], AppServices]]:
    """Return a factory that provides test services with injected Config.

    Creates a services factory with the injected config loader,
    avoiding filesystem I/O while exercising the real Config API.
    Only replaces the I/O boundary (``get_config``), not the Config object itself.

    Args:
        clear_config_cache: Implicit fixture dependency ensuring cache is cleared.

    Returns:
        Callable[[Config], Callable[[], AppServices]]: Function that accepts a Config
            and returns a services factory callable suitable for ``cli_runner.invoke(obj=...)``.

    Example:
        def test_config_display(
            cli_runner: CliRunner,
            config_factory: Callable[[dict[str, Any]], Config],
            inject_config: Callable[[Config], Callable[[], AppServices]],
        ) -> None:
            config = config_factory({"section": {"key": "value"}})
            factory = inject_config(config)
            result = cli_runner.invoke(cli, ["config"], obj=factory)
            assert "key" in result.output
    """
    from bmk.adapters.memory import check_logging_config_in_memory, init_logging_in_memory
    from bmk.composition import AppServices, build_production

    def _inject(config: Config) -> Callable[[], AppServices]:
        def _fake_get_config(**_kwargs: Any) -> Config:
            return config

        prod = build_production()
        test_services = AppServices(
            get_config=_fake_get_config,
            get_default_config_path=prod.get_default_config_path,
            deploy_configuration=prod.deploy_configuration,
            display_config=prod.display_config,
            send_email=prod.send_email,
            send_notification=prod.send_notification,
            load_email_config_from_dict=prod.load_email_config_from_dict,
            # The quiet runtime: production init_logging queues INFO lines that race into
            # CliRunner's stderr, so a stderr assertion would depend on timing.
            init_logging=init_logging_in_memory,
            check_logging_config=check_logging_config_in_memory,
        )
        return lambda: test_services

    return _inject


@pytest.fixture
def inject_config_with_profile_capture(
    clear_config_cache: None,
) -> Callable[[Config, list[str | None]], Callable[[], AppServices]]:
    """Return a factory that captures profile arguments during get_config.

    Creates a services factory with a get_config that records profile
    arguments for assertion in tests verifying --profile propagation.

    Args:
        clear_config_cache: Implicit fixture dependency ensuring cache is cleared.

    Returns:
        Callable[[Config, list[str | None]], Callable[[], AppServices]]: Function
            that accepts (Config, capture_list) and returns a services factory.
            Profile values passed to get_config are appended to capture_list.

    Example:
        def test_profile_passed(
            cli_runner: CliRunner,
            config_factory: Callable[[dict[str, Any]], Config],
            inject_config_with_profile_capture: Callable[..., Callable[[], AppServices]],
        ) -> None:
            captured: list[str | None] = []
            config = config_factory({})
            factory = inject_config_with_profile_capture(config, captured)
            cli_runner.invoke(cli, ["--profile", "staging", "config"], obj=factory)
            assert captured == ["staging"]
    """
    from bmk.adapters.memory import check_logging_config_in_memory, init_logging_in_memory
    from bmk.composition import AppServices, build_production

    def _inject(config: Config, captured_profiles: list[str | None]) -> Callable[[], AppServices]:
        def _capturing_get_config(*, profile: str | None = None, **_kwargs: Any) -> Config:
            captured_profiles.append(profile)
            return config

        prod = build_production()
        test_services = AppServices(
            get_config=_capturing_get_config,
            get_default_config_path=prod.get_default_config_path,
            deploy_configuration=prod.deploy_configuration,
            display_config=prod.display_config,
            send_email=prod.send_email,
            send_notification=prod.send_notification,
            load_email_config_from_dict=prod.load_email_config_from_dict,
            # The quiet runtime: production init_logging queues INFO lines that race into
            # CliRunner's stderr, so a stderr assertion would depend on timing.
            init_logging=init_logging_in_memory,
            check_logging_config=check_logging_config_in_memory,
        )
        return lambda: test_services

    return _inject


@pytest.fixture
def inject_deploy_with_profile_capture(
    clear_config_cache: None,
) -> Callable[[Path, list[str | None]], Callable[[], AppServices]]:
    """Return a factory with deploy_configuration that captures profile arguments.

    Creates a services factory with a deploy_configuration that records
    profile arguments for assertion in tests verifying --profile propagation
    to deployment operations.

    Args:
        clear_config_cache: Implicit fixture dependency ensuring cache is cleared.

    Returns:
        Callable[[Path, list[str | None]], Callable[[], AppServices]]: Function
            that accepts (deployed_path, capture_list) and returns a services factory.
            The fake deploy always returns [deployed_path] and appends profile to capture_list.

    Example:
        def test_deploy_profile(
            cli_runner: CliRunner,
            tmp_path: Path,
            inject_deploy_with_profile_capture: Callable[..., Callable[[], AppServices]],
        ) -> None:
            captured: list[str | None] = []
            factory = inject_deploy_with_profile_capture(tmp_path / "config.toml", captured)
            cli_runner.invoke(cli, ["--profile", "prod", "config-deploy", ...], obj=factory)
            assert captured == ["prod"]
    """
    from bmk.adapters.memory import check_logging_config_in_memory, init_logging_in_memory
    from bmk.composition import AppServices, build_production

    def _inject(deployed_path: Path, captured_profiles: list[str | None]) -> Callable[[], AppServices]:
        def _capturing_deploy(
            *,
            targets: Any,
            force: bool = False,
            profile: str | None = None,
            set_permissions: bool | None = None,
            dir_mode: int | None = None,
            file_mode: int | None = None,
            permission_overrides: Mapping[str, object] | None = None,
        ) -> list[Path]:
            captured_profiles.append(profile)
            return [deployed_path]

        prod = build_production()
        test_services = AppServices(
            get_config=prod.get_config,
            get_default_config_path=prod.get_default_config_path,
            deploy_configuration=_capturing_deploy,
            display_config=prod.display_config,
            send_email=prod.send_email,
            send_notification=prod.send_notification,
            load_email_config_from_dict=prod.load_email_config_from_dict,
            # The quiet runtime: production init_logging queues INFO lines that race into
            # CliRunner's stderr, so a stderr assertion would depend on timing.
            init_logging=init_logging_in_memory,
            check_logging_config=check_logging_config_in_memory,
        )
        return lambda: test_services

    return _inject


@pytest.fixture
def inject_deploy_configuration() -> Callable[[Callable[..., list[Path]]], Callable[[], AppServices]]:
    """Return a factory with a custom deploy_configuration function.

    Creates a services factory with the provided deploy_configuration
    function while keeping other services as production. Use this for
    testing deploy behavior with custom implementations (mocks, spies).

    Returns:
        Callable[[Callable[..., list[Path]]], Callable[[], AppServices]]: Function
            that accepts a deploy function and returns a services factory.

    Example:
        def test_deploy_called(
            cli_runner: CliRunner,
            inject_deploy_configuration: Callable[..., Callable[[], AppServices]],
        ) -> None:
            calls = []
            def spy_deploy(**kwargs) -> list[Path]:
                calls.append(kwargs)
                return [Path("/fake/path")]
            factory = inject_deploy_configuration(spy_deploy)
            cli_runner.invoke(cli, ["config-deploy", "--target", "user"], obj=factory)
            assert len(calls) == 1
    """
    from bmk.adapters.memory import check_logging_config_in_memory, init_logging_in_memory
    from bmk.composition import AppServices, build_production

    def _inject(deploy_fn: Callable[..., list[Path]]) -> Callable[[], AppServices]:
        prod = build_production()
        test_services = AppServices(
            get_config=prod.get_config,
            get_default_config_path=prod.get_default_config_path,
            deploy_configuration=deploy_fn,
            display_config=prod.display_config,
            send_email=prod.send_email,
            send_notification=prod.send_notification,
            load_email_config_from_dict=prod.load_email_config_from_dict,
            # The quiet runtime: production init_logging queues INFO lines that race into
            # CliRunner's stderr, so a stderr assertion would depend on timing.
            init_logging=init_logging_in_memory,
            check_logging_config=check_logging_config_in_memory,
        )
        return lambda: test_services

    return _inject


@pytest.fixture
def inject_test_services() -> Callable[[], Callable[[], AppServices]]:
    """Return the build_testing factory for full in-memory testing.

    For full service replacement with in-memory adapters. Use
    ``inject_config`` or ``email_cli_context`` for more granular control.

    Returns:
        Callable[[], Callable[[], AppServices]]: Function that returns the
            ``build_testing`` factory (in-memory adapters, no filesystem I/O).

    Example:
        def test_with_memory_services(
            cli_runner: CliRunner,
            inject_test_services: Callable[[], Callable[[], AppServices]],
        ) -> None:
            factory = inject_test_services()
            result = cli_runner.invoke(cli, ["config"], obj=factory)
            # Uses in-memory config, no disk access
    """
    from bmk.composition import build_testing

    def _inject() -> Callable[[], AppServices]:
        return build_testing

    return _inject


@dataclass
class EmailCliContext:
    """Container for email CLI test setup.

    Bundles the services factory and email spy together for tests that need
    both email configuration and email capture assertions.

    Attributes:
        factory: Callable that returns wired AppServices for CLI invocation.
        spy: EmailSpy instance for asserting on sent emails/notifications.
    """

    factory: Callable[[], Any]
    spy: EmailSpy


@pytest.fixture
def email_cli_context(
    clear_config_cache: None,
) -> Callable[[dict[str, Any]], EmailCliContext]:
    """Create email CLI test context with configured factory and spy.

    Combines config creation, injection, and email service replacement
    into a single fixture. Returns a function that takes email config
    dict (the "email" section contents) and returns a context with
    the wired factory and spy for asserting on sent emails.

    Args:
        clear_config_cache: Implicit fixture dependency ensuring cache is cleared.

    Returns:
        Callable[[dict[str, Any]], EmailCliContext]: Function that takes email
            config dict and returns EmailCliContext with factory and spy.

    Example:
        def test_send_email(
            cli_runner: CliRunner,
            email_cli_context: Callable[[dict[str, Any]], EmailCliContext],
        ) -> None:
            ctx = email_cli_context({
                "smtp_hosts": ["smtp.test.com:587"],
                "from_address": "test@example.com",
            })
            result = cli_runner.invoke(
                cli, ["send-notification", "--subject", "Hi", "--message", "Test", "--to", "a@b.com"],
                obj=ctx.factory,
            )
            assert result.exit_code == 0
            assert ctx.spy.sent_notifications[0].subject == "Hi"
    """
    from bmk.adapters.email.config import load_email_config_from_dict
    from bmk.adapters.memory import check_logging_config_in_memory, init_logging_in_memory
    from bmk.adapters.memory.email import EmailSpy as EmailSpyImpl
    from bmk.composition import AppServices, build_production

    def _create(email_data: dict[str, Any]) -> EmailCliContext:
        spy = EmailSpyImpl()
        config = Config({"email": email_data}, {})
        prod = build_production()

        def _fake_get_config(**_kwargs: Any) -> Config:
            return config

        test_services = AppServices(
            get_config=_fake_get_config,
            get_default_config_path=prod.get_default_config_path,
            deploy_configuration=prod.deploy_configuration,
            display_config=prod.display_config,
            send_email=spy.send_email,
            send_notification=spy.send_notification,
            load_email_config_from_dict=load_email_config_from_dict,
            # The quiet runtime: production init_logging queues INFO lines that race into
            # CliRunner's stderr, so a stderr assertion would depend on timing.
            init_logging=init_logging_in_memory,
            check_logging_config=check_logging_config_in_memory,
        )
        return EmailCliContext(factory=lambda: test_services, spy=spy)

    return _create


@pytest.fixture
def config_cli_context(
    clear_config_cache: None,
) -> Callable[[dict[str, Any]], Callable[[], AppServices]]:
    """Create CLI test context with injected config.

    Combines config creation and injection into a single fixture.
    Simpler than ``inject_config`` when you don't need a pre-built Config object.

    Args:
        clear_config_cache: Implicit fixture dependency ensuring cache is cleared.

    Returns:
        Callable[[dict[str, Any]], Callable[[], AppServices]]: Function that takes
            a config dict and returns a services factory for CLI invocation.

    Example:
        def test_config_display(
            cli_runner: CliRunner,
            config_cli_context: Callable[[dict[str, Any]], Callable[[], AppServices]],
        ) -> None:
            factory = config_cli_context({"section": {"key": "value"}})
            result = cli_runner.invoke(cli, ["config"], obj=factory)
            assert "key" in result.output
    """
    from bmk.adapters.memory import check_logging_config_in_memory, init_logging_in_memory
    from bmk.composition import AppServices, build_production

    def _create(config_data: dict[str, Any]) -> Callable[[], AppServices]:
        config = Config(config_data, {})
        prod = build_production()

        def _fake_get_config(**_kwargs: Any) -> Config:
            return config

        test_services = AppServices(
            get_config=_fake_get_config,
            get_default_config_path=prod.get_default_config_path,
            deploy_configuration=prod.deploy_configuration,
            display_config=prod.display_config,
            send_email=prod.send_email,
            send_notification=prod.send_notification,
            load_email_config_from_dict=prod.load_email_config_from_dict,
            # The quiet runtime: production init_logging queues INFO lines that race into
            # CliRunner's stderr, so a stderr assertion would depend on timing.
            init_logging=init_logging_in_memory,
            check_logging_config=check_logging_config_in_memory,
        )
        return lambda: test_services

    return _create


@pytest.fixture
def cli_pipeline_probe(
    cli_runner: CliRunner,
    production_factory: Callable[[], Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., Result]:
    """Run a bmk CLI command end-to-end against a scratch project.

    The named pipeline is replaced (via a real ``[tool.bmk.pipelines]`` overlay)
    with a single probe stage that writes a ``PROBE`` marker and exits with a
    chosen code. Nothing internal is mocked: the marker appears only if the
    command dispatches the expected prefix through the real stage runner.
    """
    import rtoml

    from bmk.adapters import cli as cli_mod
    from bmk.adapters.stagerunner.registry import PIPELINES

    def run(cli_args: list[str], *, prefix: str, exit_code: int = 0) -> Result:
        probe = tmp_path / "probe.py"
        probe.write_text(
            f"import pathlib, sys\npathlib.Path('PROBE').write_text('ran')\nsys.exit({exit_code})\n",
            encoding="utf-8",
        )
        # TOML requires scalar values before tables, so emit 'remove' before 'add'.
        pipeline: dict[str, Any] = {}
        remove = [stage.name for stage in PIPELINES.get(prefix, ())]
        if remove:
            pipeline["remove"] = remove
        pipeline["add"] = [{"name": "probe", "order": 1, "argv": [sys.executable, str(probe)]}]
        overlay = {"tool": {"bmk": {"pipelines": {prefix: pipeline}}}}
        (tmp_path / "pyproject.toml").write_text(rtoml.dumps(overlay), encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        return cli_runner.invoke(cli_mod.cli, cli_args, obj=production_factory)

    return run


@pytest.fixture
def stub_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StubUv:
    """A stub ``uv`` first on PATH, recording every call, with the venv locks kept under tmp_path.

    Installed with all-succeeding answers before the test body runs, so a test that forgets to
    configure it still never reaches the real uv. Reconfigure with ``stub_uv.install(...)``.
    Skips on Windows: the stub is a POSIX shell script, and ``subprocess`` there only finds an
    ``uv.exe``.
    """
    if sys.platform == "win32":
        pytest.skip("the stub uv is a POSIX shell script")
    stub = StubUv(tmp_path / "stub-uv", allowed=tmp_path)
    stub.install()
    monkeypatch.setenv("PATH", f"{stub.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("BMK_VENV_LOCK_DIR", str(tmp_path / "locks"))
    return stub
