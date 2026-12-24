"""CLI command for the full release: push, optional CI, release, wait for the publish.

``ship`` chains the existing ``push`` and ``release`` steps. The local gate that
``push`` runs (``make test``: Linux, plus Windows when ``[tool.ci].os`` lists it)
is what gates the release; GitHub CI does not run on a push. So ``ship``:

1. ``push`` - run the local gate, commit, push to the remote.
2. Only with ``--ci``: dispatch the ``CI`` workflow on the pushed branch and wait
   for that run to pass; abort if it fails.
3. ``test-all`` - only when no pass is recorded for the pushed content: ``release``
   refuses content no ``test-all`` run passed on, since ``make test`` checks the
   newest declared Python only. A failure stops ``ship`` before the tag.
4. ``release`` - create the version tag and the release entry.
5. Wait for the release workflow, but only when one of the repo's workflows named
   ``--release-workflow`` starts on a tag push or a release event (the public
   template's PyPI publish). A dispatch-only release workflow (the private
   template) never starts on the tag, so waiting for it would only time out.

The waits use the GitHub CLI (``gh``); a run is matched to the pushed commit so
concurrent activity does not confuse it. Without ``gh``, ``ship`` still pushes
and releases (``release`` needs no ``gh``) and says it did not watch the publish;
``--ci`` without ``gh`` is refused before anything is pushed. For a remote that is not
on GitHub gh is never asked: ``--ci`` is refused the same way, and ``ship`` ends with
the release and says that no workflow was watched. A ``[gitea]`` entry that cannot be used is
refused before the push too.

Contents:
    * :func:`cli_ship` - Ship command.
    * :func:`cli_sh` - Short alias for ``cli_ship``.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import time
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, cast

import lib_log_rich.runtime
import pydantic_core
import rich_click as click
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ...stagerunner.helpers._release import release_remote
from ...stagerunner.helpers._testall_record import untested_content
from ...stagerunner.nuitka.staged import has_nuitka_table
from ...stagerunner.release_host.choose import NoReleaseHost, choose_release_host, is_github, remote_push_url
from ..constants import CLICK_CONTEXT_SETTINGS
from ..exit_codes import ExitCode
from ..typed_click import argument, get_current_context, option
from ._shared import configured_gitea

if TYPE_CHECKING:
    from ...stagerunner.release_host.settings import GiteaHosts

logger = logging.getLogger(__name__)

_POLL_SECONDS = 15
_FIND_RUN_TIMEOUT = 180  # how long to wait for a run to appear after a dispatch or the tag push
_DEFAULT_CI_WORKFLOW = "CI"
_DEFAULT_RELEASE_WORKFLOW = "Release"
_WORKFLOWS_DIR = Path(".github") / "workflows"
_NO_SKIP: frozenset[str] = frozenset()


class GhRunEvent(str, Enum):
    """GitHub Actions trigger events ``ship`` gates on.

    Only the events ``ship`` asks for are members. gh reports many more
    (``pull_request``, ``schedule``, ...), so a parsed run keeps its event as plain
    text and is compared against ``.value``: an event outside this set then simply
    never matches, instead of failing validation or collapsing into a catch-all
    member that would match every other unknown event.
    """

    PUSH = "push"
    RELEASE = "release"
    WORKFLOW_DISPATCH = "workflow_dispatch"


def git_head() -> str:
    """Return the current HEAD commit sha, or empty string on failure."""
    result = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False)  # noqa: S607
    return result.stdout.strip() if result.returncode == 0 else ""


def git_branch() -> str:
    """Return the checked-out branch name (``HEAD`` when detached), or empty string on failure."""
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


class WorkflowRun(BaseModel):
    """One run from ``gh run list --json``; only the fields this module matches on.

    ``extra="ignore"`` drops the requested-but-unused ``status``/``conclusion``.
    A run that is missing a field or types it oddly fails validation and is
    skipped, matching the previous tolerant ``.get()`` reads.
    """

    model_config = ConfigDict(extra="ignore")

    database_id: int = Field(alias="databaseId")
    workflow_name: str = Field(alias="workflowName")
    event: str
    head_sha: str = Field(alias="headSha")


def _list_runs() -> list[WorkflowRun]:
    """The 20 most recent runs as gh reports them, newest first; empty when gh fails."""
    fields = "databaseId,workflowName,event,headSha,status,conclusion"
    result = subprocess.run(  # noqa: S603
        ["gh", "run", "list", "--limit", "20", "--json", fields],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []
    try:
        raw_runs = pydantic_core.from_json(result.stdout.encode("utf-8"))
    except ValueError:
        return []
    if not isinstance(raw_runs, list):
        return []
    parsed = (_parse_run(raw_run) for raw_run in cast("list[object]", raw_runs))
    return [run for run in parsed if run is not None]


def _parse_run(raw_run: object) -> WorkflowRun | None:
    """One gh run entry as a WorkflowRun, or None when it lacks a field or types one oddly."""
    try:
        return WorkflowRun.model_validate(raw_run)
    except ValidationError:
        return None


def find_run_id(
    workflow: str, *, event: GhRunEvent | None, head_sha: str, skip_ids: frozenset[str] = _NO_SKIP
) -> str | None:
    """Find the most recent workflow run id matching workflow/event/head_sha.

    Args:
        workflow: GitHub workflow name to match.
        event: Trigger event to match, or None for any.
        head_sha: Commit sha the run must belong to; empty matches any.
        skip_ids: Run ids to pass over, such as the runs that existed before a dispatch.

    Returns:
        The run id as text, or None when no run matches.
    """
    for run in _list_runs():
        if run.workflow_name != workflow or str(run.database_id) in skip_ids:
            continue
        if event is not None and run.event != event.value:
            continue
        if head_sha and run.head_sha and run.head_sha != head_sha:
            continue
        return str(run.database_id)
    return None


def run_ids(workflow: str) -> frozenset[str]:
    """Return the ids of the workflow's recent runs, so a new run can be told from them."""
    return frozenset(str(run.database_id) for run in _list_runs() if run.workflow_name == workflow)


