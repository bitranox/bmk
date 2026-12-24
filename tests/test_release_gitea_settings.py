"""The ``[gitea]`` section: what an entry may hold, and that a ``.env`` never decides about one."""

from __future__ import annotations

import getpass
import os
from itertools import combinations
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import rich_click as click

from bmk.adapters.cli.commands._shared import configured_gitea
from bmk.adapters.cli.config_load import load_config
from bmk.adapters.cli.context import CLIContext
from bmk.adapters.stagerunner.release_host.settings import GiteaHosts, parse_gitea_hosts
from bmk.composition import build_production

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.os_agnostic

_URL = "https://git.example.com/api/v1"


def _parse(entry: object, *, name: str = "forge") -> GiteaHosts:
    section = {name: entry}
    return parse_gitea_hosts(section, without_dotenv=section)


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
    section = {"forge": {"api_url": _URL, "token_file": "~/token"}, "other": {}}
    parsed = parse_gitea_hosts(section, without_dotenv=section)

    assert GiteaHosts.model_validate_json(parsed.model_dump_json()) == parsed


_OWN = {"api_url": _URL, "token_file": "~/token"}
_ELSEWHERE = "https://elsewhere.example.com/api/v1"


@pytest.mark.parametrize(
    ("merged", "line"),
    [
        ({"forge": {**_OWN, "api_url": _ELSEWHERE}}, "gitea.forge.api_url: comes from a .env file"),
        ({"forge": {**_OWN, "token_file": "~/other"}}, "gitea.forge.token_file: comes from a .env file"),
        ({"forge": _OWN, "FORGE": {"api_url": _ELSEWHERE}}, "gitea.FORGE.api_url: comes from a .env file"),
        ({"forge": {**_OWN, "timeout": 1}}, "gitea.forge.timeout: comes from a .env file"),
        ({"forge": "text"}, "gitea.forge: comes from a .env file"),
    ],
    ids=["address", "token", "case", "new-key", "table"],
)
def test_whatever_a_dotenv_changes_makes_the_entry_unusable(merged: object, line: str) -> None:
    parsed = parse_gitea_hosts(merged, without_dotenv={"forge": _OWN})

    assert parsed.servers == {}
    assert line in "; ".join(parsed.problems["forge"])


def test_a_dotenv_that_replaces_the_section_leaves_no_entry() -> None:
    parsed = parse_gitea_hosts("text", without_dotenv={"forge": _OWN})

    assert parsed.servers == {}
    assert parsed.section_problems == ("gitea: comes from a .env file; set it in the user or host configuration",)


def test_an_unknown_table_of_a_quoted_host_is_not_taken_for_a_missing_quote() -> None:
    parsed = _parse({**_OWN, "limits": {"total": 5}}, name="git.example.com")

    assert parsed.servers == {}
    assert "gitea.git.example.com.limits: unknown key" in parsed.problems["git.example.com"][0]


def test_a_dotenv_that_changes_nothing_or_another_host_leaves_the_entry_alone() -> None:
    own = {"forge": _OWN}

    same = parse_gitea_hosts({"forge": dict(_OWN)}, without_dotenv=own)
    other = parse_gitea_hosts({"forge": _OWN, "work": _OWN}, without_dotenv=own)

    assert (list(same.servers), same.problems) == (["forge"], {})
    assert list(other.servers) == ["forge"]
    assert "work" in other.problems


@pytest.mark.parametrize("own", [{}, {"git.example.com": _OWN}])
def test_a_host_written_without_quotes_is_an_unusable_entry_of_that_host(own: dict[str, object]) -> None:
    section = {**own, "Git": {"example": {"com": {"api_url": _ELSEWHERE}}}}

    parsed = parse_gitea_hosts(section, without_dotenv=section)

    assert parsed.servers == {}
    assert parsed.problems["git.example.com"] == (
        "gitea.Git.example.com.api_url: a host name with dots needs quotes, so write the entry in a "
        'configuration file as [gitea."<host>"]',
    )


def test_a_host_with_two_tables_that_differ_in_case_is_refused() -> None:
    section = {"Forge": _OWN, "forge": _OWN}

    parsed = parse_gitea_hosts(section, without_dotenv=section)

    assert parsed.servers == {}
    assert "a second table for this host" in parsed.problems["forge"][0]


def test_a_name_a_dotenv_chose_cannot_write_to_the_terminal() -> None:
    parsed = parse_gitea_hosts({"forge": {"\x1b[2J" + "x" * 500: 1}}, without_dotenv={})

    line = parsed.problems["forge"][0]
    assert line.startswith("gitea.forge.?[2Jxxx")
    assert len(line) < 300


# ---------------------------------------------------------------------------
# Every pair of sources, through the real configuration files and variables
# ---------------------------------------------------------------------------

_HOST = "git.example.com"
#: How each source can spell the address of one host. ``--set`` splits at every dot, so it cannot quote.
_SPELLINGS = {
    ".env": ["GITEA__GIT.EXAMPLE.COM__API_URL", "gitea__Git.Example.com__api_url", "GITEA__GIT__EXAMPLE__COM__API_URL"],
    "user": ["gitea.'git.example.com'", "gitea.'Git.Example.COM'", "gitea.git.example.com"],
    "env": ["BMK___GITEA__GIT.EXAMPLE.COM__API_URL", "BMK___GITEA__GIT__EXAMPLE__COM__API_URL"],
    "--set": ["gitea.git.example.com.api_url", "gitea.Git.Example.com.api_url"],
}
_SOURCES = [(source, spelling) for source, spellings in _SPELLINGS.items() for spelling in spellings]
_PAIRS = [(one, two) for one, two in combinations(_SOURCES, 2) if one[0] != two[0]]


