"""Choosing a Windows machine for a run: the order, the reports and the hand-over to the next one.

The pool runs with a fake transport and a fake probe through its own constructor; the real probe is
driven against a stub ``ssh`` program, as the ssh transport's own tests do. No network is used.
"""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import textwrap
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.output import CapturingSink, OutputSink
from bmk.adapters.stagerunner.windows.gate import (
    AgentRequest,
    AgentResult,
    AgentStage,
    BuildAgentRequest,
    RemoteOutcome,
)
from bmk.adapters.stagerunner.windows.hosts import HostPoolRunner, HostState, probe_host, rank_hosts
from bmk.adapters.stagerunner.windows.settings import WindowsSettings, parse_windows_config

if TYPE_CHECKING:
    from pathlib import Path

_FRIDAY = datetime(2026, 1, 2, 12, 0)
_SATURDAY = datetime(2026, 1, 3, 12, 0)
_PASSED = RemoteOutcome(AgentResult(stage=AgentStage.PYTEST, rc=0))
_FAILED = RemoteOutcome(AgentResult(stage=AgentStage.PYTEST, rc=1))
_NOT_COPIED = RemoteOutcome(None, 1, detail="copying the agent with scp failed (exit 1)", started=False)
_NOT_MAPPED = RemoteOutcome(AgentResult(stage=AgentStage.MAP, rc=53, detail="share not found"))


def _section(**extra: object) -> dict[str, object]:
    return {
        "host": "spare",
        "user": "builder",
        "ssh_key": "/tmp/key",
        "share_unc": "\\\\fileserver\\projects",
        "local_share_root": tempfile.gettempdir(),
        "password_file": "/tmp/pw",
        **extra,
    }


def _settings(**extra: object) -> WindowsSettings:
    return WindowsSettings.model_validate(_section(**extra))


def _request() -> AgentRequest:
    return AgentRequest(
        run_id="0123456789abcdef",
        share_unc="\\\\fileserver\\projects",
        drive="W:",
        user="builder",
        project_rel="demo",
        venv_name="demo-0000000000",
        sync_args=(),
        pytest_args=(),
    )


@dataclass
class _Transport:
    """Answers per machine and records the machines it was sent to."""

    outcomes: dict[str, RemoteOutcome] = field(default_factory=dict[str, RemoteOutcome])
    asked: list[str] = field(default_factory=list[str])

    def __call__(
        self, settings: WindowsSettings, request: AgentRequest | BuildAgentRequest, *, password: str, sink: OutputSink
    ) -> RemoteOutcome:
        self.asked.append(settings.host)
        return self.outcomes.get(settings.host, _PASSED)


@dataclass
class _Probe:
    """Answers with the planned states; a machine without one is a test's mistake."""

    states: dict[str, HostState]

    def __call__(self, settings: WindowsSettings, host: str) -> HostState:
        return self.states[host]


def _run(
    transport: _Transport, *states: HostState, now: datetime = _SATURDAY, **extra: object
) -> tuple[RemoteOutcome, str]:
    settings = _settings(hosts=[state.host for state in states], **extra)
    pool = HostPoolRunner(runner=transport, probe=_Probe({state.host: state for state in states}), now=lambda: now)
    sink = CapturingSink()
    outcome = pool(settings, _request(), password="secret", sink=sink)
    return outcome, sink.getvalue()


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("states", "workday", "expected"),
    [
        pytest.param([("a", False, 5), ("b", True, 5)], False, ["b", "a"], id="the locked one first"),
        pytest.param([("a", False, 5), ("b", True, 5)], True, ["b", "a"], id="locked beats the workday preference"),
        pytest.param([("b", False, 5), ("a", False, 5)], True, ["a", "b"], id="both in use on a workday"),
        pytest.param([("b", True, 5), ("a", True, 5)], True, ["a", "b"], id="both locked on a workday"),
        pytest.param([("b", False, 5), ("a", False, 5)], False, ["b", "a"], id="configured order at the weekend"),
        pytest.param([("a", True, 80), ("b", False, 79)], False, ["b", "a"], id="busy gives way to one in use"),
        pytest.param([("a", True, 79), ("b", False, 0)], False, ["a", "b"], id="just below busy stays first"),
        pytest.param([("a", True, 99), ("b", False, 90)], True, ["b", "a"], id="both busy: the less loaded"),
    ],
)
def test_the_order_of_the_machines(states: list[tuple[str, bool, int]], workday: bool, expected: list[str]) -> None:
    asked = [HostState(host, locked=locked, cpu=cpu) for host, locked, cpu in states]
    ranked = rank_hosts(asked, busy_percent=80, workday_host="a", workday=workday)
    assert [state.host for state in ranked] == expected


@pytest.mark.os_agnostic
def test_a_run_goes_to_the_locked_machine_and_says_so() -> None:
    transport = _Transport()
    outcome, output = _run(transport, HostState("home", cpu=3), HostState("office", locked=True, cpu=4))
    assert transport.asked == ["office"]
    assert outcome.host == "office"
    assert output == "bmk: Windows machine office (locked, nobody works on it, CPU 4 %)\n"


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("now", "expected"), [(_FRIDAY, "home"), (_SATURDAY, "office")])
def test_the_workday_preference_ends_on_friday(now: datetime, expected: str) -> None:
    transport = _Transport()
    _run(transport, HostState("office"), HostState("home"), now=now, workday_host="home")
    assert transport.asked == [expected]


