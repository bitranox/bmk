"""A tiny console-script project the real executable builds compile, shared by the e2e tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from bmk.adapters.stagerunner.helpers._toml_config import load_pyproject_config
from bmk.adapters.stagerunner.nuitka.plan import BuildPaths, plan_build
from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["ENTRY_POINT", "GREETING", "NAME", "PACKAGE", "planned_nuitka_args", "write_hello_project"]

NAME = "hello-exe"
ENTRY_POINT = "hello_exe.cli:main"
# A program named like its package, the usual case, and the one where a folder build can fail: the
# package's data files then lie in a folder of the program's name.
PACKAGE = "hello_exe"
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
classifiers = ["Programming Language :: Python :: 3.15"]

[project.scripts]
{NAME} = "{ENTRY_POINT}"

# A uv cooldown that ends before bmk's Nuitka floor was published: the build must install
# Nuitka anyway, because bmk picks that version, not the project. An absolute date, so the
# fixture keeps testing this after the floor ages past any rolling window.
[tool.uv]
exclude-newer = "{_COOLDOWN_CUTOFF}"

# No nuitka-args: the binary reads its package data only through bmk's own default flag.
[tool.bmk.nuitka]
targets = ["linux-x86_64-manylinux", "windows-x86_64"]
"""

# The greeting is a package data file, as a bitranox CLI reads its defaultconfig.toml: the binary
# finds it only when bmk shipped the package's data files (its default --include-package-data).
# It is read before ``--version`` is answered, so the builders' own ``--version`` smoke test fails
# on a binary without it: the Windows test sees only that smoke test, never the plain run.
_CLI = f"""\
import sys
from pathlib import Path


def main() -> int:
    greeting = Path(__file__).with_name("greeting.txt").read_text(encoding="utf-8").strip()
    if sys.argv[1:] == ["--version"]:
        print("{NAME} 0.1.0")
        return 0
    print(greeting)
    return 0
"""


def write_hello_project(root: Path) -> Path:
    """Write the project into ``root`` (created) and return ``root``."""
    package = root / "src" / "hello_exe"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text(_CLI, encoding="utf-8")
    (package / "greeting.txt").write_text(f"{GREETING}\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
    return root


def planned_nuitka_args(root: Path) -> tuple[str, ...]:
    """The Nuitka arguments ``build-exe`` plans for the project at ``root``, bmk's defaults included."""
    config = load_pyproject_config(root / "pyproject.toml")
    paths = BuildPaths(docker=True, windows=True)
    plan = plan_build(config, requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=paths)
    return plan.executables[0].nuitka_args
