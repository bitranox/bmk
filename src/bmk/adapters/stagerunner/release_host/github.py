"""The GitHub adapter: release entries through the ``gh`` CLI, which holds its own login.

``gh`` finds the repository from the current directory's remotes and prints its own errors, so a
create or an edit it refuses is not repeated here; only a failed upload is an error of the port.

Contents:
    * :func:`gh_available` - whether gh is on PATH.
    * :class:`GitHubHost` - the :class:`~.port.ReleaseHost` over gh.
"""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING

from .port import ReleaseHostError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

__all__ = ["GitHubHost", "gh_available"]


def gh_available() -> bool:
    """Check if the GitHub CLI (gh) is available."""
    return shutil.which("gh") is not None


def _gh(*args: str, capture: bool = False) -> int:
    return subprocess.run(["gh", *args], check=False, capture_output=capture, text=True).returncode  # noqa: S603, S607


class GitHubHost:
    """Release entries on github.com."""

    @property
    def label(self) -> str:
        """``GitHub``."""
        return "GitHub"

    def release_exists(self, tag: str) -> bool:
        """Check if a GitHub release exists for the given tag."""
        return _gh("release", "view", tag, capture=True) == 0

    def create_release(self, tag: str, *, title: str, notes: str) -> None:
        """Create a new GitHub release."""
        _gh("release", "create", tag, "-t", title, "-n", notes)

    def edit_release(self, tag: str, *, title: str, notes: str) -> None:
        """Edit an existing GitHub release."""
        _gh("release", "edit", tag, "-t", title, "-n", notes)

    def upload_files(self, tag: str, files: Sequence[Path]) -> None:
        """Upload files to the release, replacing same-named assets.

        Raises:
            ReleaseHostError: gh exited non-zero.
        """
        code = _gh("release", "upload", tag, *(str(f) for f in files), "--clobber")
        if code != 0:
            raise ReleaseHostError(f"gh exit {code}")
