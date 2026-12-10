"""A release's executables: built by the release's first stage, attached by the release stage.

Real git repositories with a bare remote throughout, as in test_release_requires_test_all.py. The
builds come from a fake builder at the TargetBuilder port; gh is a fake script first on PATH that
logs every call, so the release talks to it exactly as it talks to the real one.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.helpers import _release
from bmk.adapters.stagerunner.helpers import _testall_record as record
from bmk.adapters.stagerunner.model import StageContext
from bmk.adapters.stagerunner.nuitka.command import Machine
from bmk.adapters.stagerunner.nuitka.release import ReleaseBuildAction
from bmk.adapters.stagerunner.nuitka.result import BuildResult, measure
from bmk.adapters.stagerunner.nuitka.staged import ReleaseAssetsError, read_staged, release_notes, release_staging_dir
from bmk.adapters.stagerunner.output import CapturingSink
from bmk.domain.enums import ToolOutputFormat

if TYPE_CHECKING:
    from collections.abc import Callable

    from bmk.domain.exe_target import ExeTarget

_PYPROJECT = """\
[project]
name = "mytool"
version = "1.2.3"
classifiers = ["Programming Language :: Python :: 3.15"]

[project.scripts]
mytool = "mytool.cli:main"
"""
_TABLE = '\n[tool.bmk.nuitka]\ntargets = ["linux-x86_64-manylinux", "linux-x86_64-debian"]\n'
_TWO_EXECUTABLES = (
    _PYPROJECT.replace('mytool = "mytool.cli:main"\n', 'mytool = "mytool.cli:main"\nmytoolw = "mytool.cli:main"\n')
    + _TABLE
    + 'executables = [{ entry = "mytool" }, { entry = "mytoolw", nuitka-args = ["--windows-console-mode=disable"] }]\n'
)
_MANYLINUX = "mytool-1.2.3-linux-x86_64-glibc2.28"
_DEBIAN = "mytool-1.2.3-linux-x86_64-glibc2.41"


class _FakeBuilder:
    """Writes ``<out>/<name>`` holding the executable's and the target's name; fails the targets it is told to."""

    def __init__(self, *, failing: tuple[str, ...] = ()) -> None:
        self.failing = failing
        self.calls: list[str] = []

    def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        del source_dir
        self.calls.append(target.name)
        if target.name in self.failing:
            return BuildResult(ok=False, problem="compiler exploded", tail=("cc: error",))
        out_dir.mkdir(parents=True, exist_ok=True)
        binary = out_dir / name
        binary.write_bytes(f"{name} {target.name}".encode())
        size, sha256 = measure(binary)
        glibc = "2.28" if target.name.endswith("manylinux") else "2.41"
        return BuildResult(ok=True, path=binary, glibc=glibc, size=size, sha256=sha256)


def _project(root: Path, run_git: Callable[..., None], *, table: bool = True, pyproject: str = "") -> Path:
    (root / "src" / "mytool").mkdir(parents=True)
    (root / "src" / "mytool" / "cli.py").write_text("def main(): pass\n", encoding="utf-8")
    text = pyproject or _PYPROJECT + (_TABLE if table else "")
    (root / "pyproject.toml").write_text(text, encoding="utf-8")
    run_git("add", "-A")
    run_git("commit", "-q", "-m", "init")
    return root


def _passed_test_all(project: Path) -> None:
    tree = record.clean_tree(project)
    assert tree is not None
    record.record_pass(project, tree)


def _ctx(project: Path) -> StageContext:
    return StageContext(
        project_dir=project,
        args=(),
        output_format=ToolOutputFormat.JSON,
        python_cmd=sys.executable,
        package_name="",
        env={},
        show_warnings=False,
    )


def _stage(builder: _FakeBuilder, *, gh: bool = True) -> ReleaseBuildAction:
    return ReleaseBuildAction(
        machine=lambda: Machine(docker=True, uv_binary=Path("uv"), builder=builder), gh_available=lambda: gh
    )


def _run_stage(project: Path, builder: _FakeBuilder, *, gh: bool = True) -> tuple[int, str]:
    sink = CapturingSink()
    code = _stage(builder, gh=gh)(_ctx(project), sink)
    return code, sink.getvalue()


# ---------------------------------------------------------------------------
# The build stage
# ---------------------------------------------------------------------------


@pytest.mark.os_agnostic
def test_a_project_without_the_table_passes_the_stage_untouched(
    tmp_path: Path, git_project: Callable[..., None]
) -> None:
    project = _project(tmp_path, git_project, table=False)

    def no_machine() -> Machine:
        raise AssertionError("a project without the table must not look at the machine")

    code = ReleaseBuildAction(machine=no_machine, gh_available=lambda: False)(_ctx(project), CapturingSink())

    staging = release_staging_dir(project)
    assert code == 0
    assert staging is not None
    assert not staging.exists()


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("setup", "gh", "said"),
    [
        ("none", False, "gh is not on PATH"),
        ("untracked", True, "a release builds its executables from a clean tree"),
        ("untested", True, "make test-all"),
    ],
    ids=["no-gh", "untracked-file", "no-test-all-pass"],
)
def test_the_stage_refuses_before_building_anything(
    tmp_path: Path, git_project: Callable[..., None], setup: str, gh: bool, said: str
) -> None:
    project = _project(tmp_path, git_project)
    if setup != "untested":
        _passed_test_all(project)
    if setup == "untracked":
        (project / "notes.txt").write_text("x", encoding="utf-8")
    builder = _FakeBuilder()

    code, printed = _run_stage(project, builder, gh=gh)

    assert code == 1
    assert said in printed
    assert printed.endswith("[release] nothing was pushed or tagged\n")
    assert builder.calls == []


@pytest.mark.os_agnostic
def test_the_stage_builds_every_target_and_stages_the_manifest(
    tmp_path: Path, git_project: Callable[..., None]
) -> None:
    project = _project(tmp_path, git_project)
    _passed_test_all(project)

    code, printed = _run_stage(project, _FakeBuilder())

    staging = release_staging_dir(project)
    assert staging is not None
    assert code == 0
    assert printed == f"[release] built the executables for 1.2.3: {_MANYLINUX}, {_DEBIAN}\n"
    assert sorted(p.name for p in staging.iterdir()) == sorted([_MANYLINUX, _DEBIAN, "SHA256SUMS", "release.json"])
    sums = (staging / "SHA256SUMS").read_text(encoding="ascii").splitlines()
    assert sums == [f"{measure(staging / name)[1]}  {name}" for name in (_MANYLINUX, _DEBIAN)]
    staged = read_staged(project, version="1.2.3")
    assert staged is not None
    assert [a.note for a in staged[0].assets] == [
        f"`{_MANYLINUX}`: Linux x86_64, needs glibc 2.28 or newer (built on quay.io/pypa/manylinux_2_28_x86_64)",
        f"`{_DEBIAN}`: Linux x86_64, needs glibc 2.41 or newer (built on python:3.15-slim-trixie)",
    ]
    assert staged[1] == [staging / _MANYLINUX, staging / _DEBIAN, staging / "SHA256SUMS"]


@pytest.mark.os_agnostic
def test_a_failed_target_stops_the_release_and_stages_no_manifest(
    tmp_path: Path, git_project: Callable[..., None]
) -> None:
    project = _project(tmp_path, git_project)
    _passed_test_all(project)

    code, printed = _run_stage(project, _FakeBuilder(failing=("linux-x86_64-debian",)))

    staging = release_staging_dir(project)
    assert staging is not None
    assert code == 1
    assert printed == (
        "[release] linux-x86_64-debian failed: compiler exploded\n"
        "[release]   | cc: error\n"
        "[release] nothing was pushed or tagged\n"
    )
    assert not (staging / "release.json").exists()


@pytest.mark.os_agnostic
def test_the_stage_builds_every_executable_for_every_target_into_one_manifest(
    tmp_path: Path, git_project: Callable[..., None]
) -> None:
    project = _project(tmp_path, git_project, pyproject=_TWO_EXECUTABLES)
    _passed_test_all(project)
    window_manylinux = _MANYLINUX.replace("mytool-", "mytoolw-")
    window_debian = _DEBIAN.replace("mytool-", "mytoolw-")
    files = [_MANYLINUX, _DEBIAN, window_manylinux, window_debian]

    code, printed = _run_stage(project, _FakeBuilder())

    staging = release_staging_dir(project)
    assert staging is not None
    assert code == 0
    assert printed == f"[release] built the executables for 1.2.3: {', '.join(files)}\n"
    manifest = json.loads((staging / "release.json").read_text(encoding="utf-8"))
    assert sorted(manifest) == ["assets", "tree", "version"]
    assert [sorted(asset) for asset in manifest["assets"]] == [["file", "note", "sha256", "size", "target"]] * 4
    assert [(asset["file"], asset["target"]) for asset in manifest["assets"]] == [
        (_MANYLINUX, "linux-x86_64-manylinux"),
        (_DEBIAN, "linux-x86_64-debian"),
        (window_manylinux, "linux-x86_64-manylinux"),
        (window_debian, "linux-x86_64-debian"),
    ]
    staged = read_staged(project, version="1.2.3")
    assert staged is not None
    assert staged[1] == [*(staging / name for name in files), staging / "SHA256SUMS"]
    assert [(staging / name).read_bytes() for name in files] == [
        b"mytool linux-x86_64-manylinux",
        b"mytool linux-x86_64-debian",
        b"mytoolw linux-x86_64-manylinux",
        b"mytoolw linux-x86_64-debian",
    ]
    notes = release_notes("v1.2.3", staged[0]).splitlines()
    assert [line.split("`")[1] for line in notes if line.startswith("- ")] == files


@pytest.mark.os_agnostic
def test_a_failed_build_names_its_executable_when_the_release_builds_several(
    tmp_path: Path, git_project: Callable[..., None]
) -> None:
    project = _project(tmp_path, git_project, pyproject=_TWO_EXECUTABLES)
    _passed_test_all(project)

    code, printed = _run_stage(project, _FakeBuilder(failing=("linux-x86_64-debian",)))

    assert code == 1
    assert printed == (
        "[release] mytool linux-x86_64-debian failed: compiler exploded\n"
        "[release]   | cc: error\n"
        "[release] mytoolw linux-x86_64-debian failed: compiler exploded\n"
        "[release]   | cc: error\n"
        "[release] nothing was pushed or tagged\n"
    )


# ---------------------------------------------------------------------------
# Reading the staged executables back
# ---------------------------------------------------------------------------


@pytest.mark.os_agnostic
def test_a_project_without_the_table_has_nothing_to_attach(tmp_path: Path, git_project: Callable[..., None]) -> None:
    project = _project(tmp_path, git_project, table=False)

    assert read_staged(project, version="1.2.3") is None


@pytest.mark.os_agnostic
def test_nothing_staged_for_a_project_with_the_table_is_refused(
    tmp_path: Path, git_project: Callable[..., None]
) -> None:
    project = _project(tmp_path, git_project)

    with pytest.raises(ReleaseAssetsError, match="no executables are staged"):
        read_staged(project, version="1.2.3")


@pytest.mark.os_agnostic
def test_executables_staged_for_an_earlier_commit_are_refused(tmp_path: Path, git_project: Callable[..., None]) -> None:
    project = _project(tmp_path, git_project)
    _passed_test_all(project)
    _run_stage(project, _FakeBuilder())
    (project / "src" / "mytool" / "cli.py").write_text("def main(): return 1\n", encoding="utf-8")
    git_project("commit", "-qam", "later")

    with pytest.raises(ReleaseAssetsError, match=re.escape("not for 1.2.3 from this commit's tree")):
        read_staged(project, version="1.2.3")


@pytest.mark.os_agnostic
def test_a_staged_executable_that_changed_is_refused(tmp_path: Path, git_project: Callable[..., None]) -> None:
    project = _project(tmp_path, git_project)
    _passed_test_all(project)
    _run_stage(project, _FakeBuilder())
    staging = release_staging_dir(project)
    assert staging is not None
    (staging / _DEBIAN).write_bytes(b"swapped")

    with pytest.raises(ReleaseAssetsError, match="changed or vanished"):
        read_staged(project, version="1.2.3")


# ---------------------------------------------------------------------------
# The release, end to end with a fake gh
# ---------------------------------------------------------------------------


_FAKE_GH = """\
import json, os, sys
with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["release", "view"]:
    sys.exit(0 if os.path.exists(os.environ["FAKE_GH_LOG"] + ".created") else 1)
