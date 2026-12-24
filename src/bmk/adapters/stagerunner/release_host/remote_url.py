"""A git remote's URL as its parts: the one parser for the Codecov upload and the release.

Contents:
    * :class:`RemoteUrl` - the server and the path a remote URL names.
    * :func:`parse_remote_url` - the parts of a URL in any form git pushes to a server with.
"""

from __future__ import annotations

import re
from typing import NamedTuple

__all__ = ["RemoteUrl", "parse_remote_url"]

#: git's scp form, ``[user@]host:path``: the colon comes before any slash. A ``//`` after it makes
#: a URL with a scheme, and a second colon names a remote helper (``ext::...``).
_SCP = re.compile(r"(?:[^@/:\[]*@)?(?P<host>\[[^\]/]+\]|[^@/:\[\]]+):(?!//|:)(?P<path>.*)", re.DOTALL)
_WITH_SCHEME = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://(?P<authority>[^/]*)(?:/(?P<path>.*))?", re.DOTALL)
_SSH_SCHEMES = frozenset({"ssh", "git+ssh", "ssh+git"})
_OTHER_SCHEMES = frozenset({"http", "https", "git", "git+https", "ftp", "ftps", "file"})
#: git reads ``[host:port]`` in the scp form, with the user inside the brackets or in front of them.
_IN_BRACKETS = re.compile(r"\[(?:[^@\]]*@)?(?P<host>[^:\]]+)(?::[0-9]*)?\]")
_PORT = re.compile(r":[0-9]*\Z")
_WINDOWS_DRIVE = re.compile(r"[A-Za-z]:[\\/]")


class RemoteUrl(NamedTuple):
    """The server and the path of a remote URL; credentials in the URL are dropped, never kept.

    Attributes:
        authority: The server as written, without credentials. An HTTP(S) URL keeps its port; an
            ssh port says nothing about the server's web address and is dropped. An IPv6 address
            keeps its brackets.
        segments: The path split at ``/``, without a ``.git`` suffix. Segments can be empty.
        over_ssh: The URL connects through ssh, so ``authority`` may be an ssh alias.
    """

    authority: str
    segments: tuple[str, ...]
    over_ssh: bool

    @property
    def host(self) -> str:
        """The host name in lower case, without a port.

        Example:
            >>> RemoteUrl("Git.Example.com:3000", ("acme", "tool"), False).host
            'git.example.com'
        """
        return _PORT.sub("", self.authority).lower()


def parse_remote_url(url: str) -> RemoteUrl | None:
    """Split a remote URL, or answer None for one that names no server (a local path) or an unknown form.

    Args:
        url: The URL as ``git remote get-url`` prints it.

    Returns:
        The parts, or None.

    Examples:
        >>> parse_remote_url("ssh://git@git.example.com:2222/acme/tool.git")
        RemoteUrl(authority='git.example.com', segments=('acme', 'tool'), over_ssh=True)
        >>> parse_remote_url("forge:acme/tool.git")
        RemoteUrl(authority='forge', segments=('acme', 'tool'), over_ssh=True)
        >>> parse_remote_url("https://user:secret@git.example.com:3000/acme/tool")
        RemoteUrl(authority='git.example.com:3000', segments=('acme', 'tool'), over_ssh=False)
        >>> parse_remote_url("git@[git.example.com:2222]:acme/tool.git")
        RemoteUrl(authority='git.example.com', segments=('acme', 'tool'), over_ssh=True)
        >>> parse_remote_url("/srv/git/tool.git") is None
        True
    """
    if _WINDOWS_DRIVE.match(url):
        return None
    with_scheme = _WITH_SCHEME.fullmatch(url)
    if with_scheme is not None:
        scheme = with_scheme["scheme"].lower()
        if scheme not in _SSH_SCHEMES | _OTHER_SCHEMES:
            return None
        authority = with_scheme["authority"].rpartition("@")[2]
        over_ssh = scheme in _SSH_SCHEMES
        return _parts(_PORT.sub("", authority) if over_ssh else authority, with_scheme["path"] or "", over_ssh=over_ssh)
    scp = _SCP.fullmatch(url)
    if scp is None:
        return None
    named = _IN_BRACKETS.fullmatch(scp["host"])
    address = scp["host"].rpartition("@")[2]  # what is left is an IPv6 address, bare of its user
    host = named["host"] if named is not None else address if address == scp["host"] else f"[{address}"
    return _parts(host, scp["path"], over_ssh=True)


def _parts(authority: str, path: str, *, over_ssh: bool) -> RemoteUrl | None:
    if not authority:
        return None
    return RemoteUrl(authority, tuple(path.removesuffix(".git").split("/")), over_ssh)
