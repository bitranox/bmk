"""Tests for the ship command: the release sequence, the optional CI dispatch, and the gh lookups."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import click
import pytest
from fakes import fake_of

from bmk.adapters.cli.commands import ship_cmd
from bmk.adapters.cli.commands.ship_cmd import GhRunEvent, find_run_id
from bmk.adapters.cli.exit_codes import ExitCode
from bmk.adapters.stagerunner.release_host.choose import NoReleaseHost, goes_to_github
from bmk.adapters.stagerunner.release_host.github import GitHubHost
from bmk.adapters.stagerunner.release_host.settings import GiteaHosts

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_RUNS_JSON = (
    '[{"databaseId": 123, "workflowName": "CI", "event": "push", "headSha": "abc"},'
    ' {"databaseId": 456, "workflowName": "Release", "event": "release", "headSha": "def"}]'
)


def _fake_gh(stdout: str, returncode: int = 0) -> Callable[..., subprocess.CompletedProcess[str]]:
    def _run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")

    return _run


def _found(run_id: str | None) -> Callable[..., str | None]:
    """A find_run_id stand-in that always answers ``run_id``."""

    def _find(*_args: object, **_kwargs: object) -> str | None:
        return run_id

    return _find


def _watched(succeeded: bool) -> Callable[[str], bool]:
    """A watch_run stand-in whose watched run ends with ``succeeded``."""

    def _watch(_run_id: str) -> bool:
        return succeeded

    return _watch


def _which(found: str | None) -> Callable[[str], str | None]:
    """A shutil.which stand-in that answers ``found`` for every name."""

    def _lookup(_name: str) -> str | None:
        return found

    return _lookup


def _record(order: list[str], label: str) -> Callable[[object], None]:
    """A one-argument stand-in that appends ``label`` to ``order`` when called."""

    def _call(_arg: object) -> None:
        order.append(label)

    return _call


def _no_sleep(_seconds: float) -> None:
    return None


@pytest.mark.os_agnostic
def test_find_run_id_matches_workflow_event_and_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh(_RUNS_JSON))
    assert find_run_id("CI", event=GhRunEvent.PUSH, head_sha="abc") == "123"


@pytest.mark.os_agnostic
def test_find_run_id_filters_by_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh(_RUNS_JSON))
    assert find_run_id("Release", event=GhRunEvent.RELEASE, head_sha="def") == "456"


@pytest.mark.os_agnostic
def test_find_run_id_none_on_sha_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh(_RUNS_JSON))
    assert find_run_id("CI", event=GhRunEvent.PUSH, head_sha="different") is None


@pytest.mark.os_agnostic
def test_find_run_id_ignores_sha_and_event_filters_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh(_RUNS_JSON))
    assert find_run_id("CI", event=None, head_sha="") == "123"


@pytest.mark.os_agnostic
def test_find_run_id_none_when_gh_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh("", returncode=1))
    assert find_run_id("CI", event=None, head_sha="") is None


@pytest.mark.os_agnostic
def test_find_run_id_none_on_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh("not json at all"))
    assert find_run_id("CI", event=None, head_sha="") is None


@pytest.mark.os_agnostic
def test_find_run_id_skips_malformed_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run missing required fields fails validation and is skipped, not fatal."""
    mixed = (
        '[{"workflowName": "CI", "event": "push"},'  # no databaseId/headSha -> skipped
        ' {"databaseId": 99, "workflowName": "CI", "event": "push", "headSha": "abc"}]'
    )
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh(mixed))
    assert find_run_id("CI", event=GhRunEvent.PUSH, head_sha="abc") == "99"


# gh reports every trigger event, not only the two ship gates on.
_RUNS_WITH_OTHER_EVENTS_JSON = (
    '[{"databaseId": 301, "workflowName": "CI", "event": "pull_request", "headSha": "abc",'
    ' "status": "completed", "conclusion": "success"},'
    ' {"databaseId": 302, "workflowName": "CI", "event": "workflow_dispatch", "headSha": "abc",'
    ' "status": "in_progress", "conclusion": ""},'
    ' {"databaseId": 303, "workflowName": "CI", "event": "push", "headSha": "abc",'
    ' "status": "queued", "conclusion": ""}]'
)


@pytest.mark.os_agnostic
def test_workflow_run_parses_an_event_outside_the_gated_set() -> None:
    run = ship_cmd.WorkflowRun.model_validate(
        {"databaseId": 1, "workflowName": "CI", "event": "schedule", "headSha": "abc", "status": "queued"}
    )
    assert run.event == "schedule"
    assert type(run.event) is str


