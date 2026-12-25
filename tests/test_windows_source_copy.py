"""The project copy sent to a Windows machine that should not read the share, and its journey there.

The archive is packed from real git checkouts and unpacked with the real tar, the transport runs
against stub ``ssh`` and ``scp`` programs, and the agent's own ``Expand-Source`` runs in pwsh.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tarfile
import textwrap
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.output import CapturingSink
from bmk.adapters.stagerunner.windows.gate import RESULT_MARKER, AgentRequest
from bmk.adapters.stagerunner.windows.settings import WindowsSettings, parse_windows_config
from bmk.adapters.stagerunner.windows.source_copy import pack_project
from bmk.adapters.stagerunner.windows.ssh_runner import AGENT_SCRIPT, SshRemoteRunner

if TYPE_CHECKING:
    from pathlib import Path

_MTIME = 1_700_000_000


def _git(cwd: Path, *arguments: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "init.defaultBranch=main"]
    ended = subprocess.run(["git", *identity, *arguments], cwd=cwd, capture_output=True, check=True)
    return ended.stdout.decode("utf-8")


def _project(tmp_path: Path) -> Path:
    """A checkout with a committed, an edited, a new, a deleted and an ignored file."""
    project = tmp_path / "share" / "demo"
    (project / "src").mkdir(parents=True)
    (project / ".gitignore").write_text(".env\n*.log\nuv.lock\n", encoding="utf-8")
    (project / "src" / "kept.py").write_text("old\n", encoding="utf-8")
    (project / "gone.py").write_text("x\n", encoding="utf-8")
    _git(project, "init", "--quiet")
    _git(project, "add", ".")
    _git(project, "commit", "--quiet", "-m", "first")
    (project / "src" / "kept.py").write_text("edited\n", encoding="utf-8")
    os.utime(project / "src" / "kept.py", (_MTIME, _MTIME))
    (project / "new.py").write_text("new\n", encoding="utf-8")
    (project / "gone.py").unlink()
    (project / "noise.log").write_text("noise\n", encoding="utf-8")
    (project / ".env").write_text("KEY=value\n", encoding="utf-8")
    (project / "uv.lock").write_text("lock\n", encoding="utf-8")
    return project


def _unpacked(project: Path, tmp_path: Path) -> Path:
    archive = tmp_path / "source.tar.gz"
    pack_project(project, archive)
    target = tmp_path / "unpacked"
    target.mkdir()
    subprocess.run(["tar", "-xf", str(archive), "-C", str(target)], check=True)
    return target


def _files(root: Path) -> list[str]:
    found = (path.relative_to(root) for path in root.rglob("*") if path.is_file())
    return sorted(path.as_posix() for path in found if path.parts[0] != ".git")


@pytest.mark.os_posix
def test_the_copy_is_the_work_tree_as_it_is_on_disk(tmp_path: Path) -> None:
    copy = _unpacked(_project(tmp_path), tmp_path)
    assert _files(copy) == [".env", ".gitignore", "new.py", "src/kept.py", "uv.lock"]
    assert (copy / "src" / "kept.py").read_text(encoding="utf-8") == "edited\n"
    assert int((copy / "src" / "kept.py").stat().st_mtime) == _MTIME


@pytest.mark.os_posix
@pytest.mark.parametrize("linked", [False, True], ids=["main checkout", "linked worktree"])
def test_git_answers_in_the_copy_without_the_history(tmp_path: Path, linked: bool) -> None:
    project = _project(tmp_path)
    _git(project, "add", "new.py")
    _git(project, "commit", "--quiet", "-m", "second")
    if linked:
        _git(project, "worktree", "add", "--quiet", str(tmp_path / "linked"))
        project = tmp_path / "linked"
    copy = _unpacked(project, tmp_path)
    assert (copy / ".git").is_dir()
    assert _git(copy, "rev-parse", "HEAD") == _git(project, "rev-parse", "HEAD")
    assert _git(copy, "ls-files") == _git(project, "ls-files")
    assert _git(copy, "rev-list", "--count", "HEAD").strip() == "1"
    assert _git(copy, "remote") == ""


@pytest.mark.os_posix
def test_a_project_outside_git_is_sent_without_a_git_directory(tmp_path: Path) -> None:
    project = tmp_path / "plain"
    project.mkdir()
    (project / "a.py").write_text("a\n", encoding="utf-8")
    copy = _unpacked(project, tmp_path)
    assert _files(copy) == ["a.py"]
    assert not (copy / ".git").exists()


def _stub(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _runner(tmp_path: Path) -> SshRemoteRunner:
    """Stub programs that keep every copied file and the agent's stdin in ``tmp_path / "far"``."""
    far = tmp_path / "far"
    far.mkdir()
    payload = json.dumps({"stage": "pytest", "rc": 0, "detail": ""}).encode()
    verdict = RESULT_MARKER + base64.b64encode(payload).decode()
    scp = f"import shutil, sys\nshutil.copy(sys.argv[-2], {str(far)!r} + '/' + sys.argv[-1].split(':')[1])\n"
    ssh = f"import sys\nopen({str(far / 'stdin')!r}, 'a').write(sys.stdin.read())\nprint({verdict!r})\n"
    return SshRemoteRunner(ssh=_stub(tmp_path / "ssh", ssh), scp=_stub(tmp_path / "scp", scp))


