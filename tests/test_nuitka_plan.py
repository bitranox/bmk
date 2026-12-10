"""The build plan: which targets, which entry, which version, and every refusal before anything builds."""

from __future__ import annotations

from typing import Any

import pytest

from bmk.adapters.stagerunner.helpers._toml_config import PyprojectConfig
from bmk.adapters.stagerunner.nuitka.plan import BuildPaths, BuildPlan, ExecutablePlan, plan_build
from bmk.adapters.stagerunner.nuitka.settings import NuitkaSettings
from bmk.domain.errors import ConfigurationError, InvalidProjectVersionError, RefusalError
from bmk.domain.exe_target import ExeTarget

_ALL_PATHS = BuildPaths(docker=True, windows=True)
_CLASSIFIERS = ["Programming Language :: Python :: 3.14", "Programming Language :: Python :: 3.15"]


def _config(
    *, table: dict[str, Any] | None = None, classifiers: list[str] | None = None, version: str = "1.2.3"
) -> PyprojectConfig:
    data: dict[str, Any] = {
        "project": {
            "name": "mytool",
            "version": version,
            "classifiers": _CLASSIFIERS if classifiers is None else classifiers,
            "scripts": {"mytool": "mytool.cli:main", "mytool-admin": "mytool.admin:main", "mytoolw": "mytool.gui:main"},
        },
    }
    if table is not None:
        data["tool"] = {"bmk": {"nuitka": table}}
    return PyprojectConfig.model_validate(data)


def _targets(*names: str) -> tuple[ExeTarget, ...]:
    return tuple(ExeTarget.parse(name) for name in names)


def _only(plan: BuildPlan) -> ExecutablePlan:
    assert len(plan.executables) == 1
    return plan.executables[0]


@pytest.mark.os_agnostic
def test_the_table_decides_targets_entry_and_extra_arguments() -> None:
    table = {
        "targets": ["windows-x86_64", "linux-x86_64-manylinux"],
        "entry": "mytool-admin",
        "nuitka-args": ["--lto=no"],
    }

    plan = plan_build(
        _config(table=table), requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
    )

    assert plan.targets == _targets("windows-x86_64", "linux-x86_64-manylinux")
    assert (_only(plan).entry, _only(plan).entry_point) == ("mytool-admin", "mytool.admin:main")
    assert _only(plan).nuitka_args == ("--include-package-data=mytool", "--lto=no")
    assert (plan.version, plan.dirty) == ("1.2.3", False)


_TWO_EXECUTABLES = {
    "targets": ["windows-x86_64", "linux-x86_64-manylinux"],
    "nuitka-args": ["--enable-plugin=tk-inter"],
    "executables": [{"entry": "mytool"}, {"entry": "mytoolw", "nuitka-args": ["--windows-console-mode=disable"]}],
}
_DATA = "--include-package-data=mytool"
_SHARED = "--enable-plugin=tk-inter"
_WINDOW = "--windows-console-mode=disable"


@pytest.mark.os_agnostic
def test_every_listed_executable_gets_the_shared_arguments_then_its_own() -> None:
    plan = plan_build(
        _config(table=_TWO_EXECUTABLES),
        requested=(),
        entry="",
        dirty=False,
        settings=NuitkaSettings(),
        paths=_ALL_PATHS,
    )

    assert plan.targets == _targets("windows-x86_64", "linux-x86_64-manylinux")
    assert plan.executables == (
        ExecutablePlan(entry="mytool", entry_point="mytool.cli:main", nuitka_args=(_DATA, _SHARED)),
        ExecutablePlan(entry="mytoolw", entry_point="mytool.gui:main", nuitka_args=(_DATA, _SHARED, _WINDOW)),
    )