@pytest.mark.os_agnostic
def test_find_run_id_skips_runs_of_other_events(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs triggered by pull_request / workflow_dispatch parse, but never match a push gate."""
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh(_RUNS_WITH_OTHER_EVENTS_JSON))
    assert find_run_id("CI", event=GhRunEvent.PUSH, head_sha="abc") == "303"


@pytest.mark.os_agnostic
def test_find_run_id_none_when_only_other_events_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    only_others = _RUNS_WITH_OTHER_EVENTS_JSON.replace('"event": "push"', '"event": "schedule"')
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh(only_others))
    assert find_run_id("CI", event=GhRunEvent.PUSH, head_sha="abc") is None
    assert find_run_id("CI", event=GhRunEvent.RELEASE, head_sha="abc") is None


@pytest.mark.os_agnostic
def test_find_run_id_with_no_event_filter_takes_any_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh(_RUNS_WITH_OTHER_EVENTS_JSON))
    assert find_run_id("CI", event=None, head_sha="abc") == "301"


@pytest.mark.os_agnostic
def test_gh_run_event_values_are_the_strings_gh_reports() -> None:
    assert [event.value for event in GhRunEvent] == ["push", "release", "workflow_dispatch"]
    assert all(type(event.value) is str for event in GhRunEvent)


# ---------------------------------------------------------------------------
# watch_run / git_head
# ---------------------------------------------------------------------------


@pytest.mark.os_agnostic
def test_watch_run_true_on_zero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh("", returncode=0))
    assert ship_cmd.watch_run("1") is True


@pytest.mark.os_agnostic
def test_watch_run_false_on_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh("", returncode=1))
    assert ship_cmd.watch_run("1") is False


@pytest.mark.os_agnostic
def test_git_head_returns_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh("abc123\n", returncode=0))
    assert ship_cmd.git_head() == "abc123"


@pytest.mark.os_agnostic
def test_git_head_empty_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh("nope", returncode=128))
    assert ship_cmd.git_head() == ""


# ---------------------------------------------------------------------------
# gate_on_ci
# ---------------------------------------------------------------------------


@pytest.mark.os_agnostic
def test_gate_on_ci_raises_when_watched_run_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd, "find_run_id", _found("77"))
    monkeypatch.setattr(ship_cmd, "watch_run", _watched(False))
    with click.Context(ship_cmd.cli_ship).scope(), pytest.raises(click.exceptions.Exit) as exited:
        ship_cmd.gate_on_ci("CI", event=GhRunEvent.PUSH, head_sha="abc", label="CI")
    assert exited.value.exit_code == ExitCode.GENERAL_ERROR


@pytest.mark.os_agnostic
def test_gate_on_ci_raises_when_no_run_appears_before_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The find-run loop times out to GENERAL_ERROR; monotonic is stubbed so no real wait happens."""
    monkeypatch.setattr(ship_cmd, "find_run_id", _found(None))
    monkeypatch.setattr(ship_cmd.time, "sleep", _no_sleep)
    clock = iter([0.0, 10_000.0])  # deadline set from 0, next read is already past it
    monkeypatch.setattr(ship_cmd.time, "monotonic", lambda: next(clock))
    with click.Context(ship_cmd.cli_ship).scope(), pytest.raises(click.exceptions.Exit) as exited:
        ship_cmd.gate_on_ci("CI", event=GhRunEvent.PUSH, head_sha="abc", label="CI")
    assert exited.value.exit_code == ExitCode.GENERAL_ERROR


@pytest.mark.os_agnostic
def test_gate_on_ci_passes_when_run_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd, "find_run_id", _found("5"))
    monkeypatch.setattr(ship_cmd, "watch_run", _watched(True))
    ship_cmd.gate_on_ci("CI", event=GhRunEvent.PUSH, head_sha="abc", label="CI")  # must not raise


# ---------------------------------------------------------------------------
# run_ship orchestration
# ---------------------------------------------------------------------------


def _gate_recorder(order: list[str]) -> Callable[..., None]:
    """A gate_on_ci stand-in that records ``gate:<label>:<event>``."""

    def _gate(_workflow: str, *, label: str, event: GhRunEvent | None, **_kwargs: object) -> None:
        order.append(f"gate:{label}:{event.value if event else 'any'}")

    return _gate


