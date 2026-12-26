"""The release's build stage: the executables, built before the release pushes anything.

``make release`` (and ``ship``, through it) runs this stage first. For a project with a
``[tool.bmk.nuitka]`` table it requires a server that can hold the release entry the
executables are attached to (gh for a remote on GitHub, else a usable ``[gitea]`` entry), a
clean tree (untracked files count, since the build copies them), and a test-all pass for that
tree, then builds every executable of the table for every target into ``<git common dir>/bmk/nuitka/release`` and
stages the manifest beside them (:mod:`.staged`). A target that fails stops the release before
anything is pushed or tagged. A project without the table passes the stage untouched.

The builds come from the cache when the same commit was built before, so a release that stopped
after this stage and runs again does not compile twice.

Contents:
    * :class:`ReleaseBuildAction` - the stage.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

from bmk.domain.enums import ExeOS, ToolOutputFormat
from bmk.domain.errors import RefusalError

from ..helpers._release import release_remote
from ..helpers._testall_record import clean_tree, untested_content
from ..release_host.choose import NoReleaseHost, choose_release_host, remote_push_url
from ..release_host.github import gh_available
from .command import BuildOutcome, DiscardSink, Machine, TargetRequest, build_targets
from .linux import image_for
from .settings import parse_nuitka_settings
from .staged import StagedAsset, StagedRelease, has_nuitka_table, release_staging_dir, write_staged

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..model import StageContext
    from ..output import OutputSink
    from .run import BuiltAsset
    from .settings import NuitkaSettings

__all__ = ["ReleaseBuildAction", "staged_asset"]


class ReleaseBuildAction:
    """Build and stage the release's executables, or pass when the project asks for none.

    Args:
        machine: Reads what this machine offers (injectable for tests).
        gh_on_path: Answers whether gh is on PATH (injectable for tests).
    """

    def __init__(
        self, *, machine: Callable[[], Machine] = Machine.detect, gh_on_path: Callable[[], bool] = gh_available
    ) -> None:
        self._machine = machine
        self._gh_on_path = gh_on_path

    def __call__(self, ctx: StageContext, sink: OutputSink) -> int:
        """0 when there is nothing to build or every target built; 1 otherwise, nothing pushed."""
        if not has_nuitka_table(ctx.project_dir):
            return 0
        try:
            outcome = self._build(ctx, sink)
        except RefusalError as exc:
            sink.write(f"[release] {exc}\n[release] nothing was pushed or tagged\n")
            return 1
        if outcome.report.failed:
            several = len(outcome.plan.executables) > 1
            for failure in outcome.report.failed:
                sink.write(f"[release] {failure.label(several=several)} failed: {failure.problem}\n")
                sink.write("".join(f"[release]   | {line}\n" for line in failure.tail))
            sink.write("[release] nothing was pushed or tagged\n")
            return 1
        names = ", ".join(asset.path.name for asset in outcome.report.built)
        sink.write(f"[release] built the executables for {outcome.plan.version}: {names}\n")
        return 0

    def _build(self, ctx: StageContext, sink: OutputSink) -> BuildOutcome:
        project_dir = ctx.project_dir
        url = remote_push_url(project_dir, release_remote(project_dir, ctx.args))
        host = choose_release_host(url, ctx.gitea, gh_on_path=self._gh_on_path)
        if isinstance(host, NoReleaseHost):
            raise RefusalError(host.refusal)
        if clean_tree(project_dir) is None:
            raise RefusalError(
                "a release builds its executables from a clean tree, and git status lists changes "
                "(untracked files count: the build copies them); commit or remove them"
            )
        untested = untested_content(project_dir)
        if untested is not None:
            raise RefusalError(untested)
        settings = parse_nuitka_settings(ctx.nuitka)
        staging = release_staging_dir(project_dir)
        if staging is None:  # clean_tree answered, so git is there; this guards the type only
            raise RefusalError(f"{project_dir} is not in a git repository")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        stream = sink if ctx.output_format is ToolOutputFormat.TEXT else DiscardSink()
        outcome = build_targets(
            project_dir,
            TargetRequest(requested=(), entry="", out_dir=staging),
            settings=settings,
            windows=ctx.windows,
            machine=self._machine(),
            sink=stream,
        )
        if not outcome.report.failed:
            assets = tuple(
                staged_asset(asset, settings, folder=outcome.plan.folder(asset.entry)) for asset in outcome.report.built
            )
            write_staged(staging, StagedRelease(tree=outcome.tree, version=outcome.plan.version, assets=assets))
        return outcome


def staged_asset(asset: BuiltAsset, settings: NuitkaSettings, *, folder: str) -> StagedAsset:
    """The manifest entry for one built executable, with its release-notes line.

    Args:
        asset: The built executable.
        settings: bmk's ``[nuitka]`` section, which names the image it was built in.
        folder: The folder inside its archive; empty when the asset is the executable itself.
    """
    name = asset.path.name
    if asset.target.os is ExeOS.WINDOWS:
        note = f"`{name}`: Windows x86_64"
        start = f"{folder}\\{asset.entry}.exe"
    else:
        image = image_for(asset.target, settings)
        note = f"`{name}`: Linux x86_64, needs glibc {asset.glibc} or newer (built on {image})"
        start = f"{folder}/{asset.entry}.bin"
    if folder:
        note += f"; unpack it and run `{start}`"
    return StagedAsset(file=name, target=asset.target.name, size=asset.size, sha256=asset.sha256, note=note)
