"""A real Windows executable build on the configured Windows host: compiled, smoke-tested, copied back.

Slow (Nuitka compiles the whole interpreter with MSVC) and it needs a Windows host reachable over
ssh with Visual Studio Build Tools installed, so it runs only on request (``make
testintegration``), never in CI. Two variables name what it uses:

* ``BMK_E2E_WINDOWS_CONFIG`` - a bmk config file holding the ``[windows]`` section. The suite
  points every configuration layer at ``tmp_path``, so the machine's own config is not read.
* ``BMK_E2E_SHARE_DIR`` - a directory below ``windows.local_share_root`` to stage the project in.

Either one unset skips the test; a named config whose section is refused fails it.
"""

from __future__ import annotations

import os
import shutil
import uuid
import zipfile
from pathlib import Path

import pytest
import rtoml
from nuitka_e2e_project import ENTRY_POINT, NAME, PACKAGE, planned_nuitka_args, write_hello_project

from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
from bmk.adapters.stagerunner.nuitka.source import stage_source
from bmk.adapters.stagerunner.nuitka.windows import WindowsBuildRequest, build_windows
from bmk.adapters.stagerunner.output import CapturingSink
from bmk.adapters.stagerunner.windows.gate import read_password
from bmk.adapters.stagerunner.windows.settings import WindowsSettings, parse_windows_config
from bmk.adapters.stagerunner.windows.ssh_runner import SshRemoteRunner
from bmk.domain.exe_target import ExeTarget

pytestmark = [pytest.mark.integration, pytest.mark.local_only]

_SHARE_DIR_ENV = "BMK_E2E_SHARE_DIR"
_CONFIG_ENV = "BMK_E2E_WINDOWS_CONFIG"


def _windows() -> WindowsSettings:
    raw = os.environ.get(_CONFIG_ENV, "")
    if not raw:
        pytest.skip(f"needs {_CONFIG_ENV}, a bmk config file with a [windows] section")
    section = rtoml.load(Path(raw)).get("windows", {})
    parsed = parse_windows_config(section)
    if parsed.settings is None:
        pytest.fail(f"{raw}: " + ("; ".join(parsed.problems) or "no [windows] section"))
    return parsed.settings


def _share_dir() -> Path:
    raw = os.environ.get(_SHARE_DIR_ENV, "")
    if not raw:
        pytest.skip(f"needs {_SHARE_DIR_ENV}, a directory below windows.local_share_root")
    return Path(raw)


def test_a_console_script_is_built_into_a_windows_executable_and_copied_back() -> None:
    windows = _windows()
    work = _share_dir() / f"work-{uuid.uuid4().hex[:12]}"
    try:
        project = write_hello_project(work / "proj")
        stage_source(project, work / "src")
        request = WindowsBuildRequest(
            target=ExeTarget.parse("windows-x86_64"),
            source_dir=work / "src",
            out_dir=work / "out",
            name=NAME,
            entry_point=ENTRY_POINT,
            run_id=work.name,
            nuitka_args=planned_nuitka_args(project),
        )

        result = build_windows(
            request,
            windows=windows,
            nuitka=NuitkaSettings(),
            runner=SshRemoteRunner(),
            password=read_password(windows.password_file),
            sink=CapturingSink(),
        )

        assert result.ok, f"{result.problem}\n" + "\n".join(result.tail)
        assert result.path == work / "out" / f"{NAME}.exe"
        assert (work / "out" / f"{NAME}.exe").read_bytes()[:2] == b"MZ"
        assert result.size > 1_000_000
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_a_console_script_is_built_into_a_folder_and_copied_back_as_one_zip() -> None:
    windows = _windows()
    work = _share_dir() / f"work-{uuid.uuid4().hex[:12]}"
    try:
        project = write_hello_project(work / "proj")
        stage_source(project, work / "src")
        request = WindowsBuildRequest(
            target=ExeTarget.parse("windows-x86_64"),
            source_dir=work / "src",
            out_dir=work / "out",
            name=PACKAGE,
            entry_point=ENTRY_POINT,
            run_id=work.name,
            nuitka_args=planned_nuitka_args(project),
            folder="hello_exe-0.1.0",
        )

        result = build_windows(
            request,
            windows=windows,
            nuitka=NuitkaSettings(),
            runner=SshRemoteRunner(),
            password=read_password(windows.password_file),
            sink=CapturingSink(),
        )

        assert result.ok, f"{result.problem}\n" + "\n".join(result.tail)
        assert result.path is not None
        assert result.path == work / "out" / "hello_exe.zip"
        with zipfile.ZipFile(result.path) as archive:
            names = archive.namelist()
            program = archive.read("hello_exe-0.1.0/hello_exe.exe")
        assert {name.split("/")[0] for name in names} == {"hello_exe-0.1.0"}
        assert program[:2] == b"MZ"
    finally:
        shutil.rmtree(work, ignore_errors=True)
