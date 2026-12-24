"""A Gitea release API on a loopback port, in the test process, for the release tests.

It keeps releases and attached files the way Gitea does (several files of one name are allowed, a
bare tag is no release), records every request, and can be told to answer one request differently.
An upload is read in pieces and only counted, so the stub adds nothing to a memory measurement.

Imported by bare module name: ``tests/`` has no ``__init__.py`` (see ``uv_stub.py``).
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import unquote

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = ["TOKEN", "GiteaStub", "Reply", "Seen", "Trickle"]

TOKEN = "0123456789abcdef0123456789abcdef01234567"
_PIECE = 64 * 1024
_KEPT = 1024 * 1024


@dataclass(frozen=True)
class Reply:
    """What the stub answers in place of its own answer; ``after`` holds the answer until it is set.

    Status 0 closes the connection without an answer.
    """

    status: int = 200
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict[str, str])
    after: threading.Event | None = None


@dataclass(frozen=True)
class Trickle:
    """An answer that never ends: one byte now and then, in its ``headers`` or in its ``body``."""

    where: str


@dataclass(frozen=True)
class Seen:
    """One request: its method, path, authorization header and (small) body."""

    method: str
    path: str
    authorization: str
    body: bytes


class GiteaStub:
    """The server and its state; use it as a context manager."""

    def __init__(self) -> None:
        self.seen: list[Seen] = []
        self.releases: dict[int, dict[str, Any]] = {}
        self.replies: dict[tuple[str, str], Reply | Trickle] = {}
        self.closing = threading.Event()
        #: An upload's body is read only once this is set, when a test puts an event here.
        self.hold_upload: threading.Event | None = None
        self.upload_ended = threading.Event()
        self.uploaded_bytes = 0
        self._next = 100
        self._server = _Server(self)
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True)

    def __enter__(self) -> GiteaStub:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        for reply in self.replies.values():
            if isinstance(reply, Reply) and reply.after is not None:
                reply.after.set()
        self.closing.set()
        if self.hold_upload is not None:
            self.hold_upload.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    @property
    def api_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/api/v1"

    def reply(self, method: str, path_end: str, reply: Reply | Trickle) -> None:
        """Answer requests whose method matches and whose path ends in ``path_end`` with ``reply``."""
        self.replies[method, path_end] = reply

    def add_release(self, tag: str, *files: tuple[str, int]) -> int:
        """A release of ``tag`` with these attached files (name, size); returns its id."""
        release: dict[str, Any] = {"id": self._id(), "tag_name": tag, "name": tag, "body": "", "assets": []}
        self.releases[release["id"]] = release
        for name, size in files:
            self._attach(release, name, size)
        return release["id"]

    def files(self, release_id: int) -> list[tuple[str, int]]:
        """The attached files of a release as (name, size)."""
        return [(a["name"], a["size"]) for a in self.releases[release_id]["assets"]]

    def calls(self) -> list[str]:
        """Every request as ``METHOD path``, below the repository."""
        return [f"{s.method} {s.path.removeprefix('/api/v1/repos/acme/tool')}" for s in self.seen]

    def answer(self, seen: Seen, uploaded: tuple[str, int] | None) -> Reply | Trickle:
        for (method, path_end), reply in self.replies.items():
            if seen.method == method and seen.path.endswith(path_end):
                return reply
        if seen.authorization != f"token {TOKEN}":
            return _json(401, {"message": "invalid username, password or token"})
        below = re.fullmatch(r"/api/v1/repos/acme/tool/releases(/.*)?", seen.path)
        if below is None:
            return _json(404, {"message": "not found"})
        return self._route(seen, below[1] or "", uploaded)

    def _route(self, seen: Seen, below: str, uploaded: tuple[str, int] | None) -> Reply:
        if seen.method == "POST" and not below:
            sent = json.loads(seen.body)
            release = self.releases[self.add_release(sent["tag_name"])]
            release.update(name=sent["name"], body=sent["body"])
            return _json(201, release)
        if seen.method == "GET" and below.startswith("/tags/"):
            tag = unquote(below.removeprefix("/tags/"))
            found = [r for r in self.releases.values() if r["tag_name"] == tag]
            return _json(200, found[0]) if found else _json(404, {"message": "not found"})
        parts = below.strip("/").split("/")
        release = self.releases[int(parts[0])]
        if seen.method == "PATCH":
            release.update(json.loads(seen.body))
            return _json(200, release)
        if seen.method == "POST" and uploaded is not None:
            return _json(201, self._attach(release, *uploaded))
        if seen.method == "DELETE":
            release["assets"] = [a for a in release["assets"] if a["id"] != int(parts[2])]
            return Reply(204)
        return _json(405, {"message": "method not allowed"})

    def _attach(self, release: dict[str, Any], name: str, size: int) -> dict[str, Any]:
        asset = {"id": self._id(), "name": name, "size": size}
        release["assets"].append(asset)
        return asset

    def _id(self) -> int:
        self._next += 1
        return self._next


def _json(status: int, value: object) -> Reply:
    return Reply(status, json.dumps(value).encode(), {"Content-Type": "application/json"})


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, stub: GiteaStub) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.stub = stub


class _Handler(BaseHTTPRequestHandler):
    def __getattr__(self, name: str) -> Callable[[], None]:
        """Serve every method alike: http.server looks up ``do_<METHOD>``."""
        if name.startswith("do_"):
            return self._serve
        raise AttributeError(name)

    def _serve(self) -> None:
        stub = cast("_Server", self.server).stub
        body, length = self._read_body()
        if length < int(self.headers.get("Content-Length", "0")):
            self.close_connection = True
            return  # the client went away in the middle of it
        seen = Seen(self.command, self.path, self.headers.get("Authorization", ""), body)
        stub.seen.append(seen)
        reply = stub.answer(seen, _uploaded(self.headers.get("Content-Type", ""), body, length))
        if isinstance(reply, Trickle):
            self._trickle(reply)
            return
        if reply.after is not None:
            reply.after.wait()
        if reply.status != 0:
            self._send(reply)

    def _send(self, reply: Reply) -> None:
        try:
            self.send_response(reply.status)
            for name, value in reply.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(reply.body)))
            self.end_headers()
            self.wfile.write(reply.body)
        except OSError:
            return  # the client gave up waiting, which is what a late answer tests

    def _trickle(self, reply: Trickle) -> None:
        self.close_connection = True
        start = b"HTTP/1.1 200 OK\r\n" + (
            b"X-Slow: " if reply.where == "headers" else b"Content-Length: 1000000\r\n\r\n"
        )
        try:
            self.wfile.write(start)
            while not cast("_Server", self.server).stub.closing.wait(0.02):
                self.wfile.write(b" ")
        except OSError:
            return  # the client gave up

    def _read_body(self) -> tuple[bytes, int]:
        """The start of the body, and how many bytes of it arrived."""
        stub = cast("_Server", self.server).stub
        length = left = int(self.headers.get("Content-Length", "0"))
        uploading = self.path.endswith("/assets")
        if uploading and stub.hold_upload is not None:
            stub.hold_upload.wait()
        kept = b""
        try:
            while left and (piece := self.rfile.read(min(_PIECE, left))):
                left -= len(piece)
                if len(kept) < _KEPT:
                    kept += piece
        except OSError:
            pass  # the client reset the connection
        if uploading:
            stub.uploaded_bytes = length - left
            stub.upload_ended.set()
        return kept, length - left

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """Keep the test output free of access lines."""


def _uploaded(content_type: str, body: bytes, length: int) -> tuple[str, int] | None:
    """The name and size of the multipart field ``attachment``, computed from the body's length."""
    boundary = re.search(r"multipart/form-data; boundary=(\S+)", content_type)
    head, found, _rest = body.partition(b"\r\n\r\n")
    name = re.search(rb'name="attachment"; filename="([^"]*)"', head)
    if boundary is None or name is None or not found:
        return None
    return name[1].decode(), length - len(head) - 4 - len(f"\r\n--{boundary[1]}--\r\n")