def _wire_ship(
    monkeypatch: pytest.MonkeyPatch,
    order: list[str],
    *,
    gh: str | None,
    release_runs: bool,
    untested: str | None = None,
    on_github: bool = True,
) -> None:
    """Replace every outside effect of run_ship with a recorder appending to ``order``.

    ``untested`` is what the release gate's check answers for the pushed content: None means a
    ``test-all`` pass is already recorded, so ship goes straight to the release.
    """
    server = GitHubHost() if on_github else NoReleaseHost(line="", refusal="")
    monkeypatch.setattr(ship_cmd, "release_server", fake_of(ship_cmd.release_server).returning(server))
    monkeypatch.setattr(ship_cmd.shutil, "which", _which(gh))
    monkeypatch.setattr("bmk.adapters.cli.commands.push_cmd.run_push", _record(order, "push"))

    def _test_all(*, human: bool = False) -> None:
        _ = human
        order.append("test-all")

    monkeypatch.setattr("bmk.adapters.cli.commands.testall_cmd.run_test_all", _test_all)

    def _untested(_project_dir: Path) -> str | None:
        return untested

    monkeypatch.setattr(ship_cmd, "untested_content", _untested)
    monkeypatch.setattr("bmk.adapters.cli.commands.release_cmd.run_release", _record(order, "release"))
    monkeypatch.setattr(ship_cmd, "git_head", lambda: "abc")
    monkeypatch.setattr(ship_cmd, "git_branch", lambda: "main")
    monkeypatch.setattr(ship_cmd, "gate_on_ci", _gate_recorder(order))

    def _runs_on_release(_name: str, _workflows_dir: Path) -> bool:
        return release_runs

    def _run_ids(_workflow: str) -> frozenset[str]:
        return frozenset({"old"})

    monkeypatch.setattr(ship_cmd, "workflow_runs_on_release", _runs_on_release)
    monkeypatch.setattr(ship_cmd, "run_ids", _run_ids)

    def _dispatch(workflow: str, *, ref: str) -> bool:
        order.append(f"dispatch:{workflow}@{ref}")
        return True

    monkeypatch.setattr(ship_cmd, "dispatch_workflow", _dispatch)


@pytest.mark.os_agnostic
def test_run_ship_waits_for_no_ci_run_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The local gate gates the release: push, release, then only the tag-triggered publish."""
    order: list[str] = []
    _wire_ship(monkeypatch, order, gh="/usr/bin/gh", release_runs=True)
    ship_cmd.run_ship((), "CI", "Release", run_ci=False)
    assert order == ["push", "release", "gate:release:any"]


@pytest.mark.os_agnostic
def test_run_ship_runs_test_all_before_the_release_when_the_pushed_content_has_no_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``release`` refuses content no test-all run passed; ship runs it rather than fail at the tag."""
    order: list[str] = []
    _wire_ship(monkeypatch, order, gh="/usr/bin/gh", release_runs=True, untested="no pass")
    ship_cmd.run_ship((), "CI", "Release", run_ci=False)
    assert order == ["push", "test-all", "release", "gate:release:any"]


@pytest.mark.os_agnostic
def test_run_ship_with_ci_runs_test_all_after_the_ci_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    _wire_ship(monkeypatch, order, gh="/usr/bin/gh", release_runs=False, untested="no pass")
    ship_cmd.run_ship(("msg",), "CI", "Release", run_ci=True)
    assert order == ["push", "dispatch:CI@main", "gate:CI:workflow_dispatch", "test-all", "release"]


@pytest.mark.os_agnostic
def test_run_ship_skips_the_release_wait_when_no_workflow_runs_on_the_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dispatch-only Release workflow never starts on the tag, so waiting for it would time out."""
    order: list[str] = []
    _wire_ship(monkeypatch, order, gh="/usr/bin/gh", release_runs=False)
    ship_cmd.run_ship((), "CI", "Release", run_ci=False)
    assert order == ["push", "release"]


@pytest.mark.os_agnostic
def test_run_ship_with_ci_dispatches_and_gates_before_the_release(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    _wire_ship(monkeypatch, order, gh="/usr/bin/gh", release_runs=True)
    ship_cmd.run_ship(("msg",), "CI", "Release", run_ci=True)
    assert order == ["push", "dispatch:CI@main", "gate:CI:workflow_dispatch", "release", "gate:release:any"]


@pytest.mark.os_agnostic
def test_run_ship_with_ci_ignores_runs_that_existed_before_the_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    _wire_ship(monkeypatch, [], gh="/usr/bin/gh", release_runs=False)

    def _gate(_workflow: str, **kwargs: object) -> None:
        seen.update(kwargs)

    monkeypatch.setattr(ship_cmd, "gate_on_ci", _gate)
    ship_cmd.run_ship((), "CI", "Release", run_ci=True)
    assert seen["skip_ids"] == frozenset({"old"})


@pytest.mark.os_agnostic
def test_run_ship_without_gh_pushes_and_releases_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Release needs no gh, so ship still releases; only the workflow wait is skipped."""
    order: list[str] = []
    _wire_ship(monkeypatch, order, gh=None, release_runs=True)
    ship_cmd.run_ship(("msg",), "CI", "Release", run_ci=False)
    assert order == ["push", "release"]


