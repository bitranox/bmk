"""A tiny console-script project the real executable builds compile, shared by the e2e tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["ENTRY_POINT", "GREETING", "NAME", "write_hello_project"]

NAME = "hello-exe"
ENTRY_POINT = "hello_exe.cli:main"
GREETING = "hello from a compiled binary"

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
