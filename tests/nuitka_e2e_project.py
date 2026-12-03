"""A tiny console-script project the real executable builds compile, shared by the e2e tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["ENTRY_POINT", "GREETING", "NAME", "write_hello_project"]

NAME = "hello-exe"
ENTRY_POINT = "hello_exe.cli:main"
GREETING = "hello from a compiled binary"

# Before nuitka 4.4.1 (published 2026-12-01), bmk's default floor; hatchling, which builds this
# project, has releases long before it.
_COOLDOWN_CUTOFF = "2026-11-01T00:00:00Z"

_PYPROJECT = f"""\
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "{NAME}"
version = "0.1.0"
requires-python = ">=3.10"

[project.scripts]
{NAME} = "{ENTRY_POINT}"

# A uv cooldown that ends before bmk's Nuitka floor was published: the build must install
# Nuitka anyway, because bmk picks that version, not the project. An absolute date, so the
# fixture keeps testing this after the floor ages past any rolling window.
[tool.uv]
exclude-newer = "{_COOLDOWN_CUTOFF}"
"""

_CLI = f"""\
import sys


def main() -> int:
    if sys.argv[1:] == ["--version"]:
        print("{NAME} 0.1.0")
        return 0
    print("{GREETING}")
    return 0
"""


def write_hello_project(root: Path) -> Path:
    """Write the project into ``root`` (created) and return ``root``."""
    package = root / "src" / "hello_exe"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text(_CLI, encoding="utf-8")
    (root / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
    return root
