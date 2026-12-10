"""A refused configuration value in bmk's words, never the validation library's.

A reader of a TOML table or of a bmk configuration section validates it with a pydantic model and
turns each refusal into one line, ``<prefix>.<key>[<index>]: <reason>``. The reason is bmk's own
sentence: a validator's text, a wrong type with what the key holds instead, a missing or empty
value, an unknown key with the keys read there, a value outside a bound. The library's own text
names its private models and internal tags, which a project cannot act on, so it is never shown.

Contents:
    * :func:`value_kind` - what a value is, as a refusal names it.
    * :func:`model_keys` - the keys a model reads, as written in TOML.
    * :func:`refusal_line` - one refusal line for one validation error.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic import BaseModel
    from pydantic_core import ErrorDetails

__all__ = ["model_keys", "refusal_line", "value_kind"]

#: What a TOML value is, in the words of its reader; bool comes before int, which it subclasses.
_KINDS: tuple[tuple[type | tuple[type, ...], str], ...] = (
    (bool, "a boolean"),
    (int, "a number"),
    (float, "a decimal number"),
    (str, "a string"),
    (Mapping, "a table"),
    ((list, tuple), "a list"),
)

#: A value of the wrong type, in bmk's words: what the key takes, then what it holds (`value_kind`).
_TYPE_WORDS = {
    "string_type": "must be a string",
    "bool_type": "must be true or false",
    "int_type": "must be a whole number",
    "int_parsing": "must be a whole number",
    "int_from_float": "must be a whole number",
    "path_type": "must be a path",
}


def value_kind(value: object) -> str:
    """What ``value`` is, as a refusal names it: a string, a number, a table, ...

    Example:
        >>> value_kind(True), value_kind(3), value_kind({})
        ('a boolean', 'a number', 'a table')
    """
    return next((words for kind, words in _KINDS if isinstance(value, kind)), type(value).__name__)


def model_keys(model: type[BaseModel]) -> tuple[str, ...]:
    """The keys ``model`` reads, as written in TOML, for a refusal of an unknown one."""
    return tuple(field.alias or name for name, field in model.model_fields.items())


def _bound_words(item: ErrorDetails) -> str | None:
    """A value outside a length or range bound, in bmk's words, or None for another refusal."""
    ctx: dict[str, Any] = item.get("ctx") or {}
    value = item["input"]
    match item["type"]:
        case "too_short" | "string_too_short" if ctx.get("min_length") == 1:
            return "must not be empty"
        case "string_too_long" | "too_long":
            # A length bound after a before-validator reports the generic too_long, for a string too.
            unit = "characters" if isinstance(value, str) else "items"
            return f"must be at most {ctx['max_length']} {unit}, not {len(value)}"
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
        return f"{_TYPE_WORDS[kind]}, not {value_kind(item['input'])}"
    if kind == "missing":
        return "must be set"
    if kind == "extra_forbidden":
        return _unknown_key(item["loc"][-1], known=known)
    # Any refusal not named above still never shows the library's text: it names its own models
    # and internal tags, which a project cannot act on.
    return _bound_words(item) or f"cannot be {value_kind(item['input'])} here"


def refusal_line(prefix: str, item: ErrorDetails, *, known: tuple[str, ...], item_known: tuple[str, ...] = ()) -> str:
    """One refusal line, ``<prefix>.<key>[<index>]: <reason>``, never echoing a library's internals.

    Args:
        prefix: What the key sits under, as a project writes it (``tool.bmk.nuitka``, ``nuitka``).
        item: One error of the model's ``ValidationError.errors()``.
        known: The keys the model reads, for a refusal of an unknown one (:func:`model_keys`).
        item_known: The keys an item of a list reads, when the model holds a list of tables.

    Returns:
        The line. A list index stays in the key (``executables[1].nuitka-args``), so a refusal in
        one item of several names that item; an unknown key inside an item lists the item's keys.
    """
    location = ""
    for part in item["loc"]:
        location += f"[{part}]" if isinstance(part, int) else (f".{part}" if location else str(part))
    in_item = bool(item_known) and any(isinstance(part, int) for part in item["loc"][:-1])
    reason = _reason(item, known=item_known if in_item else known)
    return f"{prefix}.{location}: {reason}" if location else f"{prefix}: {reason}"
