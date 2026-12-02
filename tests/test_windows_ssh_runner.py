"""The real ssh transport of the Windows gate, driven against stub ``ssh`` and ``scp`` programs.

The stubs are real executables, so the runner's own process handling runs unchanged: stdin delivery
of the password and request, line streaming, verdict parsing, and the timeout that must take the
whole ssh process tree down. No network is used.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import textwrap
import time
from pathlib import Path

import pytest

from bmk.adapters.stagerunner.output import CapturingSink
from bmk.adapters.stagerunner.windows.gate import RESULT_MARKER, AgentRequest, AgentStage
from bmk.adapters.stagerunner.windows.settings import WindowsSettings
from bmk.adapters.stagerunner.windows.ssh_runner import SshRemoteRunner, parse_result_line

_SECRET = "pa ss;word"


def _verdict_line(stage: str, rc: int) -> str:
    payload = json.dumps({"stage": stage, "rc": rc, "detail": ""}).encode()
    return RESULT_MARKER + base64.b64encode(payload).decode()


def _stub(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)
    return path


def _settings(tmp_path: Path, *, timeout: int = 60) -> WindowsSettings:
    return WindowsSettings(
        host="winbox",
        user="builder",
        ssh_key=tmp_path / "key",
        share_unc="\\\\fileserver\\projects",
        local_share_root=tmp_path,
        password_file=tmp_path / "pw",
        timeout_seconds=timeout,
    )


def _request() -> AgentRequest:
    return AgentRequest(
        run_id="0123456789abcdef",
        share_unc="\\\\fileserver\\projects",
        drive="W:",
        user="builder",
        project_rel="projects\\demo",
        venv_name="demo-0000000000",
        sync_args=("sync", "--frozen"),
        pytest_args=("-q",),
    )


def _scp_ok(tmp_path: Path) -> Path:
    return _stub(
        tmp_path / "scp",
        f"""
        import json, sys
        with open({str(tmp_path / "scp.json")!r}, "w") as out:
            json.dump(sys.argv[1:], out)
        """,
    )


def _ssh_agent(tmp_path: Path, verdict: str) -> Path:
    """An ssh that records argv and stdin, prints two lines of 'test output', then the verdict."""
    return _stub(
        tmp_path / "ssh",
        f"""
        import json, sys
        stdin = sys.stdin.read()
        with open({str(tmp_path / "ssh.json")!r}, "w") as out:
            json.dump({{"argv": sys.argv[1:], "stdin": stdin}}, out)
        print("collected 2 items", flush=True)
        print("2 passed", flush=True)
        print({verdict!r}, flush=True)
        """,
    )


@pytest.mark.os_posix
def test_the_agent_is_copied_then_run_and_its_verdict_parsed(tmp_path: Path) -> None:
    runner = SshRemoteRunner(ssh=str(_ssh_agent(tmp_path, _verdict_line("pytest", 0))), scp=str(_scp_ok(tmp_path)))
    sink = CapturingSink()

    outcome = runner(_settings(tmp_path), _request(), password=_SECRET, sink=sink)

    assert outcome.result is not None
    assert (outcome.result.stage, outcome.result.rc, outcome.timed_out) == (AgentStage.PYTEST, 0, False)
    assert sink.getvalue().splitlines() == ["collected 2 items", "2 passed"]
    scp_argv = json.loads((tmp_path / "scp.json").read_text(encoding="utf-8"))
    assert scp_argv[-1] == "builder@winbox:bmk-windows-agent-0123456789abcdef.ps1"
    assert "BatchMode=yes" in scp_argv


@pytest.mark.os_posix
def test_the_password_and_request_travel_on_stdin_never_on_the_command_line(tmp_path: Path) -> None:
    runner = SshRemoteRunner(ssh=str(_ssh_agent(tmp_path, _verdict_line("pytest", 0))), scp=str(_scp_ok(tmp_path)))
    runner(_settings(tmp_path), _request(), password=_SECRET, sink=CapturingSink())

    recorded = json.loads((tmp_path / "ssh.json").read_text(encoding="utf-8"))
    password_line, request_line = recorded["stdin"].splitlines()
    assert password_line == _SECRET
    assert AgentRequest.model_validate_json(base64.b64decode(request_line)) == _request()
    command_line = " ".join(recorded["argv"])
    assert _SECRET not in command_line
    assert recorded["argv"][-1].endswith("-File bmk-windows-agent-0123456789abcdef.ps1")
    assert "BatchMode=yes" in recorded["argv"]


@pytest.mark.os_posix
def test_a_run_without_a_verdict_reports_ssh_and_its_last_line(tmp_path: Path) -> None:
    ssh = _stub(
        tmp_path / "ssh",
        """
        import sys
        sys.stdin.read()
        print("ssh: connect to host winbox port 22: Connection refused", flush=True)
        sys.exit(255)
        """,
    )
    outcome = SshRemoteRunner(ssh=str(ssh), scp=str(_scp_ok(tmp_path)))(
        _settings(tmp_path), _request(), password=_SECRET, sink=CapturingSink()
    )
    assert outcome.result is None
    assert outcome.transport_rc == 255
    assert "Connection refused" in outcome.detail


@pytest.mark.os_posix
def test_a_failed_copy_stops_before_ssh_runs(tmp_path: Path) -> None:
    scp = _stub(tmp_path / "scp", "import sys\nprint('scp: permission denied')\nsys.exit(1)\n")
    ssh = _ssh_agent(tmp_path, _verdict_line("pytest", 0))
    sink = CapturingSink()
    outcome = SshRemoteRunner(ssh=str(ssh), scp=str(scp))(_settings(tmp_path), _request(), password=_SECRET, sink=sink)
    assert outcome.result is None
    assert "copying the agent with scp failed (exit 1)" in outcome.detail
    assert "permission denied" in sink.getvalue()
    assert not (tmp_path / "ssh.json").exists()


@pytest.mark.os_posix
def test_a_timeout_kills_the_whole_ssh_process_tree(tmp_path: Path) -> None:
    """ssh's own child must die too: a timeout that kills only the direct child leaves the
    grandchild running and holding the pipe, so the read would never end."""
    child_pid = tmp_path / "child.pid"
    ssh = _stub(
        tmp_path / "ssh",
        f"""
        import subprocess, sys, time
        if sys.argv[-1].startswith("del "):
            sys.exit(0)
        sys.stdin.read()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        with open({str(child_pid)!r}, "w") as out:
            out.write(str(child.pid))
        print("started", flush=True)
        time.sleep(120)
        """,
    )
    started = time.monotonic()
    outcome = SshRemoteRunner(ssh=str(ssh), scp=str(_scp_ok(tmp_path)))(
        _settings(tmp_path, timeout=2), _request(), password=_SECRET, sink=CapturingSink()
    )
    elapsed = time.monotonic() - started

    assert outcome.timed_out
    assert "windows.timeout_seconds (2 s)" in outcome.detail
    assert elapsed < 30
    grandchild = int(child_pid.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _alive(grandchild):
        time.sleep(0.05)
    assert not _alive(grandchild)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child of an exited parent is reaped by init; until then it is a zombie, which counts
    # as dead here.
    try:
        return Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()[2] != "Z"
    except OSError:
        return True


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "line",
    [
        "",
        "2 passed",
        f"{RESULT_MARKER}not-base64!!",
        RESULT_MARKER + base64.b64encode(b'{"stage":"nope","rc":0}').decode(),
    ],
)
def test_a_line_that_is_not_a_valid_verdict_parses_to_none(line: str) -> None:
    assert parse_result_line(line) is None
