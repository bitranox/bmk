"""One parser reads a remote's URL for the Codecov upload and for the release."""

from __future__ import annotations

import pytest

from bmk.adapters.stagerunner.release_host.remote_url import RemoteUrl, parse_remote_url

pytestmark = pytest.mark.os_agnostic

_PATH = ("acme", "tool")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("ssh://git@git.example.com/acme/tool.git", RemoteUrl("git.example.com", _PATH, True)),
        ("ssh://git@git.example.com:2222/acme/tool.git", RemoteUrl("git.example.com", _PATH, True)),
        ("ssh://git.example.com/acme/tool", RemoteUrl("git.example.com", _PATH, True)),
        ("ssh://forge/acme/tool.git", RemoteUrl("forge", _PATH, True)),
        ("git@git.example.com:acme/tool.git", RemoteUrl("git.example.com", _PATH, True)),
        ("forge:acme/tool.git", RemoteUrl("forge", _PATH, True)),
        ("forge:/acme/tool.git", RemoteUrl("forge", ("", *_PATH), True)),
        ("[::1]:acme/tool.git", RemoteUrl("[::1]", _PATH, True)),
        ("git@[::1]:acme/tool.git", RemoteUrl("[::1]", _PATH, True)),
        ("[git@::1]:acme/tool.git", RemoteUrl("[::1]", _PATH, True)),
        ("git@[git.example.com:2222]:acme/tool.git", RemoteUrl("git.example.com", _PATH, True)),
        ("[git@git.example.com:2222]:acme/tool.git", RemoteUrl("git.example.com", _PATH, True)),
        ("[git.example.com]:acme/tool.git", RemoteUrl("git.example.com", _PATH, True)),
        ("git+ssh://git@git.example.com:2222/acme/tool.git", RemoteUrl("git.example.com", _PATH, True)),
        ("ssh+git://git@git.example.com/acme/tool.git", RemoteUrl("git.example.com", _PATH, True)),
        ("git://git.example.com:9418/acme/tool.git", RemoteUrl("git.example.com:9418", _PATH, False)),
        ("git+https://git.example.com/acme/tool.git", RemoteUrl("git.example.com", _PATH, False)),
        ("https://git.example.com/acme/tool.git", RemoteUrl("git.example.com", _PATH, False)),
        ("https://git.example.com:3000/acme/tool", RemoteUrl("git.example.com:3000", _PATH, False)),
        ("http://git.example.com/git/acme/tool", RemoteUrl("git.example.com", ("git", *_PATH), False)),
        ("HTTPS://git.example.com/acme/tool.git", RemoteUrl("git.example.com", _PATH, False)),
    ],
)
def test_each_url_form_gives_its_server_and_path(url: str, expected: RemoteUrl) -> None:
    assert parse_remote_url(url) == expected


@pytest.mark.parametrize("userinfo", ["s3cret", "user:s3cret", "user:s3c@ret", ":s3cret"])
def test_credentials_in_the_url_are_dropped(userinfo: str) -> None:
    parsed = parse_remote_url(f"https://{userinfo}@git.example.com/acme/tool.git")

    assert parsed == RemoteUrl("git.example.com", _PATH, False)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "/srv/git/tool.git",
        "../tool.git",
        "./odd:name/tool.git",
        "C:\\git\\tool.git",
        "C:/git/tool.git",
        "file:///srv/git/tool.git",
        "rsync://git.example.com/acme/tool.git",
        "ext::ssh git.example.com %S acme/tool",
        "ssh:///acme/tool.git",
        "https://user@/acme/tool.git",
    ],
)
def test_a_url_that_names_no_server_bmk_can_ask_is_none(url: str) -> None:
    assert parse_remote_url(url) is None


def test_the_host_ignores_case_and_port() -> None:
    parsed = parse_remote_url("https://Git.Example.COM:3000/acme/tool")

    assert parsed is not None
    assert parsed.host == "git.example.com"