def dispatch_workflow(workflow: str, *, ref: str) -> bool:
    """Start the workflow on ``ref`` with ``gh workflow run``; return True when gh accepted it."""
    result = subprocess.run(["gh", "workflow", "run", workflow, "--ref", ref], check=False)  # noqa: S603, S607
    return result.returncode == 0


def watch_run(run_id: str) -> bool:
    """Block until the run finishes; return True on success."""
    result = subprocess.run(["gh", "run", "watch", run_id, "--exit-status"], check=False)  # noqa: S603, S607
    return result.returncode == 0


def gate_on_ci(
    workflow: str, *, event: GhRunEvent | None, head_sha: str, label: str, skip_ids: frozenset[str] = _NO_SKIP
) -> None:
    """Find and watch the workflow run for *head_sha*; exit with GENERAL_ERROR on failure.

    Args:
        workflow: GitHub workflow name to match.
        event: Trigger event to match, or None for any.
        head_sha: Commit sha the run must belong to.
        label: Human label for log messages.
        skip_ids: Run ids that existed before the run being waited for.

    Raises:
        click.exceptions.Exit: If the run fails, or no run appears within the timeout.
    """
    logger.info("Waiting for the %s workflow run to start", label)
    deadline = time.monotonic() + _FIND_RUN_TIMEOUT
    run_id: str | None = None
    while run_id is None and time.monotonic() < deadline:
        run_id = find_run_id(workflow, event=event, head_sha=head_sha, skip_ids=skip_ids)
        if run_id is None:
            time.sleep(_POLL_SECONDS)
    if run_id is None:
        logger.error("No %s workflow run appeared within %ds", label, _FIND_RUN_TIMEOUT)
        get_current_context().exit(ExitCode.GENERAL_ERROR)
    logger.info("Watching %s workflow run %s", label, run_id)
    if not watch_run(run_id):
        logger.error("%s workflow run %s failed", label, run_id)
        get_current_context().exit(ExitCode.GENERAL_ERROR)
    logger.info("%s workflow run %s succeeded", label, run_id)


def _trigger_names(document: dict[object, object]) -> dict[str, object]:
    """The workflow's ``on:`` triggers as ``{event name: its settings}``.

    YAML 1.1 reads the bare key ``on`` as the boolean True, so PyYAML hands the
    triggers back under ``True``; the literal string key is accepted as well.
    ``on`` may be a single event name, a list of names, or a mapping.
    """
    triggers = document.get(True, document.get("on"))
    if isinstance(triggers, str):
        return {triggers: None}
    if isinstance(triggers, list):
        return {str(name): None for name in cast("list[object]", triggers)}
    if isinstance(triggers, dict):
        return {str(name): value for name, value in cast("dict[object, object]", triggers).items()}
    return {}


