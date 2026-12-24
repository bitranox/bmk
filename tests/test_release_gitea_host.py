"""The Gitea adapter against a real HTTP server on a loopback port."""

from __future__ import annotations

import json
import os
import threading
import time
import traceback
import tracemalloc
from typing import TYPE_CHECKING

import certifi
import httpx2
import pytest
from gitea_stub import TOKEN, GiteaStub, Reply, Trickle

from bmk.adapters.stagerunner.release_host.gitea import (
    REQUEST_LIMITS,
    UPLOAD_LIMITS,
    GiteaHost,
    GiteaRepository,
    RequestLimits,
    TokenFileError,
    read_token,
)
from bmk.adapters.stagerunner.release_host.port import ReleaseHostError
from bmk.adapters.stagerunner.release_host.settings import GiteaServer

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

pytestmark = pytest.mark.os_agnostic

_TAG = "v1.2.3"
#: The timeout tests wait 0.2 s; a request that ignored its limit would wait for a default, 30 s or more.
_FAR_BELOW_THE_DEFAULTS = 15.0


def _step_limit(read: float) -> RequestLimits:
    return RequestLimits(httpx2.Timeout(10.0, read=read), total=60.0)


_CLIENT_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR")


@pytest.fixture(autouse=True)
def no_client_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _CLIENT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def stub() -> Iterator[GiteaStub]:
    with GiteaStub() as server:
        yield server


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "token"
    path.write_text(f"{TOKEN}\n", encoding="utf-8")
    return path


@pytest.fixture
def host(stub: GiteaStub, token_file: Path) -> GiteaHost:
    return GiteaHost(GiteaServer(api_url=stub.api_url, token_file=token_file), GiteaRepository("acme", "tool"))


def _file(folder: Path, name: str, content: bytes) -> Path:
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(content)
    return path


def _refusal(call: Callable[[], object]) -> str:
    """The error's text, after checking that no form of the error shows the token."""
    with pytest.raises(ReleaseHostError) as caught:
        call()
    shown = "".join(traceback.format_exception(caught.value)) + repr(caught.value)
    assert TOKEN not in shown
    assert TOKEN[:12] not in shown
    return str(caught.value)


# ---------------------------------------------------------------------------
# Finding, creating and editing the entry
# ---------------------------------------------------------------------------


def test_a_tag_without_an_entry_does_not_exist_and_one_with_it_does(host: GiteaHost, stub: GiteaStub) -> None:
    assert host.release_exists(_TAG) is False

    stub.add_release(_TAG)

    assert host.release_exists(_TAG) is True
    assert stub.calls() == [f"GET /releases/tags/{_TAG}"] * 2


def test_a_tag_is_one_path_segment(host: GiteaHost, stub: GiteaStub) -> None:
    stub.add_release("v1!2.0/x")

    assert host.release_exists("v1!2.0/x") is True
    assert stub.calls() == ["GET /releases/tags/v1%212.0%2Fx"]


def test_create_sends_the_tag_the_title_and_the_notes(host: GiteaHost, stub: GiteaStub) -> None:
    host.create_release(_TAG, title=_TAG, notes="Notes \u00e4\n- one")

    assert stub.calls() == ["POST /releases"]
    assert json.loads(stub.seen[0].body) == {"tag_name": _TAG, "name": _TAG, "body": "Notes \u00e4\n- one"}
    assert stub.seen[0].authorization == f"token {TOKEN}"


def test_edit_changes_the_entry_of_the_tag(host: GiteaHost, stub: GiteaStub) -> None:
    stub.add_release("v1.0.0")
    wanted = stub.add_release(_TAG)

    host.edit_release(_TAG, title="T", notes="new")

    assert stub.calls()[-1] == f"PATCH /releases/{wanted}"
    assert (stub.releases[wanted]["name"], stub.releases[wanted]["body"]) == ("T", "new")


def test_editing_an_entry_that_is_gone_is_an_error(host: GiteaHost) -> None:
    assert f"has no release entry for {_TAG}" in _refusal(lambda: host.edit_release(_TAG, title="T", notes="n"))


# ---------------------------------------------------------------------------
# Attaching files
# ---------------------------------------------------------------------------


def test_files_are_attached_under_their_names(host: GiteaHost, stub: GiteaStub, tmp_path: Path) -> None:
    release = stub.add_release(_TAG)

    host.upload_files(_TAG, [_file(tmp_path, "tool", b"\0binary"), _file(tmp_path, "SHA256SUMS", b"")])

    assert stub.files(release) == [("tool", 7), ("SHA256SUMS", 0)]
    assert b"\0binary" in stub.seen[1].body