@pytest.mark.os_agnostic
def test_an_executable_s_own_package_data_flag_replaces_bmk_s_for_that_executable_only() -> None:
    own = "--include-package-data=mytool:*.toml"
    table = {
        "targets": ["windows-x86_64"],
        "executables": [{"entry": "mytool"}, {"entry": "mytoolw", "nuitka-args": [own]}],
    }

    plan = plan_build(
        _config(table=table), requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
    )

    assert [executable.nuitka_args for executable in plan.executables] == [(_DATA,), (own,)]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        (
            "mytoolw",
            ExecutablePlan(entry="mytoolw", entry_point="mytool.gui:main", nuitka_args=(_DATA, _SHARED, _WINDOW)),
        ),
        ("mytool", ExecutablePlan(entry="mytool", entry_point="mytool.cli:main", nuitka_args=(_DATA, _SHARED))),
        (
            "mytool-admin",
            ExecutablePlan(entry="mytool-admin", entry_point="mytool.admin:main", nuitka_args=(_DATA, _SHARED)),
        ),
    ],
    ids=["listed-with-own-args", "listed-without-own-args", "not-listed"],
)
def test_an_explicit_entry_builds_that_executable_alone(entry: str, expected: ExecutablePlan) -> None:
    plan = plan_build(
        _config(table=_TWO_EXECUTABLES),
        requested=(),
        entry=entry,
        dirty=False,
        settings=NuitkaSettings(),
        paths=_ALL_PATHS,
    )

    assert plan.executables == (expected,)


@pytest.mark.os_agnostic
def test_the_entry_package_s_data_files_are_included_by_default() -> None:
    plan = plan_build(
        _config(table={"targets": ["windows-x86_64"]}),
        requested=(),
        entry="",
        dirty=False,
        settings=NuitkaSettings(),
        paths=_ALL_PATHS,
    )

    assert _only(plan).nuitka_args == ("--include-package-data=mytool",)


@pytest.mark.os_agnostic
def test_include_package_data_false_leaves_the_package_data_out() -> None:
    table = {"targets": ["windows-x86_64"], "include-package-data": False, "nuitka-args": ["--lto=no"]}

    plan = plan_build(
        _config(table=table), requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
    )

    assert _only(plan).nuitka_args == ("--lto=no",)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "own",
    ["--include-package-data=mytool", "--include-package-data=mytool:*.toml"],
    ids=["whole-package", "with-pattern"],
)
def test_a_project_that_names_its_package_data_itself_gets_no_second_flag(own: str) -> None:
    table = {"targets": ["windows-x86_64"], "nuitka-args": [own]}

    plan = plan_build(
        _config(table=table), requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
    )

    assert _only(plan).nuitka_args == (own,)


@pytest.mark.os_agnostic
def test_another_package_s_data_flag_does_not_replace_the_entry_package_s() -> None:
    table = {"targets": ["windows-x86_64"], "nuitka-args": ["--include-package-data=mytoolkit"]}

    plan = plan_build(
        _config(table=table), requested=(), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
    )

    assert _only(plan).nuitka_args == ("--include-package-data=mytool", "--include-package-data=mytoolkit")


@pytest.mark.os_agnostic
def test_requested_targets_replace_the_table_and_keep_its_entry() -> None:
    table = {"targets": ["windows-x86_64"], "entry": "mytool-admin"}

    plan = plan_build(
        _config(table=table),
        requested=("linux-x86_64-debian-bookworm",),
        entry="",
        dirty=True,
        settings=NuitkaSettings(),
        paths=_ALL_PATHS,
    )

    assert plan.targets == _targets("linux-x86_64-debian-bookworm")
    assert (_only(plan).entry, plan.dirty) == ("mytool-admin", True)


@pytest.mark.os_agnostic
def test_a_project_without_the_table_builds_a_requested_target_from_its_first_script() -> None:
    plan = plan_build(
        _config(), requested=("windows-x86_64",), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
    )

    assert (_only(plan).entry, _only(plan).entry_point) == ("mytool", "mytool.cli:main")
    assert _only(plan).nuitka_args == ("--include-package-data=mytool",)