def _starts_on_release(triggers: dict[str, object]) -> bool:
    """True when the triggers include a release event or a push of tags."""
    if "release" in triggers:
        return True
    push = triggers.get("push")
    return isinstance(push, dict) and "tags" in cast("dict[object, object]", push)


def _parse_workflow(text: str) -> dict[object, object] | None:
    """The workflow document as a mapping, or None when it is not valid YAML or not a mapping."""
    try:
        document: object = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return cast("dict[object, object]", document) if isinstance(document, dict) else None


def release_triggers_from_text(text: str) -> bool:
    """Return True when the workflow text starts on a release event or a tag push."""
    document = _parse_workflow(text)
    return document is not None and _starts_on_release(_trigger_names(document))


def workflow_runs_on_release(name: str, workflows_dir: Path) -> bool:
    """Return True when a workflow named *name* in *workflows_dir* starts on the release tag.

    ``release`` pushes a ``v*`` tag and creates a GitHub release, so a workflow
    triggered by a tag push or a release event starts from it; a workflow that
    only runs by hand does not, and ``ship`` must then not wait for it.

    Args:
        name: The workflow's ``name:`` as gh reports it.
        workflows_dir: The repository's ``.github/workflows`` directory.

    Returns:
        True when such a workflow exists; False when none does, the directory is
        missing, or the matching file cannot be parsed.
    """
    if not workflows_dir.is_dir():
        return False
    for path in sorted([*workflows_dir.glob("*.yml"), *workflows_dir.glob("*.yaml")]):
        document = _parse_workflow(path.read_text(encoding="utf-8", errors="replace"))
        if document is not None and document.get("name") == name:
            return _starts_on_release(_trigger_names(document))
    return False


def releases_to_github(project_dir: Path) -> bool:
    """Whether the remote ``release`` pushes to is on GitHub, so gh can be asked about its runs."""
    return is_github(remote_push_url(project_dir, release_remote(project_dir, ())))


def release_problem(project_dir: Path, gitea: GiteaHosts) -> str | None:
    """Why ``release`` would refuse the remote's server, or None; ``ship`` pushes long before it.

    A missing ``gh`` is not reported: on GitHub the push comes first, and ``release`` says it.
    """
    host = choose_release_host(remote_push_url(project_dir, release_remote(project_dir, ())), gitea)
    if not isinstance(host, NoReleaseHost):
        return None
    with_executables = has_nuitka_table(project_dir) and not releases_to_github(project_dir)
    return host.refusal if host.stops_release(with_executables=with_executables) else None


def _dispatch_and_gate_ci(ci_workflow: str, head_sha: str) -> None:
    """Start the CI workflow on the pushed branch and wait for that run.

    Raises:
        click.exceptions.Exit: If gh refuses the dispatch, or the run fails or never appears.
    """
    branch = git_branch()
    known = run_ids(ci_workflow)
    logger.info("Dispatching the %s workflow on %s", ci_workflow, branch)
    if not dispatch_workflow(ci_workflow, ref=branch):
        logger.error("gh refused to dispatch the %s workflow on %s", ci_workflow, branch)
        get_current_context().exit(ExitCode.GENERAL_ERROR)
    gate_on_ci(ci_workflow, event=GhRunEvent.WORKFLOW_DISPATCH, head_sha=head_sha, label="CI", skip_ids=known)


def run_ship(message: tuple[str, ...], ci_workflow: str, release_workflow: str, *, run_ci: bool) -> None:
    """Execute push, the optional CI run, test-all when needed, release, and the workflow wait.

    Args:
        message: The commit message words for ``push``.
        ci_workflow: The CI workflow name, dispatched only when *run_ci*.
        release_workflow: The release workflow name to wait for after the tag.
        run_ci: Dispatch the CI workflow and wait for it before releasing.

    Raises:
        click.exceptions.Exit: On any step failure.
    """
    # Deferred: pull in the push/release command implementations only when
    # `bmk ship` actually runs, not on command registration.
    from .push_cmd import run_push  # noqa: PLC0415
    from .release_cmd import run_release  # noqa: PLC0415
    from .testall_cmd import run_test_all  # noqa: PLC0415

    on_github = releases_to_github(Path.cwd())
    if run_ci and not on_github:
        logger.error("--ci dispatches a GitHub workflow, and the release remote is not on GitHub; nothing was pushed.")
        get_current_context().exit(ExitCode.GENERAL_ERROR)
    has_gh = shutil.which("gh") is not None
    if run_ci and not has_gh:
        logger.error("--ci needs the gh CLI to dispatch and watch the CI run; nothing was pushed.")
        get_current_context().exit(ExitCode.GENERAL_ERROR)

    problem = release_problem(Path.cwd(), configured_gitea())
    if problem is not None:
        logger.error("%s; nothing was pushed.", problem)
        get_current_context().exit(ExitCode.GENERAL_ERROR)

    run_push(message)
    head_sha = git_head()
    if run_ci:
        _dispatch_and_gate_ci(ci_workflow, head_sha)
    untested = untested_content(Path.cwd())
    if untested is not None:
        # release refuses content no test-all run passed on (make test checks the newest Python
        # only); run it here so ship stays one command. It exits on failure, before the tag.
        logger.info("Running test-all before the release: %s", untested)
        run_test_all()
    run_release(())
    if not on_github:
        logger.warning("The release remote is not on GitHub; no release workflow was watched. Check it on the server.")
        return
    if not workflow_runs_on_release(release_workflow, _WORKFLOWS_DIR):
        logger.info("No %s workflow starts on the release tag; nothing to wait for.", release_workflow)
        return
    if not has_gh:
        logger.warning("gh CLI not found; the %s workflow was not watched. Check it on GitHub.", release_workflow)
        return
    # The release tag points at the same commit; match the release workflow by sha.
    gate_on_ci(release_workflow, event=None, head_sha=head_sha, label="release")


