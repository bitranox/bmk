"""The project's [tool.bmk.nuitka] table and bmk's own [nuitka] section, read at the boundary."""

from __future__ import annotations

from typing import Any

import pytest

from bmk.adapters.stagerunner.nuitka.settings import (
    NuitkaExecutable,
    NuitkaSettings,
    load_nuitka_project,
    parse_nuitka_settings,
    require_build_python,
    resolve_entry,
)
from bmk.domain.enums import RefusalKind
from bmk.domain.errors import ConfigurationError, RefusalError
from bmk.domain.exe_target import ExeTarget

_SCRIPTS = {"mytool": "mytool.cli:main", "mytool-admin": "mytool.admin:run"}


@pytest.mark.os_agnostic
def test_a_project_without_the_table_ships_no_executables() -> None:
    assert load_nuitka_project({}, scripts=_SCRIPTS) is None
    assert load_nuitka_project({"pipelines": {"x": {}}}, scripts=_SCRIPTS) is None


@pytest.mark.os_agnostic
def test_the_table_reads_targets_entry_and_extra_arguments() -> None:
    project = load_nuitka_project(
        {
            "nuitka": {
                "targets": ["windows-x86_64", "linux-x86_64-debian"],
                "entry": "mytool-admin",
                "nuitka-args": ["--include-package-data=mytool"],
            }
        },
        scripts=_SCRIPTS,
    )

    assert project is not None
    assert project.targets == (ExeTarget.parse("windows-x86_64"), ExeTarget.parse("linux-x86_64-debian"))
    assert project.executables == (NuitkaExecutable(entry="mytool-admin", entry_point="mytool.admin:run"),)
    assert project.nuitka_args == ("--include-package-data=mytool",)
    assert project.include_package_data is True


@pytest.mark.os_agnostic
def test_include_package_data_reads_an_explicit_false() -> None:
    project = load_nuitka_project(
        {"nuitka": {"targets": ["windows-x86_64"], "include-package-data": False}}, scripts=_SCRIPTS
    )

    assert project is not None
    assert project.include_package_data is False


@pytest.mark.os_agnostic
def test_without_an_entry_the_first_console_script_is_built() -> None:
    project = load_nuitka_project({"nuitka": {"targets": ["windows-x86_64"]}}, scripts=_SCRIPTS)

    assert project is not None
    assert project.executables == (NuitkaExecutable(entry="mytool", entry_point="mytool.cli:main"),)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("table", "scripts", "reason"),
    [
        ({"targets": []}, _SCRIPTS, "targets"),
        ({}, _SCRIPTS, "targets"),
        ({"targets": "windows-x86_64"}, _SCRIPTS, "targets"),
        ({"targets": ["windows-x86_64", "windows-x86_64"]}, _SCRIPTS, "listed twice"),
        ({"targets": ["macos-x86_64"]}, _SCRIPTS, "unknown os"),
        ({"targets": ["windows-x86_64"], "entry": "nope"}, _SCRIPTS, "'nope'"),
        ({"targets": ["windows-x86_64"]}, {}, "[project.scripts]"),
        ({"targets": ["windows-x86_64"], "nuitka-args": "--lto=yes"}, _SCRIPTS, "nuitka-args"),
        ({"targets": ["windows-x86_64"], "nuitka-args": ["--output-dir=x"]}, _SCRIPTS, "--output-dir"),
        ({"targets": ["windows-x86_64"], "nuitka-args": ["--mode=standalone"]}, _SCRIPTS, "--mode"),
        ({"targets": ["windows-x86_64"], "target": ["linux-x86_64-debian"]}, _SCRIPTS, "target"),
        ({"targets": ["windows-x86_64"], "include-package-data": "no"}, _SCRIPTS, "include-package-data"),
        ({"targets": ["windows-x86_64"], "include-package-data": 0}, _SCRIPTS, "include-package-data"),
    ],
    ids=[
        "empty-targets",
        "no-targets",
        "targets-not-a-list",
        "duplicate",
        "bad-target",
        "unknown-entry",
        "no-scripts",
        "args-not-a-list",
        "args-own-output-dir",
        "args-own-mode",
        "misspelt-key",
        "package-data-a-string",
        "package-data-a-number",
    ],
)
def test_a_bad_table_is_refused_naming_the_table_and_the_reason(
    table: dict[str, Any], scripts: dict[str, str], reason: str
) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": table}, scripts=scripts)

    message = str(caught.value)
    assert "[tool.bmk.nuitka]" in message
    assert reason in message