@pytest.mark.os_agnostic
def test_run_ship_with_ci_but_no_gh_refuses_before_pushing(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    _wire_ship(monkeypatch, order, gh=None, release_runs=True)
    with click.Context(ship_cmd.cli_ship).scope(), pytest.raises(click.exceptions.Exit) as exited:
        ship_cmd.run_ship((), "CI", "Release", run_ci=True)
    assert exited.value.exit_code == ExitCode.GENERAL_ERROR
    assert order == []


@pytest.mark.os_agnostic
@pytest.mark.parametrize("gh", ["/usr/bin/gh", None])
def test_run_ship_off_github_ends_with_the_release_and_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, gh: str | None
) -> None:
    order: list[str] = []
    _wire_ship(monkeypatch, order, gh=gh, release_runs=True, on_github=False)
    ship_cmd.run_ship(("msg",), "CI", "Release", run_ci=False)
    assert order == ["push", "release"]
    assert [r.getMessage() for r in caplog.records if "not on GitHub" in r.getMessage()] == [
        "The release remote is not on GitHub; no release workflow was watched. Check it on the server."
    ]


@pytest.mark.os_agnostic
def test_run_ship_with_ci_off_github_refuses_before_pushing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    order: list[str] = []
    _wire_ship(monkeypatch, order, gh="/usr/bin/gh", release_runs=True, on_github=False)
    with click.Context(ship_cmd.cli_ship).scope(), pytest.raises(click.exceptions.Exit) as exited:
        ship_cmd.run_ship((), "CI", "Release", run_ci=True)
    assert exited.value.exit_code == ExitCode.GENERAL_ERROR
    assert order == []
    assert "not on GitHub; nothing was pushed" in caplog.text


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("origin", "upstream", "pyproject", "expected"),
    [
        ("git@github.com:acme/tool.git", None, "", True),
        ("https://git.example.com/acme/tool.git", None, "", False),
        (
            "git@github.com:acme/tool.git",
            "https://git.example.com/a/t",
            '[tool.git]\ndefault-remote = "upstream"\n',
            False,
        ),
        ("https://git.example.com/a/t", "git@github.com:a/t", '[tool.git]\ndefault-remote = "upstream"\n', True),
    ],
)
def test_ship_judges_the_remote_the_release_pushes_to(
    tmp_path: Path,
    git_project: Callable[..., None],
    origin: str,
    upstream: str | None,
    pyproject: str,
    expected: bool,
) -> None:
    (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    git_project("remote", "add", "origin", origin)
    if upstream is not None:
        git_project("remote", "add", "upstream", upstream)

    assert goes_to_github(ship_cmd.release_server(tmp_path, GiteaHosts())) is expected


@pytest.mark.os_agnostic
def test_run_ship_stops_when_the_dispatch_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    _wire_ship(monkeypatch, order, gh="/usr/bin/gh", release_runs=True)

    def _refused(_workflow: str, *, ref: str) -> bool:
        del ref
        return False

    monkeypatch.setattr(ship_cmd, "dispatch_workflow", _refused)
    with click.Context(ship_cmd.cli_ship).scope(), pytest.raises(click.exceptions.Exit) as exited:
        ship_cmd.run_ship((), "CI", "Release", run_ci=True)
    assert exited.value.exit_code == ExitCode.GENERAL_ERROR
    assert order == ["push"]


# ---------------------------------------------------------------------------
# workflow_runs_on_release: does the named workflow start on the release tag?
# ---------------------------------------------------------------------------


def _workflow(tmp_path: Path, filename: str, text: str) -> Path:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / filename).write_text(text, encoding="utf-8")
    return workflows


@pytest.mark.os_agnostic
def test_tag_push_trigger_counts(tmp_path: Path) -> None:
    text = "name: Release\non:\n  push:\n    tags: ['v*']\n  workflow_dispatch:\n"
    assert ship_cmd.workflow_runs_on_release("Release", _workflow(tmp_path, "rel.yml", text)) is True


