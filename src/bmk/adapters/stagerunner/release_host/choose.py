"""The release server for a git remote, or why no release entry can be made there.

Both stages of a release ask here before anything is pushed: the build stage, so a project with
executables is refused before they are compiled, and the release stage.

Contents:
    * :class:`NoReleaseHost` - no entry can be made: what to print, and what to refuse with.
    * :data:`NO_ENTRY` - how the line about a missing entry starts.
    * :func:`remote_push_url` - the URL a remote pushes to.
    * :func:`is_github` - whether a remote URL is on github.com.
    * :func:`choose_release_host` - the adapter for a remote URL.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .gitea import GiteaHost, GiteaRepository, TokenFileError, read_token
from .github import GitHubHost, gh_available
from .remote_url import parse_remote_url
from .settings import SECTION

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from .port import ReleaseHost
    from .remote_url import RemoteUrl
    from .settings import GiteaHosts, GiteaServer

__all__ = ["NO_ENTRY", "NoReleaseHost", "choose_release_host", "is_github", "remote_push_url", "ssh_host_name"]

#: The stage that runs the release shows its output only on failure; it repeats a line starting so.
NO_ENTRY = "[release] no release entry was made: "

#: ssh.github.com is GitHub's ssh service on port 443.
_GITHUB_HOSTS = frozenset({"github.com", "ssh.github.com"})
_REPOSITORY_NAME = re.compile(r"(?!\.{1,2}\Z)[A-Za-z0-9._-]+")
_ALIAS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_SSH_TIMEOUT_SECONDS = 10


@dataclass(frozen=True, slots=True)
class NoReleaseHost:
    """No release entry can be made for a remote.

    Attributes:
        line: What a release without executables prints instead, whole.
        refusal: Why a release with executables is refused.
    """

    line: str
    refusal: str


def _no_entry(reason: str) -> NoReleaseHost:
    return NoReleaseHost(
        line=f"{NO_ENTRY}{reason}",
        refusal=f"[tool.bmk.nuitka] attaches executables to the release entry, and none can be made: {reason}",
    )


_NO_GH = NoReleaseHost(
    line="[release] gh CLI not found; skipping GitHub release creation",
    refusal="[tool.bmk.nuitka] attaches executables to the GitHub release, and gh is not on PATH; install gh",
)


def remote_push_url(project_dir: Path, remote: str) -> str:
    """The URL ``remote`` pushes to; ``remote`` itself when git knows no remote of that name.

    ``git push`` takes a URL in place of a name, and so does ``--remote``.
    """
    try:
        done = subprocess.run(  # noqa: S603
            ["git", "remote", "get-url", "--push", remote],  # noqa: S607
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return remote
    return done.stdout.strip() if done.returncode == 0 else remote


def ssh_host_name(alias: str) -> str:
    """The host name ssh connects to for ``alias``, from ``ssh -G``; ``alias`` when ssh cannot tell."""
    try:
        done = subprocess.run(  # noqa: S603
            ["ssh", "-G", alias],  # noqa: S607
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=_SSH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return alias
    names = (line.partition(" ")[2] for line in done.stdout.splitlines() if line.startswith("hostname "))
    return next(names, alias).strip().lower()


def is_github(url: str, *, resolve_alias: Callable[[str], str] = ssh_host_name) -> bool:
    """Whether a remote URL is on github.com, directly or through an ssh alias.

    Args:
        url: The remote's URL.
        resolve_alias: The host name behind an ssh alias.

    Examples:
        >>> is_github("git@github.com:acme/tool.git")
        True
        >>> is_github("work:acme/tool.git", resolve_alias=lambda alias: "github.com")
        True
        >>> is_github("https://git.example.com/acme/tool.git")
        False
    """
    remote = parse_remote_url(url)
    return remote is not None and _on_github(remote, resolve_alias)


def _on_github(remote: RemoteUrl, resolve_alias: Callable[[str], str]) -> bool:
    if remote.host in _GITHUB_HOSTS:
        return True
    # _ALIAS also keeps a name starting with a dash from reaching ssh as an option.
    # ssh matches its aliases by case, so it gets the name as the URL writes it.
    alias = remote.authority
    return remote.over_ssh and _ALIAS.fullmatch(alias) is not None and resolve_alias(alias) in _GITHUB_HOSTS


def choose_release_host(
    url: str,
    gitea: GiteaHosts,
    *,
    gh_on_path: Callable[[], bool] = gh_available,
    resolve_alias: Callable[[str], str] = ssh_host_name,
) -> ReleaseHost | NoReleaseHost:
    """The release server a remote URL names, checked as far as possible without asking it.

    Args:
        url: The URL the release pushes to.
        gitea: bmk's ``[gitea]`` section.
        gh_on_path: Whether gh is on PATH.
        resolve_alias: The host name behind an ssh alias.

    Returns:
        The adapter, or why there is none: gh is missing, the host has no usable ``[gitea]``
        entry, its token file cannot be read, or the URL names no repository.
    """
    remote = parse_remote_url(url)
    if remote is None:
        return _no_entry("the remote names no server bmk knows how to ask (a local path, or an unknown kind of URL)")
    server = gitea.servers.get(remote.host)
    problems = gitea.problems.get(remote.host, ())
    # A host with an entry is what the entry says, so only one without is worth asking ssh about.
    configured = server is not None or bool(problems)
    if remote.host in _GITHUB_HOSTS or (not configured and _on_github(remote, resolve_alias)):
        return GitHubHost() if gh_on_path() else _NO_GH
    if server is None:
        return _no_entry("; ".join(problems or gitea.section_problems) or _missing_entry(remote.host))
    return _gitea_host(remote, server)


def _missing_entry(host: str) -> str:
    return (
        f'{host} is not GitHub and bmk has no [{SECTION}."{host}"] entry; set api_url and '
        "token_file there in bmk's user or host configuration"
    )


def _gitea_host(remote: RemoteUrl, server: GiteaServer) -> ReleaseHost | NoReleaseHost:
    repository = _repository(remote, server)
    if repository is None:
        return _no_entry(f"the remote's URL on {remote.host} does not end in one owner and one repository name")
    try:
        read_token(server.token_file)
    except TokenFileError as exc:
        return _no_entry(str(exc))
    return GiteaHost(server, repository)


def _repository(remote: RemoteUrl, server: GiteaServer) -> GiteaRepository | None:
    """The owner and the name in the remote's path, or None when it holds anything else.

    A Gitea served below a path (``https://example.com/git/api/v1``) has that path in its HTTP
    remotes too, in front of the owner.
    """
    segments = [segment for segment in remote.segments if segment]
    served_below = [part for part in server.api_url.split("/")[3:] if part][:-2]  # without "api", "v1"
    if served_below and not remote.over_ssh and segments[: len(served_below)] == served_below:
        segments = segments[len(served_below) :]
    if not all(_REPOSITORY_NAME.fullmatch(segment) for segment in segments):
        return None
    match segments:
        case [owner, name]:
            return GiteaRepository(owner=owner, name=name.removesuffix(".git"))
        case _:
            return None