@pytest.mark.os_agnostic
def test_a_table_that_is_not_a_table_is_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"\[tool\.bmk\.nuitka\] must be a table"):
        load_nuitka_project({"nuitka": ["windows-x86_64"]}, scripts=_SCRIPTS)


_TWO_SCRIPTS = {"mytool": "mytool.cli:main", "mytoolw": "mytool.gui:main"}


@pytest.mark.os_agnostic
def test_executables_list_each_entry_with_its_own_arguments_after_the_shared_ones() -> None:
    project = load_nuitka_project(
        {
            "nuitka": {
                "targets": ["windows-x86_64"],
                "nuitka-args": ["--enable-plugin=tk-inter"],
                "executables": [
                    {"entry": "mytool"},
                    {"entry": "mytoolw", "nuitka-args": ["--windows-console-mode=disable"]},
                ],
            }
        },
        scripts=_TWO_SCRIPTS,
    )

    assert project is not None
    assert project.executables == (
        NuitkaExecutable(entry="mytool", entry_point="mytool.cli:main"),
        NuitkaExecutable(
            entry="mytoolw", entry_point="mytool.gui:main", nuitka_args=("--windows-console-mode=disable",)
        ),
    )
    assert project.nuitka_args == ("--enable-plugin=tk-inter",)
    assert project.executable("mytoolw") == project.executables[1]
    assert project.executable("mytool-admin") is None


