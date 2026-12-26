"""A folder build carried through a run: builder, asset name, cache and release notes."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.nuitka.cache import cache_key
from bmk.adapters.stagerunner.nuitka.plan import BuildPlan, ExecutablePlan
from bmk.adapters.stagerunner.nuitka.release import staged_asset
from bmk.adapters.stagerunner.nuitka.result import BuildResult, measure
from bmk.adapters.stagerunner.nuitka.run import BuiltAsset, run_builds
from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
from bmk.domain.enums import ExeForm, ExeOS
from bmk.domain.exe_target import ExeTarget

if TYPE_CHECKING:
    from pathlib import Path

_SETTINGS = NuitkaSettings.model_validate(
    {
        "python": "3.14",
        "nuitka": ">=4.4.1",
        "manylinux_image": "example.org/m:1",
        "debian_newest": "trixie",
    }
)


def _plan(*, form: ExeForm, dirty: bool = False) -> BuildPlan:
    return BuildPlan(
        targets=(ExeTarget.parse("windows-x86_64"), ExeTarget.parse("linux-x86_64-manylinux")),
        executables=(ExecutablePlan(entry="mytool", entry_point="mytool.cli:main"),),
        version="1.2.3",
        dirty=dirty,
        form=form,
    )


def _key(*, folder: str = "") -> str:
    return cache_key(
        "a" * 40, settings=_SETTINGS, entry="tool", entry_point="m:f", nuitka_args=("--lto=no",), folder=folder
    )


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("form", "dirty", "expected"),
    [
        (ExeForm.ONEFILE, False, ""),
        (ExeForm.FOLDER, False, "mytool-1.2.3"),
        (ExeForm.FOLDER, True, "mytool-1.2.3+dirty"),
    ],
)
def test_the_plan_names_the_folder_an_archive_unpacks_to(form: ExeForm, dirty: bool, expected: str) -> None:
    assert _plan(form=form, dirty=dirty).folder("mytool") == expected


@pytest.mark.os_agnostic
def test_a_onefile_build_keeps_the_cache_key_it_always_had() -> None:
    """The literal is the key bmk 3.43.1 computes; another one would rebuild every cached executable."""
    assert _key() == "aaaaaaaaaaaa-b576cfe5e4e371ed"


@pytest.mark.os_agnostic
def test_a_folder_build_never_shares_a_cache_entry_with_a_onefile_one() -> None:
    assert len({_key(), _key(folder="tool-1.2.3"), _key(folder="tool-1.2.4")}) == 3


@pytest.mark.os_agnostic
def test_each_archive_lands_under_its_asset_name(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "pyproject.toml").write_text("[project]\nname = 'mytool'\n", encoding="utf-8")

    def builder(target: ExeTarget, *, source_dir: Path, out_dir: Path, name: str) -> BuildResult:
        del source_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        windows = target.os is ExeOS.WINDOWS
        archive = out_dir / (f"{name}.zip" if windows else f"{name}.tar.gz")
        archive.write_bytes(target.name.encode())
        size, sha256 = measure(archive)
        return BuildResult(ok=True, path=archive, glibc="" if windows else "2.28", size=size, sha256=sha256)

    report = run_builds(
        _plan(form=ExeForm.FOLDER),
        project_dir=project,
        work_root=tmp_path / "work",
        out_dir=tmp_path / "dist",
        builder=builder,
        run_id="r1",
    )

    assert report.failed == ()
    assert {asset.path.name: asset.path.read_text(encoding="ascii") for asset in report.built} == {
        "mytool-1.2.3-windows-x86_64.zip": "windows-x86_64",
        "mytool-1.2.3-linux-x86_64-glibc2.28.tar.gz": "linux-x86_64-manylinux",
    }


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("target", "file", "glibc", "note"),
    [
        (
            "windows-x86_64",
            "mytool-1.2.3-windows-x86_64.zip",
            "",
            "`mytool-1.2.3-windows-x86_64.zip`: Windows x86_64; unpack it and run `mytool-1.2.3\\mytool.exe`",
        ),
        (
            "linux-x86_64-manylinux",
            "mytool-1.2.3-linux-x86_64-glibc2.28.tar.gz",
            "2.28",
            "`mytool-1.2.3-linux-x86_64-glibc2.28.tar.gz`: Linux x86_64, needs glibc 2.28 or newer "
            "(built on example.org/m:1); unpack it and run `mytool-1.2.3/mytool.bin`",
        ),
    ],
)
def test_the_release_notes_say_how_to_start_a_folder(
    tmp_path: Path, target: str, file: str, glibc: str, note: str
) -> None:
    asset = BuiltAsset("mytool", ExeTarget.parse(target), tmp_path / file, glibc, 3, "0" * 64)

    assert staged_asset(asset, _SETTINGS, folder="mytool-1.2.3").note == note
    assert "unpack" not in staged_asset(asset, _SETTINGS, folder="").note
