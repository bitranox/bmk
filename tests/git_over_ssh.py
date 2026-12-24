"""An ssh remote that ends in a local bare repository, so a test can push to an invented server.

git runs the stand-in in place of ssh; it ignores the host and path it is given and answers from
the bare repository. The remote's URL therefore stays the one the release reads, which git's own
``url.<base>.insteadOf`` would replace.

Imported by bare module name: ``tests/`` has no ``__init__.py`` (see ``uv_stub.py``).
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

__all__ = ["bare_repository_behind_ssh"]


def bare_repository_behind_ssh(repository: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create the bare ``repository`` and make every ssh push of the test arrive in it."""
    subprocess.run(["git", "init", "-q", "--bare", str(repository)], capture_output=True, check=True)
    # git runs the command through its own sh, appending the host and the remote command.
    monkeypatch.setenv("GIT_SSH_COMMAND", f"f() {{ git receive-pack '{repository.as_posix()}'; }}; f")
    monkeypatch.setenv("GIT_SSH_VARIANT", "simple")
    return repository
