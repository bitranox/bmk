"""The Windows agent's venv slots, run for real in pwsh.

Runs of one checkout must never share a VM-local venv: one run's FRESH removal or sync pulled
packages out from under the other's pytest (measured on the Windows host: "Das Verzeichnis ist nicht
leer" in the FRESH run, ModuleNotFoundError in the other). They must not wait for each other either,
so each run takes the first free slot (``<name>``, ``<name>.1``, ...). These tests lift
``Enter-VenvSlot`` out of the shipped agent and run it in real pwsh processes; .NET enforces
``FileShare.None`` between processes on Linux and macOS too, so the behaviour is checked wherever
pwsh is installed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.windows.ssh_runner import AGENT_SCRIPT

if TYPE_CHECKING:
    from pathlib import Path

_PWSH = shutil.which("pwsh")
_DEADLINE_SECONDS = 30.0
_NAME = "demo-0123456789"

pytestmark = [
    pytest.mark.os_agnostic,
    pytest.mark.skipif(_PWSH is None, reason="pwsh is not installed"),
]

_DRIVER_TAIL = """
$slot = Enter-VenvSlot -VenvRoot $args[0] -Name $args[1]
[Console]::Out.WriteLine('VENV ' + $slot.Venv)
Start-Sleep -Milliseconds ([int]$args[2])
$slot.Held.Dispose()
[Console]::Out.WriteLine('RELEASED')
"""


def _driver(tmp_path: Path) -> Path:
    """A script holding the agent's own ``Enter-VenvSlot``, so a change to it is what runs here."""
    found = re.search(r"^function Enter-VenvSlot \{.*?^\}$", AGENT_SCRIPT.read_text(encoding="utf-8"), re.M | re.S)
    assert found is not None, "agent.ps1 no longer defines Enter-VenvSlot"
    driver = tmp_path / "slot_driver.ps1"
    driver.write_text("$script:MaxVenvSlots = 4\n" + found.group(0) + "\n" + _DRIVER_TAIL, encoding="utf-8")
    return driver


def _start(driver: Path, root: Path, *, hold_ms: int, log: Path, name: str = _NAME) -> subprocess.Popen[bytes]:
    assert _PWSH is not None
    with log.open("wb") as sink:
        return subprocess.Popen(
            [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(driver), str(root), name, str(hold_ms)],
            stdout=sink,
            stderr=subprocess.STDOUT,
        )


def _venv_of(log: Path) -> str:
    """The venv a run reported, waiting for the line within the deadline."""
    deadline = time.monotonic() + _DEADLINE_SECONDS
    while True:
        text = log.read_text(encoding="utf-8", errors="replace")
        found = re.search(r"^VENV (.+?)\r?$", text, re.M)
        if found:
            return found.group(1)
        assert time.monotonic() < deadline, f"no VENV line within {_DEADLINE_SECONDS} s: {text}"
        time.sleep(0.05)


def _run_once(driver: Path, root: Path, log: Path, name: str = _NAME) -> str:
    proc = _start(driver, root, hold_ms=0, log=log, name=name)
    assert proc.wait(timeout=_DEADLINE_SECONDS) == 0, log.read_text(encoding="utf-8", errors="replace")
    return _venv_of(log)


def _stop(proc: subprocess.Popen[bytes]) -> None:
    proc.kill()
    proc.wait(timeout=_DEADLINE_SECONDS)


def test_a_second_run_of_the_same_checkout_takes_its_own_venv_without_waiting(tmp_path: Path) -> None:
    driver = _driver(tmp_path)
    root = tmp_path / "venvs"
    holder = _start(driver, root, hold_ms=600_000, log=tmp_path / "holder.log")
    try:
        first = _venv_of(tmp_path / "holder.log")
        second = _run_once(driver, root, tmp_path / "second.log")
    finally:
        _stop(holder)
    assert first == str(root / _NAME)
    assert second == str(root / f"{_NAME}.1")
    assert "other runs of this checkout are active" in (tmp_path / "second.log").read_text(encoding="utf-8")


def test_sequential_runs_reuse_the_warm_first_venv(tmp_path: Path) -> None:
    driver = _driver(tmp_path)
    root = tmp_path / "venvs"
    assert _run_once(driver, root, tmp_path / "a.log") == str(root / _NAME)
    assert _run_once(driver, root, tmp_path / "b.log") == str(root / _NAME)


def test_a_killed_run_frees_its_venv(tmp_path: Path) -> None:
    driver = _driver(tmp_path)
    root = tmp_path / "venvs"
    holder = _start(driver, root, hold_ms=600_000, log=tmp_path / "holder.log")
    _venv_of(tmp_path / "holder.log")
    _stop(holder)
    assert _run_once(driver, root, tmp_path / "after.log") == str(root / _NAME)


def test_another_checkout_keeps_its_own_first_venv(tmp_path: Path) -> None:
    driver = _driver(tmp_path)
    root = tmp_path / "venvs"
    holder = _start(driver, root, hold_ms=600_000, log=tmp_path / "holder.log")
    try:
        _venv_of(tmp_path / "holder.log")
        other = _run_once(driver, root, tmp_path / "other.log", name="other-9876543210")
    finally:
        _stop(holder)
    assert other == str(root / "other-9876543210")


def test_running_out_of_slots_fails_loudly(tmp_path: Path) -> None:
    driver = _driver(tmp_path)
    root = tmp_path / "venvs"
    holders = [_start(driver, root, hold_ms=600_000, log=tmp_path / f"h{n}.log") for n in range(4)]
    try:
        taken = {_venv_of(tmp_path / f"h{n}.log") for n in range(4)}
        assert len(taken) == 4
        proc = _start(driver, root, hold_ms=0, log=tmp_path / "fifth.log")
        assert proc.wait(timeout=_DEADLINE_SECONDS) != 0
    finally:
        for holder in holders:
            _stop(holder)
    assert "venv slots of" in (tmp_path / "fifth.log").read_text(encoding="utf-8", errors="replace")
