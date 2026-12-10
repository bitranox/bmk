"""bmk's ``[windows]`` configuration section: where and how the Windows test gate runs.

The section is read once by the CLI dispatcher (``run_command``) and travels to the stage in the
``StageContext``. It is validated there but NOT refused there: a malformed section must stop only
the Windows gate, never every other command, so the outcome is carried as a value
(:class:`WindowsConfig`) holding either the settings or the problems.

Contents:
    * :class:`WindowsSettings` - the validated section.
    * :class:`WindowsConfig` - the settings, or why there are none.
    * :func:`parse_windows_config` - the raw section as a :class:`WindowsConfig`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, cast

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictInt, ValidationError, field_validator

if TYPE_CHECKING:
    from pydantic_core import ErrorDetails

__all__ = ["WindowsConfig", "WindowsSettings", "parse_windows_config"]

# A host or user name goes into ssh's argv as `user@host`: a leading dash would be read as an
# option, and whitespace or shell characters are never part of a real name.
_NAME_PATTERN = r"^[A-Za-z0-9_][A-Za-z0-9._-]*$"
_UNC_PATTERN = r"^\\\\[^\\/\s]+\\[^\\/]+"
_DRIVE_PATTERN = r"^[A-Za-z]:$"
_MAX_TIMEOUT_SECONDS = 86_400


def _as_text(value: object) -> object:
    # lib_layered_config reads an unquoted all-digit environment value as an int.
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else value


class WindowsSettings(BaseModel):
    """The ``[windows]`` section; an unknown key is refused so a misspelt one cannot hide.

    Attributes:
        host: The Windows host to ssh into.
        user: The account for ssh and for the share mapping.
        ssh_key: The private key ssh authenticates with (no password prompt is ever offered).
        share_unc: The share the project tree lives on, as Windows names it (``\\\\server\\share``).
        drive: The drive letter the agent maps the share to, per ssh logon session.
        local_share_root: Where this machine mounts that same share; a project outside it is refused.
        password_file: The file holding the share password, one line. Only its path is configured;
            the password travels on ssh's stdin, never on a command line.
        timeout_seconds: The longest a whole remote run may take before its process tree is killed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    host: Annotated[str, BeforeValidator(_as_text), Field(pattern=_NAME_PATTERN, max_length=253)]
    user: Annotated[str, BeforeValidator(_as_text), Field(pattern=_NAME_PATTERN, max_length=104)]
    ssh_key: Path
    share_unc: Annotated[str, Field(pattern=_UNC_PATTERN, max_length=260)]
    drive: Annotated[str, Field(pattern=_DRIVE_PATTERN)] = "W:"
    local_share_root: Path
    password_file: Path
    # Strict: a lax int reads `true` as 1 second and "60" or 2.0 as numbers, so a wrong value
    # would set a timeout nobody wrote; TOML, --set and the environment all give a real int.
    timeout_seconds: Annotated[StrictInt, Field(ge=1, le=_MAX_TIMEOUT_SECONDS)] = 3600

    @field_validator("ssh_key", "local_share_root", "password_file", mode="after")
    @classmethod
    def _expand_home(cls, value: Path) -> Path:
        return value.expanduser()

    @field_validator("local_share_root", mode="after")
    @classmethod
    def _absolute(cls, value: Path) -> Path:
        if not value.is_absolute():
            msg = f"must be an absolute path, got {str(value)!r}"
            raise ValueError(msg)
        return value


@dataclass(frozen=True, slots=True)
class WindowsConfig:
    """The ``[windows]`` section as the gate needs it: settings, or why there are none.

    Attributes:
        settings: The validated section; None when it is absent or refused.
        problems: One line per refused value, each naming its key; empty when none.
    """

    settings: WindowsSettings | None = None
    problems: tuple[str, ...] = ()


def parse_windows_config(section: object) -> WindowsConfig:
    """Validate the raw ``[windows]`` section; an absent or empty section configures nothing.

    Args:
        section: The raw ``[windows]`` value of the loaded configuration.

    Returns:
        The settings, or the problems that refused them; never raises.

    Example:
        >>> parse_windows_config({}).settings is None
        True
        >>> parse_windows_config({"host": "winbox"}).problems[0]
        'windows.user: Field required'
    """
    raw = dict(cast("Mapping[str, object]", section)) if isinstance(section, Mapping) else {}
    if not raw:
        return WindowsConfig()
    try:
        return WindowsConfig(settings=WindowsSettings.model_validate(raw))
    except ValidationError as exc:
        return WindowsConfig(problems=tuple(_problem(item) for item in exc.errors(include_url=False)))


def _problem(item: ErrorDetails) -> str:
    """One refusal line, ``windows.<key>: <reason>``, never echoing a library's internals."""
    location = ".".join(str(part) for part in item["loc"])
    return f"windows.{location}: {item['msg']}"
