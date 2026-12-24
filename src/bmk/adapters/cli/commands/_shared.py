"""Shared helper for CLI command modules.

Runs a command's staged pipeline via the in-process Python stage runner
(:mod:`bmk.adapters.stagerunner`). The prefix's stages come from the built-in
registry, which a project ``[tool.bmk.pipelines]`` overlay (in pyproject.toml or
``bmk_makescripts/stages.toml``) may override.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import TYPE_CHECKING

import rich_click as click

from bmk.adapters.config.loader import NO_DOTENV
from bmk.adapters.stagerunner.output_format_env import read_tool_output_format
from bmk.domain.enums import ToolOutputFormat, VenvProvisioning

from .. import safe_console
from ..config_load import load_config
from ..context import CLIContext
from ..exit_codes import ExitCode
from ..typed_click import get_current_context

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from bmk.adapters.stagerunner.release_host.settings import GiteaHosts
    from bmk.adapters.stagerunner.settings import BmkSettings
    from bmk.adapters.stagerunner.windows.settings import WindowsConfig

# Pipelines whose stages read or write the project's Python environment, and so
# need it provisioned and synced first. Everything else (clean, bump, commit,
# release, run) must not pay for building a venv it never looks at.
VENV_PIPELINES: frozenset[str] = frozenset({"test", "cov", "test_integration", "push", "deps", "deps_update", "bld"})


def run_command(
    cwd: Path,
    extra_args: tuple[str, ...],
    *,
    command_prefix: str,
    output_format: ToolOutputFormat | None = None,
) -> int:
    """Resolve and run the pipeline for ``command_prefix`` via the stage runner.

    Args:
        cwd: Project directory (the pipeline runs here).
        extra_args: Arguments forwarded to the pipeline's stages.
        command_prefix: Pipeline to run (e.g. ``"test"``, ``"clean"``).
        output_format: TEXT (verbose) or JSON (machine-readable, quiet). When
            ``None``, resolved from ``BMK_OUTPUT_FORMAT`` (default JSON).

    Returns:
        Exit code from the pipeline, or FILE_NOT_FOUND (2) when no pipeline is defined for the
        prefix. Returned rather than raised: the command decides how to exit, and only a click
        context exit keeps main() from printing "SystemExit: N" after the error.

    Raises:
        click.exceptions.Exit: With CONFIG_ERROR (78) when the ``[bmk]`` section holds a value
            bmk refuses.
    """
    # Deferred: the stagerunner subsystem (pipeline engine, registry, venv provisioning)
    # is expensive to import and only every command that actually RUNS a pipeline needs
    # it - `bmk --version` / `bmk info` must not pay for it.
    from bmk.adapters.stagerunner.context import build_context  # noqa: PLC0415
    from bmk.adapters.stagerunner.engine import run_pipeline  # noqa: PLC0415
    from bmk.adapters.stagerunner.registry import resolve_python_pipeline  # noqa: PLC0415

    if output_format is None:
        output_format = resolve_output_format(human=False)
    # Read here, not by each command: a key that only some commands passed on silently fell back
    # to its default in all the others.
    settings = _configured_bmk_settings()
    windows = _configured_windows()
    nuitka = _configured_section("nuitka")
    gitea = configured_gitea()

    stages = resolve_python_pipeline(cwd, command_prefix)
    if stages is None:
        safe_console.echo(f"Error: no pipeline defined for '{command_prefix}'", err=True)
        safe_console.echo(
            "Define one under [tool.bmk.pipelines] in pyproject.toml or in bmk_makescripts/stages.toml.",
            err=True,
        )
        return ExitCode.FILE_NOT_FOUND

    # Provision before build_context: it pins VIRTUAL_ENV / PIPAPI_PYTHON_LOCATION
    # once and StageContext is frozen, so a venv created later could not repair the
    # pins for the stages that follow.
    provisioning = _provision_venv(cwd, command_prefix, quiet=output_format is not ToolOutputFormat.TEXT)

    ctx = build_context(
        cwd,
        extra_args,
        command_prefix=command_prefix,
        output_format=output_format,
        show_warnings=settings.show_warnings,
        package_name=settings.package_name,
        supply_chain=settings.supply_chain,
        venv_provisioning=provisioning,
        windows=windows,
        nuitka=nuitka,
        gitea=gitea,
    )
    return run_pipeline(stages, ctx)


def _provision_venv(cwd: Path, command_prefix: str, *, quiet: bool) -> VenvProvisioning:
    """Provision the project venv for a pipeline that uses it, and say what happened.

    The answer travels to the stages in the StageContext: ``deps_update`` re-syncs the venv, and must
    not repeat a sync this run already saw fail when its re-lock changed nothing.
    """
    from bmk.adapters.stagerunner.venv import ensure_project_venv, venv_sync_disabled  # noqa: PLC0415 - see run_command

    if command_prefix not in VENV_PIPELINES:
        return VenvProvisioning.NOT_ATTEMPTED
    if venv_sync_disabled(os.environ):
        return VenvProvisioning.SKIPPED
    venv = ensure_project_venv(cwd, os.environ, quiet=quiet)
    return VenvProvisioning.FAILED if venv is None else VenvProvisioning.PROVISIONED


def _configured_bmk_settings() -> BmkSettings:
    """The ``[bmk]`` section the running CLI loaded, validated; defaults outside the CLI.

    A value bmk must not use stops the command with CONFIG_ERROR (78) and one stderr line per
    problem, rather than running under a setting nobody chose.
    """
    from bmk.adapters.stagerunner.settings import (  # noqa: PLC0415 - see run_command
        BmkSettings,
        BmkSettingsError,
        parse_bmk_settings,
    )

    ctx = click.get_current_context(silent=True)
    obj = ctx.find_root().obj if ctx is not None else None
    if not isinstance(obj, CLIContext):
        return BmkSettings()
    try:
        return parse_bmk_settings(obj.config.get("bmk", default={}))
    except BmkSettingsError as exc:
        for problem in exc.problems:
            safe_console.echo(f"Error: {problem}", err=True)
        get_current_context().exit(ExitCode.CONFIG_ERROR)


def _configured_windows() -> WindowsConfig:
    """The ``[windows]`` section the running CLI loaded, validated but never refused here.

    Only the Windows test gate uses it, so a bad section must stop that gate and nothing else: the
    problems travel to the stage inside the :class:`WindowsConfig`. Outside the CLI there is none.
    """
    from bmk.adapters.stagerunner.windows.settings import (  # noqa: PLC0415 - see run_command
        WindowsConfig,
        parse_windows_config,
    )

    ctx = click.get_current_context(silent=True)
    obj = ctx.find_root().obj if ctx is not None else None
    if not isinstance(obj, CLIContext):
        return WindowsConfig()
    return parse_windows_config(obj.config.get("windows", default={}))


def configured_gitea() -> GiteaHosts:
    """The ``[gitea]`` section of the running CLI, read without the ``.env`` a project may bring.

    A value the ``.env`` changed makes its entry unusable (see
    :mod:`bmk.adapters.stagerunner.release_host.settings`). Problems travel inside the result, so
    only a release to that host stops. A configuration that did not load is a problem of the whole
    section: whether it has an entry for the host is then unknown, not answered with no. Outside
    the CLI there is no section.
    """
    from bmk.adapters.stagerunner.release_host.settings import (  # noqa: PLC0415 - see run_command
        SECTION,
        GiteaHosts,
        parse_gitea_hosts,
        unread_gitea_hosts,
    )

    ctx = click.get_current_context(silent=True)
    obj = ctx.find_root().obj if ctx is not None else None
    if not isinstance(obj, CLIContext):
        return GiteaHosts()
    if obj.config_error is not None:
        options = "" if obj.profile is None and obj.env_file is None else " with the same --profile and --env-file"
        return unread_gitea_hosts(f"the configuration could not be loaded; run 'bmk config'{options} to see why")
    if SECTION not in obj.config:
        return GiteaHosts()  # the usual case, not worth a second load of the configuration
    with _silent_config_library():
        own = load_config(obj.services, profile=obj.profile, env_file=NO_DOTENV, set_overrides=obj.set_overrides)
    if own.error is not None:
        # "bmk config" loads with the .env and shows nothing of this, so the reason is given here.
        return unread_gitea_hosts(f"the configuration could not be loaded without the .env file: {own.error}")
    return parse_gitea_hosts(obj.config.get(SECTION), without_dotenv=own.config.get(SECTION, default={}))


@contextmanager
def _silent_config_library() -> Generator[None]:
    """Keep a second load of the same files off the console: the first one has said it all."""
    logger = logging.getLogger("lib_layered_config")
    before = logger.disabled
    logger.disabled = True
    try:
        yield
    finally:
        logger.disabled = before


def _configured_section(name: str) -> object:
    """A raw section of the configuration the running CLI loaded; empty outside the CLI.

    Left unvalidated: the one stage that reads it validates it, so a bad section stops that stage
    and no other command.
    """
    ctx = click.get_current_context(silent=True)
    obj = ctx.find_root().obj if ctx is not None else None
    if not isinstance(obj, CLIContext):
        return {}
    return obj.config.get(name, default={})


def resolve_output_format(*, human: bool) -> ToolOutputFormat:
    """Parse the tool output format at the CLI boundary.

    ``--human`` forces TEXT; otherwise ``BMK_OUTPUT_FORMAT=text`` (any case) selects TEXT and
    anything else (including unset) defaults to JSON, with a stderr warning for a value that is
    neither unset, empty, ``text`` nor ``json``.
    """
    if human:
        return ToolOutputFormat.TEXT
    return read_tool_output_format()


__all__ = ["configured_gitea", "resolve_output_format", "run_command"]
