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

from typing import TYPE_CHECKING

import pytest
from pwsh_driver import PWSH, PwshRun, agent_function, start_pwsh

if TYPE_CHECKING:
    from pathlib import Path

#: Longer than any test here can take, so a run that waited for a holder's slot could not end in time.
_HOLD_MS = 600_000
#: A run that waits for a while and then takes its own venv after all needs longer than this.
_WITHOUT_WAITING_SECONDS = 30.0
_NAME = "demo-0123456789"

pytestmark = [
    pytest.mark.os_agnostic,
    pytest.mark.skipif(PWSH is None, reason="pwsh is not installed"),
]

_DRIVER_TAIL = """
$slot = Enter-VenvSlot -VenvRoot $args[0] -Name $args[1]
[Console]::Out.WriteLine('VENV ' + $slot.Venv)
Start-Sleep -Milliseconds ([int]$args[2])
$slot.Held.Dispose()
[Console]::Out.WriteLine('RELEASED')
"""


def _start(root: Path, *, hold_ms: int, log: Path, name: str = _NAME) -> PwshRun:
    script = "$script:MaxVenvSlots = 4\n" + agent_function("Enter-VenvSlot") + "\n" + _DRIVER_TAIL
    return start_pwsh(script, str(root), name, str(hold_ms), log=log)


def _venv_of(run: PwshRun) -> str:
    """The venv a run reported, waiting for the line within the deadline."""
    return run.line("VENV (.+?)")


def _run_once(root: Path, log: Path, name: str = _NAME) -> str:
    run = _start(root, hold_ms=0, log=log, name=name)
    assert run.finish() == 0, run.output()
    return _venv_of(run)


def test_a_second_run_of_the_same_checkout_takes_its_own_venv_without_waiting(tmp_path: Path) -> None:
    root = tmp_path / "venvs"
    holder = _start(root, hold_ms=_HOLD_MS, log=tmp_path / "holder.log")
    try:
        first = _venv_of(holder)
        second_run = _start(root, hold_ms=0, log=tmp_path / "second.log")
        assert second_run.finish(within=_WITHOUT_WAITING_SECONDS) == 0, second_run.output()
        second = _venv_of(second_run)
    finally:
        holder.stop()
    assert first == str(root / _NAME)
    assert second == str(root / f"{_NAME}.1")
    assert "other runs of this checkout are active" in (tmp_path / "second.log").read_text(encoding="utf-8")


def test_sequential_runs_reuse_the_warm_first_venv(tmp_path: Path) -> None:
    root = tmp_path / "venvs"
    assert _run_once(root, tmp_path / "a.log") == str(root / _NAME)
    assert _run_once(root, tmp_path / "b.log") == str(root / _NAME)


def test_a_killed_run_frees_its_venv(tmp_path: Path) -> None:
    root = tmp_path / "venvs"
    holder = _start(root, hold_ms=_HOLD_MS, log=tmp_path / "holder.log")
    _venv_of(holder)
    holder.stop()
    assert _run_once(root, tmp_path / "after.log") == str(root / _NAME)


def test_another_checkout_keeps_its_own_first_venv(tmp_path: Path) -> None:
    root = tmp_path / "venvs"
    holder = _start(root, hold_ms=_HOLD_MS, log=tmp_path / "holder.log")
    try:
        _venv_of(holder)
        other = _run_once(root, tmp_path / "other.log", name="other-9876543210")
    finally:
        holder.stop()
    assert other == str(root / "other-9876543210")


def test_running_out_of_slots_fails_loudly(tmp_path: Path) -> None:
    root = tmp_path / "venvs"
    holders = [_start(root, hold_ms=_HOLD_MS, log=tmp_path / f"h{n}.log") for n in range(4)]
    try:
        taken = {_venv_of(holder) for holder in holders}
        assert len(taken) == 4
        fifth = _start(root, hold_ms=0, log=tmp_path / "fifth.log")
        assert fifth.finish() != 0
    finally:
        for holder in holders:
            holder.stop()
    assert "venv slots of" in fifth.output()