_WINDOWS = ["windows-x86_64"]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("table", "message"),
    [
        (
            {"targets": _WINDOWS, "entry": "mytool", "executables": [{"entry": "mytoolw"}]},
            "[tool.bmk.nuitka]: tool.bmk.nuitka: set entry or executables, not both "
            "(with executables, every entry is listed there)",
        ),
        (
            {"targets": _WINDOWS, "entry": "", "executables": [{"entry": "mytoolw"}]},
            "[tool.bmk.nuitka]: tool.bmk.nuitka: set entry or executables, not both "
            "(with executables, every entry is listed there)",
        ),
        (
            {"targets": _WINDOWS, "executables": []},
            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables: list at least one executable, or leave the key out",
        ),
        (
            {"targets": _WINDOWS, "executables": [{"entry": "mytool"}, {"entry": "mytool"}]},
            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables: entry 'mytool' is listed twice",
        ),
        (
            {"targets": _WINDOWS, "executables": ["mytool"]},
            '[tool.bmk.nuitka]: tool.bmk.nuitka.executables[0]: each item is a table such as { entry = "mytool" }',
        ),
        (
            {"targets": _WINDOWS, "executables": [{"nuitka-args": ["--lto=no"]}]},
            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables[0].entry: must be set",
        ),
        (
            {"targets": _WINDOWS, "executables": [{"entry": ""}]},
            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables[0].entry: must not be empty",
        ),
        (
            {"targets": _WINDOWS, "executables": [{"entry": "mytool", "nuitka_args": ["--lto=no"]}]},
            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables[0].nuitka_args: unknown key; use nuitka-args",
        ),
        (
            {"targets": _WINDOWS, "executables": [{"entry": "mytool", "nuitka-args": ["--output-filename=x"]}]},
            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables[0].nuitka-args: "
            "--output-filename is set by bmk (onefile, its own output directory and file name)",
        ),
        (
            {"targets": _WINDOWS, "executables": [{"entry": "mytool"}, {"entry": "nope"}]},
            "[tool.bmk.nuitka] executables: entry 'nope' is not in [project.scripts] (declared: 'mytool', 'mytoolw')",
        ),
    ],
    ids=[
        "entry-and-executables",
        "empty-entry-and-executables",
        "empty-list",
        "entry-twice",
        "item-not-a-table",
        "item-without-entry",
        "item-empty-entry",
        "item-underscore-key",
        "item-reserved-flag",
        "item-unknown-entry",
    ],
)
def test_a_bad_executables_list_is_refused_in_one_line_naming_its_key(table: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": table}, scripts=_TWO_SCRIPTS)

    assert str(caught.value) == message


_ITEM_TWO = [{"entry": "mytool"}]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("item", "message"),
    [
        (
            {"entry": "mytoolw", "bogus": 1},
            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables[1].bogus: unknown key (known here: entry, nuitka-args)",
        ),
        (
            {"entry": ""},
            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables[1].entry: must not be empty",
        ),
        (
            {"entry": "mytoolw", "nuitka-args": ["--onefile"]},
            "[tool.bmk.nuitka]: tool.bmk.nuitka.executables[1].nuitka-args: "
            "--onefile is set by bmk (onefile, its own output directory and file name)",
        ),
    ],
    ids=["unknown-key", "empty-entry", "reserved-flag"],
)
def test_a_refusal_in_a_later_item_names_that_item(item: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": {"targets": _WINDOWS, "executables": [*_ITEM_TWO, item]}}, scripts=_TWO_SCRIPTS)

    assert str(caught.value) == message


#: Every key the table and an executables item read with a dash, and a value each accepts.
_DASHED_KEYS: list[tuple[str, str, object]] = [
    ("table", "nuitka-args", ["--lto=no"]),
    ("table", "include-package-data", False),
    ("item", "nuitka-args", ["--lto=no"]),
]


def _with_key(where: str, key: str, value: object) -> dict[str, Any]:
    if where == "table":
        return {"targets": _WINDOWS, key: value}
    return {"targets": _WINDOWS, "executables": [{"entry": "mytool", key: value}]}


@pytest.mark.os_agnostic
def test_the_dashed_keys_listed_here_are_every_dashed_key_bmk_reads() -> None:
    """The cases below cover every dashed key of the table and of an item, so none is left out."""
    item_keys = "entry, nuitka-args"
    table = sorted(key for key in _TABLE_KEYS.split(", ") if "-" in key)
    item = sorted(key for key in item_keys.split(", ") if "-" in key)

    assert sorted(key for where, key, _ in _DASHED_KEYS if where == "table") == table
    assert sorted(key for where, key, _ in _DASHED_KEYS if where == "item") == item
    with pytest.raises(ConfigurationError, match=rf"known here: {item_keys}\)$"):
        load_nuitka_project({"nuitka": _with_key("item", "bogus", 1)}, scripts=_TWO_SCRIPTS)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("where", "key", "value"), _DASHED_KEYS, ids=[f"{where}-{key}" for where, key, _ in _DASHED_KEYS]
)
def test_the_python_spelling_of_a_dashed_key_is_refused_naming_the_dashed_one(
    where: str, key: str, value: object
) -> None:
    written = key.replace("-", "_")
    path = "tool.bmk.nuitka." if where == "table" else "tool.bmk.nuitka.executables[0]."

    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": _with_key(where, written, value)}, scripts=_TWO_SCRIPTS)

    assert str(caught.value) == f"[tool.bmk.nuitka]: {path}{written}: unknown key; use {key}"


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("table", "message"),
    [
        (
            {"targets": _WINDOWS, "include-package_data": False},
            "tool.bmk.nuitka.include-package_data: unknown key; use include-package-data",
        ),
        (
            {"targets": _WINDOWS, "nuitka-args": ["--lto=no"], "nuitka_args": ["--jobs=4"]},
            "tool.bmk.nuitka.nuitka_args: unknown key; use nuitka-args",
        ),
        (
            {"targets": _WINDOWS, "executables": [{"entry": "mytool", "nuitka-args": [], "nuitka_args": ["--jobs=4"]}]},
            "tool.bmk.nuitka.executables[0].nuitka_args: unknown key; use nuitka-args",
        ),
    ],
    ids=["a-mixed-spelling", "beside-the-dashed-key", "beside-the-dashed-key-in-an-item"],
)
def test_any_underscore_spelling_is_refused_also_beside_the_dashed_key(table: dict[str, Any], message: str) -> None:
    """A mixed spelling is refused too, and one written beside the right key is not dropped silently."""
    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": table}, scripts=_TWO_SCRIPTS)

    assert str(caught.value) == f"[tool.bmk.nuitka]: {message}"


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("table", "message"),
    [
        (
            {"targets": _WINDOWS, "executables": "x"},
            'tool.bmk.nuitka.executables: must be a list of tables such as [{ entry = "mytool" }], not a string',
        ),
        (
            {"targets": _WINDOWS, "executables": {"entry": "mytool"}},
            'tool.bmk.nuitka.executables: must be a list of tables such as [{ entry = "mytool" }], not a table '
            "(write [[tool.bmk.nuitka.executables]] once per executable)",
        ),
        (
            {"targets": _WINDOWS, "nuitka-args": "--x"},
            'tool.bmk.nuitka.nuitka-args: must be a list of strings such as ["--lto=no"], not a string',
        ),
        (
            {"targets": _WINDOWS, "executables": [{"entry": "mytool", "nuitka-args": "--x"}]},
            'tool.bmk.nuitka.executables[0].nuitka-args: must be a list of strings such as ["--lto=no"], not a string',
        ),
        (
            {"targets": "windows-x86_64"},
            'tool.bmk.nuitka.targets: must be a list of target names such as ["linux-x86_64-manylinux"], not a string',
        ),
        ({"targets": _WINDOWS, "entry": 3}, "tool.bmk.nuitka.entry: must be a string, not a number"),
        (
            {"targets": _WINDOWS, "executables": [{"entry": True}]},
            "tool.bmk.nuitka.executables[0].entry: must be a string, not a boolean",
        ),
        ({"targets": _WINDOWS, "nuitka-args": [3]}, "tool.bmk.nuitka.nuitka-args[0]: must be a string, not a number"),
        (
            {"targets": _WINDOWS, "executables": [{"entry": "mytool", "nuitka-args": ["--lto=no", 3]}]},
            "tool.bmk.nuitka.executables[0].nuitka-args[1]: must be a string, not a number",
        ),
        (
            {"targets": _WINDOWS, "include-package-data": "yes"},
            "tool.bmk.nuitka.include-package-data: must be true or false, not a string",
        ),
    ],
    ids=[
        "executables-a-string",
        "executables-a-table",
        "args-a-string",
        "item-args-a-string",
        "targets-a-string",
        "entry-a-number",
        "item-entry-a-boolean",
        "arg-a-number",
        "item-arg-a-number",
        "package-data-a-string",
    ],
)
def test_a_value_of_the_wrong_type_is_refused_in_bmk_s_words(table: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": table}, scripts=_TWO_SCRIPTS)

    assert str(caught.value) == f"[tool.bmk.nuitka]: {message}"


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("timeout", "kind"),
    [
        ("soon", "a string"),
        (1.5, "a decimal number"),
        (True, "a boolean"),
        ("60", "a string"),
        (2.0, "a decimal number"),
    ],
    ids=["a-string", "a-fraction", "a-boolean", "digits-in-a-string", "a-whole-float"],
)
def test_a_bmk_section_value_of_the_wrong_type_is_refused_in_bmk_s_words(timeout: object, kind: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        parse_nuitka_settings({"timeout_seconds": timeout, "debian_newest": 13})

    assert str(caught.value) == (
        "bmk configuration: nuitka.debian_newest: must be a string, not a number; "
        f"nuitka.timeout_seconds: must be a whole number, not {kind}"
    )


_TABLE_KEYS = "targets, entry, form, executables, nuitka-args, include-package-data"
#: Every refusal of the table that is not a wrong-type one, and the line bmk prints for it.
_TABLE_REFUSALS: list[tuple[dict[str, Any], str]] = [
    (
        {"targets": [1]},
        'tool.bmk.nuitka.targets: each target is a name such as "linux-x86_64-manylinux", not a number',
    ),
    ({"targets": []}, "tool.bmk.nuitka.targets: must not be empty"),
    ({"entry": "mytool"}, "tool.bmk.nuitka.targets: must be set"),
    ({"targets": _WINDOWS, "executables": [{"nuitka-args": []}]}, "tool.bmk.nuitka.executables[0].entry: must be set"),
    ({"targets": _WINDOWS, "executables": [{"entry": ""}]}, "tool.bmk.nuitka.executables[0].entry: must not be empty"),
    ({"targets": _WINDOWS, "entyr": "mytool"}, f"tool.bmk.nuitka.entyr: unknown key (known here: {_TABLE_KEYS})"),
    (
        {"targets": _WINDOWS, "include-data": False},
        f"tool.bmk.nuitka.include-data: unknown key (known here: {_TABLE_KEYS})",
    ),
    (
        {"targets": _WINDOWS, "executables": [{"entry": "mytool", "args": []}]},
        "tool.bmk.nuitka.executables[0].args: unknown key (known here: entry, nuitka-args)",
    ),
]
_TABLE_REFUSAL_IDS = [
    "target-a-number",
    "no-target",
    "targets-missing",
    "item-entry-missing",
    "item-entry-empty",
    "unknown-key",
    "misspelt-key",
    "item-unknown-key",
]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("table", "message"), _TABLE_REFUSALS, ids=_TABLE_REFUSAL_IDS)
def test_every_refusal_of_the_table_is_in_bmk_s_words(table: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": table}, scripts=_TWO_SCRIPTS)

    assert str(caught.value) == f"[tool.bmk.nuitka]: {message}"


_SECTION_KEYS = "python, nuitka, manylinux_image, debian_newest, timeout_seconds"
_SECTION_REFUSALS: list[tuple[dict[str, Any], str]] = [
    ({"python": "abc"}, "nuitka.python: must be a Python minor version such as \"3.15\", not 'abc'"),
    ({"nuitka": ""}, "nuitka.nuitka: must not be empty"),
    ({"nuitka": ">=" + "1" * 199}, "nuitka.nuitka: must be at most 200 characters, not 201"),
    (
        {"manylinux_image": "Quay.io/x"},
        "nuitka.manylinux_image: must be an image name such as \"quay.io/pypa/manylinux_2_28_x86_64\", not 'Quay.io/x'",
    ),
    (
        {"debian_newest": "Trixie"},
        "nuitka.debian_newest: must be a Debian codename in lower-case letters such as \"trixie\", not 'Trixie'",
    ),
    ({"timeout_seconds": 0}, "nuitka.timeout_seconds: must be at least 1, not 0"),
    ({"timeout_seconds": 86_401}, "nuitka.timeout_seconds: must be at most 86400, not 86401"),
    ({"pyhton": "3.15"}, f"nuitka.pyhton: unknown key (known here: {_SECTION_KEYS})"),
    ({"python": True}, "nuitka.python: must be a string, not a boolean"),
]
_SECTION_REFUSAL_IDS = [
    "python-not-a-minor",
    "nuitka-empty",
    "nuitka-too-long",
    "image-upper-case",
    "codename-upper-case",
    "timeout-zero",
    "timeout-past-a-day",
    "unknown-key",
    "python-a-boolean",
]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("section", "message"), _SECTION_REFUSALS, ids=_SECTION_REFUSAL_IDS)
def test_every_refusal_of_the_bmk_section_is_in_bmk_s_words(section: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        parse_nuitka_settings(section)

    assert str(caught.value) == f"bmk configuration: {message}"


#: Phrases of the validation library's own messages and the names of bmk's private models.
_LIBRARY_WORDS = (
    "Input should",
    "should match pattern",
    "Field required",
    "Extra inputs",
    "String should",
    "Tuple should",
    "List should",
    "instance of",
    "Value error",
    "ExeTarget",
    "_ProjectTable",
    "_ExecutableTable",
    "NuitkaSettings",
)


@pytest.mark.os_agnostic
def test_no_refusal_of_the_table_or_the_section_carries_the_validation_library_s_words() -> None:
    texts: list[str] = []
    for table, _message in _TABLE_REFUSALS:
        with pytest.raises(ConfigurationError) as caught:
            load_nuitka_project({"nuitka": table}, scripts=_TWO_SCRIPTS)
        texts.append(str(caught.value))
    for section, _message in _SECTION_REFUSALS:
        with pytest.raises(ConfigurationError) as caught:
            parse_nuitka_settings(section)
        texts.append(str(caught.value))

    assert len(texts) == len(_TABLE_REFUSALS) + len(_SECTION_REFUSALS)
    assert [(text, word) for text in texts for word in _LIBRARY_WORDS if word in text] == []


_OWN_FORM = "is set by bmk (onefile, its own output directory and file name)"
_OWN_ENTRY = "is set by bmk (it compiles its own launcher for the entry)"
_REFUSED_ARGS = [
    (["--output-fi=x"], "--output-fi abbreviates --output-filename, which " + _OWN_FORM),
    (["--output-d", "x"], "--output-d abbreviates --output-dir, which " + _OWN_FORM),
    (["--stand"], "--stand abbreviates --standalone, which " + _OWN_FORM),
    (["--main=x.py"], "--main " + _OWN_ENTRY),
    (["--script-name", "x.py"], "--script-name " + _OWN_ENTRY),
    (["--sc=x.py"], "--sc abbreviates --script-name, which " + _OWN_ENTRY),
    (["--main-entry-point=x=m:f"], "--main-entry-point " + _OWN_ENTRY),
    (["--main-e=x=m:f"], "--main-e abbreviates --main-entry-point, which " + _OWN_ENTRY),
    (["-o", "x"], "-o is --output-filename, which " + _OWN_FORM),
    (["-ox"], "-o is --output-filename, which " + _OWN_FORM),
    (
        ["--lto=no", "x.py"],
        "'x.py' is not a flag: Nuitka would read it as the file to compile (write a flag's value as --name=value)",
    ),
    (["--", "--lto=no"], "-- ends Nuitka's options, so what follows would be read as the file to compile"),
    (["--lto=no", ""], "an argument must not be empty"),
    (["--lto=no"] * 257, "at most 256 arguments, got 257"),
]
_REFUSED_IDS = [
    "output-filename-prefix",
    "output-dir-prefix",
    "standalone-prefix",
    "main",
    "script-name",
    "script-name-prefix",
    "main-entry-point",
    "main-entry-point-prefix",
    "short-o",
    "short-o-attached",
    "positional",
    "double-dash",
    "empty",
    "too-many",
]


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("args", "reason"), _REFUSED_ARGS, ids=_REFUSED_IDS)
def test_an_argument_nuitka_would_read_as_bmk_s_own_is_refused_in_the_table(args: list[str], reason: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": {"targets": _WINDOWS, "nuitka-args": args}}, scripts=_SCRIPTS)

    assert str(caught.value) == f"[tool.bmk.nuitka]: tool.bmk.nuitka.nuitka-args: {reason}"


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("args", "reason"), _REFUSED_ARGS, ids=_REFUSED_IDS)
def test_an_argument_nuitka_would_read_as_bmk_s_own_is_refused_in_an_item(args: list[str], reason: str) -> None:
    table = {"targets": _WINDOWS, "executables": [{"entry": "mytool"}, {"entry": "mytoolw", "nuitka-args": args}]}

    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": table}, scripts=_TWO_SCRIPTS)

    assert str(caught.value) == f"[tool.bmk.nuitka]: tool.bmk.nuitka.executables[1].nuitka-args: {reason}"