def test_a_new_file_replaces_every_attached_file_of_its_name(host: GiteaHost, stub: GiteaStub, tmp_path: Path) -> None:
    release = stub.add_release(_TAG, ("tool", 1), ("other", 5), ("tool", 2))

    host.upload_files(_TAG, [_file(tmp_path, "tool", b"new!")])

    assert stub.files(release) == [("other", 5), ("tool", 4)]
    assert [call.split()[0] for call in stub.calls()] == ["GET", "POST", "DELETE", "DELETE"]


@pytest.mark.parametrize(
    "reply",
    [
        Reply(413, b'{"message": "attachment exceeds limit 4"}'),
        Reply(500, b"oops"),
        Reply(201, b"<html>proxy</html>"),
        Reply(201, b'{"id": 9, "name": "tool", "size": 3}'),
    ],
    ids=["too-large", "server-error", "not-json", "cut-short"],
)
def test_an_upload_that_failed_leaves_the_old_file_attached(
    host: GiteaHost, stub: GiteaStub, tmp_path: Path, reply: Reply
) -> None:
    release = stub.add_release(_TAG, ("tool", 1))
    stub.reply("POST", "/assets", reply)

    _refusal(lambda: host.upload_files(_TAG, [_file(tmp_path, "tool", b"new!")]))

    assert stub.files(release) == [("tool", 1)]
    assert not any(call.startswith("DELETE") for call in stub.calls())


def test_an_old_file_that_cannot_be_removed_is_an_error_and_the_next_upload_removes_it(
    host: GiteaHost, stub: GiteaStub, tmp_path: Path
) -> None:
    release = stub.add_release(_TAG, ("tool", 1))
    old = stub.releases[release]["assets"][0]["id"]
    file = _file(tmp_path, "tool", b"new!")
    stub.reply("DELETE", f"/assets/{old}", Reply(500))

    assert "answered 500" in _refusal(lambda: host.upload_files(_TAG, [file]))
    assert stub.files(release) == [("tool", 1), ("tool", 4)]

    stub.replies.clear()
    host.upload_files(_TAG, [file])
    assert stub.files(release) == [("tool", 4)]


def test_an_old_file_somebody_else_removed_is_no_error(host: GiteaHost, stub: GiteaStub, tmp_path: Path) -> None:
    release = stub.add_release(_TAG, ("tool", 1))
    stub.reply("DELETE", f"/assets/{stub.releases[release]['assets'][0]['id']}", Reply(404))

    host.upload_files(_TAG, [_file(tmp_path, "tool", b"new!")])


def test_a_file_that_cannot_be_read_is_an_error(host: GiteaHost, stub: GiteaStub, tmp_path: Path) -> None:
    stub.add_release(_TAG)

    assert "gone cannot be read" in _refusal(lambda: host.upload_files(_TAG, [tmp_path / "gone"]))


def test_the_memory_of_an_upload_does_not_grow_with_the_file(host: GiteaHost, stub: GiteaStub, tmp_path: Path) -> None:
    stub.add_release(_TAG)
    mebibyte = 1024 * 1024

    def peak(name: str, size: int) -> int:
        file = tmp_path / name
        with file.open("wb") as stream:
            stream.truncate(size)  # sparse: the test costs no disk
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        host.upload_files(_TAG, [file])
        return tracemalloc.get_traced_memory()[1] - before

    host.upload_files(_TAG, [_file(tmp_path, "warm-up", b"x")])
    tracemalloc.start()
    try:
        peaks = [peak("small", 4 * mebibyte), peak("large", 48 * mebibyte)]
    finally:
        tracemalloc.stop()

    assert [size for _name, size in stub.files(next(iter(stub.releases)))] == [1, 4 * mebibyte, 48 * mebibyte]
    # The stub keeps up to 1 MiB of a body, growing it by copies.
    assert max(peaks) < 4 * mebibyte, peaks