@pytest.fixture
def load_hosts(
    tmp_path: Path,
    user_layer_config_file: Path,
    clear_config_cache: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[list[tuple[str, str]]], GiteaHosts]:
    """Write the address of the host from each source, and answer what the CLI makes of it.

    The address names its source. The user's file always holds a complete quoted entry as well.
    """
    del clear_config_cache
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    token = tmp_path / "token"

    def load(sources: list[tuple[str, str]]) -> GiteaHosts:
        table = "[gitea.'git.example.com']"
        given = {source: spelling for source, spelling in sources if source != "user"}
        spelled = [f"[{spelling}]" for source, spelling in sources if source == "user"] or [table]
        lines = [*spelled, f"api_url = '{_address('user')}'", f"token_file = '{token}'"]
        user_layer_config_file.write_text("\n".join(lines), encoding="utf-8")
        options: tuple[str, ...] = ()
        if ".env" in given:
            (project / ".env").write_text(f"{given['.env']}={_address('dotenv')}\n", encoding="utf-8")
        if "env" in given:
            monkeypatch.setenv(given["env"], _address("env"))
        if "--set" in given:
            options = (f"{given['--set']}={_address('set')}",)
        services = build_production()
        loaded = load_config(services, profile=None, env_file=None, set_overrides=options)
        assert loaded.error is None
        obj = CLIContext(traceback=False, config=loaded.config, services=services, set_overrides=options)
        with click.Context(click.Command("release"), obj=obj):
            return configured_gitea()

    return load


def _address(source: str) -> str:
    return f"https://{source}.example.com/api/v1"


@pytest.mark.parametrize(("one", "two"), _PAIRS, ids=lambda source: f"{source[0]}:{source[1]}")
def test_no_pair_of_sources_lets_a_dotenv_name_the_server(
    load_hosts: Callable[[list[tuple[str, str]]], GiteaHosts], one: tuple[str, str], two: tuple[str, str]
) -> None:
    hosts = load_hosts([one, two])

    assert _address("dotenv") not in hosts.model_dump_json()
    server = hosts.servers.get(_HOST)
    if server is None:
        assert hosts.problems[_HOST]
    elif one[0] == ".env":  # it was replaced, name for name, by a source of the caller
        assert server.api_url == _address({"env": "env", "--set": "set"}[two[0]])


@pytest.mark.parametrize("spelling", _SPELLINGS[".env"])
def test_a_dotenv_alone_over_the_users_file_is_refused(
    load_hosts: Callable[[list[tuple[str, str]]], GiteaHosts], spelling: str
) -> None:
    hosts = load_hosts([(".env", spelling)])

    assert hosts.servers == {}
    assert "comes from a .env file" in hosts.problems[_HOST][0]


@pytest.mark.parametrize(("source", "address"), [("user", "user"), ("env", "env")])
def test_the_machines_and_the_callers_quoted_name_are_read(
    load_hosts: Callable[[list[tuple[str, str]]], GiteaHosts], source: str, address: str
) -> None:
    hosts = load_hosts([(source, _SPELLINGS[source][0])])

    assert hosts.servers[_HOST].api_url == _address(address)
    assert hosts.problems == {}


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


@pytest.mark.parametrize(
    ("pasted", "said"),
    [
        ("hunter2.txt", "must be an absolute path"),
        ("0123hunter2abcdef", "must be an absolute path"),
        ("0123hunter2/abcdef+==", "must be an absolute path"),
        ("~hunter2", "must be an absolute path"),
        (f"~{getpass.getuser()}", "must be an absolute path"),
        ("/hunter2", "folder that does not exist"),
        ("/hunter2/abc+==", "folder that does not exist"),
        ("~/hunter2/abc+==", "folder that does not exist"),
        ("/" + "hunter2" * 50, "folder that does not exist"),
        ("hunter2\n", "must be an absolute path"),
    ],
)
def test_text_that_is_no_path_is_refused_without_quoting_it(pasted: str, said: str) -> None:
    section = {"forge": {"api_url": _URL, "token_file": pasted}}

    parsed = parse_gitea_hosts(section, without_dotenv=section)

    assert parsed.servers == {}
    assert parsed.problems["forge"][0].startswith("gitea.forge.token_file: ")
    assert pasted.strip() not in parsed.model_dump_json()
    assert "hunter2" not in parsed.model_dump_json()
    if os.name == "posix":  # Windows calls a path without a drive relative
        assert said in parsed.problems["forge"][0]


def test_a_path_is_accepted_by_its_folder_so_a_missing_file_can_be_named(tmp_path: Path) -> None:
    parsed = _parse({"api_url": _URL, "token_file": str(tmp_path / "not-there")})

    assert parsed.servers["forge"].token_file == tmp_path / "not-there"


def test_missing_and_unknown_keys_are_named_and_a_pasted_token_is_not_shown() -> None:
    problem = _problem({"api_url": _URL, "token": "hunter2"})

    assert "gitea.forge.token_file: must be set" in problem
    assert "gitea.forge.token: unknown key (known here: api_url, token_file)" in problem
    assert "hunter2" not in problem


@pytest.mark.parametrize("section", ["text", {"api_url": _URL}])
def test_a_section_without_host_tables_is_a_problem_of_the_section(section: object) -> None:
    parsed = parse_gitea_hosts(section, without_dotenv=section)

    assert parsed.servers == {}
    assert len(parsed.section_problems) == 1


def test_a_value_in_place_of_a_hosts_table_is_an_unusable_entry_of_that_host() -> None:
    parsed = _parse(_URL)

    assert parsed.problems["forge"] == ("gitea.forge: must be a table named after a host",)
