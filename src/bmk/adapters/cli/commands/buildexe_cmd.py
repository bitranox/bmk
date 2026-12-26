"""CLI command that compiles the project into standalone executables with Nuitka.

``build-exe`` builds the working tree as it is, dirty included, for the targets the project's
``[tool.bmk.nuitka]`` table lists or the ones ``--target`` names: Linux targets in docker on this
machine, the Windows target on the host bmk's ``[windows]`` section configures. It is the test
build; a release builds the same way from a clean tree.

Contents:
    * :func:`cli_build_exe` - Build-exe command.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import lib_log_rich.runtime
import rich_click as click

from bmk.domain.enums import RefusalKind, ToolOutputFormat
from bmk.domain.errors import RefusalError

from .. import safe_console
from ..config_load import require_config
from ..constants import CLICK_CONTEXT_SETTINGS
from ..context import get_cli_context
from ..typed_click import get_current_context, option
from ._shared import resolve_output_format

logger = logging.getLogger(__name__)

#: A build that cannot run here (no docker or uv, no Windows host, the share out of reach, the
#: project outside git or without the build Python's classifier) exits 2, as test-windows does:
#: main() would end such a precondition refusal with 1, the code of a target that failed to build.
_CANNOT_RUN = 2


@click.command("build-exe", context_settings=CLICK_CONTEXT_SETTINGS)
@option(
    "--target",
    "targets",
    multiple=True,
    metavar="TARGET",
    help="Build only this target (repeatable), listed in the project's table or not, e.g. linux-x86_64-debian.",
)
@option(
    "--entry",
    default="",
    help="Build only this [project.scripts] name; default every executable of the table, else the first script.",
)
@option(
    "--out",
    "out_dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Where the executables go; default dist/exe in the project.",
)
@option("--list-targets", is_flag=True, default=False, help="List the target forms and which build on this machine.")
@option("--human", is_flag=True, default=False, help="Use human-readable text output instead of JSON.")
@click.pass_context
def cli_build_exe(
    ctx: click.Context,
    *,
    targets: tuple[str, ...],
    entry: str,
    out_dir: Path | None,
    list_targets: bool,
    human: bool,
) -> None:
    """Compile the project into standalone executables with Nuitka.

    Targets are <os>-<arch>[-<base>]: windows-x86_64, linux-x86_64-manylinux,
    linux-x86_64-manylinux_2_<N>, linux-x86_64-debian, linux-x86_64-debian-<codename>. Each Linux
    executable's name carries the glibc it needs; a dirty tree's carry +dirty. Exit 0: every target
    built; 1: a target failed; 2: it cannot build here; 22 or 78: a bad argument or configuration.

    Example:
        bmk build-exe
        bmk build-exe --target linux-x86_64-debian-bookworm --human
        bmk build-exe --list-targets
    """
    # The stagerunner import is expensive; only a command that builds pays for it (see run_command).
    from bmk.adapters.stagerunner.nuitka.command import (  # noqa: PLC0415 - see run_command
        BuildExeOptions,
        Machine,
        build_exe,
        describe_targets,
    )

    config = require_config(ctx, get_cli_context(ctx))
    sections: tuple[object, object] = (config.get("nuitka", default={}), config.get("windows", default={}))
    machine = Machine.detect()
    if list_targets:
        sys.stdout.write(describe_targets(sections, machine))
        return
    options = BuildExeOptions(
        requested=targets,
        entry=entry,
        out_dir=out_dir,
        human=resolve_output_format(human=human) is ToolOutputFormat.TEXT,
    )
    with lib_log_rich.runtime.bind(job_id="cli-build-exe"):
        logger.info("Building executables (build-exe)")
        try:
            exit_code = build_exe(Path.cwd(), options, sections=sections, out=sys.stdout, machine=machine)
        except RefusalError as exc:
            # A bad argument (22) or bad configuration (78) keeps main()'s code.
            if exc.kind is not RefusalKind.PRECONDITION:
                raise
            safe_console.echo(f"Error: {exc}", err=True)
            exit_code = _CANNOT_RUN
    if exit_code != 0:
        get_current_context().exit(exit_code)


__all__ = ["cli_build_exe"]
