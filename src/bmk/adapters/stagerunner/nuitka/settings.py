"""What to build and how: a project's ``[tool.bmk.nuitka]`` table and bmk's own ``[nuitka]`` section.

The project table is read only by the commands that build executables (``build-exe`` and a
``release`` of a project that has the table), so a malformed table refuses those and never
``make test``. Both readers raise :class:`~bmk.domain.errors.ConfigurationError` with one line per
refused value, each naming its key, never a validation library's own text.

Contents:
    * :class:`NuitkaExecutable` - one executable of the table, its entry resolved.
    * :class:`NuitkaProject` - the validated project table, its entries resolved.
    * :class:`NuitkaSettings` - bmk's ``[nuitka]`` section, all defaults today's values.
    * :func:`load_nuitka_project` - the raw ``[tool.bmk]`` table as a :class:`NuitkaProject`.
    * :func:`parse_nuitka_settings` - the raw ``[nuitka]`` section as :class:`NuitkaSettings`.
    * :func:`resolve_entry` - a console script name to its ``module:function``.
    * :func:`require_build_python` - refuse a project that does not declare the build minor.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Annotated, Any, cast

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from bmk.domain.errors import ConfigurationError, RefusalError
from bmk.domain.exe_target import ExeTarget, entry_name_problem

if TYPE_CHECKING:
    from pydantic_core import ErrorDetails

__all__ = [
    "NuitkaExecutable",
    "NuitkaProject",
    "NuitkaSettings",
    "load_nuitka_project",
    "parse_nuitka_settings",
    "require_build_python",
    "resolve_entry",
]

_TABLE = "[tool.bmk.nuitka]"
# bmk decides the build's form, where it lands and which file it compiles; a project flag for any
# of them would silently fight the onefile build, the asset name, the cache or the launcher, so it
# is refused instead, with why.
_OWN_FORM = "onefile, its own output directory and file name"
_OWN_ENTRY = "it compiles its own launcher for the entry"
_RESERVED_ARGS = {
    "--mode": _OWN_FORM,
    "--onefile": _OWN_FORM,
    "--standalone": _OWN_FORM,
    "--output-dir": _OWN_FORM,
    "--output-filename": _OWN_FORM,
    "--main": _OWN_ENTRY,
    "--script-name": _OWN_ENTRY,
    "--main-entry-point": _OWN_ENTRY,
}
# Nuitka's short options (4.4.1: -h, -j, -o): -o is --output-filename, and -j and -o take a value,
# attached (-j4) or as the next argument (-j 4).
_RESERVED_SHORT = {"o": "--output-filename"}
_SHORT_WITH_VALUE = frozenset("jo")
#: The most arguments one nuitka-args list may hold, at the table and in each item.
MAX_NUITKA_ARGS = 256
# The launcher bmk writes is `from <module> import <function>`, so only that shape of a
# console-script value can be built: no extras, no attribute chain after the colon.
_ENTRY_POINT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*")
_MAX_TIMEOUT_SECONDS = 86_400
# The shapes of the [nuitka] section's names, checked in a validator so a refusal says what the key
# takes in bmk's words; ASCII classes, since a non-ASCII digit or letter names no Python or image.
_PYTHON_MINOR = re.compile(r"[0-9]+\.[0-9]+")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9./_-]*(?::[A-Za-z0-9._-]+)?")
_CODENAME = re.compile(r"[a-z]+")


#: What a TOML value is, in the words of its reader; bool comes before int, which it subclasses.
_KINDS: tuple[tuple[type | tuple[type, ...], str], ...] = (
    (bool, "a boolean"),
    (int, "a number"),
    (float, "a decimal number"),
    (str, "a string"),
    (Mapping, "a table"),
    ((list, tuple), "a list"),
)


def _kind(value: object) -> str:
    """What ``value`` is, as a refusal names it: a string, a number, a table, ..."""
    return next((words for kind, words in _KINDS if isinstance(value, kind)), type(value).__name__)


def _list_of(what: str, example: str, value: object, *, hint: str = "") -> list[object]:
    """``value`` as a list, or a refusal saying what the key holds instead of the library's words."""
    if isinstance(value, list | tuple):
        return list(cast("list[object] | tuple[object, ...]", value))
    msg = f"must be a list of {what} such as {example}, not {_kind(value)}"
    raise ValueError(f"{msg} {hint}" if hint and isinstance(value, Mapping) else msg)


