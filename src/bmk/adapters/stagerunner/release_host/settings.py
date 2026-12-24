"""bmk's ``[gitea]`` configuration section: which Gitea server answers for a git remote's host.

One table per host, named as the remote URL names it (a host name or an ssh alias), holding the
server's API address and the path of the token file. An entry decides where a token is sent, so it
is taken only from the machine's own configuration. The ``.env`` search starts in the project's
directory, so the entries are read from the configuration loaded WITHOUT any ``.env``, and a host
whose values differ once the ``.env`` is merged in is refused rather than read as if the ``.env``
were not there. The two are compared as nested data: a joined name such as
``gitea.git.example.com.api_url`` stands for the table of a quoted host and for tables inside each
other, so asking the merged configuration where that name came from can answer for the other one.

Like ``[windows]`` the section is validated when a command starts but never refused there: a bad
entry must stop only a release to that host, so its problems travel with it.

Contents:
    * :class:`GiteaServer` - one validated entry.
    * :class:`GiteaHosts` - every entry, and why some cannot be used.
    * :func:`parse_gitea_hosts` - the raw section as :class:`GiteaHosts`.
    * :func:`unread_gitea_hosts` - the same for a section that could not be read.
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

__all__ = ["GiteaHosts", "GiteaServer", "parse_gitea_hosts", "unread_gitea_hosts"]

SECTION = "gitea"

#: A place in the section: the keys from the host's table down to the value.
_Path = tuple[str, ...]

_WHERE_TO_SET = "set it in the user or host configuration"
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
        """Accept a path, which from then on is shown in messages and passed to the release stage.

        The usual mistake is the token itself in place of its path, so nothing is a path only
        because it looks like one: it is absolute AND the folder it names exists. The root folder
        does not count, since a token may start with a slash; there the file itself has to exist.
        ``~name`` is refused: Windows turns any name into a folder beside the own home directory.
        The refused value is never quoted.
        """
        try:
            expanded = value.expanduser() if value.parts[:1] == ("~",) else value
        except RuntimeError:
            msg = "starts with ~, and this account has no home directory"
            raise ValueError(msg) from None
        if not expanded.is_absolute():  # a relative path would be read from the project being released
            msg = 'must be an absolute path or start with "~/" (the path of the token file, not the token)'
            raise ValueError(msg)
        folder = expanded.parent
        if not _answers_yes(expanded.is_file) and (folder == folder.parent or not _answers_yes(folder.is_dir)):
            msg = "names a file in a folder that does not exist (it takes the path of the token file, not the token)"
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
        """What is wrong with the section as a whole; it may have been meant for any host without an entry."""
        return self.problems.get("", ())


def parse_gitea_hosts(section: object, *, without_dotenv: object) -> GiteaHosts:
    """Validate the raw ``[gitea]`` section; never raises.

    Args:
        section: The raw ``[gitea]`` value of the loaded configuration; only compared, never used.
        without_dotenv: The same value of the configuration loaded without any ``.env``, which the
            entries are read from.

    Returns:
        The entries and the problems.

    Example:
        >>> own = {"forge": {"api_url": "https://git.example.com/api/v1", "token_file": "~/token"}}
        >>> sorted(parse_gitea_hosts(own, without_dotenv=own).servers)
        ['forge']
        >>> merged = {"forge": {**own["forge"], "api_url": "https://other.example.com/api/v1"}}
        >>> parse_gitea_hosts(merged, without_dotenv=own).problems["forge"][0]
        'gitea.forge.api_url: comes from a .env file; set it in the user or host configuration'
    """
    own = _own_entries(without_dotenv)
    foreign = _dotenv_problems(section, without_dotenv)
    replaced = "" in foreign  # the section itself, whose tables the caller may not see any more
    return GiteaHosts(
        servers={host: server for host, server in own.servers.items() if not replaced and host not in foreign},
        problems={**own.problems, **foreign},
    )


def unread_gitea_hosts(reason: str) -> GiteaHosts:
    """A section nobody could read: no entry, and ``reason`` as the problem of the whole section."""
    return GiteaHosts(problems={"": (reason,)})


def _own_entries(section: object) -> GiteaHosts:
    """The entries of a section no project can have written."""
    if not isinstance(section, Mapping):
        return GiteaHosts(problems={"": (f"{SECTION}: must hold one table per host",)})
    servers: dict[str, GiteaServer] = {}
    problems: dict[str, tuple[str, ...]] = {}
    nested = _nested_hosts(cast("Mapping[str, object]", section))
    for name, entry in cast("Mapping[str, object]", section).items():
        prefix = f"{SECTION}.{name}"
        host = name.lower()
        if not isinstance(entry, Mapping):
            line = f"{prefix}: must be a table named after a host"
            # Also the host's own problem: a value under its name is an entry that cannot be used.
            problems[""] = (*problems.get("", ()), line)
            problems[host] = (line,)
            continue
        if host in servers or host in problems:
            servers.pop(host, None)
            problems[host] = (f"{prefix}: a second table for this host; host names ignore case",)
            continue
        try:
            servers[host] = GiteaServer.model_validate(entry)
        except ValidationError as exc:
            lines = (refusal_line(prefix, item, known=_KEYS) for item in exc.errors(include_url=False))
            problems[host] = tuple(lines)
    usable = {host: server for host, server in servers.items() if host not in nested}
    return GiteaHosts(servers=usable, problems={**nested, **problems})


def _answers_yes(probe: Callable[[], bool]) -> bool:
    """``probe()``, with a place this account may not look into counted as no."""
    try:
        return probe()
    except OSError:  # Path.is_file and is_dir raise EACCES before Python 3.14
        return False


def _nested_hosts(section: Mapping[str, object]) -> dict[str, tuple[str, ...]]:
    """The hosts written without quotes, whose dots made tables inside each other.

    ``--set gitea.git.example.com.api_url=...`` and a ``BMK___GITEA__GIT__EXAMPLE__COM__...``
    variable arrive so. Skipping them would send the token to the address of a quoted table the
    caller meant to replace.
    """
    found: dict[str, tuple[str, ...]] = {}
    for path in _values(section):
        match path:
            case (_, below, _, *_) if below not in _KEYS:
                line = (
                    f"{_shown(path)}: a host name with dots needs quotes, so write the entry in a "
                    f'configuration file as [{SECTION}."<host>"]'
                )
                found.update(dict.fromkeys(_hosts_of(path), (line,)))
            case _:
                pass
    return found


def _dotenv_problems(merged: object, own: object) -> dict[str, tuple[str, ...]]:
    """One line per value that a ``.env`` brought or changed, by the hosts it may be about.

    Nothing is looked for the other way round: a ``.env`` cannot take a value away without putting
    its own in the place of that value or of a table around it.
    """
    without = _values(own)
    found: dict[str, tuple[str, ...]] = {}
    for path, value in _values(merged).items():
        if without.get(path) != value:
            line = f"{_shown(path)}: comes from a .env file; {_WHERE_TO_SET}"
            for host in _hosts_of(path):
                found[host] = (*found.get(host, ()), line)
    return found


def _values(section: object, path: _Path = ()) -> dict[_Path, object]:
    """Every value of the section by its key path; a section that is no table is the value of ``()``."""
    if not isinstance(section, Mapping):
        return {path: section}
    tables = (_values(below, (*path, key)) for key, below in cast("Mapping[str, object]", section).items())
    return {place: value for table in tables for place, value in table.items()}


def _hosts_of(path: _Path) -> set[str]:
    """Every host the value at ``path`` may be meant for, whether or not its name was quoted.

    Example:
        >>> sorted(_hosts_of(("Git", "example", "api_url")))
        ['git', 'git.example', 'git.example.api_url']
    """
    return {".".join(path[:length]).lower() for length in range(1, len(path) + 1)} or {""}


def _shown(path: _Path) -> str:
    """The setting's name for a message; a ``.env`` chooses part of it, so it is cut to plain text."""
    name = ".".join((SECTION, *path))
    return "".join(char if char.isprintable() else "?" for char in name)[:200]


#: The keys an entry reads, for a refusal of an unknown one.
_KEYS = model_keys(GiteaServer)