@pytest.mark.os_agnostic
def test_release_event_trigger_counts(tmp_path: Path) -> None:
    text = "name: Release\non:\n  release:\n    types: [published]\n"
    assert ship_cmd.workflow_runs_on_release("Release", _workflow(tmp_path, "rel.yaml", text)) is True


@pytest.mark.os_agnostic
def test_list_and_string_trigger_forms_count(tmp_path: Path) -> None:
    workflows = _workflow(tmp_path, "a.yml", "name: A\non: [release, workflow_dispatch]\n")
    _workflow(tmp_path, "b.yml", "name: B\non: release\n")
    assert ship_cmd.workflow_runs_on_release("A", workflows) is True
    assert ship_cmd.workflow_runs_on_release("B", workflows) is True


@pytest.mark.os_agnostic
def test_dispatch_only_workflow_does_not_count(tmp_path: Path) -> None:
    text = "name: Release\non:\n  workflow_dispatch: {}\n"
    assert ship_cmd.workflow_runs_on_release("Release", _workflow(tmp_path, "rel.yml", text)) is False


@pytest.mark.os_agnostic
def test_branch_push_without_tags_does_not_count(tmp_path: Path) -> None:
    text = "name: Release\non:\n  push:\n    branches: [main]\n"
    assert ship_cmd.workflow_runs_on_release("Release", _workflow(tmp_path, "rel.yml", text)) is False


@pytest.mark.os_agnostic
def test_only_the_named_workflow_is_read(tmp_path: Path) -> None:
    workflows = _workflow(tmp_path, "ci.yml", "name: CI\non:\n  push:\n    tags: ['v*']\n")
    _workflow(tmp_path, "rel.yml", "name: Release\non:\n  workflow_dispatch:\n")
    assert ship_cmd.workflow_runs_on_release("Release", workflows) is False


@pytest.mark.os_agnostic
def test_missing_dir_and_broken_yaml_do_not_count(tmp_path: Path) -> None:
    assert ship_cmd.workflow_runs_on_release("Release", tmp_path / "absent") is False
    workflows = _workflow(tmp_path, "bad.yml", "name: Release\non: [unclosed\n")
    assert ship_cmd.workflow_runs_on_release("Release", workflows) is False


@pytest.mark.os_agnostic
def test_the_shipped_public_and_private_release_templates() -> None:
    """The two real template shapes: tag-triggered public publish, dispatch-only private build."""
    public = "name: Release\non:\n  push:\n    tags:\n      - 'v*'\n  workflow_dispatch:\n"
    private = "name: Release\n\non:\n  workflow_dispatch: {}\n\njobs:\n  b:\n    runs-on: x\n"
    assert ship_cmd.release_triggers_from_text(public) is True
    assert ship_cmd.release_triggers_from_text(private) is False


# ---------------------------------------------------------------------------
# dispatch_workflow / run_ids / git_branch / find_run_id skip_ids
# ---------------------------------------------------------------------------


@pytest.mark.os_agnostic
def test_dispatch_workflow_runs_gh_workflow_run_on_the_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ship_cmd.subprocess, "run", _run)
    assert ship_cmd.dispatch_workflow("CI", ref="main") is True
    assert calls == [["gh", "workflow", "run", "CI", "--ref", "main"]]


@pytest.mark.os_agnostic
def test_dispatch_workflow_false_on_gh_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh("", returncode=1))
    assert ship_cmd.dispatch_workflow("CI", ref="main") is False


@pytest.mark.os_agnostic
def test_run_ids_lists_the_workflow_s_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh(_RUNS_JSON))
    assert ship_cmd.run_ids("CI") == frozenset({"123"})


@pytest.mark.os_agnostic
def test_run_ids_empty_when_gh_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh("", returncode=1))
    assert ship_cmd.run_ids("CI") == frozenset()


@pytest.mark.os_agnostic
def test_git_branch_returns_the_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh("main\n"))
    assert ship_cmd.git_branch() == "main"


@pytest.mark.os_agnostic
def test_find_run_id_skips_listed_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ship_cmd.subprocess, "run", _fake_gh(_RUNS_WITH_OTHER_EVENTS_JSON))
    assert find_run_id("CI", event=None, head_sha="abc", skip_ids=frozenset({"301"})) == "302"


@pytest.mark.os_agnostic
def test_cli_ship_help_lists_workflow_options() -> None:
    from click.testing import CliRunner

    result = CliRunner().invoke(ship_cmd.cli_ship, ["--help"])
    assert result.exit_code == 0
    assert "--ci-workflow" in result.output
    assert "--release-workflow" in result.output
    assert "--ci" in result.output