def _target_list(value: object) -> object:
    names = _list_of("target names", '["linux-x86_64-manylinux"]', value)
    for name in names:
        if not isinstance(name, str):
            msg = f'each target is a name such as "linux-x86_64-manylinux", not {_kind(name)}'
            raise ValueError(msg)
    return tuple(ExeTarget.parse(cast("str", name)) for name in names)


def _argument_list(value: object) -> object:
    return _list_of("strings", '["--lto=no"]', value)


def _executable_list(value: object) -> object:
    # A TOML [tool.bmk.nuitka.executables] header makes one table, not a list of them.
    return _list_of(
        "tables",
        '[{ entry = "mytool" }]',
        value,
        hint="(write [[tool.bmk.nuitka.executables]] once per executable)",
    )


def _item_table(value: object) -> object:
    # A bare string or number as an item would otherwise be refused in the validation library's
    # words, which name bmk's private model; say what an item looks like instead.
    if isinstance(value, Mapping):
        return cast("Mapping[str, object]", value)
    msg = 'each item is a table such as { entry = "mytool" }'
    raise ValueError(msg)


def _long_problem(arg: str) -> str | None:
    """Why Nuitka would read the long option ``arg`` as one bmk sets, or None.

    Nuitka reads an unambiguous prefix of a long option as that option (its ``_match_long_opt``),
    and in Nuitka 4.4.1's option table no other option is a prefix of a reserved one, so a prefix
    of a reserved name either is that option or one Nuitka refuses as ambiguous.
    """
    name = arg.split("=", 1)[0]
    if name in _RESERVED_ARGS:
        return f"{name} is set by bmk ({_RESERVED_ARGS[name]})"
    meant = [flag for flag in _RESERVED_ARGS if flag.startswith(name)]
    if not meant:
        return None
    return f"{name} abbreviates {' or '.join(meant)}, which is set by bmk ({_RESERVED_ARGS[meant[0]]})"


def _short_problem(arg: str) -> tuple[str | None, bool]:
    """Why the short options ``arg`` (``-j4``, ``-o``) hold one bmk sets, and whether the next argument is a value."""
    letters = arg[1:]
    for at, letter in enumerate(letters):
        if letter in _RESERVED_SHORT:
            flag = _RESERVED_SHORT[letter]
            return f"-{letter} is {flag}, which is set by bmk ({_RESERVED_ARGS[flag]})", False
        if letter in _SHORT_WITH_VALUE:
            return None, at == len(letters) - 1
    return None, False


def _argument_problem(arg: str) -> tuple[str | None, bool]:
    """Why ``arg`` cannot go to Nuitka, or None; and whether the next argument is its value."""
    if not arg:
        return "an argument must not be empty", False
    if arg == "--":
        return "-- ends Nuitka's options, so what follows would be read as the file to compile", False
    if arg.startswith("--"):
        return _long_problem(arg), False
    if arg.startswith("-") and arg != "-":
        return _short_problem(arg)
    return (
        f"{arg!r} is not a flag: Nuitka would read it as the file to compile (write a flag's value as --name=value)",
        False,
    )


def _refuse_reserved(args: tuple[str, ...]) -> tuple[str, ...]:
    """``args`` unchanged, or a refusal naming the first argument Nuitka would read as bmk's own.

    bmk passes the arguments to Nuitka before its own launcher, so an option bmk sets (or an
    abbreviation of one), a file to compile, or ``--`` would override what bmk builds.
    """
    if len(args) > MAX_NUITKA_ARGS:
        msg = f"at most {MAX_NUITKA_ARGS} arguments, got {len(args)}"
        raise ValueError(msg)
    value_next = False
    for arg in args:
        if value_next:
            value_next = False
            continue
        problem, value_next = _argument_problem(arg)
        if problem is not None:
            raise ValueError(problem)
    return args


