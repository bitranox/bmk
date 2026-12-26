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
import tarfile
from pathlib import Path

import pytest
from nuitka_e2e_project import ENTRY_POINT, GREETING, NAME, PACKAGE, planned_nuitka_args, write_hello_project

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


def _owner() -> str:
    if sys.platform == "win32":
        return ""
    return f"{os.getuid()}:{os.getgid()}"


@pytest.mark.parametrize(("target", "glibc"), [("linux-x86_64-manylinux", "2.28")])
def test_a_console_script_is_built_into_a_working_onefile_binary(tmp_path: Path, target: str, glibc: str) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    project = write_hello_project(tmp_path / "proj")
    request = LinuxBuildRequest(
        target=ExeTarget.parse(target),
        project_dir=project,
        out_dir=tmp_path / "out",
        name=NAME,
        entry_point=ENTRY_POINT,
        container=f"bmk-nuitka-it-{os.getpid()}",
        owner=_owner(),
        nuitka_args=planned_nuitka_args(project),
    )
    sink = CapturingSink()

    result = build_linux(request, NuitkaSettings(), run=docker_run, uv_binary=Path(uv).resolve(), sink=sink)

    assert result.ok, f"{result.problem}\n" + "\n".join(result.tail)
    assert result.glibc == glibc
    assert result.path is not None
    stat = result.path.stat()
    assert f"{stat.st_uid}:{stat.st_gid}" == _owner()
    ran = subprocess.run([str(result.path)], capture_output=True, text=True, check=False, timeout=60)
    assert (ran.returncode, ran.stdout.strip()) == (0, GREETING)


def test_a_console_script_is_built_into_a_folder_that_runs_after_unpacking(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    project = write_hello_project(tmp_path / "proj")
    request = LinuxBuildRequest(
        target=ExeTarget.parse("linux-x86_64-manylinux"),
        project_dir=project,
        out_dir=tmp_path / "out",
        name=PACKAGE,
        entry_point=ENTRY_POINT,
        container=f"bmk-nuitka-it-folder-{os.getpid()}",
        owner=_owner(),
        nuitka_args=planned_nuitka_args(project),
        folder="hello_exe-0.1.0",
    )

    result = build_linux(request, NuitkaSettings(), run=docker_run, uv_binary=Path(uv).resolve(), sink=CapturingSink())

    assert result.ok, f"{result.problem}\n" + "\n".join(result.tail)
    assert result.path is not None
    assert result.path == tmp_path / "out" / "hello_exe.tar.gz"
    stat = result.path.stat()
    assert f"{stat.st_uid}:{stat.st_gid}" == _owner()
    with tarfile.open(result.path) as archive:
        assert {name.split("/")[0] for name in archive.getnames()} == {"hello_exe-0.1.0"}
        archive.extractall(tmp_path / "unpacked", filter="data")
    program = tmp_path / "unpacked" / "hello_exe-0.1.0" / "hello_exe.bin"
    ran = subprocess.run([str(program)], capture_output=True, text=True, check=False, timeout=60)
    assert (ran.returncode, ran.stdout.strip()) == (0, GREETING)
