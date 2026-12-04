"""The Windows agent's run environment lets Python children reuse compiled bytecode.

A test suite that starts Python children (a CLI under test run as ``python -m pkg``) pays the
interpreter's start for every child. With no bytecode to read, each child compiled every module it
imports from source: measured on the Windows host, 3.2 s per start for one project's dependencies
against 1.6 s with ``.pyc``, and under load the children of one project ran past their own
timeouts. These tests lift ``Initialize-RunEnvironment`` out of the shipped agent, run it in real
pwsh, and start a real Python child under the environment it leaves.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.windows.ssh_runner import AGENT_SCRIPT

if TYPE_CHECKING:
    from pathlib import Path

_PWSH = shutil.which("pwsh")
_DEADLINE_SECONDS = 60.0

pytestmark = [
    pytest.mark.os_agnostic,
    pytest.mark.skipif(_PWSH is None, reason="pwsh is not installed"),
]

#: Imports the module twice in two children, the way a suite starts one CLI child after another.
_DRIVER_TAIL = """
Initialize-RunEnvironment -RunDir $args[0] -PycDir $args[1]
$env:PYTHONPATH = $args[2]
& $args[3] -c 'import probe_module'
& $args[3] -c 'import probe_module'
[Console]::Out.WriteLine('DONTWRITE=' + [string]$env:PYTHONDONTWRITEBYTECODE)
[Console]::Out.WriteLine('PREFIX=' + [string]$env:PYTHONPYCACHEPREFIX)
"""


def _run_environment(tmp_path: Path) -> tuple[Path, Path, str]:
    """Run the agent's own ``Initialize-RunEnvironment``, then two Python children; return the dirs and output."""
    found = re.search(
        r"^function Initialize-RunEnvironment \{.*?^\}$", AGENT_SCRIPT.read_text(encoding="utf-8"), re.M | re.S
    )
    assert found is not None, "agent.ps1 no longer defines Initialize-RunEnvironment"
    driver = tmp_path / "env_driver.ps1"
    driver.write_text(found.group(0) + "\n" + _DRIVER_TAIL, encoding="utf-8")
    source = tmp_path / "share"
    source.mkdir()
    (source / "probe_module.py").write_text("VALUE = 1\n", encoding="utf-8")
    pyc = tmp_path / "venv.pyc"
    assert _PWSH is not None
    command = [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(driver)]
    result = subprocess.run(
        [*command, str(tmp_path / "run"), str(pyc), str(source), sys.executable],
        capture_output=True,
        timeout=_DEADLINE_SECONDS,
        check=False,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return source, pyc, result.stdout


def test_a_child_writes_its_bytecode_to_the_given_cache_for_the_next_child(tmp_path: Path) -> None:
    _, pyc, output = _run_environment(tmp_path)

    lines = output.splitlines()
    assert "DONTWRITE=" in lines, output
    assert f"PREFIX={pyc}" in lines, output
    assert list(pyc.rglob("probe_module*.pyc")), f"no bytecode under {pyc}"


def test_no_bytecode_lands_beside_the_source_on_the_share(tmp_path: Path) -> None:
    source, _, _ = _run_environment(tmp_path)

    assert not list(source.rglob("__pycache__")), sorted(source.rglob("*"))
