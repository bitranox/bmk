"""Runs functions of the shipped Windows agent in a real pwsh, and owns how long a test waits for one.

PowerShell processes that start together queue behind each other: measured on a 28-core Windows host,
one start takes 0.75 s and each of four at once up to 3.1 s, so with one pytest worker per core the
start alone can outlast a deadline meant for the code under test. A driver therefore says when its
own code begins, the start has a limit of its own, and :data:`DEADLINE_SECONDS` counts from there.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from bmk.adapters.stagerunner.windows.ssh_runner import AGENT_SCRIPT

if TYPE_CHECKING:
    from pathlib import Path

PWSH = shutil.which("pwsh")
#: How long a pwsh may take from its launch to the first line of its script.
START_SECONDS = 180.0
#: How long what a test measures may take, once the script runs.
DEADLINE_SECONDS = 60.0

_STARTED = "DRIVER-STARTED"
_POLL_SECONDS = 0.05


def agent_function(name: str) -> str:
    """One function of the shipped agent, so a change to it is what a test runs."""
    found = re.search(rf"^function {name} \{{.*?^\}}$", AGENT_SCRIPT.read_text(encoding="utf-8"), re.M | re.S)
    assert found is not None, f"agent.ps1 no longer defines {name}"
    return found.group(0)


@dataclass
class PwshRun:
    """A pwsh running a driver script, its output going to a log file."""

    process: subprocess.Popen[bytes]
    log: Path
    launched: float = field(default_factory=time.monotonic)
    _started: float | None = field(default=None, init=False)

    def output(self) -> str:
        """What it has written so far, without the driver's own first line."""
        return self._text().replace(_STARTED, "", 1).lstrip("\r\n")

    def line(self, pattern: str) -> str:
        """The first group of the first line matching ``pattern``, waited for within the deadline."""
        return self._wait_for(pattern, until=self._start() + DEADLINE_SECONDS)

    def finish(self, *, within: float = DEADLINE_SECONDS) -> int:
        """Its exit code, once it ends ``within`` that many seconds of its script's first line."""
        remaining = self._start() + within - time.monotonic()
        try:
            return self.process.wait(timeout=max(remaining, 0.0))
        except subprocess.TimeoutExpired:
            self.stop()
            message = f"still running {within} s after its script began: {self._text()}"
            raise AssertionError(message) from None

    def stop(self) -> None:
        """Kill it."""
        self.process.kill()
        self.process.wait(timeout=DEADLINE_SECONDS)

    def _start(self) -> float:
        """When its script was first seen running; the wait for that has its own limit."""
        if self._started is None:
            self._wait_for(f"({_STARTED})", until=self.launched + START_SECONDS)
            self._started = time.monotonic()
        return self._started

    def _wait_for(self, pattern: str, *, until: float) -> str:
        while True:
            # Read the state before the text: a process that ended has written all it will.
            ended = self.process.poll() is not None
            found = re.search(rf"^{pattern}\r?$", self._text(), re.M)
            if found:
                return found.group(1)
            assert not ended, f"ended (exit {self.process.returncode}) without a line {pattern!r}: {self._text()}"
            assert time.monotonic() < until, f"no line {pattern!r} in time: {self._text()}"
            time.sleep(_POLL_SECONDS)

    def _text(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace")


def start_pwsh(script: str, *args: str, log: Path) -> PwshRun:
    """Start ``script`` in a pwsh of its own; it lies beside ``log``, where its output goes."""
    assert PWSH is not None
    driver = log.with_suffix(".ps1")
    driver.write_text(f"[Console]::Out.WriteLine('{_STARTED}')\n{script}", encoding="utf-8")
    with log.open("wb") as sink:
        process = subprocess.Popen(
            [PWSH, "-NoProfile", "-NonInteractive", "-File", str(driver), *args], stdout=sink, stderr=subprocess.STDOUT
        )
    return PwshRun(process, log)