_CI_HELP = "Dispatch the CI workflow on the pushed branch and wait for it to pass before releasing."


@click.command("ship", context_settings=CLICK_CONTEXT_SETTINGS)
@option("--ci", "run_ci", is_flag=True, default=False, help=_CI_HELP)
@option("--ci-workflow", default=_DEFAULT_CI_WORKFLOW, show_default=True, help="CI workflow name for --ci.")
@option(
    "--release-workflow",
    default=_DEFAULT_RELEASE_WORKFLOW,
    show_default=True,
    help="Release workflow to wait for, when it starts on the release tag.",
)
@argument("message", nargs=-1)
def cli_ship(message: tuple[str, ...], run_ci: bool, ci_workflow: str, release_workflow: str) -> None:
    """Push, release, and wait for the tag-triggered release workflow.

    Runs ``push`` (the local gate + commit + push), then ``test-all`` when no
    pass is recorded for the pushed content, then ``release`` (tag + release
    entry). The local gates are the release gate: GitHub CI is not waited for
    unless ``--ci`` asks for a dispatched run first. Afterwards ``ship`` waits for
    the release workflow when it starts on the tag (a PyPI publish) and skips the
    wait when it runs only by hand. The waits need the GitHub CLI (``gh``) and a
    remote on GitHub; for any other remote ``ship`` ends with the release.

    MESSAGE is the commit message (default: "chores").

    Example:
        bmk ship "fix reconnect bug"
        bmk ship --ci "release 1.2.3"
    """
    with lib_log_rich.runtime.bind(job_id="cli-ship"):
        logger.info("Running ship pipeline (push, %srelease, release workflow wait)", "CI run, " if run_ci else "")
        run_ship(message, ci_workflow, release_workflow, run_ci=run_ci)


@click.command("sh", context_settings=CLICK_CONTEXT_SETTINGS)
@option("--ci", "run_ci", is_flag=True, default=False, help=_CI_HELP)
@option("--ci-workflow", default=_DEFAULT_CI_WORKFLOW, show_default=True, help="CI workflow name for --ci.")
@option(
    "--release-workflow",
    default=_DEFAULT_RELEASE_WORKFLOW,
    show_default=True,
    help="Release workflow to wait for, when it starts on the release tag.",
)
@argument("message", nargs=-1)
def cli_sh(message: tuple[str, ...], run_ci: bool, ci_workflow: str, release_workflow: str) -> None:
    """Push, release, wait for the release workflow (short alias for 'ship').

    See ``bmk ship --help`` for full documentation.
    """
    with lib_log_rich.runtime.bind(job_id="cli-ship"):
        logger.info("Running ship pipeline (push, %srelease, release workflow wait)", "CI run, " if run_ci else "")
        run_ship(message, ci_workflow, release_workflow, run_ci=run_ci)


__all__ = [
    "GhRunEvent",
    "WorkflowRun",
    "cli_sh",
    "cli_ship",
    "dispatch_workflow",
    "find_run_id",
    "gate_on_ci",
    "git_branch",
    "git_head",
    "release_problem",
    "release_triggers_from_text",
    "releases_to_github",
    "run_ids",
    "run_ship",
    "watch_run",
    "workflow_runs_on_release",
]