@pytest.mark.os_agnostic
def test_a_machine_that_does_not_answer_is_reported_even_when_the_run_passes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The sink is shown only for a failing run, so the warning must not depend on it."""
    transport = _Transport()
    outcome, output = _run(transport, HostState("office", problem="ssh exited 255: timed out"), HostState("home"))
    assert transport.asked == ["home"]
    assert outcome == replace(_PASSED, host="home")
    assert capsys.readouterr().err == (
        "bmk: WARNING: Windows machine office is not available: ssh exited 255: timed out\n"
    )
    assert "WARNING" not in output


@pytest.mark.os_agnostic
def test_the_configured_host_is_the_last_resort(capsys: pytest.CaptureFixture[str]) -> None:
    transport = _Transport()
    outcome, _ = _run(transport, HostState("office", problem="off"), HostState("home", problem="off"))
    assert (transport.asked, outcome.host) == (["spare"], "spare")
    warned = capsys.readouterr().err.splitlines()
    assert len(warned) == 3
    assert warned[-1] == "bmk: WARNING: none of windows.hosts answered; the run goes to spare"


@pytest.mark.os_agnostic
@pytest.mark.parametrize("broken", [_NOT_COPIED, _NOT_MAPPED], ids=["not copied", "not mapped"])
def test_a_run_that_never_started_goes_to_the_next_machine(
    broken: RemoteOutcome, capsys: pytest.CaptureFixture[str]
) -> None:
    transport = _Transport({"office": broken})
    outcome, _ = _run(transport, HostState("office", locked=True), HostState("home"))
    assert transport.asked == ["office", "home"]
    assert outcome.host == "home"
    assert "WARNING: Windows machine office could not take the run" in capsys.readouterr().err


@pytest.mark.os_agnostic
def test_machines_that_answer_but_cannot_start_leave_the_run_to_the_last_resort() -> None:
    transport = _Transport({"office": _NOT_COPIED, "home": _NOT_MAPPED})
    outcome, _ = _run(transport, HostState("office", locked=True), HostState("home"))
    assert transport.asked == ["office", "home", "spare"]
    assert outcome.host == "spare"


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "ended",
    [_FAILED, RemoteOutcome(None, 255, detail="ssh exited 255"), RemoteOutcome(None, -9, timed_out=True)],
    ids=["red suite", "connection lost", "timed out"],
)
def test_a_run_that_started_is_never_repeated_elsewhere(ended: RemoteOutcome) -> None:
    transport = _Transport({"office": ended})
    _run(transport, HostState("office", locked=True), HostState("home"))
    assert transport.asked == ["office"]


@pytest.mark.os_agnostic
def test_without_hosts_nothing_is_asked() -> None:
    transport = _Transport()
    outcome, output = _run(transport)
    assert (transport.asked, outcome.host, output) == (["spare"], "spare", "")


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("extra", "problem"),
    [
        ({"hosts": ["-oProxyCommand=x"]}, "windows.hosts"),
        ({"hosts": ["pc", "PC"]}, "windows.hosts"),
        ({"hosts": ["pc"], "workday_host": "other"}, "windows.workday_host"),
        ({"workday_host": "other"}, "windows.workday_host"),
        ({"busy_percent": 0}, "windows.busy_percent"),
    ],
)
def test_a_wrong_host_list_is_refused_by_its_key(extra: dict[str, object], problem: str) -> None:
    config = parse_windows_config(_section(**extra))
    assert config.settings is None
    assert [line.split(":")[0].split("[")[0] for line in config.problems] == [problem]


def _stub_ssh(tmp_path: Path, body: str) -> str:
    path = tmp_path / "ssh"
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@pytest.mark.os_posix
def test_the_probe_reads_the_answer_and_names_the_asked_machine(tmp_path: Path) -> None:
    record = tmp_path / "argv.json"
    ssh = _stub_ssh(
        tmp_path,
        f"""
        import json, sys
        json.dump(sys.argv[1:], open({str(record)!r}, "w"))
        print("** WARNING: a banner")
        print("BMK-HOST locked=1 cpu=42")
        """,
    )
    assert probe_host(_settings(), "office", ssh=ssh) == HostState("office", locked=True, cpu=42)
    argv = json.loads(record.read_text(encoding="utf-8"))
    assert argv[-2] == "builder@office"
    assert "BatchMode=yes" in argv
    script = base64.b64decode(argv[-1].split()[-1]).decode("utf-16-le")
    assert "LogonUI" in script


@pytest.mark.os_posix
def test_a_machine_that_refuses_ssh_has_ssh_s_reason(tmp_path: Path) -> None:
    ssh = _stub_ssh(tmp_path, 'import sys\nprint("no route to host")\nsys.exit(255)\n')
    assert probe_host(_settings(), "office", ssh=ssh).problem == "ssh exited 255: no route to host"


@pytest.mark.os_agnostic
def test_a_missing_ssh_is_a_reported_problem(tmp_path: Path) -> None:
    assert "cannot be started" in probe_host(_settings(), "office", ssh=str(tmp_path / "none")).problem
