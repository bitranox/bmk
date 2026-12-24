"""Built-in pipeline registry.

Maps a command prefix to its ordered tuple of stages. Leaf helpers live in the
``helpers`` subpackage and are called in-process (``HelperAction``) or as
subprocesses (``tools.py``); external tools run via ``ToolAction``; a pipeline can
delegate to another via ``PipelineAction`` (e.g. ``bld`` -> ``clean``).
"""

from __future__ import annotations

import sys
from dataclasses import replace
from typing import TYPE_CHECKING

from bmk.domain.enums import BumpPart, ToolOutputFormat, VenvProvisioning

from . import git_ops, tools
from .actions import HelperAction, PipAuditAction, PipelineAction, ReleaseAction, ToolAction, ToolRunsAction
from .context import resolve_audit_python
from .helpers import _clean, _dependencies, _matrix
from .model import Stage, StageContext
from .nuitka.release import ReleaseBuildAction
from .overrides import load_overlay, resolve_stages
from .venv import (
    desired_python_minor,
    ensure_project_venv_at,
    is_venv,
    lock_project_reporting,
    resolve_project_venv,
    venv_python,
    venv_sync_disabled,
)
from .windows.gate import (
    GateExit,
    IntegrationTestsAction,
    LocalTestsAction,
    WindowsRefusedError,
    WindowsTestsAction,
    windows_cell_tests,
)
from .windows.ssh_runner import SshRemoteRunner

if TYPE_CHECKING:
    from pathlib import Path

    from .output import OutputSink


def clean_action(ctx: StageContext) -> int:
    """Remove build artifacts and caches for the project."""
    return _clean.main(
        project_dir=ctx.project_dir,
        dry_run=False,
        verbose=False,
        quiet=ctx.output_format is not ToolOutputFormat.TEXT,
    )


def purge_action(ctx: StageContext) -> int:
    """Everything ``clean`` removes, PLUS every ``.venv*`` (the ``clean-all`` target).

    ``clean`` deliberately keeps the venv (deleting it forces a full re-resolve; see
    ``_clean``). ``clean-all`` is the explicit "remove it all" - the whole version matrix
    (``.venv-3.10`` .. ``.venv-3.14``) plus ``.venv`` / ``.venv-bmk``. Not in
    ``VENV_PIPELINES``, so no venv is provisioned just to delete it.
    """
    patterns = (*_clean.get_clean_patterns(ctx.project_dir / "pyproject.toml"), ".venv*")
    return _clean.clean(
        project_dir=ctx.project_dir,
        patterns=patterns,
        dry_run=False,
        verbose=False,
        quiet=ctx.output_format is not ToolOutputFormat.TEXT,
    )


def matrix_action(ctx: StageContext) -> int:
    """Run pytest + pyright on every Python version the classifiers declare (``test-all``)."""
    try:
        run_tests = windows_cell_tests(ctx, runner=SshRemoteRunner())
    except WindowsRefusedError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return GateExit.CANNOT_RUN
    return _matrix.main(
        project_dir=ctx.project_dir,
        quiet=ctx.output_format is not ToolOutputFormat.TEXT,
        run_tests=run_tests,
    )


def _project_python(ctx: StageContext) -> str | None:
    """Interpreter ``deps update`` may install into, or None if there is none.

    Deliberately *not* ``resolve_audit_python``: that falls back to bmk's own
    interpreter when the project venv is missing, which is right for auditing
    (read-only) but would make an install write into whatever environment
    launched bmk - a shared editor venv, or a system Python. Installing has no
    safe fallback, so the absence of a project venv must yield None and skip the
    sync rather than silently retarget it.
    """
    venv = resolve_project_venv(ctx.project_dir, ctx.env)
    if not is_venv(venv):
        return None
    interpreter = venv_python(venv)
    return str(interpreter) if interpreter.exists() else None


def deps_action(ctx: StageContext) -> int:
    """Check project dependencies against PyPI."""
    return _dependencies.main(
        pyproject=ctx.project_dir / "pyproject.toml",
        quiet=ctx.output_format is not ToolOutputFormat.TEXT,
    )


