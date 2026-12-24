"""The Gitea adapter: release entries through the server's REST API, version 1.

Endpoints (Gitea's own API description, ``<server>/api/swagger``), below ``/repos/{owner}/{repo}``:

* ``GET /releases/tags/{tag}`` - 404 for a tag without a release entry.
* ``POST /releases`` - 201; turns a bare tag into a release entry.
* ``PATCH /releases/{id}`` - 200.
* ``POST /releases/{id}/assets`` - 201; the file is the multipart field ``attachment``.
* ``DELETE /releases/{id}/assets/{attachment_id}`` - 204.

The token goes into the ``Authorization`` header of requests to the configured address and nowhere
else: a redirect is reported, never followed (a renamed repository answers one), and the token is
cut out of any server text an error quotes.

Contents:
    * :func:`read_token` - the token file's one line, or why it cannot be used.
    * :class:`GiteaHost` - the :class:`~.port.ReleaseHost` over the API.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, NamedTuple, TypeVar
from urllib.parse import quote

import httpx2
from pydantic import BaseModel, BeforeValidator, ConfigDict, SecretStr, ValidationError

from .port import ReleaseHostError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path
    from typing import Any

    from .settings import GiteaServer

__all__ = ["REQUEST_TIMEOUT", "UPLOAD_TIMEOUT", "GiteaHost", "GiteaRepository", "TokenFileError", "read_token"]

#: Each step of a request (connect, one write, one read) may take this long.
REQUEST_TIMEOUT = httpx2.Timeout(30.0, connect=10.0)
#: Gitea answers an upload only after it stored the whole file, so that one read may take longer.
UPLOAD_TIMEOUT = httpx2.Timeout(60.0, connect=10.0, read=600.0)
_MAX_ANSWER_BYTES = 4 * 1024 * 1024
_MAX_TOKEN_FILE_BYTES = 4096
_MAX_QUOTED = 300
_TOKEN = re.compile(r"[!-~]+")

_OK = 200
_CREATED = 201
_NO_CONTENT = 204
_NOT_FOUND = 404


class TokenFileError(ReleaseHostError):
    """The token file cannot be used; the text names the path, never the content."""


def read_token(path: Path) -> SecretStr:
    """Read the access token, the one line of ``path``.

    Raises:
        TokenFileError: The file is missing, unreadable, empty or not one line of plain ASCII.
    """
    try:
        if not path.is_file():  # a named pipe would block the read below
            raise TokenFileError(f"the token file {path} does not exist or is not a file")
        with path.open("rb") as stream:
            raw = stream.read(_MAX_TOKEN_FILE_BYTES + 1)
    except OSError as exc:
        raise TokenFileError(f"the token file {path} cannot be read ({exc.strerror})") from None
    text = raw.removeprefix(b"\xef\xbb\xbf").decode("latin-1").strip(" \t\r\n")
    if not text:
        raise TokenFileError(f"the token file {path} is empty")
    if len(raw) > _MAX_TOKEN_FILE_BYTES or _TOKEN.fullmatch(text) is None:
        raise TokenFileError(f"the token file {path} must hold one line with the token and nothing else")
    return SecretStr(text)


def _none_as_empty(value: object) -> object:
    return () if value is None else value


class _Asset(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: int
    name: str
    size: int


class _Release(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: int
    assets: Annotated[tuple[_Asset, ...], BeforeValidator(_none_as_empty)] = ()


_Model = TypeVar("_Model", bound=BaseModel)


class GiteaRepository(NamedTuple):
    """The repository a release belongs to, as the remote URL names it."""

    owner: str
    name: str


class _Answer(NamedTuple):
    """One response, read whole; ``request`` is how an error names it."""

    request: str
    status: int
    body: bytes
    location: str
    message: str


class GiteaHost:
    """Release entries of one repository on a Gitea server.

    Args:
        server: The configured API address and token file.
        repository: The repository to publish on.
        timeout: The limits of every request but an upload.
        upload_timeout: The limits of an upload.
    """

    def __init__(
        self,
        server: GiteaServer,
        repository: GiteaRepository,
        *,
        timeout: httpx2.Timeout = REQUEST_TIMEOUT,
        upload_timeout: httpx2.Timeout = UPLOAD_TIMEOUT,
    ) -> None:
        self._server = server
        self._releases = f"/repos/{quote(repository.owner, safe='')}/{quote(repository.name, safe='')}/releases"
        self._timeout = timeout
        self._upload_timeout = upload_timeout

    @property
    def label(self) -> str:
        """``Gitea``."""
        return "Gitea"

    def release_exists(self, tag: str) -> bool:
        """Whether the repository has a release entry for ``tag``; a bare tag is none.

        Raises:
            ReleaseHostError: The server did not answer the question.
        """
        return self._find(tag) is not None

    def create_release(self, tag: str, *, title: str, notes: str) -> None:
        """Create the release entry for the pushed ``tag``.

        Raises:
            ReleaseHostError: The server did not create it.
        """
        answer = self._send("POST", self._releases, json={"tag_name": tag, "name": title, "body": notes})
        self._expect(answer, _CREATED)

    def edit_release(self, tag: str, *, title: str, notes: str) -> None:
        """Set the title and the notes of the release entry for ``tag``.

        Raises:
            ReleaseHostError: There is no such entry, or the server did not change it.
        """
        path = f"{self._releases}/{self._existing(tag).id}"
        self._expect(self._send("PATCH", path, json={"name": title, "body": notes}), _OK)

    def upload_files(self, tag: str, files: Sequence[Path]) -> None:
        """Attach ``files``, each replacing the attached files of its name.

        Gitea keeps several attached files of one name, so the new file is attached first and the
        old ones are deleted only once the server reports the new one at its full size: a failed
        upload leaves the release with the old file. When only the deletion fails the release
        holds both, and the next upload removes every old one.

        Raises:
            ReleaseHostError: A file was not attached, or an old one was not removed.
        """
        release = self._existing(tag)
        for file in files:
            self._attach(release, file)
            for old in release.assets:
                if old.name == file.name:
                    answer = self._send("DELETE", f"{self._releases}/{release.id}/assets/{old.id}")
                    if answer.status != _NOT_FOUND:  # already gone is what was wanted
                        self._expect(answer, _NO_CONTENT)

    def _attach(self, release: _Release, file: Path) -> None:
        path = f"{self._releases}/{release.id}/assets"
        try:
            with file.open("rb") as stream:
                # httpx2 reads the multipart file in 64 KiB pieces, so memory stays flat.
                files = {"attachment": (file.name, stream, "application/octet-stream")}
                answer = self._send("POST", path, files=files, timeout=self._upload_timeout)
        except OSError as exc:
            raise ReleaseHostError(f"{file} cannot be read ({exc.strerror})") from None
        attached = self._parse(self._expect(answer, _CREATED), _Asset)
        size = file.stat().st_size
        if attached.size != size:
            raise ReleaseHostError(f"{answer.request} stored {attached.size} of the {size} bytes of {file.name}")

    def _find(self, tag: str) -> _Release | None:
        answer = self._send("GET", f"{self._releases}/tags/{quote(tag, safe='')}")
        return None if answer.status == _NOT_FOUND else self._parse(self._expect(answer, _OK), _Release)

    def _existing(self, tag: str) -> _Release:
        release = self._find(tag)
        if release is None:
            raise ReleaseHostError(f"{self._server.api_url} has no release entry for {tag}")
        return release

    def _send(self, method: str, path: str, *, timeout: httpx2.Timeout | None = None, **body: Any) -> _Answer:
        """Send one request and read its answer, at most :data:`_MAX_ANSWER_BYTES` of it."""
        url = f"{self._server.api_url}{path}"
        request = f"{method} {url}"
        token = read_token(self._server.token_file)
        headers = {"Authorization": f"token {token.get_secret_value()}", "Accept": "application/json"}
        limits = self._timeout if timeout is None else timeout
        try:
            with (
                httpx2.Client(timeout=limits, follow_redirects=False) as client,
                client.stream(method, url, headers=headers, **body) as response,
            ):
                content = bytearray()
                for piece in response.iter_bytes():
                    content += piece
                    if len(content) > _MAX_ANSWER_BYTES:
                        raise ReleaseHostError(f"{request} answered more than {_MAX_ANSWER_BYTES} bytes")
                return _Answer(
                    request,
                    response.status_code,
                    bytes(content),
                    location=_quoted(response.headers.get("location", ""), token),
                    message=_quoted(_server_message(bytes(content)), token),
                )
        except httpx2.TimeoutException:
            raise ReleaseHostError(f"{request} got no answer in time") from None
        except httpx2.RequestError as exc:
            raise ReleaseHostError(f"{request} failed: {_quoted(str(exc), token) or type(exc).__name__}") from None

    def _expect(self, answer: _Answer, status: int) -> _Answer:
        """``answer`` when it has ``status``; else the error that says what came instead."""
        if answer.status == status:
            return answer
        if httpx2.codes.is_redirect(answer.status):
            raise ReleaseHostError(
                f"{answer.request} answered {answer.status}, a redirect to {answer.location or 'nowhere'}; "
                "the token is not sent there. A renamed repository answers so: update the remote's URL"
            )
        raise ReleaseHostError(f"{answer.request} answered {answer.status}{answer.message and f': {answer.message}'}")

    def _parse(self, answer: _Answer, model: type[_Model]) -> _Model:
        try:
            return model.model_validate_json(answer.body)
        except ValidationError:
            raise ReleaseHostError(
                f"{answer.request} answered {answer.status} with something other than Gitea's JSON; check api_url"
            ) from None


class _ErrorBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: str = ""


def _server_message(body: bytes) -> str:
    """The ``message`` of Gitea's error answer; empty when the body holds none."""
    try:
        return _ErrorBody.model_validate_json(body).message
    except ValidationError:
        return ""


def _quoted(text: str, token: SecretStr) -> str:
    """Server text for an error line: the token cut out, one line of ASCII, bounded.

    Example:
        >>> _quoted("bad token abc\\nretry", SecretStr("abc"))
        'bad token *** retry'
    """
    # Cut out before the text is shortened: a token split by the cut would no longer be found.
    clean = text.replace(token.get_secret_value(), "***")
    clean = " ".join("".join(char if char.isprintable() else " " for char in clean).split())
    return clean.encode("ascii", "backslashreplace").decode("ascii")[:_MAX_QUOTED]
