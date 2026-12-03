"""Which content passed ``test-all``, so ``release`` can refuse content that did not.

``make test`` gates on the newest declared Python only, and no CI runs on a push, so a defect that
shows only on the oldest supported Python reached a release (3.35.0 shipped a 3.13-only call on a
3.10 floor). ``release`` therefore requires a ``test-all`` pass - every declared Python - for the
content it tags, and ``ship`` runs ``test-all`` when none is recorded.

A pass is keyed by the commit's TREE hash, not the commit hash: ``make push`` makes a commit even
on a committed tree (an empty timestamp commit), which changes the commit hash but not the content
that was tested. A tree hash names exactly the files, so a pass recorded for it says that content
passed, whichever commit carries it.

A pass is recorded only when the work tree was clean (``git status --porcelain`` empty: no
tracked change and no untracked file outside ``.gitignore``) both before and after the run, at the
same tree. Otherwise the run tested something other than a commit, or the run itself changed the
tree (a ``uv.lock`` rewritten while the version venvs were provisioned), and its pass says nothing
about any commit.

The record lives in the repository's COMMON git dir, so a pass recorded in a linked worktree is
seen by a release run from the main checkout of the same repository, and nothing is ever written
into the work tree or committed. It keeps the newest ``MAX_RECORDED`` trees; two runs finishing at
the same moment can lose one of the two writes, which costs a re-run, never a wrong pass.
"""

from __future__ import annotations

import os
import subprocess  # nosec B404 - git argv lists, no shell
from pathlib import Path

__all__ = [
    "MAX_RECORDED",
    "bmk_state_dir",
    "clean_tree",
    "has_pass",
    "head_tree",
    "record_pass",
    "record_path",
    "untested_content",
]

#: How many passing trees are kept; older ones are dropped, so the file stays a few KiB.
MAX_RECORDED = 64

_RECORD_NAME = "test-all-passes"


def _git(project_dir: Path, *args: str) -> str | None:
    """Run git in *project_dir*; its stdout without the trailing newline, or None on failure."""
    try:
        done = subprocess.run(  # nosec B603 B607 - fixed git argv
            ["git", "-C", str(project_dir), *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return None
    if done.returncode != 0:
        return None
    return done.stdout.rstrip("\n")


def head_tree(project_dir: Path) -> str | None:
    """The tree hash of HEAD, or None outside a git repository or before the first commit."""
    tree = _git(project_dir, "rev-parse", "--verify", "-q", "HEAD^{tree}")
    return tree or None


def clean_tree(project_dir: Path) -> str | None:
    """HEAD's tree hash when the work tree holds exactly that tree, else None.

    Clean means ``git status --porcelain`` prints nothing: no staged or unstaged change to a
    tracked file and no untracked file that ``.gitignore`` does not cover, since an untracked
    test or module takes part in a run but is not in the commit.
    """
    status = _git(project_dir, "status", "--porcelain", "--untracked-files=normal")
    if status is None or status != "":
        return None
    return head_tree(project_dir)


def bmk_state_dir(project_dir: Path) -> Path | None:
    """``<git common dir>/bmk``, where bmk keeps state beside a repository, or None outside git.

    Shared by every worktree of the repository and never part of a work tree or a commit.
    """
    common = _git(project_dir, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return None
    return Path(common) / "bmk"


def record_path(project_dir: Path) -> Path | None:
    """Where passes are recorded: ``<git common dir>/bmk/test-all-passes``, or None outside git."""
    state = bmk_state_dir(project_dir)
    return None if state is None else state / _RECORD_NAME


def _recorded(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [line.strip() for line in text.splitlines() if line.strip()]


def has_pass(project_dir: Path, tree: str) -> bool:
    """True when a ``test-all`` pass is recorded for *tree* in this repository."""
    path = record_path(project_dir)
    if path is None:
        return False
    return tree in _recorded(path)


def record_pass(project_dir: Path, tree: str) -> Path | None:
    """Record that *tree* passed ``test-all``; return the record file, or None outside git.

    The newest pass goes last and an earlier entry for the same tree is dropped, so the file
    holds each tree once. Written to a temporary file and moved into place, so a reader never
    sees a half-written record.
    """
    path = record_path(project_dir)
    if path is None:
        return None
    kept = [entry for entry in _recorded(path) if entry != tree]
    kept.append(tree)
    kept = kept[-MAX_RECORDED:]
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text("".join(f"{entry}\n" for entry in kept), encoding="utf-8")
    temporary.replace(path)
    return path


def untested_content(project_dir: Path) -> str | None:
    """Why HEAD's content may not be released yet, or None when ``test-all`` passed on it.

    ``release`` refuses with this text, and ``ship`` runs ``test-all`` when it is not None. The
    pass is looked up by HEAD's TREE hash, so the commit ``make push`` adds on a committed tree
    does not void it.

    Args:
        project_dir: Any directory of the repository whose HEAD is to be released.

    Returns:
        None when a pass is recorded for HEAD's tree, else one sentence naming what to run.
    """
    tree = head_tree(project_dir)
    if tree is None:
        return "no commit to release: HEAD does not resolve"
    if has_pass(project_dir, tree):
        return None
    return (
        f"no `make test-all` pass is recorded for this commit's content (tree {tree[:12]}): `make test` "
        "checks only the newest declared Python. Run `make test-all` on this commit, then `make release` "
        "again (`make ship` runs it for you)."
    )