# ---------------------------------------------------------------------------
# A server that does not do it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 307, 308])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_a_redirect_is_reported_and_never_followed(
    host: GiteaHost, stub: GiteaStub, token_file: Path, method: str, status: int
) -> None:
    del token_file
    with GiteaStub() as elsewhere:
        target = f"{elsewhere.api_url}/repos/other/tool/releases"
        stub.reply(method, "", Reply(status, headers={"Location": target}))

        if method == "GET":
            said = _refusal(lambda: host.release_exists(_TAG))
        else:
            said = _refusal(lambda: host.create_release(_TAG, title="t", notes="n"))

        assert elsewhere.seen == []
    assert f"answered {status}, a redirect to {target}; the token is not sent there" in said


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_an_error_answer_to_the_question_is_an_error_and_not_a_no(
    host: GiteaHost, stub: GiteaStub, status: int
) -> None:
    stub.reply("GET", _TAG, Reply(status, b'{"message": "server says why"}'))

    said = _refusal(lambda: host.release_exists(_TAG))

    assert said == f"GET {stub.api_url}/repos/acme/tool/releases/tags/{_TAG} answered {status}: server says why"


def test_a_repository_the_token_cannot_see_fails_the_creation(host: GiteaHost, stub: GiteaStub) -> None:
    stub.reply("POST", "/releases", Reply(404, b""))

    assert _refusal(lambda: host.create_release(_TAG, title="t", notes="n")).endswith("/releases answered 404")


@pytest.mark.parametrize(
    "body", [b"", b"<html>", b"[]", b'{"id": "x"}', b"\xff\xfe", b'{"id": 1, "assets": [{}]}'], ids=repr
)
def test_an_answer_that_is_not_giteas_json_is_an_error(host: GiteaHost, stub: GiteaStub, body: bytes) -> None:
    stub.reply("GET", _TAG, Reply(200, body))

    assert "something other than Gitea's JSON; check api_url" in _refusal(lambda: host.release_exists(_TAG))


def test_a_release_whose_file_list_is_null_has_no_files(host: GiteaHost, stub: GiteaStub) -> None:
    stub.reply("GET", _TAG, Reply(200, b'{"id": 1, "assets": null}'))

    assert host.release_exists(_TAG) is True


def test_an_endless_answer_is_cut_off(host: GiteaHost, stub: GiteaStub) -> None:
    stub.reply("GET", _TAG, Reply(200, b" " * (4 * 1024 * 1024 + 1)))

    assert "answered more than" in _refusal(lambda: host.release_exists(_TAG))


def test_a_server_that_answers_after_the_timeout_is_an_error(stub: GiteaStub, token_file: Path) -> None:
    released = threading.Event()
    stub.reply("GET", _TAG, Reply(200, b'{"id": 1}', after=released))
    server = GiteaServer(api_url=stub.api_url, token_file=token_file)
    host = GiteaHost(server, GiteaRepository("acme", "tool"), limits=_step_limit(0.2))

    started = time.perf_counter()
    said = _refusal(lambda: host.release_exists(_TAG))

    assert not released.is_set()
    assert said.endswith("got no answer in time")
    assert time.perf_counter() - started < _FAR_BELOW_THE_DEFAULTS


def test_an_upload_has_its_own_timeout(stub: GiteaStub, token_file: Path, tmp_path: Path) -> None:
    stub.add_release(_TAG)
    stub.reply("POST", "/assets", Reply(201, b"{}", after=threading.Event()))
    server = GiteaServer(api_url=stub.api_url, token_file=token_file)
    host = GiteaHost(server, GiteaRepository("acme", "tool"), upload_limits=_step_limit(0.2))

    started = time.perf_counter()
    said = _refusal(lambda: host.upload_files(_TAG, [_file(tmp_path, "tool", b"x")]))

    assert said.endswith("got no answer in time")
    assert time.perf_counter() - started < _FAR_BELOW_THE_DEFAULTS


@pytest.mark.parametrize("limits", [REQUEST_LIMITS, UPLOAD_LIMITS])
def test_no_step_of_a_request_may_take_forever_by_default(limits: RequestLimits) -> None:
    steps = limits.step.as_dict().values()

    assert None not in steps
    assert max(step for step in steps if step is not None) < limits.total <= 15 * 60


@pytest.mark.parametrize("where", ["headers", "body"])
def test_a_server_that_sends_a_byte_now_and_then_is_an_error(stub: GiteaStub, token_file: Path, where: str) -> None:
    """Every read succeeds in time, so only the bound on the whole request can end it."""
    stub.reply("GET", _TAG, Trickle(where))
    server = GiteaServer(api_url=stub.api_url, token_file=token_file)
    limits = RequestLimits(httpx2.Timeout(_FAR_BELOW_THE_DEFAULTS), total=0.5)
    host = GiteaHost(server, GiteaRepository("acme", "tool"), limits=limits)

    started = time.perf_counter()
    said = _refusal(lambda: host.release_exists(_TAG))

    assert said.endswith("got no whole answer within 0.5 seconds")
    assert time.perf_counter() - started < _FAR_BELOW_THE_DEFAULTS


