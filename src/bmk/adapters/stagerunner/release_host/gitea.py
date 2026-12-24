"""The Gitea adapter: release entries through the server's REST API, version 1.

Endpoints (Gitea's own API description, ``<server>/api/swagger``), below ``/repos/{owner}/{repo}``:

* ``GET /releases/tags/{tag}`` - 404 for a tag without a release entry.
* ``POST /releases`` - 201; turns a bare tag into a release entry.
* ``PATCH /releases/{id}`` - 200.
* ``POST /releases/{id}/assets`` - 201; the file is the multipart field ``attachment``.
* ``DELETE /releases/{id}/assets/{attachment_id}`` - 204.

The token goes into the ``Authorization`` header of requests to the configured address and nowhere
else: a redirect is reported, never followed (a renamed repository answers one), the token is cut
out of any server text an error quotes, and a request to a plain ``http://`` address uses no proxy,
which would read the header. Over ``https://`` a proxy only relays the encrypted connection, so the
proxy and CA variables of the environment count as for every other program.

The library limits each step of a request; :mod:`.deadline` limits the whole.

Contents:
    * :class:`RequestLimits` - how long a request may take.
    * :func:`read_token` - the token file's one line, or why it cannot be used.
    * :class:`GiteaHost` - the :class:`~.port.ReleaseHost` over the API.
"""

from __future__ import annotations

import errno
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NamedTuple, TypeVar
from urllib.parse import quote

import httpx2
from pydantic import BaseModel, BeforeValidator, ConfigDict, SecretStr, ValidationError

from .deadline import GivenUpError, WatchedFile, finish_in_time
from .port import ReleaseHostError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from .deadline import Progress
    from .settings import GiteaServer

__all__ = [
    "REQUEST_LIMITS",
    "UPLOAD_LIMITS",
    "GiteaHost",
    "GiteaRepository",
    "RequestLimits",
    "TokenFileError",
    "read_token",
]


class RequestLimits(NamedTuple):
    """How long a request may take.

    Attributes:
        step: The limit of each step: connect, one write, one read.
        total: The seconds until the whole answer is there, counted from the start of the request
            and again from each piece of an uploaded file. So the size of a file and the speed of
            the line do not count, while a server that answers slowly gets this long and no more.
    """

    step: httpx2.Timeout
    total: float


REQUEST_LIMITS = RequestLimits(httpx2.Timeout(30.0, connect=10.0), total=60.0)
#: Gitea answers an upload only after it stored the whole file, so that one read may take 10
#: minutes. The total leaves room for sending the last 64 KiB piece on a slow line before it.
UPLOAD_LIMITS = RequestLimits(httpx2.Timeout(60.0, connect=10.0, read=600.0), total=900.0)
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


class _Request(NamedTuple):
    """One request; ``file`` is uploaded as the multipart field ``attachment``."""

    method: str
    url: str
    json: Mapping[str, str] | None = None
    file: Path | None = None

    def __str__(self) -> str:
        return f"{self.method} {self.url}"


