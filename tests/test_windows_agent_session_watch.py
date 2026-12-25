"""The Windows agent ends its own programs when its ssh session is gone, run for real on Windows.

Windows keeps a session's programs when the connection drops, so a gate stopped on the calling side
once left its test workers running on the host. The test lifts ``Invoke-SessionWatch`` out of the
shipped agent, gives it a stand-in for the session's sshd, ends the stand-in and expects the step
that was running to end and the agent's own cleanup to follow.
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

_POWERSHELL = shutil.which("powershell")
_DEADLINE_SECONDS = 60.0

pytestmark = [
    pytest.mark.os_windows,
    pytest.mark.skipif(sys.platform != "win32" or _POWERSHELL is None, reason="needs Windows PowerShell"),
]

_DRIVER_TAIL = """
$watch = Invoke-SessionWatch -SessionId ([int]$args[0]) -AgentId $PID
[Console]::Out.WriteLine('RUNNING')
try {
    & $args[1] -c 'import time; time.sleep(600)'
} finally {
    [Console]::Out.WriteLine('CLEANED')
}
exit 0
"""


def test_the_running_step_ends_with_the_session_and_the_agent_cleans_up(tmp_path: Path) -> None:
    text = AGENT_SCRIPT.read_text(encoding="utf-8")
    found = re.search(r"^function Invoke-SessionWatch \{.*?^\}$", text, re.M | re.S)
    assert found is not None, "agent.ps1 no longer defines Invoke-SessionWatch"
    driver = tmp_path / "watch_driver.ps1"
    driver.write_text(found.group(0) + "\n" + _DRIVER_TAIL, encoding="utf-8")
    assert _POWERSHELL is not None
    command = [_POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(driver)]
    session = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        agent = subprocess.Popen(
            [*command, str(session.pid), sys.executable], stdout=subprocess.PIPE, encoding="utf-8", errors="replace"
        )
        try:
            assert agent.stdout is not None
            assert agent.stdout.readline().strip() == "RUNNING"
            session.kill()
            session.wait()
            out, _ = agent.communicate(timeout=_DEADLINE_SECONDS)
        finally:
            agent.kill()
            agent.wait()
    finally:
        session.kill()
        session.wait()
    assert "CLEANED" in out
    assert agent.returncode == 0
