"""What one target's build produced, whichever operating system built it.

Contents:
    * :class:`BuildResult` - the binary and its facts, or why there is none.
    * :func:`measure` - a file's size and SHA-256, read in chunks.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["BuildResult", "measure"]

_HASH_CHUNK = 1 << 20


@dataclass(frozen=True, slots=True)
class BuildResult:
    """A finished build: the binary and its facts, or the reason there is none.

    Attributes:
        ok: The binary was built, passed its smoke test and is at :attr:`path`.
        path: The binary, when ``ok``.
        glibc: The glibc a Linux binary needs (``2.28``); empty for Windows.
        size: The binary's size in bytes, when ``ok``.
        sha256: The binary's SHA-256 in hex, when ``ok``.
        problem: Why the build failed, when not ``ok``.
        tail: The last lines of the build log, for a failure report.
    """

    ok: bool
    path: Path | None = None
    glibc: str = ""
    size: int = 0
    sha256: str = ""
    problem: str = ""
    tail: tuple[str, ...] = ()


def measure(path: Path) -> tuple[int, str]:
    """The file's size and SHA-256, read in chunks so a large binary never sits in memory.

    Example:
        >>> import tempfile
        >>> from pathlib import Path
        >>> with tempfile.TemporaryDirectory() as tmp:
        ...     file = Path(tmp) / "x"
        ...     _ = file.write_bytes(b"abc")
        ...     measure(file)[0]
        3
    """
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(_HASH_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()
