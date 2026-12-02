"""CLI test-windows command: dispatch, and the [windows] section reaching the stage (no network)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from bmk.adapters import cli as cli_mod

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from click.testing import CliRunner, Result


@pytest.mark.os_agnostic
def test_test_windows_dispatches_its_pipeline(cli_pipeline_probe: Callable[..., Result], tmp_path: Path) -> None:
    result = cli_pipeline_probe(["test-windows", "--fresh"], prefix="test_windows")
    assert result.exit_code == 0
    assert (tmp_path / "PROBE").read_text(encoding="utf-8") == "ran"


@pytest.mark.os_agnostic
def test_test_windows_propagates_the_gate_exit_code(cli_pipeline_probe: Callable[..., Result]) -> None:
    assert cli_pipeline_probe(["test-windows"], prefix="test_windows", exit_code=1).exit_code == 1


@pytest.mark.os_agnostic
def test_without_a_windows_section_the_command_says_which_config_to_set(
    cli_runner: CliRunner, production_factory: Callable[[], Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0.0"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    result = cli_runner.invoke(cli_mod.cli, ["test-windows", "--human"], obj=production_factory)
    assert result.exit_code == 2
    assert "bmk test-windows needs bmk's [windows] config" in result.output


@pytest.mark.os_agnostic
def test_the_windows_section_from_the_cli_configuration_reaches_the_stage(
    cli_runner: CliRunner, production_factory: Callable[[], Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read in the shared dispatcher, the section reaches the real stage: a project outside the
    configured share root is refused there, before any transport is started."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0.0"\n', encoding="utf-8")
    monkeypatch.chdir(project)
    overrides = {
        "host": "winbox",
        "user": "builder",
        "ssh_key": str(tmp_path / "key"),
        "share_unc": "\\\\fileserver\\projects",
        "local_share_root": str(tmp_path / "share"),
        "password_file": str(tmp_path / "pw"),
    }
    args = [item for key, value in overrides.items() for item in ("--set", f"windows.{key}={value}")]
    result = cli_runner.invoke(cli_mod.cli, [*args, "test-windows", "--human"], obj=production_factory)
    assert result.exit_code == 2
    assert "is not below windows.local_share_root" in result.output
