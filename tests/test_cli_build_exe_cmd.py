"""CLI build-exe command: the configuration reaches it, and every refusal ends with its own code.

Driven through the real ``main()`` entry point (or the root group, for ``--set``), so the exit codes
are the ones a user sees. Nothing here builds: each case is refused in the plan, or only lists the
targets. PATH is emptied first, so a regression that skips a refusal meets "no build path" at once
instead of starting a real docker build on a machine that has docker and uv.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
from lib_layered_config import Config

from bmk.adapters import cli as cli_mod
from bmk.adapters.cli.exit_codes import ExitCode
from bmk.adapters.cli.main import main
from bmk.composition import AppServices, build_testing

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from click.testing import CliRunner

_PYPROJECT = """\
[project]
name = "mytool"
version = "1.2.3"
classifiers = ["Programming Language :: Python :: {python}"]

[project.scripts]
mytool = "mytool.cli:main"
"""


def _services() -> Callable[[], AppServices]:
    config = Config({}, {})

    def get_config(**_kwargs: Any) -> Config:
        return config

    def build() -> AppServices:
        return dataclasses.replace(build_testing(), get_config=get_config)

    return build


def _project(root: Path, *, python: str = "3.15", version: str = "1.2.3") -> Path:
    root.mkdir()
    text = _PYPROJECT.format(python=python).replace('version = "1.2.3"', f'version = "{version}"')
    (root / "pyproject.toml").write_text(text, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(["git", "init", "-q"], cwd=root, env=env, check=True)
    return root


def _no_build_tools_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert (shutil.which("docker"), shutil.which("uv")) == (None, None)


def _run(project: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    _no_build_tools_on_path(project.parent, monkeypatch)
    monkeypatch.chdir(project)
    return main(["build-exe", *args], services_factory=_services())


@pytest.mark.os_agnostic
def test_a_project_without_the_build_python_cannot_build_and_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path / "proj", python="3.14")

    code = _run(project, monkeypatch, "--target", "linux-x86_64-manylinux")

    err = capsys.readouterr().err
    assert code == 2
    assert "Error: executables are compiled only on Python 3.15" in err
    assert "Traceback" not in err


@pytest.mark.os_agnostic
def test_a_target_this_machine_has_no_path_for_exits_2_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path / "proj")

    code = _run(project, monkeypatch, "--target", "windows-x86_64")

    assert code == 2
    assert "no build path on this machine for: windows-x86_64 (needs bmk's [windows] section" in capsys.readouterr().err


@pytest.mark.os_agnostic
def test_a_malformed_target_keeps_the_configuration_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path / "proj")

    code = _run(project, monkeypatch, "--target", "plan9-x86_64")

    assert code == ExitCode.CONFIG_ERROR
    assert "Error: --target:" in capsys.readouterr().err


@pytest.mark.os_agnostic
def test_an_unknown_entry_keeps_the_configuration_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path / "proj")

    code = _run(project, monkeypatch, "--target", "linux-x86_64-manylinux", "--entry", "nope")

    assert code == ExitCode.CONFIG_ERROR
    assert "entry 'nope' is not in [project.scripts]" in capsys.readouterr().err


@pytest.mark.os_agnostic
def test_the_nuitka_section_reaches_the_target_list(
    cli_runner: CliRunner, production_factory: Callable[[], Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    result = cli_runner.invoke(
        cli_mod.cli, ["--set", "nuitka.debian_newest=bookworm", "build-exe", "--list-targets"], obj=production_factory
    )

    assert result.exit_code == 0
    assert "python:3.15-slim-bookworm" in result.output


@pytest.mark.os_agnostic
def test_a_version_that_is_not_pep_440_exits_22(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path / "proj", version="1.0/../../evil")

    code = _run(project, monkeypatch, "--target", "linux-x86_64-manylinux")

    assert code == ExitCode.INVALID_ARGUMENT
    assert "is not a PEP 440 version" in capsys.readouterr().err
