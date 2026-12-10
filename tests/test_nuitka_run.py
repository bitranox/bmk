"""One build run: the source staged once, each target built, renamed to its asset name, cleaned up."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.nuitka.plan import BuildPlan, ExecutablePlan
from bmk.adapters.stagerunner.nuitka.result import BuildResult, measure
from bmk.adapters.stagerunner.nuitka.run import run_builds
from bmk.domain.enums import ExeOS
from bmk.domain.exe_target import ExeTarget

if TYPE_CHECKING:
    from pathlib import Path

_GLIBC = {"manylinux": "2.28", "manylinux_2_28": "2.28", "debian": "2.41"}


def _plan(*names: str, dirty: bool = False, entries: tuple[str, ...] = ("mytool",)) -> BuildPlan:
    return BuildPlan(
        targets=tuple(ExeTarget.parse(name) for name in names),
        executables=tuple(ExecutablePlan(entry=entry, entry_point="mytool.cli:main") for entry in entries),
        version="1.2.3",
        dirty=dirty,
    )


def _project(root: Path) -> Path:
    (root / "src" / "mytool").mkdir(parents=True)
    (root / "src" / "mytool" / "cli.py").write_text("def main(): pass\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname = 'mytool'\n", encoding="utf-8")
    return root


class _FakeBuilder:
    """Writes a binary named after the entry, or fails the targets it is told to."""

    def __init__(self, *, failing: tuple[str, ...] = ()) -> None:
        self.failing = failing
        self.seen: list[tuple[str, list[str]]] = []
        self.names: list[str] = []

    def __call__(self, target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        self.seen.append((target.name, sorted(p.relative_to(source_dir).as_posix() for p in source_dir.rglob("*.py"))))
        self.names.append(name)
        if target.name in self.failing:
            return BuildResult(ok=False, problem=f"{target.name} broke", tail=("last line",))
        out_dir.mkdir(parents=True, exist_ok=True)
        windows = target.os is ExeOS.WINDOWS
        binary = out_dir / (f"{name}.exe" if windows else name)
        binary.write_bytes(f"binary for {target.name}".encode())
        size, sha256 = measure(binary)
        glibc = "" if windows else _GLIBC[target.name.split("-", 2)[2]]
        return BuildResult(ok=True, path=binary, glibc=glibc, size=size, sha256=sha256)


@pytest.mark.os_agnostic
def test_each_target_lands_under_its_asset_name_with_its_facts(tmp_path: Path) -> None:
    builder = _FakeBuilder()

    report = run_builds(
        _plan("windows-x86_64", "linux-x86_64-debian"),
        project_dir=_project(tmp_path / "proj"),
        work_root=tmp_path / "work",
        out_dir=tmp_path / "dist",
        builder=builder,
        run_id="r1",
    )

    assert report.failed == ()
    assert [(a.target.name, a.path.name, a.glibc) for a in report.built] == [
        ("windows-x86_64", "mytool-1.2.3-windows-x86_64.exe", ""),
        ("linux-x86_64-debian", "mytool-1.2.3-linux-x86_64-glibc2.41", "2.41"),
    ]
    for asset in report.built:
        assert asset.path.parent == tmp_path / "dist"
        assert (asset.size, asset.sha256) == measure(asset.path)
    assert [seen for _, seen in builder.seen] == [["src/mytool/cli.py"], ["src/mytool/cli.py"]]


@pytest.mark.os_agnostic
def test_every_executable_is_built_for_every_target_under_its_own_name(tmp_path: Path) -> None:
    builder = _FakeBuilder()

    report = run_builds(
        _plan("windows-x86_64", "linux-x86_64-debian", entries=("mytool", "mytoolw")),
        project_dir=_project(tmp_path / "proj"),
        work_root=tmp_path / "work",
        out_dir=tmp_path / "dist",
        builder=builder,
        run_id="r1",
    )

    assert report.failed == ()
    assert [(a.entry, a.target.name, a.path.name) for a in report.built] == [
        ("mytool", "windows-x86_64", "mytool-1.2.3-windows-x86_64.exe"),
        ("mytool", "linux-x86_64-debian", "mytool-1.2.3-linux-x86_64-glibc2.41"),
        ("mytoolw", "windows-x86_64", "mytoolw-1.2.3-windows-x86_64.exe"),
        ("mytoolw", "linux-x86_64-debian", "mytoolw-1.2.3-linux-x86_64-glibc2.41"),
    ]
    assert builder.names == ["mytool", "mytool", "mytoolw", "mytoolw"]
    assert len(builder.seen) == 4


@pytest.mark.os_agnostic
def test_a_target_failing_for_one_executable_does_not_stop_the_next_executable(tmp_path: Path) -> None:
    report = run_builds(
        _plan("linux-x86_64-manylinux", "windows-x86_64", entries=("mytool", "mytoolw")),
        project_dir=_project(tmp_path / "proj"),
        work_root=tmp_path / "work",
        out_dir=tmp_path / "dist",
        builder=_FakeBuilder(failing=("linux-x86_64-manylinux",)),
        run_id="r1",
    )

    assert [(a.entry, a.target.name) for a in report.built] == [
        ("mytool", "windows-x86_64"),
        ("mytoolw", "windows-x86_64"),
    ]
    assert [(f.entry, f.target.name, f.problem) for f in report.failed] == [
        ("mytool", "linux-x86_64-manylinux", "linux-x86_64-manylinux broke"),
        ("mytoolw", "linux-x86_64-manylinux", "linux-x86_64-manylinux broke"),
    ]


@pytest.mark.os_agnostic
def test_a_dirty_tree_marks_every_asset(tmp_path: Path) -> None:
    report = run_builds(
        _plan("windows-x86_64", dirty=True),
        project_dir=_project(tmp_path / "proj"),
        work_root=tmp_path / "work",
        out_dir=tmp_path / "dist",
        builder=_FakeBuilder(),
        run_id="r1",
    )

    assert report.built[0].path.name == "mytool-1.2.3+dirty-windows-x86_64.exe"


@pytest.mark.os_agnostic
def test_a_failed_target_is_reported_and_the_others_still_build(tmp_path: Path) -> None:
    report = run_builds(
        _plan("linux-x86_64-manylinux", "windows-x86_64"),
        project_dir=_project(tmp_path / "proj"),
        work_root=tmp_path / "work",
        out_dir=tmp_path / "dist",
        builder=_FakeBuilder(failing=("linux-x86_64-manylinux",)),
        run_id="r1",
    )

    assert [a.target.name for a in report.built] == ["windows-x86_64"]
    assert [(f.target.name, f.problem, f.tail) for f in report.failed] == [
        ("linux-x86_64-manylinux", "linux-x86_64-manylinux broke", ("last line",))
    ]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("result", "problem"),
    [
        (BuildResult(ok=False, glibc="", problem="smoke failed"), "smoke failed"),
        (BuildResult(ok=True, glibc="2.41"), "windows asset takes no glibc"),
    ],
    ids=["not-ok-despite-a-binary", "windows-with-a-glibc"],
)
def test_a_result_that_cannot_be_published_is_reported_not_published(
    tmp_path: Path, result: BuildResult, problem: str
) -> None:
    def builder(target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        binary = out_dir / f"{name}.exe"
        binary.write_bytes(b"MZ")
        return replace(result, path=binary)

    report = run_builds(
        _plan("windows-x86_64"),
        project_dir=_project(tmp_path / "proj"),
        work_root=tmp_path / "work",
        out_dir=tmp_path / "dist",
        builder=builder,
        run_id="r1",
    )

    assert report.built == ()
    assert problem in report.failed[0].problem
    assert list((tmp_path / "dist").iterdir()) == []


@pytest.mark.os_agnostic
def test_two_targets_with_the_same_asset_name_never_overwrite_each_other(tmp_path: Path) -> None:
    report = run_builds(
        _plan("linux-x86_64-manylinux", "linux-x86_64-manylinux_2_28"),
        project_dir=_project(tmp_path / "proj"),
        work_root=tmp_path / "work",
        out_dir=tmp_path / "dist",
        builder=_FakeBuilder(),
        run_id="r1",
    )

    assert [a.target.name for a in report.built] == ["linux-x86_64-manylinux"]
    assert report.built[0].path.read_bytes() == b"binary for linux-x86_64-manylinux"
    assert [(f.target.name, f.problem) for f in report.failed] == [
        (
            "linux-x86_64-manylinux_2_28",
            "its asset mytool-1.2.3-linux-x86_64-glibc2.28 is the one linux-x86_64-manylinux already produced",
        )
    ]


@pytest.mark.os_agnostic
def test_the_work_directory_is_removed_after_success_and_failure(tmp_path: Path) -> None:
    for failing in ((), ("windows-x86_64",)):
        run_builds(
            _plan("windows-x86_64"),
            project_dir=_project(tmp_path / f"proj{len(failing)}"),
            work_root=tmp_path / "work",
            out_dir=tmp_path / "dist",
            builder=_FakeBuilder(failing=failing),
            run_id=f"r{len(failing)}",
        )

    assert list((tmp_path / "work").iterdir()) == []


@pytest.mark.os_agnostic
def test_the_work_directory_is_removed_when_a_builder_raises(tmp_path: Path) -> None:
    def broken(target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        run_builds(
            _plan("windows-x86_64"),
            project_dir=_project(tmp_path / "proj"),
            work_root=tmp_path / "work",
            out_dir=tmp_path / "dist",
            builder=broken,
            run_id="r1",
        )

    assert list((tmp_path / "work").iterdir()) == []