def _locked_project(ctx: StageContext, sink: OutputSink) -> _dependencies.LockedProject:
    """``uv lock --upgrade`` for the project, and a sync of the project's OWN venv from that lock.

    The sync re-runs the same lock-based provisioning ``run_command`` used before the pipeline,
    at the same path, so the pins ``build_context`` froze stay valid. No project venv, or
    ``BMK_NO_VENV_SYNC=1``, means nothing to sync (None), never a retarget at bmk's own interpreter.

    In JSON mode every failure line, the venv report included, goes into ``sink``: the stage's
    capture is what JSON mode shows for a failed stage, and a report written past it left that
    block reading '(no output captured)'. Text mode keeps stderr; its sink streams to stdout.
    """
    quiet = ctx.output_format is not ToolOutputFormat.TEXT
    out = sink if quiet else None
    venv = resolve_project_venv(ctx.project_dir, ctx.env)

    def would_sync() -> bool:
        return not venv_sync_disabled(ctx.env) and is_venv(venv)

    def sync() -> bool | None:
        if not would_sync():
            return None
        minor = desired_python_minor(ctx.project_dir)
        return ensure_project_venv_at(ctx.project_dir, venv, minor, quiet=quiet, stream=out) is not None

    # Only a re-sync that would RUN can be skipped: when provisioning left no venv, sync() has
    # nothing to do and the stage passes, so the gates degrade to bmk's own interpreter instead of
    # the pipeline stopping here.
    return _dependencies.LockedProject(
        upgrade=lambda: lock_project_reporting(ctx.project_dir, quiet=quiet, upgrade=True, stream=out),
        sync=sync,
        sync_already_failed=ctx.venv_provisioning is VenvProvisioning.FAILED and would_sync(),
        out=out,
    )


def deps_update_action(ctx: StageContext, sink: OutputSink) -> int:
    """Update outdated dependencies to their latest versions.

    A stage action in its own right, not a ``HelperAction``: it needs the stage's sink.
    """
    return _dependencies.main(
        update=True,
        pyproject=ctx.project_dir / "pyproject.toml",
        quiet=ctx.output_format is not ToolOutputFormat.TEXT,
        python=_project_python(ctx),
        supply_chain=ctx.supply_chain,
        locked=_locked_project(ctx, sink),
    )


# The test pipeline: the stages up to order 30 each write what the next one reads (the lock,
# the venv synced from it, the source the two ruff passes rewrite), so they run one at a time.
# Every check after them only reads, so all of them share the order-40 batch. The Windows suite
# runs last, alone, once every Linux check passed: it is the slowest gate and it reads the tree
# the order-20/30 stages rewrote, so it must never overlap them (see windows/gate.py). For a project
# that lists only Windows runners it is the one test run: the pytest stage leaves the suite to it.
_TEST_PIPELINE: tuple[Stage, ...] = (
    Stage("update_deps", 10, PipelineAction("deps_update")),
    Stage("uv_lock", 15, ToolAction(tools.uv_lock_argv)),
    Stage("ruff_format_apply", 20, ToolAction(tools.ruff_format_apply_argv)),
    Stage("ruff_fix_apply", 30, ToolAction(tools.ruff_fix_apply_argv)),
    Stage("bandit", 40, ToolAction(tools.bandit_argv)),
    Stage("lint_imports", 40, ToolAction(tools.lint_imports_argv)),
    Stage("pip_audit", 40, PipAuditAction(resolve_audit_python, tools.ensure_audit_pip_argv, tools.pip_audit_argv)),
    Stage("pyright", 40, ToolRunsAction(tools.pyright_argvs, first_alone=tools.pyright_may_install)),
    Stage("pytest", 40, LocalTestsAction(tools.pytest_cov_argv)),
    Stage("ruff_format_check", 40, ToolAction(tools.ruff_format_check_argv)),
    Stage("ruff_lint", 40, ToolAction(tools.ruff_lint_argv)),
    Stage("psscriptanalyzer", 40, ToolAction(tools.psscriptanalyzer_argv)),
    Stage("shellcheck", 40, ToolAction(tools.shellcheck_argv)),
    Stage("envcheck", 40, ToolAction(tools.envcheck_argv)),
    Stage("windows_tests", 50, WindowsTestsAction(runner=SshRemoteRunner())),
)

_COV_PIPELINE: tuple[Stage, ...] = (
    Stage("coverage", 10, ToolAction(tools.coverage_run_argv)),
    Stage("clean", 20, HelperAction(clean_action)),
)

_TEST_INTEGRATION_PIPELINE: tuple[Stage, ...] = (
    Stage("pytest_integration", 10, IntegrationTestsAction(tools.integration_pytest_argv, runner=SshRemoteRunner())),
)


def _bump_pipeline(kind: BumpPart) -> tuple[Stage, ...]:
    return (
        Stage("bump", 10, ToolAction(tools.bump_argv(kind))),
        Stage("sync_initconf", 20, ToolAction(tools.sync_initconf_argv)),
    )


_COMMIT_PIPELINE: tuple[Stage, ...] = (
    Stage("sync_initconf", 5, ToolAction(tools.sync_initconf_argv)),
    Stage("commit", 10, HelperAction(git_ops.commit), interactive=True),
)

_BLD_PIPELINE: tuple[Stage, ...] = (
    Stage("clean", 10, PipelineAction("clean")),
    Stage("build", 20, ToolAction(tools.python_build_argv)),
)

