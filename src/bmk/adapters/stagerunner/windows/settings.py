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

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, cast

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from bmk.adapters.stagerunner.validation_words import model_keys, refusal_line

__all__ = ["WindowsConfig", "WindowsSettings", "parse_windows_config"]

# A host or user name goes into ssh's argv as `user@host`: a leading dash would be read as an
# option, and whitespace or shell characters are never part of a real name. The shapes are checked
# in validators, so a refusal says what the key takes in bmk's words; ASCII classes, since a
# non-ASCII letter names no host or account here.
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_NAME_RULE = '(letters, digits and "._-", not starting with "." or "-")'
# Only the start is checked (server and share); the rest of a UNC path is free.
_UNC_START = re.compile(r"\\\\[^\\/\s]+\\[^\\/]+")
_DRIVE = re.compile(r"[A-Za-z]:")
_MAX_TIMEOUT_SECONDS = 86_400


def _as_text(value: object) -> object:
    # lib_layered_config reads an unquoted all-digit environment value as an int.
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else value


class WindowsSettings(BaseModel):
    """The ``[windows]`` section; an unknown key is refused so a misspelt one cannot hide.

    Attributes:
        host: The Windows host to ssh into; with ``hosts`` set, the last resort when none of them answers.
        hosts: Windows machines that share the work, in order of preference; each run picks one
            (see :mod:`.hosts`). All of them take the same user, key, share and drive.
        workday_host: The one of ``hosts`` to prefer Monday to Friday when the locked screens do not
            decide; empty for no preference.
        copy_hosts: Machines that test from a copy bmk sends instead of from the share, for one
            reached over a VPN, where every file access on the share is a round trip.
        busy_percent: From this CPU load on, a machine counts as busy and the next one is taken.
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

    host: Annotated[str, BeforeValidator(_as_text), Field(max_length=253)]
    hosts: Annotated[
        tuple[Annotated[str, BeforeValidator(_as_text), Field(max_length=253)], ...], Field(max_length=16)
    ] = ()
    workday_host: Annotated[str, BeforeValidator(_as_text), Field(max_length=253)] = ""
    copy_hosts: Annotated[
        tuple[Annotated[str, BeforeValidator(_as_text), Field(max_length=253)], ...], Field(max_length=16)
    ] = ()
    busy_percent: Annotated[StrictInt, Field(ge=1, le=100)] = 80
    user: Annotated[str, BeforeValidator(_as_text), Field(max_length=104)]
    ssh_key: Path
    share_unc: Annotated[str, Field(max_length=260)]
    drive: str = "W:"
    local_share_root: Path
    password_file: Path
    # Strict: a lax int reads `true` as 1 second and "60" or 2.0 as numbers, so a wrong value
    # would set a timeout nobody wrote; TOML, --set and the environment all give a real int.
    timeout_seconds: Annotated[StrictInt, Field(ge=1, le=_MAX_TIMEOUT_SECONDS)] = 3600

    @field_validator("host", mode="after")
    @classmethod
    def _host_name(cls, value: str) -> str:
        if _NAME.fullmatch(value) is None:
            msg = f'must be a host name such as "winbox" {_NAME_RULE}, not {value!r}'
            raise ValueError(msg)
        return value

    @field_validator("hosts", "copy_hosts", mode="after")
    @classmethod
    def _host_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for name in value:
            cls._host_name(name)
        if len({name.casefold() for name in value}) != len(value):
            msg = "must name each machine once"
            raise ValueError(msg)
        return value

    @field_validator("copy_hosts", mode="after")
    @classmethod
    def _copy_hosts_are_used(cls, value: tuple[str, ...], info: ValidationInfo) -> tuple[str, ...]:
        if "hosts" not in info.data or "host" not in info.data:
            return value
        known = (*info.data["hosts"], info.data["host"])
        for name in value:
            if name not in known:
                msg = f"must name machines from windows.hosts or windows.host, not {name!r}"
                raise ValueError(msg)
        return value

    @field_validator("workday_host", mode="after")
    @classmethod
    def _workday_host_listed(cls, value: str, info: ValidationInfo) -> str:
        # A refused `hosts` is missing from info.data and already reported on its own.
        if value and "hosts" in info.data and value not in info.data["hosts"]:
            msg = f"must be one of windows.hosts, not {value!r}"
            raise ValueError(msg)
        return value

    @field_validator("user", mode="after")
    @classmethod
    def _user_name(cls, value: str) -> str:
        if _NAME.fullmatch(value) is None:
            msg = f'must be a user name such as "builder" {_NAME_RULE}, not {value!r}'
            raise ValueError(msg)
        return value

    @field_validator("share_unc", mode="after")
    @classmethod
    def _unc(cls, value: str) -> str:
        if _UNC_START.match(value) is None:
            msg = f'must be a share as Windows names it, such as "\\\\server\\share", not {value!r}'
            raise ValueError(msg)
        return value

    @field_validator("drive", mode="after")
    @classmethod
    def _drive_letter(cls, value: str) -> str:
        if _DRIVE.fullmatch(value) is None:
            msg = f'must be a drive letter and a colon such as "W:", not {value!r}'
            raise ValueError(msg)
        return value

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
        'windows.user: must be set'
    """
    raw = dict(cast("Mapping[str, object]", section)) if isinstance(section, Mapping) else {}
    if not raw:
        return WindowsConfig()
    try:
        return WindowsConfig(settings=WindowsSettings.model_validate(raw))
    except ValidationError as exc:
        problems = (refusal_line("windows", item, known=_KEYS) for item in exc.errors(include_url=False))
        return WindowsConfig(problems=tuple(problems))


#: The keys the section reads, for a refusal of an unknown one.
_KEYS = model_keys(WindowsSettings)