_ACCEPTED_ARGS = [
    "--onefile-tempdir-spec={CACHE_DIR}/mytool",
    "--module-parameter=x",
    "--jobs=4",
    "-j",
    "4",
    "-j4",
]


@pytest.mark.os_agnostic
def test_flags_nuitka_reads_as_other_options_are_accepted() -> None:
    """--onefile-tempdir-spec starts with a reserved name and --module-parameter with --mod; neither abbreviates one."""
    args = [*_ACCEPTED_ARGS, *["--lto=no"] * (256 - len(_ACCEPTED_ARGS))]

    project = load_nuitka_project(
        {
            "nuitka": {
                "targets": _WINDOWS,
                "executables": [{"entry": "mytool", "nuitka-args": args}],
                "nuitka-args": args,
            }
        },
        scripts=_SCRIPTS,
    )

    assert project is not None
    assert project.nuitka_args == tuple(args)
    assert project.executables[0].nuitka_args == tuple(args)


@pytest.mark.os_agnostic
def test_entries_that_differ_only_in_case_are_listed_twice() -> None:
    """Two such executables would write one file on Windows and macOS, the second over the first."""
    scripts = {"mytool": "mytool.cli:main", "MyTool": "mytool.cli:main"}
    table = {"targets": _WINDOWS, "executables": [{"entry": "mytool"}, {"entry": "MyTool"}]}

    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": table}, scripts=scripts)

    assert str(caught.value) == (
        "[tool.bmk.nuitka]: tool.bmk.nuitka.executables: entry 'MyTool' is listed twice "
        "(as 'mytool'; names that differ only in case name one file on Windows and macOS)"
    )