class GiteaHost:
    """Release entries of one repository on a Gitea server.

    Args:
        server: The configured API address and token file.
        repository: The repository to publish on.
        limits: How long every request but an upload may take.
        upload_limits: How long an upload may take.
    """

    def __init__(
        self,
        server: GiteaServer,
        repository: GiteaRepository,
        *,
        limits: RequestLimits = REQUEST_LIMITS,
        upload_limits: RequestLimits = UPLOAD_LIMITS,
    ) -> None:
        self._server = server
        self._releases = f"/repos/{quote(repository.owner, safe='')}/{quote(repository.name, safe='')}/releases"
        self._limits = limits
        self._upload_limits = upload_limits

    @property
    def label(self) -> str:
        """``Gitea``."""
        return "Gitea"

    def check_usable(self) -> None:
        """Find out, without asking the server, whether requests can be sent at all.

        Raises:
            ReleaseHostError: The token file cannot be used, or the environment's proxy or CA
                settings allow no client.
        """
        read_token(self._server.token_file)
        self._client(self._limits).close()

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
        try:
            size = file.stat().st_size
        except OSError as exc:
            raise ReleaseHostError(f"{file} cannot be read ({exc.strerror})") from None
        answer = self._send("POST", f"{self._releases}/{release.id}/assets", file=file)
        attached = self._parse(self._expect(answer, _CREATED), _Asset)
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

    def _send(
        self, method: str, path: str, *, json: Mapping[str, str] | None = None, file: Path | None = None
    ) -> _Answer:
        """Send one request and read its answer within the limits."""
        request = _Request(method, f"{self._server.api_url}{path}", json=json, file=file)
        limits = self._limits if file is None else self._upload_limits
        try:
            return finish_in_time(lambda progress: self._exchange(request, limits, progress), total=limits.total)
        except GivenUpError:
            raise ReleaseHostError(f"{request} got no whole answer within {limits.total:g} seconds") from None

    def _client(self, limits: RequestLimits) -> httpx2.Client:
        """An HTTP client that follows no redirect, and uses no proxy for a plain http address.

        Raises:
            ReleaseHostError: The environment's proxy or CA settings allow none.
        """
        secure = httpx2.URL(self._server.api_url).scheme == "https"
        try:
            if secure:
                _check_ca_folder()
            return httpx2.Client(timeout=limits.step, follow_redirects=False, trust_env=secure)
        except ImportError:
            reason = "a SOCKS proxy is not supported"
        except OSError as exc:
            reason = f"the CA certificates of SSL_CERT_FILE or SSL_CERT_DIR cannot be used ({exc.strerror})"
        except (ValueError, httpx2.InvalidURL):
            reason = "a proxy variable holds no usable http:// or https:// address"
        # Raised out here so that the library's error, which quotes the proxy's password, is not kept.
        raise ReleaseHostError(
            f"no HTTPS client can be made for {self._server.api_url}: {reason}; "
            "check HTTP_PROXY, HTTPS_PROXY, ALL_PROXY, SSL_CERT_FILE and SSL_CERT_DIR"
        )

    def _exchange(self, request: _Request, limits: RequestLimits, progress: Progress) -> _Answer:
        """Send ``request`` and read its answer; every way it can fail but being given up is a ReleaseHostError."""
        token = read_token(self._server.token_file)
        headers = {"Authorization": f"token {token.get_secret_value()}", "Accept": "application/json"}
        client = self._client(limits)
        try:
            with client:
                if request.file is None:
                    with client.stream(request.method, request.url, headers=headers, json=request.json) as response:
                        return _read_answer(response, request, token)
                with WatchedFile(request.file, progress) as file:
                    # httpx2 reads the multipart file in 64 KiB pieces, so memory stays flat.
                    files = {"attachment": (request.file.name, file, "application/octet-stream")}
                    with client.stream(request.method, request.url, headers=headers, files=files) as response:
                        return _read_answer(response, request, token)
        except httpx2.TimeoutException:
            raise ReleaseHostError(f"{request} got no answer in time") from None
        except httpx2.RequestError as exc:
            raise ReleaseHostError(f"{request} failed: {_quoted(str(exc), token) or type(exc).__name__}") from None
        except OSError as exc:  # the library reports its own as RequestError, so this is the file
            raise ReleaseHostError(f"{request.file} cannot be read ({exc.strerror})") from None
        except (httpx2.InvalidURL, httpx2.StreamError, ValueError) as exc:
            raise ReleaseHostError(f"{request} failed: {type(exc).__name__}") from None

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


def _check_ca_folder() -> None:
    """Refuse a ``SSL_CERT_DIR`` that names no folder, which OpenSSL accepts and then trusts nobody.

    Raises:
        OSError: None of its folders exists. ``SSL_CERT_FILE`` counts first, so then it is not read.
    """
    folders = os.environ.get("SSL_CERT_DIR")
    if not folders or os.environ.get("SSL_CERT_FILE"):
        return
    if not any(Path(folder).is_dir() for folder in folders.split(os.pathsep) if folder):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR))


class _ErrorBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: str = ""


def _read_answer(response: httpx2.Response, request: _Request, token: SecretStr) -> _Answer:
    """The answer read whole, at most :data:`_MAX_ANSWER_BYTES` of it."""
    content = bytearray()
    for piece in response.iter_bytes():
        content += piece
        if len(content) > _MAX_ANSWER_BYTES:
            raise ReleaseHostError(f"{request} answered more than {_MAX_ANSWER_BYTES} bytes")
    return _Answer(
        str(request),
        response.status_code,
        bytes(content),
        location=_quoted(response.headers.get("location", ""), token),
        message=_quoted(_server_message(bytes(content)), token),
    )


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
    secret = token.get_secret_value()
    # Cut out before the text is shortened: a token split by the cut would no longer be found.
    # A redirect's address may carry it percent-encoded.
    clean = text.replace(secret, "***").replace(quote(secret, safe=""), "***")
    clean = " ".join("".join(char if char.isprintable() else " " for char in clean).split())
    return clean.encode("ascii", "backslashreplace").decode("ascii")[:_MAX_QUOTED]