def _section(tmp_path: Path, **extra: object) -> dict[str, object]:
    return {
        "host": "winbox",
        "user": "builder",
        "ssh_key": str(tmp_path / "key"),
        "share_unc": "\\\\fileserver\\projects",
        "local_share_root": str(tmp_path / "share"),
        "password_file": str(tmp_path / "pw"),
        **extra,
    }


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


def _sent_request(tmp_path: Path) -> AgentRequest:
    encoded = (tmp_path / "far" / "stdin").read_text(encoding="utf-8").splitlines()[1]
    return AgentRequest.model_validate_json(base64.b64decode(encoded))


@pytest.mark.os_posix
def test_a_copy_host_gets_the_archive_and_its_name(tmp_path: Path) -> None:
    _project(tmp_path)
    settings = WindowsSettings.model_validate(_section(tmp_path, copy_hosts=["winbox"]))
    sink = CapturingSink()
    outcome = _runner(tmp_path)(settings, _request(), password="secret", sink=sink)
    assert outcome.result is not None
    name = _sent_request(tmp_path).source_archive
    assert name == "bmk-windows-source-0123456789abcdef.tar.gz"
    with tarfile.open(tmp_path / "far" / name) as tar:
        assert "src/kept.py" in tar.getnames()
    assert "sending the project to winbox" in sink.getvalue()


@pytest.mark.os_posix
def test_another_host_reads_the_share(tmp_path: Path) -> None:
    _project(tmp_path)
    settings = WindowsSettings.model_validate(_section(tmp_path))
    _runner(tmp_path)(settings, _request(), password="secret", sink=CapturingSink())
    assert _sent_request(tmp_path).source_archive == ""
    assert not list((tmp_path / "far").glob("*.tar.gz"))


@pytest.mark.os_posix
def test_a_copy_that_fails_leaves_the_run_unstarted(tmp_path: Path) -> None:
    _project(tmp_path)
    settings = WindowsSettings.model_validate(_section(tmp_path, copy_hosts=["winbox"]))
    scp = _stub(tmp_path / "scp", "import sys\nsys.exit(1)\n")
    asked = tmp_path / "asked"
    ssh = _stub(tmp_path / "ssh", f"import sys\nopen({str(asked)!r}, 'w').write(sys.argv[-1])\n")
    outcome = SshRemoteRunner(ssh=ssh, scp=scp)(settings, _request(), password="secret", sink=CapturingSink())
    assert (outcome.started, outcome.detail) == (False, "copying the project with scp failed (exit 1)")
    # A partly sent archive can hold the project's .env, and no agent is there to delete it.
    removal = asked.read_text(encoding="utf-8")
    assert removal.startswith("del /q ")
    assert "bmk-windows-source-0123456789abcdef.tar.gz" in removal


