"""The project packed for a Windows machine that reads the share too slowly to test from it.

Over a VPN every file access on the share costs a round trip, and a Python test run makes many
thousands of them. For the machines in ``windows.copy_hosts`` bmk therefore sends the tree as ONE
archive: every file git tracks or would add, as it is on disk, uncommitted edits included, plus the
root ``.env`` integration tests read their settings from. The agent unpacks it on its own disk and
deletes it when the run ends.

Git's own directory is not sent: it can be hundreds of megabytes. A shallow clone of HEAD with this
checkout's index stands in for it, so tests that ask git about the project get answers; the history,
the tags and the remotes are not there. It is a real directory even when this checkout is a linked
worktree, whose ``.git`` file names a path the Windows machine does not have.

Contents:
    * :func:`pack_project` - write the archive.
"""

from __future__ import annotations

import os
import shutil
import tarfile
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from ..helpers._project_files import iter_project_files, run_git

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["pack_project"]

#: Sent although git may ignore them: the lock the sync installs from, and the tests' settings.
_ALWAYS = ("uv.lock", ".env")


def pack_project(project_dir: Path, archive: Path) -> None:
    """Write ``project_dir`` as a gzip tar to ``archive``, paths relative to the project.

    Files are added one at a time, so memory does not grow with the project. Modification times are
    kept: the machine's bytecode cache checks them.

    Raises:
        OSError: The archive cannot be written or a file cannot be read.
    """
    with (
        tempfile.TemporaryDirectory(prefix="bmk-windows-git-") as scratch,
        tarfile.open(archive, "w:gz", compresslevel=1, format=tarfile.PAX_FORMAT) as tar,
    ):
        for relative in _members(project_dir):
            tar.add(project_dir / relative, arcname=relative.as_posix(), recursive=False)
        git_dir = _shallow_git_dir(project_dir, Path(scratch))
        if git_dir is not None:
            tar.add(git_dir, arcname=".git")


def _members(project_dir: Path) -> Iterator[Path]:
    """The files to send, each once, files git ignores but the run needs included."""
    unlisted = {Path(name) for name in _ALWAYS}
    for path in iter_project_files(project_dir):
        relative = path.relative_to(project_dir)
        unlisted.discard(relative)
        yield relative
    yield from sorted(relative for relative in unlisted if (project_dir / relative).is_file())


def _shallow_git_dir(project_dir: Path, scratch: Path) -> Path | None:
    """A one-commit git directory of the checkout's HEAD, or None where there is none to copy."""
    top = _git(project_dir, "rev-parse", "--show-toplevel")
    if top is None or Path(top).resolve() != project_dir.resolve():
        return None
    clone = scratch / "clone"
    source = project_dir.resolve().as_uri()
    if _git(project_dir, "clone", "--quiet", "--depth=1", "--no-tags", "--no-checkout", source, str(clone)) is None:
        return None
    _git(clone, "remote", "remove", "origin")
    index = _git(project_dir, "rev-parse", "--path-format=absolute", "--git-path", "index")
    if index is not None and Path(index).is_file():
        shutil.copy2(index, clone / ".git" / "index")
    return clone / ".git"


def _git(cwd: Path, *arguments: str) -> str | None:
    """git's stdout without its line ending, or None when git is missing or refuses."""
    ended = run_git(list(arguments), cwd)
    if ended is None or ended.returncode != 0:
        return None
    return os.fsdecode(ended.stdout).rstrip("\n")