@pytest.mark.os_agnostic
def test_an_explicit_entry_wins_over_the_table() -> None:
    plan = plan_build(
        _config(table={"targets": ["windows-x86_64"], "entry": "mytool-admin"}),
        requested=(),
        entry="mytool",
        dirty=False,
        settings=NuitkaSettings(),
        paths=_ALL_PATHS,
    )

    assert _only(plan).entry_point == "mytool.cli:main"


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("requested", "entry", "match"),
    [
        ((), "", "no targets"),
        (("linux-x86_64",), "", "linux-x86_64"),
        (("windows-x86_64", "windows-x86_64"), "", "twice"),
        (("windows-x86_64",), "nope", "'nope' is not in"),
    ],
    ids=["no-targets", "malformed", "duplicate", "unknown-entry"],
)
def test_a_bad_request_is_a_configuration_refusal(requested: tuple[str, ...], entry: str, match: str) -> None:
    with pytest.raises(ConfigurationError, match=match):
        plan_build(
            _config(), requested=requested, entry=entry, dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
        )


@pytest.mark.os_agnostic
def test_a_project_without_the_build_minor_is_refused() -> None:
    config = _config(classifiers=["Programming Language :: Python :: 3.14"])

    with pytest.raises(RefusalError, match=r"compiled only on Python 3\.15"):
        plan_build(
            config, requested=("windows-x86_64",), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
        )


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("target", "paths", "reason"),
    [
        ("linux-aarch64-manylinux", _ALL_PATHS, "aarch64"),
        ("windows-aarch64", _ALL_PATHS, "aarch64"),
        ("linux-x86_64-debian", BuildPaths(docker=False, windows=True), "docker"),
        ("windows-x86_64", BuildPaths(docker=True, windows=False), "[windows]"),
    ],
    ids=["linux-arm", "windows-arm", "no-docker", "no-windows-host"],
)
def test_a_target_without_a_build_path_here_is_refused_by_name(target: str, paths: BuildPaths, reason: str) -> None:
    with pytest.raises(RefusalError) as caught:
        plan_build(_config(), requested=(target,), entry="", dirty=False, settings=NuitkaSettings(), paths=paths)

    assert target in str(caught.value)
    assert reason in str(caught.value)


@pytest.mark.os_agnostic
def test_a_refused_windows_section_is_named_with_its_problems_not_as_missing() -> None:
    paths = BuildPaths(docker=True, windows=False, windows_refused=("windows.host: field required",))

    with pytest.raises(RefusalError) as caught:
        plan_build(
            _config(), requested=("windows-x86_64",), entry="", dirty=False, settings=NuitkaSettings(), paths=paths
        )

    assert str(caught.value) == (
        "no build path on this machine for: windows-x86_64 "
        "(bmk's [windows] section is refused: windows.host: field required)"
    )


@pytest.mark.os_agnostic
def test_every_unbuildable_target_is_named_in_one_refusal() -> None:
    with pytest.raises(RefusalError) as caught:
        plan_build(
            _config(),
            requested=("windows-x86_64", "linux-aarch64-debian", "linux-x86_64-manylinux"),
            entry="",
            dirty=False,
            settings=NuitkaSettings(),
            paths=BuildPaths(docker=False, windows=True),
        )

    assert "linux-aarch64-debian" in str(caught.value)
    assert "linux-x86_64-manylinux" in str(caught.value)
    assert "windows-x86_64" not in str(caught.value)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("version", "match"),
    [("", "no version found"), ("1.0/../../evil", "not a PEP 440 version"), ("v1.0.0", "write it as")],
    ids=["empty", "path", "non-canonical"],
)
def test_a_version_bmk_will_not_release_is_refused_before_anything_builds(version: str, match: str) -> None:
    """The version names every executable, so it must be one bmk would also tag and release."""
    with pytest.raises(InvalidProjectVersionError, match=match):
        plan_build(
            _config(version=version),
            requested=("windows-x86_64",),
            entry="",
            dirty=False,
            settings=NuitkaSettings(),
            paths=_ALL_PATHS,
        )


#: Canonical PEP 440 versions bmk would release that no asset name can carry: an epoch's ``!`` is
#: outside the file-name characters, and 107 characters is past what a 64-character entry leaves.
_VERSION_WITH_EPOCH = "1!1.2.3"
_VERSION_TOO_LONG = "1." + "0." * 52 + "1"
_VERSION_LONGEST = "1." + "0." * 51 + "1"


