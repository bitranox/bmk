"""The release server for a git remote, or why no release entry can be made there.

Both stages of a release ask here before anything is pushed: the build stage, so a project with
executables is refused before they are compiled, and the release stage.

Contents:
    * :class:`NoReleaseHost` - no entry can be made: what to print, and what to refuse with.
    * :data:`NO_ENTRY` - how the line about a missing entry starts.
    * :func:`remote_push_url` - the URL a remote pushes to.
    * :func:`choose_release_host` - the adapter for a remote URL.
    * :func:`goes_to_github` - whether that choice was GitHub.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .gitea import GiteaHost, GiteaRepository
from .github import GitHubHost, gh_available
from .port import ReleaseHostError
from .remote_url import parse_remote_url
from .settings import SECTION

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from .port import ReleaseHost
    from .remote_url import RemoteUrl
    from .settings import GiteaHosts, GiteaServer

__all__ = ["NO_ENTRY", "NoReleaseHost", "choose_release_host", "goes_to_github", "remote_push_url", "ssh_host_name"]

#: The stage that runs the release shows its output only on failure; it repeats a line starting so.
NO_ENTRY = "[release] no release entry was made: "

_GITHUB = "github.com"
#: GitHub's ssh service on port 443; the name serves nothing else.
_GITHUB_SSH = "ssh.github.com"
#: A remote name for a URL given in place of one, set for a single git call and never written.
_URL_REMOTE = "bmk-release-url"
_REPOSITORY_NAME = re.compile(r"(?!\.{1,2}\Z)[A-Za-z0-9._-]+")
_ALIAS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_SSH_TIMEOUT_SECONDS = 10


@dataclass(frozen=True, slots=True)
class NoReleaseHost:
    """No release entry can be made for a remote.

    Attributes:
        line: What a release that goes on without an entry prints instead, whole.
        refusal: Why a release is refused.
        unusable: The host has a ``[gitea]`` entry that cannot be used, or it has none and the
            section as a whole cannot be used. Then every release to it is refused; otherwise
            only one that attaches executables is.
        on_github: The remote is on GitHub, and only ``gh`` is missing.
    """

    line: str
    refusal: str
    unusable: bool = False
    on_github: bool = False

    def stops_release(self, *, with_executables: bool) -> bool:
        """Whether the release must be refused before anything is pushed.

        Example:
            >>> NoReleaseHost("line", "refusal").stops_release(with_executables=False)
            False
            >>> NoReleaseHost("line", "refusal", unusable=True).stops_release(with_executables=False)
            True
        """
        return self.unusable or with_executables


def _unusable(what: str, reason: str) -> NoReleaseHost:
    refusal = f"bmk's [{SECTION}] {what} cannot be used: {reason}"
    return NoReleaseHost(line=f"{NO_ENTRY}{reason}", refusal=refusal, unusable=True)


def _no_entry(reason: str) -> NoReleaseHost:
    return NoReleaseHost(
        line=f"{NO_ENTRY}{reason}",
        refusal=f"[tool.bmk.nuitka] attaches executables to the release entry, and none can be made: {reason}",
    )


_NO_GH = NoReleaseHost(
    line="[release] gh CLI not found; skipping GitHub release creation",
    refusal="[tool.bmk.nuitka] attaches executables to the GitHub release, and gh is not on PATH; install gh",
    on_github=True,
)


def remote_push_url(project_dir: Path, remote: str) -> str:
    """The URL ``git push remote`` connects to, the first one when the remote has several.

    ``git push`` takes a URL in place of a name, and so does ``--remote``. git rewrites both by its
    ``insteadOf`` and ``pushInsteadOf`` settings, so git is asked about a URL too: as the address
    of a remote that exists for the one call. Only the listing answers for such a remote;
    ``get-url`` knows just the ones in the repository's own configuration.
    """
    url = _git_line(project_dir, "remote", "get-url", "--push", remote)
    if url is not None:
        return url
    listing = _git_output(project_dir, "-c", f"remote.{_URL_REMOTE}.url={remote}", "remote", "-v") or ""
    pushed = [line.removesuffix(" (push)") for line in listing.splitlines() if line.endswith(" (push)")]
    urls = {name: url for name, _tab, url in (line.partition("\t") for line in reversed(pushed))}
    # A remote of that name outside the repository's configuration, such as in the user's.
    return urls.get(remote) or urls.get(_URL_REMOTE) or remote


def _git_line(project_dir: Path, *args: str) -> str | None:
    lines = (_git_output(project_dir, *args) or "").splitlines()
    return lines[0].strip() if lines else None


def _git_output(project_dir: Path, *args: str) -> str | None:
    """What git prints, or None when it cannot answer."""
    try:
        done = subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=str(project_dir),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def ssh_host_name(alias: str, *, timeout: float = _SSH_TIMEOUT_SECONDS) -> str:
    """The host name ssh connects to for ``alias``, from ``ssh -G``; ``alias`` when ssh cannot tell.

    Args:
        alias: The host as the URL writes it.
        timeout: The seconds ssh may take; a ``Match exec`` in its configuration runs programs.
    """
    try:
        done = subprocess.run(  # noqa: S603
            ["ssh", "-G", alias],  # noqa: S607
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return alias
    names = (line.partition(" ")[2] for line in done.stdout.splitlines() if line.startswith("hostname "))
    return next(names, alias).strip().lower()


def goes_to_github(host: ReleaseHost | NoReleaseHost) -> bool:
    """Whether :func:`choose_release_host` decided for GitHub, with or without ``gh`` to reach it."""
    return isinstance(host, GitHubHost) or (isinstance(host, NoReleaseHost) and host.on_github)


def _names_github(host: str, *, over_ssh: bool) -> bool:
    """Whether gh takes ``host`` for github.com.

    gh reads the repository from the remote's URL itself, so this counts what gh does:
    ``www.github.com`` too, and ``ssh.github.com`` over ssh only. A trailing dot is another host to
    gh, which then finds no repository.
    """
    return host.removeprefix("www.") == _GITHUB or (over_ssh and host == _GITHUB_SSH)


def _is_github_alias(remote: RemoteUrl, resolve_alias: Callable[[str], str]) -> bool:
    # _ALIAS also keeps a name starting with a dash from reaching ssh as an option.
    # ssh matches its aliases by case, so it gets the name as the URL writes it.
    alias = remote.authority
    if not remote.over_ssh or _ALIAS.fullmatch(alias) is None:
        return False
    return _names_github(resolve_alias(alias), over_ssh=True)


def choose_release_host(
    url: str,
    gitea: GiteaHosts,
    *,
    gh_on_path: Callable[[], bool] = gh_available,
    resolve_alias: Callable[[str], str] = ssh_host_name,
) -> ReleaseHost | NoReleaseHost:
    """The release server a remote URL names, checked as far as possible without asking it.

    github.com itself always goes through gh. Any other name is what its ``[gitea]`` table says,
    also when ssh knows it as an alias of github.com: somebody wrote the table for that name.

    Args:
        url: The URL the release pushes to.
        gitea: bmk's ``[gitea]`` section.
        gh_on_path: Whether gh is on PATH.
        resolve_alias: The host name behind an ssh alias.

    Returns:
        The adapter, or why there is none: gh is missing, the host has no ``[gitea]`` entry, or it
        has one that cannot be used (a refused value, a token file that cannot be read, proxy or CA
        settings that allow no client, a URL that names no repository).

    Examples:
        >>> from bmk.adapters.stagerunner.release_host.settings import GiteaHosts
        >>> def choose(url, alias_of="git.example.com"):
        ...     return choose_release_host(
        ...         url, GiteaHosts(), gh_on_path=lambda: True, resolve_alias=lambda alias: alias_of
        ...     )
        >>> goes_to_github(choose("https://www.github.com/acme/tool.git"))
        True
        >>> goes_to_github(choose("work:acme/tool.git", alias_of="github.com"))
        True
        >>> goes_to_github(choose("work:acme/tool.git"))
        False
    """
    remote = parse_remote_url(url)
    if remote is None:
        return _no_entry("the remote names no server bmk knows how to ask (a local path, or an unknown kind of URL)")
    server = gitea.servers.get(remote.host)
    problems = gitea.problems.get(remote.host, ())
    if _names_github(remote.host, over_ssh=remote.over_ssh) or (
        server is None and not problems and _is_github_alias(remote, resolve_alias)
    ):
        return GitHubHost() if gh_on_path() else _NO_GH
    if problems:
        return _unusable(f"entry for {remote.host}", "; ".join(problems))
    if server is not None:
        return _gitea_host(remote, server)
    if gitea.section_problems:
        return _unusable("section", "; ".join(gitea.section_problems))
    return _no_entry(_missing_entry(remote.host))


def _missing_entry(host: str) -> str:
    return (
        f'{host} is not GitHub and bmk has no [{SECTION}."{host}"] entry; set api_url and '
        "token_file there in bmk's user or host configuration"
    )


def _gitea_host(remote: RemoteUrl, server: GiteaServer) -> ReleaseHost | NoReleaseHost:
    repository = _repository(remote, server)
    if repository is None:
        return _unusable(
            f"entry for {remote.host}", "the remote's URL does not end in one owner and one repository name"
        )
    host = GiteaHost(server, repository)
    try:
        host.check_usable()
    except ReleaseHostError as exc:
        return _unusable(f"entry for {remote.host}", str(exc))
    return host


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