@pytest.mark.os_agnostic
def test_an_entry_resolves_without_the_table() -> None:
    assert resolve_entry("", scripts=_SCRIPTS) == ("mytool", "mytool.cli:main")
    assert resolve_entry("mytool-admin", scripts=_SCRIPTS) == ("mytool-admin", "mytool.admin:run")


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "value",
    ["mytool.cli", "mytool.cli:main:x", "mytool.cli:main [extra]", ":main", "mytool.cli:"],
)
def test_an_entry_point_the_launcher_cannot_import_is_refused(value: str) -> None:
    with pytest.raises(ConfigurationError, match="module:function"):
        resolve_entry("x", scripts={"x": value})


@pytest.mark.os_agnostic
def test_the_bmk_section_has_working_defaults() -> None:
    settings = parse_nuitka_settings({})

    assert settings == NuitkaSettings()
    assert settings.python == "3.15"
    assert settings.debian_newest == "trixie"
    assert settings.manylinux_image == "quay.io/pypa/manylinux_2_28_x86_64"
    assert settings.timeout_seconds == 3600
    assert settings.requirement == "nuitka>=4.4.1"


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("spec", "requirement"), [("==4.4.1", "nuitka==4.4.1"), (">=4.4,<5", "nuitka>=4.4,<5")])
def test_the_nuitka_setting_is_a_version_range_of_nuitka(spec: str, requirement: str) -> None:
    assert parse_nuitka_settings({"nuitka": spec}).requirement == requirement


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("section", "key"),
    [
        ({"python": "3"}, "nuitka.python"),
        ({"python": "3.15t"}, "nuitka.python"),
        ({"debian_newest": "Trixie"}, "nuitka.debian_newest"),
        ({"timeout_seconds": 0}, "nuitka.timeout_seconds"),
        ({"pyhton": "3.15"}, "nuitka.pyhton"),
        ({"nuitka": "nuitka>=4.4.1"}, "nuitka.nuitka"),
        ({"nuitka": "pyinstaller"}, "nuitka.nuitka"),
        ({"nuitka": ">=4.4.1; sys_platform == 'linux'"}, "nuitka.nuitka"),
    ],
)
def test_a_bad_bmk_section_is_refused_naming_the_key(section: dict[str, Any], key: str) -> None:
    with pytest.raises(ConfigurationError, match=key.replace(".", r"\.")):
        parse_nuitka_settings(section)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("value", [3.15, 3.1, 315], ids=["float", "float-lost-zero", "int"])