def _removal_after(tmp_path: Path, agent_run: str) -> list[str]:
    """Run with a copy where ssh does ``agent_run`` for the agent, and return the delete commands."""
    _project(tmp_path)
    settings = WindowsSettings.model_validate(_section(tmp_path, copy_hosts=["winbox"]))
    asked = tmp_path / "asked"
    ssh = _stub(
        tmp_path / "ssh",
        f"""
        import os, signal, sys
        if sys.argv[-1].startswith("del "):
            open({str(asked)!r}, "a").write(sys.argv[-1] + "\\n")
            sys.exit(0)
        {agent_run}
        """,
    )
    runner = SshRemoteRunner(ssh=ssh, scp=_stub(tmp_path / "scp", "import sys\nsys.exit(0)\n"))
    outcome = runner(settings, _request(), password="secret", sink=CapturingSink())
    assert outcome.result is None
    return asked.read_text(encoding="utf-8").splitlines() if asked.exists() else []


@pytest.mark.os_posix
def test_a_lost_connection_removes_the_archive(tmp_path: Path) -> None:
    """The agent may never have started, and only an agent deletes the archive by itself."""
    (removal,) = _removal_after(tmp_path, "sys.exit(255)")
    assert removal == ("del /q bmk-windows-agent-0123456789abcdef.ps1 bmk-windows-source-0123456789abcdef.tar.gz")


class _StopError(Exception):
    pass


class _StoppingSink(CapturingSink):
    def write(self, text: str) -> None:
        raise _StopError(text)


@pytest.mark.os_posix
def test_an_interrupted_run_removes_the_archive(tmp_path: Path) -> None:
    _project(tmp_path)
    settings = WindowsSettings.model_validate(_section(tmp_path, copy_hosts=["winbox"]))
    asked = tmp_path / "asked"
    ssh = _stub(tmp_path / "ssh", f"import sys\nopen({str(asked)!r}, 'a').write(sys.argv[-1])\n")
    runner = SshRemoteRunner(ssh=ssh, scp=_stub(tmp_path / "scp", "import sys\nsys.exit(0)\n"))
    with pytest.raises(_StopError, match="sending the project"):
        runner(settings, _request(), password="secret", sink=_StoppingSink())
    assert "bmk-windows-source-0123456789abcdef.tar.gz" in asked.read_text(encoding="utf-8")


@pytest.mark.os_agnostic
def test_a_run_can_be_narrowed_to_one_machine_by_hosts_alone(tmp_path: Path) -> None:
    """The user's configuration names every machine in all three keys; a project overrides one."""
    config = parse_windows_config(_section(tmp_path, hosts=["desk"], workday_host="home", copy_hosts=["desk", "home"]))
    assert config.problems == ()
    assert config.settings is not None
    assert config.settings.hosts == ("desk",)


@pytest.mark.os_agnostic
def test_the_agent_deletes_the_copy_and_needs_no_share_for_it() -> None:
    """The copy can hold the project's .env, so the agent's cleanup of it is pinned here."""
    script = AGENT_SCRIPT.read_text(encoding="utf-8")
    copied = script.split("function Invoke-CopiedGate {")[1].split("\nfunction ")[0]
    cleanup = copied.split("} finally {")[1]
    assert "Invoke-CopiedSourceRemoval -Path $source" in cleanup
    assert "Remove-Item -LiteralPath (Join-Path $PSScriptRoot $sent)" in script.split("} finally {")[-1]
    assert "if ($needsShare) {\n        $mapRc = Connect-Share" in script
