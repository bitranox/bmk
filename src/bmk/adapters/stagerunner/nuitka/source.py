"""The source tree a build compiles: the project's own files, copied into a clean directory.

A build must not see the project's virtualenvs, build output or anything git ignores: Nuitka
would follow imports into them, and copying them costs minutes. So the build gets a directory
holding exactly the files git counts as the project's (tracked plus untracked-not-ignored),
working-tree contents included, copied one file at a time.

Contents:
    * :func:`stage_source` - copy the project's files into an empty directory.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

from ..helpers._project_files import iter_project_files

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["stage_source"]


def stage_source(project_dir: Path, dest: Path) -> int:
    """Copy the project's own files into ``dest``, keeping their relative paths.

    Args:
        project_dir: Root directory of the project.
        dest: An empty or missing directory; created when missing.

    Returns:
        How many files were copied.

    Raises:
        FileExistsError: ``dest`` already holds something, which would mix into the build.
        OSError: A file could not be read or written, or git failed while listing the project.
    """
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        msg = f"{dest} is not empty; a build tree must hold only the project's files"
        raise FileExistsError(msg)
    count = 0
    for path in iter_project_files(project_dir):
        target = dest / path.relative_to(project_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        count += 1
    return count