if sys.argv[1:3] == ["release", "create"]:
    open(os.environ["FAKE_GH_LOG"] + ".created", "w").close()
if sys.argv[1:3] == ["release", "upload"]:
    sys.exit(int(os.environ.get("FAKE_GH_UPLOAD_RC", "0")))
"""


@pytest.fixture
def fake_gh(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A ``gh`` first on PATH that logs each call as a JSON list; returns the log."""
    bin_dir = tmp_path_factory.mktemp("fake-gh")
    gh = bin_dir / "gh"
    gh.write_text(f"#!{sys.executable}\n{_FAKE_GH}", encoding="utf-8")
    gh.chmod(0o755)
    log = bin_dir / "calls.jsonl"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    return log


def _calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _bare_remote(project: Path, run_git: Callable[..., None]) -> Path:
    remote = project.parent / f"{project.name}-remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], capture_output=True, check=True)
    run_git("remote", "add", "origin", str(remote))
    return remote


def _remote_tags(remote: Path) -> list[str]:
    done = subprocess.run(["git", "-C", str(remote), "tag"], capture_output=True, encoding="utf-8", check=True)
    return done.stdout.split()


@pytest.mark.os_posix
def test_the_release_attaches_the_staged_executables_with_notes_and_checksums(
    tmp_path: Path, git_project: Callable[..., None], fake_gh: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, git_project)
    remote = _bare_remote(project, git_project)
    _passed_test_all(project)
    monkeypatch.chdir(project)
    assert _run_stage(project, _FakeBuilder())[0] == 0

    assert _release.release(project_dir=project, remote="origin") == 0

    staging = release_staging_dir(project)
    assert staging is not None
    calls = _calls(fake_gh)
    create = next(c for c in calls if c[:2] == ["release", "create"])
    assert create[:5] == ["release", "create", "v1.2.3", "-t", "v1.2.3"]
    assert f"`{_MANYLINUX}`: Linux x86_64, needs glibc 2.28 or newer" in create[6]
    assert calls[-1] == [
        "release",
        "upload",
        "v1.2.3",
        str(staging / _MANYLINUX),
        str(staging / _DEBIAN),
        str(staging / "SHA256SUMS"),
        "--clobber",
    ]
    assert _remote_tags(remote) == ["v1.2.3"]