def test_an_unquoted_build_python_is_refused_with_the_quoting_remedy(value: object) -> None:
    """--set nuitka.python=3.15 and an unquoted TOML value arrive as numbers; 3.10 would arrive as 3.1."""
    with pytest.raises(ConfigurationError, match=r'nuitka\.python: .*quote it, e\.g\. "3\.15"'):
        parse_nuitka_settings({"python": value})


@pytest.mark.os_agnostic
def test_the_build_python_must_be_a_declared_classifier() -> None:
    require_build_python(("3.10", "3.14", "3.15"), python="3.15")

    with pytest.raises(RefusalError) as caught:
        require_build_python(("3.10", "3.14"), python="3.15")

    assert caught.value.kind is RefusalKind.PRECONDITION
    assert "Programming Language :: Python :: 3.15" in str(caught.value)


# Every name below would be joined onto the output directory before the build: an absolute or
# parent path, a separator, a leading dash read as an option, a control or non-ASCII character,
# or a name longer than a file name may be. Built with chr() so the source holds no escapes.
_BAD_NAMES = [
    "/abs",
    "../x",
    "a/b",
    "a" + chr(0x5C) + "b",
    "-x",
    " ",
    "a" + chr(0) + "b",
    "a" + chr(0x1B) + "b",
    "na" + chr(0xEF) + "ve",
    "x" * 300,
]
_BAD_NAME_IDS = ["absolute", "parent", "slash", "backslash", "dash", "space", "nul", "esc", "non-ascii", "300-chars"]
_NAME_RULE = (
    "is not a plain file name: it must start with a letter or digit, hold only letters, digits "
    "and . _ + -, and be at most 64 characters"
)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("name", _BAD_NAMES, ids=_BAD_NAME_IDS)
def test_a_table_entry_that_is_not_a_plain_file_name_is_refused(name: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": {"targets": _WINDOWS, "entry": name}}, scripts={name: "mytool.cli:main"})

    assert str(caught.value) == f"[tool.bmk.nuitka]: entry {name!r} {_NAME_RULE}"


@pytest.mark.os_agnostic
@pytest.mark.parametrize("name", _BAD_NAMES, ids=_BAD_NAME_IDS)
def test_an_executables_entry_that_is_not_a_plain_file_name_is_refused(name: str) -> None:
    scripts = {"mytool": "mytool.cli:main", name: "mytool.cli:main"}
    table = {"targets": _WINDOWS, "executables": [{"entry": "mytool"}, {"entry": name}]}

    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": table}, scripts=scripts)

    assert str(caught.value) == f"[tool.bmk.nuitka] executables: entry {name!r} {_NAME_RULE}"


@pytest.mark.os_agnostic
@pytest.mark.parametrize("name", _BAD_NAMES, ids=_BAD_NAME_IDS)
def test_a_first_console_script_that_is_not_a_plain_file_name_is_refused(name: str) -> None:
    with pytest.raises(ConfigurationError) as caught:
        load_nuitka_project({"nuitka": {"targets": _WINDOWS}}, scripts={name: "mytool.cli:main"})

    assert str(caught.value) == f"[tool.bmk.nuitka]: the first [project.scripts] name {name!r} {_NAME_RULE}"


@pytest.mark.os_agnostic
def test_a_name_of_the_longest_allowed_length_resolves() -> None:
    name = "m" * 64

    assert resolve_entry(name, scripts={name: "mytool.cli:main"}) == (name, "mytool.cli:main")
