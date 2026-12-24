"""The port the release step publishes through, whatever server the project lives on.

Contents:
    * :class:`ReleaseHost` - find, create and edit a release entry, and attach files to it.
    * :class:`ReleaseHostError` - the server did not do it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

__all__ = ["ReleaseHost", "ReleaseHostError"]


class ReleaseHostError(Exception):
    """A release server refused, failed or could not be reached; the text says which, never a secret."""


class ReleaseHost(Protocol):
    """A server that keeps a release entry per tag, with files attached to it."""

    @property
    def label(self) -> str:
        """The server as a progress line names it, such as ``GitHub``."""
        ...

    def release_exists(self, tag: str) -> bool:
        """Whether a release entry for ``tag`` exists."""
        ...

    def create_release(self, tag: str, *, title: str, notes: str) -> None:
        """Create the release entry for a tag that is already pushed."""
        ...

    def edit_release(self, tag: str, *, title: str, notes: str) -> None:
        """Give the existing release entry this title and these notes."""
        ...

    def upload_files(self, tag: str, files: Sequence[Path]) -> None:
        """Attach ``files`` to the release entry, replacing attached files of the same name.

        Raises:
            ReleaseHostError: A file was not attached; the ones before it may be.
        """
        ...