@pytest.mark.os_posix
def test_a_release_with_nothing_staged_is_refused_before_pushing_or_tagging(
    tmp_path: Path,
    git_project: Callable[..., None],
    fake_gh: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = _project(tmp_path, git_project)
    remote = _bare_remote(project, git_project)
    _passed_test_all(project)
    monkeypatch.chdir(project)

    assert _release.release(project_dir=project, remote="origin") == 1

    assert "no executables are staged" in capsys.readouterr().err
    assert _remote_tags(remote) == []
    assert _calls(fake_gh) == []


@pytest.mark.os_posix
def test_a_failed_upload_fails_the_release_and_running_it_again_uploads_from_the_cache(
    tmp_path: Path,
    git_project: Callable[..., None],
    fake_gh: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = _project(tmp_path, git_project)
    _bare_remote(project, git_project)
    _passed_test_all(project)
    monkeypatch.chdir(project)
    builder = _FakeBuilder()
    assert _run_stage(project, builder)[0] == 0
    monkeypatch.setenv("FAKE_GH_UPLOAD_RC", "1")

    assert _release.release(project_dir=project, remote="origin") == 1
    assert "make release again uploads them" in capsys.readouterr().err

    monkeypatch.setenv("FAKE_GH_UPLOAD_RC", "0")
    assert _run_stage(project, builder)[0] == 0
    assert _release.release(project_dir=project, remote="origin") == 0

    assert len(builder.calls) == 2
    uploads = [c for c in _calls(fake_gh) if c[:2] == ["release", "upload"]]
    assert len(uploads) == 2
    assert any(c[:2] == ["release", "edit"] for c in _calls(fake_gh))