def test_an_upload_that_was_received_gets_no_endless_answer_either(
    stub: GiteaStub, token_file: Path, tmp_path: Path
) -> None:
    release = stub.add_release(_TAG, ("tool", 1))
    stub.reply("POST", "/assets", Trickle("body"))
    server = GiteaServer(api_url=stub.api_url, token_file=token_file)
    limits = RequestLimits(httpx2.Timeout(_FAR_BELOW_THE_DEFAULTS), total=0.5)
    host = GiteaHost(server, GiteaRepository("acme", "tool"), upload_limits=limits)

    started = time.perf_counter()
    said = _refusal(lambda: host.upload_files(_TAG, [_file(tmp_path, "tool", b"x")]))

    assert "got no whole answer" in said
    assert time.perf_counter() - started < _FAR_BELOW_THE_DEFAULTS
    assert stub.files(release) == [("tool", 1)]


def test_an_upload_that_was_given_up_stops_sending(stub: GiteaStub, token_file: Path, tmp_path: Path) -> None:
    stub.add_release(_TAG)
    stub.hold_upload = threading.Event()
    size = 64 * 1024 * 1024  # far more than the socket buffers take while the stub reads nothing
    with (tmp_path / "tool").open("wb") as stream:
        stream.truncate(size)
    server = GiteaServer(api_url=stub.api_url, token_file=token_file)
    limits = RequestLimits(httpx2.Timeout(_FAR_BELOW_THE_DEFAULTS), total=0.5)
    host = GiteaHost(server, GiteaRepository("acme", "tool"), upload_limits=limits)

    said = _refusal(lambda: host.upload_files(_TAG, [tmp_path / "tool"]))
    stub.hold_upload.set()
    stub.upload_ended.wait()

    assert "got no whole answer" in said
    assert stub.uploaded_bytes < size


def test_a_server_that_closes_the_connection_is_an_error(host: GiteaHost, stub: GiteaStub) -> None:
    stub.reply("GET", _TAG, Reply(0))

    assert " failed: " in _refusal(lambda: host.release_exists(_TAG))


# ---------------------------------------------------------------------------
# The environment's proxy and CA settings
# ---------------------------------------------------------------------------


def _https_host(token_file: Path) -> GiteaHost:
    server = GiteaServer(api_url="https://git.example.invalid/api/v1", token_file=token_file)
    return GiteaHost(server, GiteaRepository("acme", "tool"))


