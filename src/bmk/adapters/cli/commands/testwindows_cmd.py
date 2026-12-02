"""CLI command for the Windows test gate.

``test-windows`` runs the project's pytest suite on the Windows host configured in bmk's
``[windows]`` section, reading the source straight from the share this machine mounts. ``make test``
runs the same gate as its last stage whenever ``[tool.ci].os`` lists a ``windows-*`` runner; this
command runs it on its own, whatever ``[tool.ci].os`` says.

Contents:
    * :func:`cli_test_windows` - Test-windows command.
"""

from __future__ import annotations

import logging
from pathlib import Path

import lib_log_rich.runtime
import rich_click as click

from ..config_load import require_config
from ..constants import CLICK_CONTEXT_SETTINGS
from ..context import get_cli_context
from ..typed_click import get_current_context, option
from ._shared import resolve_output_format, run_command

logger = logging.getLogger(__name__)


def _run_test_windows(*, human: bool, fresh: bool) -> None:
    exit_code = run_command(
        Path.cwd(),
        ("--fresh",) if fresh else (),
        command_prefix="test_windows",
        output_format=resolve_output_format(human=human),
    )
    if exit_code != 0:
        get_current_context().exit(exit_code)


@click.command("test-windows", context_settings=CLICK_CONTEXT_SETTINGS)
@option("--human", is_flag=True, default=False, help="Use human-readable text output instead of JSON.")
@option("--fresh", is_flag=True, default=False, help="Delete the Windows-side venv first and sync it from scratch.")
@click.pass_context
def cli_test_windows(ctx: click.Context, *, human: bool, fresh: bool) -> None:
    """Run the project's pytest suite on the configured Windows host.

    The host maps the share, syncs a venv of its own from uv.lock (kept between runs, under
    %LOCALAPPDATA%\\bmk\\venvs) and runs pytest with make test's marker filter. Nothing is written
    into the project tree. Exit 0: passed; 1: tests failed on Windows; 2: the gate could not run.

    Example:
        bmk test-windows
        bmk test-windows --fresh --human
    """
    # Read only to stop with exit 78 when it failed to load; run_command reads [windows] itself.
    require_config(ctx, get_cli_context(ctx))
    with lib_log_rich.runtime.bind(job_id="cli-test-windows"):
        logger.info("Running the test suite on Windows (test-windows)")
        _run_test_windows(human=human, fresh=fresh)


__all__ = ["cli_test_windows"]
