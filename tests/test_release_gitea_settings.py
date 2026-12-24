"""The ``[gitea]`` section: what an entry may hold, and which configuration layer may write it."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.release_host.settings import GiteaHosts, parse_gitea_hosts

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.os_agnostic

_URL = "https://git.example.com/api/v1"


def _from(layer: str | None) -> Callable[[str], str | None]:
    return lambda _key: layer


def _parse(entry: object, *, name: str = "forge", layer: str | None = "user") -> GiteaHosts:
    return parse_gitea_hosts({name: entry}, layer_of=_from(layer))


def _problem(entry: object) -> str:
    parsed = _parse(entry)
    assert parsed.servers == {}
    return "; ".join(parsed.problems["forge"])


def test_an_entry_gives_the_address_and_the_expanded_token_path() -> None:
    parsed = _parse({"api_url": f"{_URL}/", "token_file": "~/token"}, name="Git.Example.com")

    server = parsed.servers["git.example.com"]
    assert server.api_url == _URL
    assert server.token_file == Path.home() / "token"
    assert parsed.problems == {}


def test_the_section_survives_the_way_to_the_release_stage() -> None:
    parsed = parse_gitea_hosts(
        {"forge": {"api_url": _URL, "token_file": "~/token"}, "other": {}}, layer_of=_from("host")
    )

    assert GiteaHosts.model_validate_json(parsed.model_dump_json()) == parsed


@pytest.mark.parametrize("layer", ["defaults", "app", "host", "user", "env", "cli"])
def test_a_layer_of_the_machine_or_the_caller_is_accepted(layer: str) -> None:
    assert "forge" in _parse({"api_url": _URL, "token_file": "~/token"}, layer=layer).servers


@pytest.mark.parametrize(("layer", "source"), [("dotenv", "a .env file"), (None, "an unknown source")])
def test_a_value_a_project_could_have_written_is_refused(layer: str | None, source: str) -> None:
    parsed = _parse({"api_url": _URL, "token_file": "~/token"}, layer=layer)

    assert parsed.servers == {}
    assert parsed.problems["forge"] == tuple(
        f"gitea.forge.{key}: comes from {source}; set it in the user or host configuration"
        for key in ("api_url", "token_file")
    )


def test_one_foreign_value_makes_the_whole_entry_unusable() -> None:
    """The address from ``.env`` beside the user's own token file is the case that would leak the token."""

    def layer_of(key: str) -> str:
        return "dotenv" if key.endswith("api_url") else "user"

    parsed = parse_gitea_hosts({"forge": {"api_url": _URL, "token_file": "~/token"}}, layer_of=layer_of)

    assert parsed.servers == {}
    assert len(parsed.problems["forge"]) == 1


def test_a_second_spelling_of_a_host_replaces_nothing() -> None:
    def layer_of(key: str) -> str:
        return "dotenv" if key.startswith("gitea.forge.") else "user"

    entry = {"api_url": _URL, "token_file": "~/token"}
    parsed = parse_gitea_hosts({"Forge": entry, "forge": entry}, layer_of=layer_of)

    assert parsed.servers == {}
    assert "a second table for this host" in parsed.problems["forge"][-1]


@pytest.mark.parametrize(
    "url",
    [
        "git.example.com/api/v1",
        "ftp://git.example.com/api/v1",
        "https://git.example.com",
        "https://git.example.com/api/v2",
        "https:///api/v1",
        "https://user:hunter2@git.example.com/api/v1",
        "https://git.example.com\\@evil.example/api/v1",
        "https://git.example.com/?x=/api/v1",
        "https://git.example.com/#/api/v1",
        "https://git.example.com/ /api/v1",
        "https://git.example.com/\n/api/v1",
        "https://git.example.com:99999999/api/v1",
        "https://g\u0456t.example.com/api/v1",
        "",
    ],
)
def test_an_address_that_is_not_an_api_root_is_refused_without_quoting_it(url: str) -> None:
    problem = _problem({"api_url": url, "token_file": "~/token"})

    assert problem.startswith("gitea.forge.api_url: must be an http(s) address ending in /api/v1")
    assert "hunter2" not in problem


def test_a_relative_token_path_is_refused_because_it_would_be_the_projects_file() -> None:
    assert "must be an absolute path" in _problem({"api_url": _URL, "token_file": "token.txt"})


def test_missing_and_unknown_keys_are_named_and_a_pasted_token_is_not_shown() -> None:
    problem = _problem({"api_url": _URL, "token": "hunter2"})

    assert "gitea.forge.token_file: must be set" in problem
    assert "gitea.forge.token: unknown key (known here: api_url, token_file)" in problem
    assert "hunter2" not in problem


@pytest.mark.parametrize("section", ["text", {"api_url": _URL}])
def test_a_section_without_host_tables_is_a_problem_of_the_section(section: object) -> None:
    parsed = parse_gitea_hosts(section, layer_of=_from("user"))

    assert parsed.servers == {}
    assert len(parsed.section_problems) == 1
