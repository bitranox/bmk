"""``release`` requires a ``test-all`` pass for the content it tags; ``test-all`` records one.

Real git repositories in ``tmp_path`` throughout: the record lives in git's common dir and is keyed
by a tree hash, so a fake git would assert the very thing under test.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.helpers import _release
from bmk.adapters.stagerunner.helpers import _testall_record as record
from bmk.adapters.stagerunner.helpers._matrix import CellResult, CellStatus, main

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _pyproject(project: Path, minors: list[str]) -> None:
    classifiers = ",".join(f'"Programming Language :: Python :: {m}"' for m in minors)
    (project / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "1.0.0"\nclassifiers = [{classifiers}]\n',
        encoding="utf-8",
    )


def _commit_all(run_git: Callable[..., None], message: str = "c") -> None:
    run_git("add", "-A")
    run_git("commit", "-q", "--allow-empty", "-m", message)


@pytest.fixture
def committed(tmp_path: Path, git_project: Callable[..., None]) -> Callable[..., None]:
    """``tmp_path`` as a repository with one commit holding a pyproject and a .gitignore."""
    _pyproject(tmp_path, ["3.10", "3.14"])
    (tmp_path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    _commit_all(git_project)
    return git_project


class _Cells:
    """Stands in at ``main``'s ``run_cell`` seam; ``during`` runs inside the first cell."""

    def __init__(self, status: CellStatus = CellStatus.PASSED, during: Callable[[], None] | None = None) -> None:
        self.status = status
        self.during = during

    def __call__(self, _project_dir: Path, minor: str, *, quiet: bool = True, pytest_workers: str = "1") -> CellResult:
        _ = (quiet, pytest_workers)
        if self.during is not None:
            self.during()
            self.during = None
        return CellResult(minor, f"{minor}.0", self.status)


def _no_prepare(_project_dir: Path, _minors: list[str], *, quiet: bool = True) -> None:
    _ = quiet


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


@pytest.mark.os_agnostic
def test_outside_git_nothing_is_clean_recorded_or_passed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert record.clean_tree(tmp_path) is None
    assert record.record_pass(tmp_path, "0" * 40) is None
    assert record.has_pass(tmp_path, "0" * 40) is False


@pytest.mark.os_agnostic
def test_a_repository_without_a_commit_has_no_tree(tmp_path: Path, git_project: Callable[..., None]) -> None:
    _ = git_project
    assert record.head_tree(tmp_path) is None
    assert record.clean_tree(tmp_path) is None


@pytest.mark.os_agnostic
def test_a_clean_tree_is_heads_tree_and_a_recorded_pass_is_found(
    tmp_path: Path, committed: Callable[..., None]
) -> None:
    _ = committed
    tree = record.clean_tree(tmp_path)
    assert tree is not None and tree == record.head_tree(tmp_path)
    assert record.has_pass(tmp_path, tree) is False
    record.record_pass(tmp_path, tree)
    assert record.has_pass(tmp_path, tree) is True


@pytest.mark.os_agnostic
def test_recording_writes_nothing_into_the_work_tree(tmp_path: Path, committed: Callable[..., None]) -> None:
    _ = committed
    tree = record.clean_tree(tmp_path)
    assert tree is not None
    path = record.record_pass(tmp_path, tree)
    assert path is not None and (tmp_path / ".git") in path.parents
    assert record.clean_tree(tmp_path) == tree


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("change", "clean"),
    [
        pytest.param(lambda p: (p / "pyproject.toml").write_text("changed\n", encoding="utf-8"), False, id="tracked-edit"),
        pytest.param(lambda p: (p / "new_test.py").write_text("x = 1\n", encoding="utf-8"), False, id="untracked-file"),
        pytest.param(lambda p: (p / "ignored.txt").write_text("x\n", encoding="utf-8"), True, id="ignored-file"),
    ],
)
def test_only_a_gitignored_file_leaves_the_tree_clean(
    tmp_path: Path, committed: Callable[..., None], change: Callable[[Path], object], clean: bool
) -> None:
    _ = committed
    change(tmp_path)
    assert (record.clean_tree(tmp_path) is not None) is clean


@pytest.mark.os_agnostic
def test_an_empty_commit_keeps_the_pass_and_a_content_commit_loses_it(
    tmp_path: Path, committed: Callable[..., None]
) -> None:
    """``make push`` commits even on a committed tree; that commit must not void the pass."""
    tree = record.clean_tree(tmp_path)
    assert tree is not None
    record.record_pass(tmp_path, tree)

    committed("commit", "-q", "--allow-empty", "-m", "timestamp")
    head = record.head_tree(tmp_path)
    assert head is not None and record.has_pass(tmp_path, head) is True

    (tmp_path / "module.py").write_text("x = 2\n", encoding="utf-8")
    _commit_all(committed, "content")
    head = record.head_tree(tmp_path)
    assert head is not None and record.has_pass(tmp_path, head) is False