# push composes other pipelines (build + test run in parallel at order 20).
# `build` runs a direct `python -m build` here, NOT the `bld` pipeline: `bld` cleans
# first, and that clean - running in the same order-20 batch as `test` - rmtree's the
# project `.venv` and the caches (.pytest_cache/.ruff_cache/.pyright/.coverage/...) that
# the concurrent `test` tools read and write, while they are pinned to `.venv` via
# VIRTUAL_ENV / PIPAPI_PYTHON_LOCATION (pip-audit crashed on the vanished interpreter;
# pyright/cache deletions were latent flakiness). So push does NOT clean before `test`;
# the sole `clean` runs at order 30, AFTER `test`, leaving every pin valid throughout.
#
# update_deps raises outdated floors (deps_update), exactly as the test pipeline's first stage does.
# The bare check (`deps`) here refused a floor a fresh release had just outdated and stopped the
# push before `test`, whose own update_deps would have raised it. It runs alone at order 10, never
# inside the order-20 batch: `build` reads pyproject.toml there while the floors would change.
_PUSH_PIPELINE: tuple[Stage, ...] = (
    Stage("update_deps", 10, PipelineAction("deps_update")),
    Stage("build", 20, ToolAction(tools.python_build_argv)),
    Stage("test", 20, PipelineAction("test")),
    Stage("clean", 30, PipelineAction("clean")),
    Stage("commit", 40, PipelineAction("commit")),
    Stage("push", 50, ToolAction(git_ops.push_argv)),
)


PIPELINES: dict[str, tuple[Stage, ...]] = {
    "clean": (Stage("clean", 10, HelperAction(clean_action)),),
    "deps": (Stage("deps", 10, HelperAction(deps_action)),),
    "deps_update": (Stage("deps_update", 10, deps_update_action),),
    "test": _TEST_PIPELINE,
    "test_all": (Stage("test_all", 10, HelperAction(matrix_action)),),
    "test_windows": (Stage("test_windows", 10, WindowsTestsAction(runner=SshRemoteRunner(), standalone=True)),),
    "clean_all": (Stage("clean_all", 10, HelperAction(purge_action)),),
    "cov": _COV_PIPELINE,
    "test_integration": _TEST_INTEGRATION_PIPELINE,
    "bump_major": _bump_pipeline(BumpPart.MAJOR),
    "bump_minor": _bump_pipeline(BumpPart.MINOR),
    "bump_patch": _bump_pipeline(BumpPart.PATCH),
    "commit": _COMMIT_PIPELINE,
    "bld": _BLD_PIPELINE,
    "push": _PUSH_PIPELINE,
    # build_exe builds a [tool.bmk.nuitka] project's executables before release pushes anything;
    # it runs in-process because it needs bmk's [nuitka] and [windows] sections, and passes a
    # project without the table untouched.
    "rel": (
        Stage("build_exe", 5, ReleaseBuildAction()),
        Stage("release", 10, ReleaseAction(tools.release_argv)),
    ),
    "run": (Stage("run", 10, ToolAction(tools.run_project_argv)),),
}

# All built-in pipeline prefixes (kept for introspection and tests).
PORTED_PREFIXES: frozenset[str] = frozenset(PIPELINES)


def _with_a_test_run(stages: list[Stage]) -> list[Stage]:
    """``stages`` with each half of the test run told when an overlay took the other half away.

    The local pytest stage leaves a Windows-only project's suite to the Windows stage, and on Windows
    the Windows stage leaves it to the local one. Each may do that only while the other is there: an
    overlay can remove or replace either, and the pipeline would then pass without running a test.
    """
    runs_on_windows = any(isinstance(stage.action, WindowsTestsAction) for stage in stages)
    runs_here = any(isinstance(stage.action, LocalTestsAction) for stage in stages)

    def told(stage: Stage) -> Stage:
        if isinstance(stage.action, LocalTestsAction) and not runs_on_windows:
            return replace(stage, action=stage.action.kept_here())
        if isinstance(stage.action, WindowsTestsAction) and not runs_here:
            return replace(stage, action=stage.action.without_local_run())
        return stage

    return [told(stage) for stage in stages]


def resolve_python_pipeline(cwd: Path, prefix: str) -> list[Stage] | None:
    """Resolve the stages to run for ``prefix``, or ``None`` if it is unknown.

    A prefix is known when it is a built-in pipeline or has a TOML overlay (the
    latter also covers custom prefixes). Returns the resolved stages (built-in
    plus any overlay), or ``None`` when nothing defines the prefix.
    """
    if prefix not in PIPELINES and load_overlay(cwd, prefix) is None:
        return None
    return _with_a_test_run(resolve_stages(cwd, prefix, PIPELINES.get(prefix, ())))