class _ExecutableTable(BaseModel):
    """One item of ``executables`` as written; an unknown key is refused so a misspelt one cannot hide."""

    # No populate_by_name: written as TOML only, so nuitka_args is a misspelling, not a field.
    model_config = ConfigDict(frozen=True, extra="forbid")

    entry: Annotated[str, Field(min_length=1)]
    nuitka_args: Annotated[tuple[str, ...], BeforeValidator(_argument_list)] = Field(default=(), alias="nuitka-args")

    @field_validator("nuitka_args", mode="after")
    @classmethod
    def _not_reserved(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _refuse_reserved(value)


class _ProjectTable(BaseModel):
    """The table as written; an unknown key is refused so a misspelt one cannot hide."""

    # No populate_by_name: written as TOML only, so nuitka_args is a misspelling, not a field.
    model_config = ConfigDict(frozen=True, extra="forbid")

    targets: Annotated[tuple[ExeTarget, ...], BeforeValidator(_target_list), Field(min_length=1)]
    entry: str = ""
    executables: Annotated[
        tuple[Annotated[_ExecutableTable, BeforeValidator(_item_table)], ...], BeforeValidator(_executable_list)
    ] = ()
    nuitka_args: Annotated[tuple[str, ...], BeforeValidator(_argument_list)] = Field(default=(), alias="nuitka-args")
    include_package_data: StrictBool = Field(default=True, alias="include-package-data")

    @field_validator("targets", mode="after")
    @classmethod
    def _unique(cls, value: tuple[ExeTarget, ...]) -> tuple[ExeTarget, ...]:
        seen: set[ExeTarget] = set()
        for target in value:
            if target in seen:
                msg = f"{target.name!r} is listed twice"
                raise ValueError(msg)
            seen.add(target)
        return value

    @field_validator("nuitka_args", mode="after")
    @classmethod
    def _not_reserved(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _refuse_reserved(value)

    @field_validator("executables", mode="after")
    @classmethod
    def _entries_once(cls, value: tuple[_ExecutableTable, ...]) -> tuple[_ExecutableTable, ...]:
        # Runs only when the key is written, so an empty list here was written, not defaulted.
        if not value:
            msg = "list at least one executable, or leave the key out"
            raise ValueError(msg)
        # Case-folded: the entry names the executable's file, and Windows and macOS treat two
        # names that differ only in case as one file, so the second build would replace the first.
        seen: dict[str, str] = {}
        for item in value:
            key = item.entry.casefold()
            first = seen.get(key)
            if first is not None:
                msg = f"entry {item.entry!r} is listed twice"
                if first != item.entry:
                    msg += f" (as {first!r}; names that differ only in case name one file on Windows and macOS)"
                raise ValueError(msg)
            seen[key] = item.entry
        return value

    @model_validator(mode="after")
    def _one_way_to_name_entries(self) -> _ProjectTable:
        # An entry beside the list would leave a reader guessing which one builds; the list wins
        # nothing silently, so both together are refused.
        if self.executables and "entry" in self.model_fields_set:
            msg = "set entry or executables, not both (with executables, every entry is listed there)"
            raise ValueError(msg)
        return self


class NuitkaExecutable(BaseModel):
    """One executable: the console script it runs and the Nuitka arguments only it gets.

    Attributes:
        entry: The console script the executable runs (a ``[project.scripts]`` name); it names
            the executable's files.
        entry_point: That script's ``module:function``.
        nuitka_args: Nuitka arguments for this executable alone, passed after the table's own.
    """

    model_config = ConfigDict(frozen=True)

    entry: str
    entry_point: str
    nuitka_args: tuple[str, ...] = ()


class NuitkaProject(BaseModel):
    """A project's executables: what to build, from which console scripts, with which extras.

    Attributes:
        targets: The targets a release builds, in the order listed.
        executables: The executables, in the order listed; at least one.
        nuitka_args: Extra Nuitka arguments for every executable, passed before each one's own.
        include_package_data: Whether bmk adds each entry package's data files to the build.
    """

    model_config = ConfigDict(frozen=True)

    targets: tuple[ExeTarget, ...]
    executables: tuple[NuitkaExecutable, ...]
    nuitka_args: tuple[str, ...] = ()
    include_package_data: bool = True

    def executable(self, entry: str) -> NuitkaExecutable | None:
        """The listed executable whose entry is ``entry``, or None when none is."""
        return next((executable for executable in self.executables if executable.entry == entry), None)


class NuitkaSettings(BaseModel):
    """bmk's ``[nuitka]`` section; an unknown key is refused.

    Attributes:
        python: The one Python minor every executable is compiled on.
        nuitka: The Nuitka versions a build may install, a PEP 440 specifier (``>=4.4.1``).
        manylinux_image: The image behind the ``manylinux`` base.
        debian_newest: The Debian codename behind the ``debian`` base.
        timeout_seconds: The longest one target's build and smoke test may take.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    python: str = "3.15"
    nuitka: Annotated[str, Field(min_length=1, max_length=200)] = ">=4.4.1"
    manylinux_image: str = "quay.io/pypa/manylinux_2_28_x86_64"
    debian_newest: str = "trixie"
    # Strict: a lax int reads `true` as 1 second and "60" or 2.0 as numbers, so a wrong value
    # would set a timeout nobody wrote; TOML, --set and the environment all give a real int.
    timeout_seconds: Annotated[StrictInt, Field(ge=1, le=_MAX_TIMEOUT_SECONDS)] = 3600

    @field_validator("python", mode="before")
    @classmethod
    def _quoted(cls, value: object) -> object:
        # An unquoted TOML value or `--set nuitka.python=3.15` arrives as a number, and a number
        # cannot be read back: 3.10 is the float 3.1. Refuse it with the remedy, never convert.
        # A boolean is not a number here: the string check refuses it as one.
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            msg = f'{value!r} is a number; quote it, e.g. "3.15" (an unquoted 3.10 reads as 3.1)'
            raise ValueError(msg)
        return value

    @field_validator("python", mode="after")
    @classmethod
    def _minor(cls, value: str) -> str:
        if _PYTHON_MINOR.fullmatch(value) is None:
            msg = f'must be a Python minor version such as "3.15", not {value!r}'
            raise ValueError(msg)
        return value

    @field_validator("manylinux_image", mode="after")
    @classmethod
    def _image(cls, value: str) -> str:
        if _IMAGE.fullmatch(value) is None:
            msg = f'must be an image name such as "quay.io/pypa/manylinux_2_28_x86_64", not {value!r}'
            raise ValueError(msg)
        return value

    @field_validator("debian_newest", mode="after")
    @classmethod
    def _codename(cls, value: str) -> str:
        if _CODENAME.fullmatch(value) is None:
            msg = f'must be a Debian codename in lower-case letters such as "trixie", not {value!r}'
            raise ValueError(msg)
        return value

    @field_validator("nuitka", mode="after")
    @classmethod
    def _specifier(cls, value: str) -> str:
        # A version range of Nuitka only: a package name or an environment marker here would
        # install something else, or nothing, under the name of the build's compiler.
        try:
            SpecifierSet(value)
        except InvalidSpecifier:
            msg = f"{value!r} is not a version range such as '>=4.4.1'"
            raise ValueError(msg) from None
        return value.strip()

    @property
    def requirement(self) -> str:
        """What the build installs: ``nuitka`` with this version range.

        Example:
            >>> NuitkaSettings(nuitka="==4.4.1").requirement
            'nuitka==4.4.1'
        """
        return f"nuitka{self.nuitka}"


def load_nuitka_project(tool_bmk: Mapping[str, Any], *, scripts: Mapping[str, str]) -> NuitkaProject | None:
    """The project's ``[tool.bmk.nuitka]`` table, or None when it has none.

    Args:
        tool_bmk: The raw ``[tool.bmk]`` table of ``pyproject.toml``.
        scripts: The project's ``[project.scripts]``.

    Returns:
        The validated table with its entries resolved, or None when the table is absent.

    Raises:
        ConfigurationError: The table is malformed; one line per problem, each naming its key.
    """
    raw = tool_bmk.get("nuitka")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ConfigurationError(f"{_TABLE} must be a table, got {type(raw).__name__}")
    try:
        table = _ProjectTable.model_validate(dict(cast("Mapping[str, object]", raw)))
    except ValidationError as exc:
        problems = "; ".join(
            _problem("tool.bmk.nuitka", item, known=_TABLE_KEYS, item_known=_ITEM_KEYS)
            for item in exc.errors(include_url=False)
        )
        raise ConfigurationError(f"{_TABLE}: {problems}") from None
    return NuitkaProject(
        targets=table.targets,
        executables=_executables(table, scripts=scripts),
        nuitka_args=table.nuitka_args,
        include_package_data=table.include_package_data,
    )


def _executables(table: _ProjectTable, *, scripts: Mapping[str, str]) -> tuple[NuitkaExecutable, ...]:
    """The table's executables with their entries resolved: the listed ones, else the one ``entry`` names."""
    if not table.executables:
        entry, entry_point = resolve_entry(table.entry, scripts=scripts, where=_TABLE)
        return (NuitkaExecutable(entry=entry, entry_point=entry_point),)
    resolved: list[NuitkaExecutable] = []
    for item in table.executables:
        entry, entry_point = resolve_entry(item.entry, scripts=scripts, where=f"{_TABLE} executables")
        resolved.append(NuitkaExecutable(entry=entry, entry_point=entry_point, nuitka_args=item.nuitka_args))
    return tuple(resolved)


def resolve_entry(entry: str, *, scripts: Mapping[str, str], where: str = "") -> tuple[str, str]:
    """A console script name and its ``module:function``; an empty name means the first one.

    Args:
        entry: A ``[project.scripts]`` name, or empty for the first one declared.
        scripts: The project's ``[project.scripts]``.
        where: What named the entry (``--entry``, the table), put before the refusal message;
            empty when nothing did and the first script is taken.

    Returns:
        ``(name, "module:function")``.

    Raises:
        ConfigurationError: The project declares no console script, the name is not one of
            them or not a plain file name (it names the executable's files), or its value is
            not a plain ``module:function`` the launcher can import.

    Example:
        >>> resolve_entry("", scripts={"tool": "pkg.cli:main"})
        ('tool', 'pkg.cli:main')
    """
    lead = f"{where}: " if where else ""
    if not scripts:
        raise ConfigurationError(f"{lead}an executable runs a console script, and [project.scripts] declares none")
    name = entry or next(iter(scripts))
    if name not in scripts:
        known = ", ".join(repr(key) for key in scripts)
        raise ConfigurationError(f"{lead}entry {name!r} is not in [project.scripts] (declared: {known})")
    # Every route to a build passes here (the table's entry, each executables item, --entry and
    # the first script), and the builders use the name as a path, so it is checked before any.
    problem = entry_name_problem(name)
    if problem is not None:
        which = f"entry {name!r}" if entry else f"the first [project.scripts] name {name!r}"
        raise ConfigurationError(f"{lead}{which} {problem}")
    value = scripts[name].strip()
    if _ENTRY_POINT.fullmatch(value) is None:
        raise ConfigurationError(
            f"{lead}[project.scripts] {name!r} = {value!r} is not a plain module:function the build can import"
        )
    return name, value


def parse_nuitka_settings(section: object) -> NuitkaSettings:
    """bmk's ``[nuitka]`` section; absent or empty means every default.

    Args:
        section: The raw ``[nuitka]`` value of bmk's loaded configuration.

    Returns:
        The validated settings.

    Raises:
        ConfigurationError: A value is refused; one line per problem, each naming its key.

    Example:
        >>> parse_nuitka_settings({}).python
        '3.15'
    """
    raw = dict(cast("Mapping[str, object]", section)) if isinstance(section, Mapping) else {}
    try:
        return NuitkaSettings.model_validate(raw)
    except ValidationError as exc:
        problems = "; ".join(_problem("nuitka", item, known=_SECTION_KEYS) for item in exc.errors(include_url=False))
        raise ConfigurationError(f"bmk configuration: {problems}") from None


def require_build_python(declared_minors: tuple[str, ...], *, python: str) -> None:
    """Refuse a project that does not declare the minor executables are compiled on.

    Args:
        declared_minors: The ``X.Y`` the project's Python classifiers declare.
        python: The build minor from bmk's ``[nuitka]`` section.

    Raises:
        RefusalError: The project does not declare ``python`` (a precondition refusal).
    """
    if python in declared_minors:
        return
    declared = ", ".join(declared_minors) or "none"
    raise RefusalError(
        f"executables are compiled only on Python {python}; add the classifier "
        f"'Programming Language :: Python :: {python}' (declared: {declared}) or drop {_TABLE}"
    )


#: A value of the wrong type, in bmk's words: what the key takes, then what it holds (`_kind`).
_TYPE_WORDS = {
    "string_type": "must be a string",
    "bool_type": "must be true or false",
    "int_type": "must be a whole number",
    "int_parsing": "must be a whole number",
    "int_from_float": "must be a whole number",
}


def _keys(model: type[BaseModel]) -> tuple[str, ...]:
    """The keys ``model`` reads, as written in TOML, for a refusal of an unknown one."""
    return tuple(field.alias or name for name, field in model.model_fields.items())


_TABLE_KEYS = _keys(_ProjectTable)
_ITEM_KEYS = _keys(_ExecutableTable)
_SECTION_KEYS = _keys(NuitkaSettings)


def _bound_words(item: ErrorDetails) -> str | None:
    """A value outside a length or range bound, in bmk's words, or None for another refusal."""
    ctx: dict[str, Any] = item.get("ctx") or {}
    value = item["input"]
    match item["type"]:
        case "too_short" | "string_too_short" if ctx.get("min_length") == 1:
            return "must not be empty"
        case "string_too_long":
            return f"must be at most {ctx['max_length']} characters, not {len(value)}"
        case "greater_than_equal":
            return f"must be at least {ctx['ge']}, not {value!r}"
        case "less_than_equal":
            return f"must be at most {ctx['le']}, not {value!r}"
        case _:
            return None


def _unknown_key(key: str | int, *, known: tuple[str, ...]) -> str:
    """Why ``key`` is refused: the key it spells with underscores, else the keys read here.

    Example:
        >>> _unknown_key("nuitka_args", known=("entry", "nuitka-args"))
        'unknown key; use nuitka-args'
        >>> _unknown_key("args", known=("entry", "nuitka-args"))
        'unknown key (known here: entry, nuitka-args)'
    """
    dashed = str(key).replace("_", "-")
    if dashed in known:
        return f"unknown key; use {dashed}"
    return f"unknown key (known here: {', '.join(known)})"


def _reason(item: ErrorDetails, *, known: tuple[str, ...]) -> str:
    """Why the value at ``item`` is refused, in bmk's words; only bmk's own validators' text is kept."""
    kind = item["type"]
    if kind == "value_error":
        return item["msg"].removeprefix("Value error, ")
    if kind in _TYPE_WORDS:
        return f"{_TYPE_WORDS[kind]}, not {_kind(item['input'])}"
    if kind == "missing":
        return "must be set"
    if kind == "extra_forbidden":
        return _unknown_key(item["loc"][-1], known=known)
    # Any refusal not named above still never shows the library's text: it names its own models
    # and internal tags, which a project cannot act on.
    return _bound_words(item) or f"cannot be {_kind(item['input'])} here"


def _problem(prefix: str, item: ErrorDetails, *, known: tuple[str, ...], item_known: tuple[str, ...] = ()) -> str:
    """One refusal line, ``<prefix>.<key>[<index>]: <reason>``, never echoing a library's internals.

    A list index stays in the key (``executables[1].nuitka-args``), so a refusal in one item of
    several names that item; an unknown key inside an item lists the item's keys (``item_known``).
    """
    location = ""
    for part in item["loc"]:
        location += f"[{part}]" if isinstance(part, int) else (f".{part}" if location else str(part))
    in_item = bool(item_known) and any(isinstance(part, int) for part in item["loc"][:-1])
    reason = _reason(item, known=item_known if in_item else known)
    return f"{prefix}.{location}: {reason}" if location else f"{prefix}: {reason}"
