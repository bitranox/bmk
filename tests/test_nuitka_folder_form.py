"""``form = "folder"``: the table key, the archive's name and the plan that carries them."""

from __future__ import annotations

from typing import Any

import pytest

from bmk.adapters.stagerunner.helpers._toml_config import PyprojectConfig
from bmk.adapters.stagerunner.nuitka.plan import BuildPaths, BuildPlan, plan_build
from bmk.adapters.stagerunner.nuitka.settings import NuitkaProject, NuitkaSettings, load_nuitka_project
from bmk.domain.enums import ExeForm
from bmk.domain.errors import ConfigurationError, InvalidProjectVersionError
from bmk.domain.exe_target import ENTRY_NAME_MAX, ExeTarget, ExeTargetError, folder_asset_name

_SCRIPTS = {"mytool": "mytool.cli:main"}
_WINDOWS = "windows-x86_64"
_LINUX = "linux-x86_64-manylinux"


def _table(**keys: Any) -> NuitkaProject:
    project = load_nuitka_project({"nuitka": {"targets": [_WINDOWS], **keys}}, scripts=_SCRIPTS)
    assert project is not None
    return project


def _plan(*, table: dict[str, Any] | None, version: str = "1.2.3", requested: tuple[str, ...] = ()) -> BuildPlan:
    data: dict[str, Any] = {
        "project": {
            "name": "mytool",
            "version": version,
            "classifiers": ["Programming Language :: Python :: 3.15"],
            "scripts": _SCRIPTS,
        }
    }
    if table is not None:
        data["tool"] = {"bmk": {"nuitka": table}}
    return plan_build(
        PyprojectConfig.model_validate(data),
        requested=requested,
        entry="",
        dirty=False,
        settings=NuitkaSettings(),
        paths=BuildPaths(docker=True, windows=True),
    )


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("target", "glibc", "expected"),
    [
        (_WINDOWS, None, "mytool-1.2.3-windows-x86_64.zip"),
        (_LINUX, "2.28", "mytool-1.2.3-linux-x86_64-glibc2.28.tar.gz"),
    ],
)
def test_a_folder_is_named_after_its_archive(target: str, glibc: str | None, expected: str) -> None:
    name = folder_asset_name("mytool", "1.2.3", ExeTarget.parse(target), glibc=glibc, dirty=False)

    assert name == expected


@pytest.mark.os_agnostic
def test_the_longest_names_of_a_folder_still_make_a_file_name() -> None:
    target = ExeTarget.parse("linux-aarch64-debian")
    entry = "m" * ENTRY_NAME_MAX

    name = folder_asset_name(entry, "1" * 98, target, glibc="2.41", dirty=True)

    assert len(name) == 200
    with pytest.raises(ExeTargetError):
        folder_asset_name(entry, "1" * 99, target, glibc="2.41", dirty=True)


@pytest.mark.os_agnostic
def test_a_table_without_the_key_builds_onefile() -> None:
    assert _table().form is ExeForm.ONEFILE


@pytest.mark.os_agnostic
@pytest.mark.parametrize("form", list(ExeForm))
def test_the_key_chooses_the_form(form: ExeForm) -> None:
    assert _table(form=form.value).form is form


@pytest.mark.os_agnostic
@pytest.mark.parametrize("form", ["standalone", "Folder", "", True, ["folder"]])
def test_an_unknown_form_is_refused_with_the_two_it_can_be(form: object) -> None:
    with pytest.raises(ConfigurationError, match=r'form: must be "onefile" or "folder", not '):
        _table(form=form)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("argument", ["--output-folder-name=x", "--output-fo=x"])
@pytest.mark.parametrize("own", [False, True])
def test_a_folder_keeps_the_name_bmk_packs(argument: str, own: bool) -> None:
    args = {"nuitka-args": [argument]}
    keys: dict[str, Any] = {"executables": [{"entry": "mytool", **args}]} if own else args

    with pytest.raises(ConfigurationError, match=r'--output-fo\S* .*set by bmk .*form = "folder"'):
        _table(form="folder", **keys)
    assert _table(**keys).form is ExeForm.ONEFILE


@pytest.mark.os_agnostic
@pytest.mark.parametrize("argument", ["--mode=standalone", "--standalone", "--onefile"])
@pytest.mark.parametrize(
    ("form", "why"),
    [
        ("onefile", r"\(onefile, its own output directory and file name\)"),
        ("folder", r'\(form = "folder", its own output directory, folder and file name\)'),
    ],
)
def test_a_flag_for_the_form_is_refused_with_the_form_bmk_builds(argument: str, form: str, why: str) -> None:
    with pytest.raises(ConfigurationError, match=f"set by bmk {why}"):
        _table(form=form, **{"nuitka-args": [argument]})


@pytest.mark.os_agnostic
def test_the_plan_carries_the_form_of_the_table() -> None:
    table = {"targets": [_WINDOWS], "form": "folder"}

    assert _plan(table=table).form is ExeForm.FOLDER
    assert _plan(table=table, requested=(_LINUX,)).form is ExeForm.FOLDER
    assert _plan(table=None, requested=(_LINUX,)).form is ExeForm.ONEFILE


@pytest.mark.os_agnostic
def test_a_version_too_long_for_the_archive_is_refused_before_anything_builds() -> None:
    fits, too_long = "1." + "1" * 96, "1." + "1" * 97
    folder = {"targets": [_WINDOWS], "form": "folder"}

    assert _plan(table=folder, version=fits).version == fits
    assert _plan(table={"targets": [_WINDOWS]}, version=too_long).version == too_long
    with pytest.raises(InvalidProjectVersionError, match="at most 98 characters"):
        _plan(table=folder, version=too_long)