@pytest.mark.os_agnostic
def test_a_pass_recorded_in_a_linked_worktree_is_seen_from_the_main_checkout(
    tmp_path: Path, committed: Callable[..., None]
) -> None:
    linked = tmp_path.parent / f"{tmp_path.name}-linked"
    committed("worktree", "add", "-q", "--detach", str(linked))
    tree = record.clean_tree(linked)
    assert tree is not None

    record.record_pass(linked, tree)

    assert record.has_pass(tmp_path, tree) is True


@pytest.mark.os_agnostic
def test_the_record_keeps_the_newest_trees_once_each(tmp_path: Path, committed: Callable[..., None]) -> None:
    _ = committed
    trees = [f"{n:040x}" for n in range(record.MAX_RECORDED + 5)]
    for tree in trees:
        record.record_pass(tmp_path, tree)
    record.record_pass(tmp_path, trees[-3])

    path = record.record_path(tmp_path)
    assert path is not None
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == record.MAX_RECORDED
    assert lines[-1] == trees[-3] and lines.count(trees[-3]) == 1
    assert record.has_pass(tmp_path, trees[0]) is False
    assert record.has_pass(tmp_path, trees[-1]) is True


# ---------------------------------------------------------------------------
# test-all records its pass
# ---------------------------------------------------------------------------


@pytest.mark.os_agnostic
def test_a_passing_matrix_on_a_clean_tree_records_the_tree(tmp_path: Path, committed: Callable[..., None]) -> None:
    _ = committed
    tree = record.clean_tree(tmp_path)
    assert tree is not None

    assert main(project_dir=tmp_path, prepare_minors=_no_prepare, run_cell=_Cells()) == 0

    assert record.has_pass(tmp_path, tree) is True


@pytest.mark.os_agnostic
def test_a_failing_matrix_records_nothing(tmp_path: Path, committed: Callable[..., None]) -> None:
    _ = committed
    tree = record.clean_tree(tmp_path)
    assert tree is not None

    assert main(project_dir=tmp_path, prepare_minors=_no_prepare, run_cell=_Cells(CellStatus.FAIL)) == 1

    assert record.has_pass(tmp_path, tree) is False


@pytest.mark.os_agnostic
def test_a_pass_on_a_dirty_tree_records_nothing_and_says_why(
    tmp_path: Path, committed: Callable[..., None], capsys: pytest.CaptureFixture[str]
) -> None:
    _ = committed
    tree = record.head_tree(tmp_path)
    assert tree is not None
    (tmp_path / "new_test.py").write_text("x = 1\n", encoding="utf-8")

    assert main(project_dir=tmp_path, prepare_minors=_no_prepare, run_cell=_Cells()) == 0

    assert record.has_pass(tmp_path, tree) is False
    assert "not recorded" in capsys.readouterr().err


@pytest.mark.os_agnostic
def test_a_run_that_changes_the_tree_records_nothing(tmp_path: Path, committed: Callable[..., None]) -> None:
    """A uv.lock rewritten while the version venvs were provisioned: the pass is not the commit's."""
    _ = committed
    tree = record.clean_tree(tmp_path)
    assert tree is not None

    def rewrite() -> None:
        (tmp_path / "pyproject.toml").write_text("rewritten\n", encoding="utf-8")

    assert main(project_dir=tmp_path, prepare_minors=_no_prepare, run_cell=_Cells(during=rewrite)) == 0

    assert record.has_pass(tmp_path, tree) is False


# ---------------------------------------------------------------------------
# release refuses content without a pass
# ---------------------------------------------------------------------------


def _bare_remote(tmp_path: Path, run_git: Callable[..., None]) -> Path:
    remote = tmp_path.parent / f"{tmp_path.name}-remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], capture_output=True, check=True)
    run_git("remote", "add", "origin", str(remote))
    return remote


def _remote_tags(remote: Path) -> str:
    return subprocess.run(["git", "-C", str(remote), "tag"], capture_output=True, encoding="utf-8", check=True).stdout


@pytest.mark.os_agnostic
def test_release_refuses_content_without_a_test_all_pass_before_pushing_or_tagging(
    tmp_path: Path, committed: Callable[..., None], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote = _bare_remote(tmp_path, committed)
    monkeypatch.chdir(tmp_path)

    assert _release.release(project_dir=tmp_path, remote="origin") == 1

    assert "make test-all" in capsys.readouterr().err
    local_tags = subprocess.run(["git", "-C", str(tmp_path), "tag"], capture_output=True, encoding="utf-8", check=True)
    assert local_tags.stdout == "" and _remote_tags(remote) == ""


@pytest.mark.os_agnostic
def test_release_tags_and_pushes_content_that_passed_test_all(
    tmp_path: Path, committed: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _bare_remote(tmp_path, committed)
    monkeypatch.chdir(tmp_path)
    # gh would look for a GitHub repository this throwaway remote is not.
    monkeypatch.setattr(_release, "gh_available", lambda: False)
    tree = record.clean_tree(tmp_path)
    assert tree is not None
    record.record_pass(tmp_path, tree)

    assert _release.release(project_dir=tmp_path, remote="origin") == 0

    assert _remote_tags(remote).split() == ["v1.0.0"]