@pytest.mark.os_agnostic
@pytest.mark.parametrize("version", [_VERSION_WITH_EPOCH, _VERSION_TOO_LONG], ids=["epoch", "107-characters"])
def test_a_version_that_cannot_name_a_file_is_refused_before_anything_builds(version: str) -> None:
    """The asset name pattern would refuse it only after the build, so the plan refuses it first."""
    with pytest.raises(InvalidProjectVersionError, match=r"cannot name an executable's files"):
        plan_build(
            _config(version=version),
            requested=("windows-x86_64",),
            entry="",
            dirty=False,
            settings=NuitkaSettings(),
            paths=_ALL_PATHS,
        )


@pytest.mark.os_agnostic
def test_the_longest_version_an_asset_name_carries_is_planned() -> None:
    assert len(_VERSION_LONGEST) == 105

    plan = plan_build(
        _config(version=_VERSION_LONGEST),
        requested=("windows-x86_64",),
        entry="",
        dirty=False,
        settings=NuitkaSettings(),
        paths=_ALL_PATHS,
    )

    assert plan.version == _VERSION_LONGEST


def _scripts_config(scripts: dict[str, str]) -> PyprojectConfig:
    return PyprojectConfig.model_validate(
        {"project": {"name": "mytool", "version": "1.2.3", "classifiers": _CLASSIFIERS, "scripts": scripts}}
    )


_BAD_NAMES = ["/abs", "../x", "a/b", "a" + chr(0x5C) + "b", "-x", " ", "a" + chr(0) + "b", "x" * 300]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "name", _BAD_NAMES, ids=["abs", "parent", "slash", "backslash", "dash", "space", "nul", "long"]
)
def test_an_entry_option_that_is_not_a_plain_file_name_is_refused(name: str) -> None:
    config = _scripts_config({"mytool": "mytool.cli:main", name: "mytool.cli:main"})

    with pytest.raises(ConfigurationError, match=r"^--entry: entry .* is not a plain file name"):
        plan_build(
            config, requested=("windows-x86_64",), entry=name, dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
        )


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "name", _BAD_NAMES, ids=["abs", "parent", "slash", "backslash", "dash", "space", "nul", "long"]
)
def test_a_first_script_without_the_table_that_is_not_a_plain_file_name_is_refused(name: str) -> None:
    config = _scripts_config({name: "mytool.cli:main"})

    # No --entry was given, so the refusal names the first script and no option.
    with pytest.raises(ConfigurationError, match=r"^the first \[project\.scripts\] name .* is not a plain file"):
        plan_build(
            config, requested=("windows-x86_64",), entry="", dirty=False, settings=NuitkaSettings(), paths=_ALL_PATHS
        )


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("scripts", "start"),
    [
        ({}, "an executable runs a console script, and [project.scripts] declares none"),
        ({"mytool": "mytool.cli"}, "[project.scripts] 'mytool' = 'mytool.cli' is not a plain module:function"),
    ],
    ids=["no-script", "not-module-function"],
)
def test_a_refusal_without_entry_or_table_names_no_option(scripts: dict[str, str], start: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        plan_build(
            _scripts_config(scripts),
            requested=("windows-x86_64",),
            entry="",
            dirty=False,
            settings=NuitkaSettings(),
            paths=_ALL_PATHS,
        )

    assert str(caught.value).startswith(start)
    assert "--entry" not in str(caught.value)


@pytest.mark.os_agnostic
def test_a_refusal_of_an_entry_option_names_the_option() -> None:
    with pytest.raises(ConfigurationError) as caught:
        plan_build(
            _scripts_config({}),
            requested=("windows-x86_64",),
            entry="mytool",
            dirty=False,
            settings=NuitkaSettings(),
            paths=_ALL_PATHS,
        )

    assert str(caught.value) == "--entry: an executable runs a console script, and [project.scripts] declares none"
