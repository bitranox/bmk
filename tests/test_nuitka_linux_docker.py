"""A real Linux executable build in docker: a tiny console-script project, compiled and run.

Slow (several minutes per target: Nuitka compiles the whole interpreter) and it needs docker,
network access to the images and PyPI, and a uv binary on PATH, so it runs only on request
(``make testintegration``), never in CI.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from bmk.adapters.stagerunner.nuitka.linux import LinuxBuildRequest, build_linux, docker_run
from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
from bmk.adapters.stagerunner.output import CapturingSink
from bmk.domain.exe_target import ExeTarget

pytestmark = [
    pytest.mark.integration,
    pytest.mark.local_only,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux targets are built from a Linux host"),
    pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker"),
    pytest.mark.skipif(shutil.which("uv") is None, reason="needs a uv binary to mount"),
]

_PYPROJECT = """\
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "hello-exe"
version = "0.1.0"
requires-python = ">=3.10"

[project.scripts]
hello-exe = "hello_exe.cli:main"
"""

_CLI = """\
import sys


def main() -> int:
    if sys.argv[1:] == ["--version"]:
        print("hello-exe 0.1.0")
        return 0
    print("hello from a compiled binary")
    return 0
"""


def _project(root: Path) -> Path:
    package = root / "src" / "hello_exe"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text(_CLI, encoding="utf-8")
    (root / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
    return root


def _owner() -> str:
    if sys.platform == "win32":
        return ""
    return f"{os.getuid()}:{os.getgid()}"


@pytest.mark.parametrize(("target", "glibc"), [("linux-x86_64-manylinux", "2.28")])
def test_a_console_script_is_built_into_a_working_onefile_binary(tmp_path: Path, target: str, glibc: str) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    request = LinuxBuildRequest(
        target=ExeTarget.parse(target),
        project_dir=_project(tmp_path / "proj"),
        out_dir=tmp_path / "out",
        name="hello-exe",
        entry_point="hello_exe.cli:main",
        container=f"bmk-nuitka-it-{os.getpid()}",
        owner=_owner(),
    )
    sink = CapturingSink()

    result = build_linux(request, NuitkaSettings(), run=docker_run, uv_binary=Path(uv).resolve(), sink=sink)

    assert result.ok, f"{result.problem}\n" + "\n".join(result.tail)
    assert result.glibc == glibc
    assert result.path is not None
    stat = result.path.stat()
    assert f"{stat.st_uid}:{stat.st_gid}" == _owner()
    ran = subprocess.run([str(result.path)], capture_output=True, text=True, check=False, timeout=60)
    assert (ran.returncode, ran.stdout.strip()) == (0, "hello from a compiled binary")
