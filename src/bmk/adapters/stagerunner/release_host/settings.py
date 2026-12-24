"""bmk's ``[gitea]`` configuration section: which Gitea server answers for a git remote's host.

One table per host, named as the remote URL names it (a host name or an ssh alias), holding the
server's API address and the path of the token file. An entry decides where a token is sent, so it
is taken only from the machine's own configuration. The ``.env`` search starts in the project's
directory, so a value from there makes its entry unusable rather than being used or skipped: it has
already replaced the machine's own value by the time the layers are merged.

Like ``[windows]`` the section is validated when a command starts but never refused there: a bad
entry must stop only a release to that host, so its problems travel with it.

Contents:
    * :class:`GiteaServer` - one validated entry.
    * :class:`GiteaHosts` - every entry, and why some cannot be used.
    * :func:`parse_gitea_hosts` - the raw section as :class:`GiteaHosts`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, cast

import httpx2
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..validation_words import model_keys, refusal_line

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["GiteaHosts", "GiteaServer", "parse_gitea_hosts"]

SECTION = "gitea"

#: The layers a project cannot write: bmk's own defaults, the machine's and the user's files, the
#: caller's environment and the command line (``--set``). The ``.env`` layer is the one left out.
_MACHINE_LAYERS = frozenset({"defaults", "app", "host", "user", "env", "cli"})
_API_ROOT = "/api/v1"
_HIGHEST_PORT = 65535
_PLAIN_URL = re.compile(r"[!-~]+")


class GiteaServer(BaseModel):
    """One ``[gitea.<host>]`` table; an unknown key is refused so a misspelt one cannot hide.

    Attributes:
        api_url: The API's base address, ending in ``/api/v1``, without a trailing slash.
        token_file: The file holding the access token, one line. Only its path is configured.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    api_url: Annotated[str, Field(max_length=2000)]
    token_file: Path

    @field_validator("api_url", mode="after")
    @classmethod
    def _api_address(cls, value: str) -> str:
        # The refused value is not quoted: it may carry a password.
        rule = f'must be an http(s) address ending in {_API_ROOT}, such as "https://git.example.com{_API_ROOT}"'
        address = value.rstrip("/")
        if _PLAIN_URL.fullmatch(address) is None or "\\" in address:
            raise ValueError(rule)
        try:
            url = httpx2.URL(address)
        except httpx2.InvalidURL:
            raise ValueError(rule) from None
        if url.scheme not in {"http", "https"} or not url.host or not url.path.endswith(_API_ROOT):
            raise ValueError(rule)
        if url.port is not None and not 0 < url.port <= _HIGHEST_PORT:  # httpx2 takes any number
            raise ValueError(rule)
        if url.userinfo or "@" in address or url.query or url.fragment or "?" in address or "#" in address:
            msg = f"{rule}, without credentials, a query or a fragment"
            raise ValueError(msg)
        return address

    @field_validator("token_file", mode="after")
    @classmethod
    def _absolute(cls, value: Path) -> Path:
        # A relative path would be read from the project being released.
        try:
            expanded = value.expanduser()
        except RuntimeError:
            msg = "names a home directory this account does not have"
            raise ValueError(msg) from None
        if not expanded.is_absolute():
            msg = f'must be an absolute path or start with "~", got {str(value)!r}'
            raise ValueError(msg)
        return expanded


class GiteaHosts(BaseModel):
    """The ``[gitea]`` section: a server per host, or why a host's entry cannot be used.

    Attributes:
        servers: The usable entries by host name in lower case.
        problems: One line per refused value, by host name in lower case; the empty name holds
            what is wrong with the section as a whole.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    servers: Mapping[str, GiteaServer] = {}
    problems: Mapping[str, tuple[str, ...]] = {}

    @property
    def section_problems(self) -> tuple[str, ...]:
        """What is wrong with the section as a whole; a host without an entry may be meant by it."""
        return self.problems.get("", ())


def parse_gitea_hosts(section: object, *, layer_of: Callable[[str], str | None]) -> GiteaHosts:
    """Validate the raw ``[gitea]`` section; never raises.

    Args:
        section: The raw ``[gitea]`` value of the loaded configuration.
        layer_of: The configuration layer a dotted key's value came from, None when unknown. A
            value whose layer is unknown is refused like one from ``.env``.

    Returns:
        The entries and the problems.

    Example:
        >>> entry = {"api_url": "https://git.example.com/api/v1", "token_file": "~/token"}
        >>> sorted(parse_gitea_hosts({"forge": entry}, layer_of=lambda key: "user").servers)
        ['forge']
        >>> parse_gitea_hosts({"forge": entry}, layer_of=lambda key: "dotenv").problems["forge"][0]
        'gitea.forge.api_url: comes from a .env file; set it in the user or host configuration'
    """
    if not isinstance(section, Mapping):
        return GiteaHosts(problems={"": (f"{SECTION}: must hold one table per host",)})
    servers: dict[str, GiteaServer] = {}
    problems: dict[str, tuple[str, ...]] = {}
    for name, entry in cast("Mapping[str, object]", section).items():
        prefix = f"{SECTION}.{name}"
        if not isinstance(entry, Mapping):
            problems[""] = (*problems.get("", ()), f"{prefix}: must be a table named after a host")
            continue
        host = name.lower()
        found = _foreign_values(prefix, cast("Mapping[str, object]", entry), layer_of)
        if host in servers or host in problems:
            found = (*found, f"{prefix}: a second table for this host; host names ignore case")
            servers.pop(host, None)
        if found:
            problems[host] = found
            continue
        try:
            servers[host] = GiteaServer.model_validate(entry)
        except ValidationError as exc:
            lines = (refusal_line(prefix, item, known=_KEYS) for item in exc.errors(include_url=False))
            problems[host] = tuple(lines)
    return GiteaHosts(servers=servers, problems=problems)


def _foreign_values(prefix: str, entry: Mapping[str, object], layer_of: Callable[[str], str | None]) -> tuple[str, ...]:
    """One line per value of ``entry`` that a project could have written."""
    keys = (f"{prefix}.{key}" for key in entry)
    return tuple(line for key in keys if (line := _foreign_value(key, layer_of(key))) is not None)


def _foreign_value(key: str, layer: str | None) -> str | None:
    if layer in _MACHINE_LAYERS:
        return None
    where = "a .env file" if layer == "dotenv" else "an unknown source"
    return f"{key}: comes from {where}; set it in the user or host configuration"


#: The keys an entry reads, for a refusal of an unknown one.
_KEYS = model_keys(GiteaServer)
