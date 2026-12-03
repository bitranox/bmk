"""One build run: stage the source once, build every target, put each binary under its asset name.

The source is staged into ``<work_root>/work-<run_id>/src`` and every target builds into ``out``
beside it, one after the other, so the Windows host reaches both through the share when the work
root lies below it. A successful binary is moved into the output directory under its asset name
before the next target builds; the whole work directory is removed afterwards, also when a build
fails or the run is interrupted.

A failed target does not stop the others: the report lists what was built and what failed, and
the caller decides the exit code. Two targets whose binaries would share one asset name (two
Linux bases on the same glibc) never overwrite each other: the later one is reported as failed.

Contents:
    * :class:`TargetBuilder` - builds one target (the Linux or the Windows builder, wired by the caller).
    * :class:`BuiltAsset`, :class:`FailedTarget`, :class:`RunReport` - what a run produced.
    * :func:`run_builds` - run one plan.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING, NamedTuple, Protocol

from bmk.domain.exe_target import ExeTargetError, asset_name

from .source import stage_source

if TYPE_CHECKING:
    from pathlib import Path

    from bmk.domain.exe_target import ExeTarget

    from .plan import BuildPlan
    from .result import BuildResult

__all__ = ["BuiltAsset", "FailedTarget", "RunReport", "TargetBuilder", "run_builds"]


class TargetBuilder(Protocol):
    """Builds one target from the staged source into ``out_dir``, the binary named ``name``."""

    def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult: ...


class BuiltAsset(NamedTuple):
    """One binary under its asset name.

    Attributes:
        target: The target it was built for.
        path: The file in the output directory.
        glibc: The glibc a Linux binary needs; empty for Windows.
        size: Its size in bytes.
        sha256: Its SHA-256 in hex.
    """

    target: ExeTarget
    path: Path
    glibc: str
    size: int
    sha256: str


class FailedTarget(NamedTuple):
    """One target that produced no asset.

    Attributes:
        target: The target.
        problem: Why, in one line.
        tail: The last lines of its build log; empty when no build ran.
    """

    target: ExeTarget
    problem: str
    tail: tuple[str, ...] = ()


class RunReport(NamedTuple):
    """What one run produced, in the plan's target order.

    Attributes:
        built: The assets.
        failed: The targets that produced none.
    """

    built: tuple[BuiltAsset, ...]
    failed: tuple[FailedTarget, ...]


def run_builds(
    plan: BuildPlan, *, project_dir: Path, work_root: Path, out_dir: Path, builder: TargetBuilder, run_id: str
) -> RunReport:
    """Build every target of ``plan`` and put each binary under its asset name in ``out_dir``.

    Args:
        plan: What to build.
        project_dir: The project whose own files are staged.
        work_root: Where the run's work directory is made; below the share for a Windows target.
        out_dir: Where the assets go; created when missing, an asset of the same name replaced.
        builder: Builds one target.
        run_id: Names the work directory.

    Returns:
        The assets built and the targets that failed.
    """
    work = work_root / f"work-{run_id}"
    try:
        source_dir = work / "src"
        stage_source(project_dir, source_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        built: list[BuiltAsset] = []
        failed: list[FailedTarget] = []
        for target in plan.targets:
            result = builder(target, source_dir=source_dir, out_dir=work / "out", name=plan.entry)
            outcome = _build_one(plan, target, result, out_dir, built)
            if isinstance(outcome, BuiltAsset):
                built.append(outcome)
            else:
                failed.append(outcome)
        return RunReport(built=tuple(built), failed=tuple(failed))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _build_one(
    plan: BuildPlan, target: ExeTarget, result: BuildResult, out_dir: Path, built: list[BuiltAsset]
) -> BuiltAsset | FailedTarget:
    """Move a successful binary under its asset name, or say why there is none."""
    if not result.ok or result.path is None:
        return FailedTarget(target, result.problem or "the build produced no binary", result.tail)
    try:
        name = asset_name(plan.entry, plan.version, target, glibc=result.glibc or None, dirty=plan.dirty)
    except ExeTargetError as exc:
        return FailedTarget(target, str(exc), result.tail)
    earlier = next((asset for asset in built if asset.path.name == name), None)
    if earlier is not None:
        return FailedTarget(target, f"its asset {name} is the one {earlier.target.name} already produced", result.tail)
    destination = out_dir / name
    shutil.move(result.path, destination)
    return BuiltAsset(target, destination, result.glibc, result.size, result.sha256)