@pytest.mark.parametrize("name", ["HTTP_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"])
def test_a_plain_http_request_uses_no_proxy(
    host: GiteaHost, stub: GiteaStub, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    with GiteaStub() as proxy:
        monkeypatch.setenv(name, proxy.api_url.removesuffix("/api/v1"))

        assert host.release_exists(_TAG) is False
        assert proxy.seen == []
    assert len(stub.seen) == 1


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "ALL_PROXY"])
def test_an_https_request_goes_through_the_users_proxy_without_showing_it_the_token(
    token_file: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    with GiteaStub() as proxy:
        monkeypatch.setenv(name, proxy.api_url.removesuffix("/api/v1"))
        _refusal(lambda: _https_host(token_file).release_exists(_TAG))

        assert [(seen.method, seen.path) for seen in proxy.seen] == [("CONNECT", "git.example.invalid:443")]
        assert proxy.seen[0].authorization == ""


@pytest.mark.parametrize(
    ("name", "value", "said"),
    [
        ("SSL_CERT_FILE", "no-such-file.pem", "the CA certificates of SSL_CERT_FILE or SSL_CERT_DIR cannot be used"),
        ("SSL_CERT_FILE", "token", "the CA certificates of SSL_CERT_FILE or SSL_CERT_DIR cannot be used"),
        ("SSL_CERT_DIR", "no-such-folder", "the CA certificates of SSL_CERT_FILE or SSL_CERT_DIR cannot be used"),
        ("SSL_CERT_DIR", "token", "the CA certificates of SSL_CERT_FILE or SSL_CERT_DIR cannot be used"),
        ("ALL_PROXY", "socks5://user:hunter2@127.0.0.1:1", "a SOCKS proxy is not supported"),
        ("HTTPS_PROXY", "foo:hunter2:baz", "a proxy variable holds no usable"),
        ("ALL_PROXY", "ftp://user:hunter2@proxy", "a proxy variable holds no usable"),
    ],
)
def test_settings_that_allow_no_client_are_found_without_a_request_and_not_quoted(
    token_file: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str, said: str
) -> None:
    monkeypatch.setenv(name, str(token_file.with_name(value)) if name.startswith("SSL_") else value)

    with pytest.raises(ReleaseHostError) as caught:
        _https_host(token_file).check_usable()

    assert said in str(caught.value)
    assert "hunter2" not in "".join(traceback.format_exception(caught.value))
    assert caught.value.__context__ is None
    assert said in _refusal(lambda: _https_host(token_file).release_exists(_TAG))


def test_a_socks_proxy_stops_the_release_even_for_a_server_no_proxy_exempts(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "git.example.invalid")

    with pytest.raises(ReleaseHostError, match="a SOCKS proxy is not supported"):
        _https_host(token_file).check_usable()


@pytest.mark.parametrize("name", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_ca_settings_do_not_matter_to_a_plain_http_server(
    host: GiteaHost, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    monkeypatch.setenv(name, str(tmp_path / "missing"))

    host.check_usable()


def test_one_folder_of_the_ca_folders_is_enough(
    token_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SSL_CERT_DIR", os.pathsep.join([str(tmp_path / "missing"), str(tmp_path)]))

    _https_host(token_file).check_usable()


def test_ca_folders_do_not_matter_beside_a_ca_file(
    token_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path / "missing"))

    _https_host(token_file).check_usable()


# ---------------------------------------------------------------------------
# The token
# ---------------------------------------------------------------------------


def test_a_token_a_redirect_carries_percent_encoded_is_cut_out(
    host: GiteaHost, stub: GiteaStub, token_file: Path
) -> None:
    token_file.write_text("ab/cd+ef==", encoding="utf-8")
    stub.reply("GET", _TAG, Reply(302, headers={"Location": "/login?token=ab%2Fcd%2Bef%3D%3D"}))

    with pytest.raises(ReleaseHostError, match=r"/login\?token=\*\*\*;"):
        host.release_exists(_TAG)


@pytest.mark.parametrize("padding", [0, 280, 296])
def test_a_server_that_repeats_the_token_does_not_get_it_printed(
    host: GiteaHost, stub: GiteaStub, padding: int
) -> None:
    """The padding puts the token across the point where a long message is cut."""
    message = json.dumps({"message": f"{'x' * padding}{TOKEN}\n\x1b[2Jend"}).encode()
    stub.reply("GET", _TAG, Reply(403, message))
    stub.reply("POST", "/releases", Reply(302, headers={"Location": f"/login?token={TOKEN}"}))

    assert "\x1b" not in _refusal(lambda: host.release_exists(_TAG))
    assert "/login?token=***" in _refusal(lambda: host.create_release(_TAG, title="t", notes="n"))


def test_the_token_is_read_at_each_use(host: GiteaHost, token_file: Path) -> None:
    host.release_exists(_TAG)
    token_file.write_text("another-token", encoding="utf-8")

    assert "answered 401" in _refusal(lambda: host.release_exists(_TAG))


def test_a_token_file_may_carry_a_line_ending_and_a_byte_order_mark(tmp_path: Path) -> None:
    file = _file(tmp_path, "token", b"\xef\xbb\xbf" + TOKEN.encode() + b"\r\n")

    token = read_token(file)

    assert token.get_secret_value() == TOKEN
    assert TOKEN not in f"{token!r} {token}"


@pytest.mark.parametrize(
    ("content", "said"),
    [
        (b"", "is empty"),
        (b" \r\n\n", "is empty"),
        (b"secret one", "one line with the token"),
        (b"secret\nsecond", "one line with the token"),
        (b"secret\x00", "one line with the token"),
        (b"secret\xff", "one line with the token"),
        (b"secret" * 1000, "one line with the token"),
        (None, "does not exist or is not a file"),
    ],
    ids=["empty", "blank", "space", "two-lines", "nul", "not-ascii", "too-long", "missing"],
)
def test_an_unusable_token_file_is_refused_by_path_without_its_content(
    tmp_path: Path, content: bytes | None, said: str
) -> None:
    path = tmp_path / "token" if content is None else _file(tmp_path, "token", content)

    with pytest.raises(TokenFileError) as caught:
        read_token(path)

    assert said in str(caught.value)
    assert str(path) in str(caught.value)
    assert "secret" not in "".join(traceback.format_exception(caught.value)).split("TokenFileError")[-1]


def test_a_directory_as_token_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(TokenFileError, match="is not a file"):
        read_token(tmp_path)
