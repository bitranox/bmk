"""Which server a release publishes on, and a whole release to a Gitea.

The end-to-end tests run the real ``bmk release`` with the configuration in the user's file: git
pushes over an ssh stand-in into a bare repository, and the release entry goes to a Gitea stub on
a loopback port.
"""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
from git_over_ssh import bare_repository_behind_ssh
from gitea_stub import TOKEN, GiteaStub, Reply

from bmk.adapters import cli as cli_mod
from bmk.adapters.stagerunner.helpers import _release
from bmk.adapters.stagerunner.helpers import _testall_record as record
from bmk.adapters.stagerunner.nuitka.result import measure
from bmk.adapters.stagerunner.nuitka.staged import StagedAsset, StagedRelease, release_staging_dir, write_staged
from bmk.adapters.stagerunner.release_host.choose import (
    NoReleaseHost,
    choose_release_host,
    is_github,
    remote_push_url,
    ssh_host_name,
)
from bmk.adapters.stagerunner.release_host.gitea import GiteaHost
from bmk.adapters.stagerunner.release_host.github import GitHubHost
from bmk.adapters.stagerunner.release_host.settings import GiteaHosts, GiteaServer

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from click.testing import CliRunner, Result

_PYPROJECT = '[project]\nname = "tool"\nversion = "1.2.3"\n'
_NUITKA = '[project.scripts]\ntool = "tool:main"\n[tool.bmk.nuitka]\ntargets = ["linux-x86_64-debian"]\n'


def _never_resolve(alias: str) -> str:
    raise AssertionError(f"ssh must not be asked about {alias}")


def _choose(url: str, gitea: GiteaHosts, *, gh: bool = True) -> object:
    return choose_release_host(url, gitea, gh_on_path=lambda: gh, resolve_alias=lambda alias: alias)


@pytest.fixture
def token_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("secrets") / "token"
    path.write_text(TOKEN, encoding="utf-8")
    return path


def _hosts(token_file: Path, *names: str, api_url: str = "https://git.example.com/api/v1") -> GiteaHosts:
    return GiteaHosts(servers={name: GiteaServer(api_url=api_url, token_file=token_file) for name in names})


# ---------------------------------------------------------------------------
# Choosing the server
# ---------------------------------------------------------------------------


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:acme/tool.git",
        "ssh://git@github.com/acme/tool.git",
        "ssh://git@ssh.github.com:443/acme/tool.git",
        "https://user:pw@GitHub.com/acme/tool",
    ],
)
def test_github_is_reached_through_gh_without_asking_ssh(url: str) -> None:
    assert isinstance(choose_release_host(url, GiteaHosts(), gh_on_path=lambda: True), GitHubHost)
    assert is_github(url, resolve_alias=_never_resolve)


@pytest.mark.os_agnostic
def test_an_ssh_alias_of_github_is_github() -> None:
    chosen = choose_release_host(
        "Work:acme/tool.git",
        GiteaHosts(),
        gh_on_path=lambda: True,
        resolve_alias={"Work": "github.com"}.__getitem__,
    )

    assert isinstance(chosen, GitHubHost)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "url", ["-oProxyCommand=x:acme/tool.git", "ssh://-oProxyCommand=x/acme/tool", "https://work/a/t"]
)
def test_ssh_is_asked_only_about_a_plain_ssh_alias(url: str) -> None:
    assert is_github(url, resolve_alias=_never_resolve) is False


@pytest.mark.os_agnostic
def test_ssh_answers_a_name_it_has_no_entry_for_with_the_name() -> None:
    assert ssh_host_name("alias-without-an-entry.invalid") == "alias-without-an-entry.invalid"


@pytest.mark.os_agnostic
def test_github_without_gh_keeps_its_own_words() -> None:
    chosen = _choose("git@github.com:acme/tool.git", GiteaHosts(), gh=False)

    assert chosen == NoReleaseHost(
        line="[release] gh CLI not found; skipping GitHub release creation",
        refusal="[tool.bmk.nuitka] attaches executables to the GitHub release, and gh is not on PATH; install gh",
    )


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("url", "entry"),
    [
        ("ssh://git@git.example.com:2222/acme/tool.git", "git.example.com"),
        ("git@Git.Example.com:acme/tool.git", "git.example.com"),
        ("https://git.example.com:3000/acme/tool", "git.example.com"),
        ("https://git.example.com/acme/tool/", "git.example.com"),
        ("forge:acme/tool.git", "forge"),
    ],
)
def test_a_configured_host_is_its_gitea_without_asking_ssh_or_gh(url: str, entry: str, token_file: Path) -> None:
    chosen = choose_release_host(url, _hosts(token_file, entry), gh_on_path=lambda: False, resolve_alias=_never_resolve)

    assert isinstance(chosen, GiteaHost)


@pytest.mark.os_agnostic
def test_a_gitea_below_a_path_has_that_path_in_its_http_remotes_only(token_file: Path) -> None:
    hosts = _hosts(token_file, "git.example.com", api_url="https://git.example.com/git/api/v1")

    assert isinstance(_choose("https://git.example.com/git/acme/tool.git", hosts), GiteaHost)
    assert isinstance(_choose("git@git.example.com:acme/tool.git", hosts), GiteaHost)
    assert isinstance(_choose("git@git.example.com:git/acme/tool.git", hosts), NoReleaseHost)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "path", ["tool", "a/b/tool", "acme/..", "acme/.", "acme/to%6Fl", "acme/to ol", "acme/tool?x=1", ""]
)
def test_a_path_that_is_not_owner_and_repository_is_refused(path: str, token_file: Path) -> None:
    chosen = _choose(f"https://git.example.com/{path}", _hosts(token_file, "git.example.com"))

    assert isinstance(chosen, NoReleaseHost)
    assert "does not end in one owner and one repository name" in chosen.line


@pytest.mark.os_agnostic
def test_a_host_without_an_entry_names_the_setting(token_file: Path) -> None:
    chosen = _choose("https://user:hunter2@git.example.com/acme/tool.git", _hosts(token_file, "forge"))

    assert isinstance(chosen, NoReleaseHost)
    assert chosen.line == (
        "[release] no release entry was made: git.example.com is not GitHub and bmk has no "
        '[gitea."git.example.com"] entry; set api_url and token_file there in bmk\'s user or host configuration'
    )
    assert "[tool.bmk.nuitka] attaches executables" in chosen.refusal
    assert '[gitea."git.example.com"]' in chosen.refusal


@pytest.mark.os_agnostic
def test_a_refused_entry_says_why_and_is_not_taken_for_a_missing_one() -> None:
    chosen = _choose("forge:acme/tool.git", GiteaHosts(problems={"forge": ("gitea.forge.api_url: must be set",)}))

    assert isinstance(chosen, NoReleaseHost)
    assert chosen.line == "[release] no release entry was made: gitea.forge.api_url: must be set"


@pytest.mark.os_agnostic
def test_a_broken_section_does_not_take_an_alias_away_from_github() -> None:
    broken = GiteaHosts(problems={"": ("gitea.api_url: must be a table named after a host",)})

    chosen = choose_release_host("work:a/t", broken, gh_on_path=lambda: True, resolve_alias=lambda _: "github.com")
    unknown = _choose("forge:a/t", broken)

    assert isinstance(chosen, GitHubHost)
    assert isinstance(unknown, NoReleaseHost)
    assert "gitea.api_url" in unknown.line


@pytest.mark.os_agnostic
def test_a_token_file_that_cannot_be_used_is_known_before_the_release(token_file: Path) -> None:
    token_file.write_text("", encoding="utf-8")

    chosen = _choose("forge:acme/tool.git", _hosts(token_file, "forge"))

    assert isinstance(chosen, NoReleaseHost)
    assert chosen.line == f"[release] no release entry was made: the token file {token_file} is empty"


@pytest.mark.os_agnostic
def test_the_push_url_decides_and_a_url_may_stand_for_the_remote(
    tmp_path: Path, git_project: Callable[..., None]
) -> None:
    git_project("remote", "add", "origin", "https://git.example.com/acme/fetch.git")
    git_project("remote", "set-url", "--push", "origin", "git@github.com:acme/push.git")

    assert remote_push_url(tmp_path, "origin") == "git@github.com:acme/push.git"
    assert remote_push_url(tmp_path, "forge:acme/tool.git") == "forge:acme/tool.git"


# ---------------------------------------------------------------------------
# A whole release
# ---------------------------------------------------------------------------


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> Iterator[GiteaStub]:
    for name in ("HTTP_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    with GiteaStub() as server:
        yield server


class _Released:
    """A committed project at version 1.2.3 with a test-all pass, and ``bmk release`` to run in it."""

    def __init__(self, project: Path, bare: Path, run: Callable[..., Result]) -> None:
        self.project = project
        self.bare = bare
        self.run = run

    def tags(self) -> list[str]:
        done = subprocess.run(["git", "-C", str(self.bare), "tag"], capture_output=True, encoding="utf-8", check=True)
        return done.stdout.split()


@pytest.fixture
def project(
    tmp_path: Path,
    git_project: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    cli_runner: CliRunner,
    production_factory: Callable[[], Any],
    user_layer_config_file: Path,
    clear_config_cache: None,
    request: pytest.FixtureRequest,
) -> _Released:
    del user_layer_config_file, clear_config_cache
    (tmp_path / "pyproject.toml").write_text(_PYPROJECT + getattr(request, "param", ""), encoding="utf-8")
    (tmp_path / ".gitignore").write_text("*\n!pyproject.toml\n", encoding="utf-8")
    git_project("add", "pyproject.toml")
    git_project("commit", "-q", "-m", "init")
    git_project("remote", "add", "origin", "ssh://git@forge/acme/tool.git")
    bare = bare_repository_behind_ssh(tmp_path.parent / f"{tmp_path.name}-remote.git", monkeypatch)
    tree = record.clean_tree(tmp_path)
    assert tree is not None
    record.record_pass(tmp_path, tree)
    monkeypatch.chdir(tmp_path)

    def run(*args: str) -> Result:
        result = cli_runner.invoke(cli_mod.cli, [*args, "release"], obj=production_factory)
        assert TOKEN not in result.output + result.stderr
        return result

    return _Released(tmp_path, bare, run)


def _configure(user_file: Path, api_url: str, token_file: Path) -> None:
    text = f"[gitea.forge]\napi_url = {json.dumps(api_url)}\ntoken_file = {json.dumps(str(token_file))}\n"
    user_file.write_text(text, encoding="utf-8")


@pytest.mark.os_agnostic
def test_a_release_pushes_the_tag_and_makes_then_edits_the_entry(
    project: _Released, stub: GiteaStub, token_file: Path, user_layer_config_file: Path
) -> None:
    _configure(user_layer_config_file, stub.api_url, token_file)

    first = project.run()
    again = project.run()

    assert (first.exit_code, again.exit_code) == (0, 0), first.stderr + again.stderr
    assert project.tags() == ["v1.2.3"]
    assert [call.split()[0] for call in stub.calls()] == ["GET", "POST", "GET", "GET", "PATCH"]
    assert [(r["tag_name"], r["name"]) for r in stub.releases.values()] == [("v1.2.3", "v1.2.3")]


@pytest.mark.os_agnostic
def test_a_release_to_an_unknown_host_tags_and_says_what_is_missing(project: _Released) -> None:
    result = project.run()

    assert result.exit_code == 0, result.stderr
    assert project.tags() == ["v1.2.3"]
    lines = [line for line in result.stderr.splitlines() if "no release entry was made" in line]
    assert len(lines) == 1
    assert '[gitea."forge"]' in lines[0]


@pytest.mark.os_agnostic
def test_a_projects_dotenv_cannot_send_the_users_token_elsewhere(
    project: _Released, stub: GiteaStub, token_file: Path, user_layer_config_file: Path
) -> None:
    _configure(user_layer_config_file, "https://git.example.com/api/v1", token_file)
    (project.project / ".env").write_text(f"GITEA__FORGE__API_URL={stub.api_url}\n", encoding="utf-8")

    result = project.run()

    assert result.exit_code == 0, result.stderr
    assert stub.seen == []
    assert "gitea.forge.api_url: comes from a .env file" in result.stderr


@pytest.mark.os_agnostic
def test_a_dotted_host_is_protected_from_a_dotenv_too(
    project: _Released,
    stub: GiteaStub,
    token_file: Path,
    user_layer_config_file: Path,
    git_project: Callable[..., None],
) -> None:
    git_project("remote", "set-url", "origin", "ssh://git@git.example.com/acme/tool.git")
    _configure(user_layer_config_file, "https://git.example.com/api/v1", token_file)
    text = user_layer_config_file.read_text(encoding="utf-8").replace("gitea.forge", 'gitea."git.example.com"')
    user_layer_config_file.write_text(text, encoding="utf-8")
    (project.project / ".env").write_text(f"GITEA__GIT.EXAMPLE.COM__API_URL={stub.api_url}\n", encoding="utf-8")

    result = project.run()

    assert result.exit_code == 0, result.stderr
    assert stub.seen == []
    assert "comes from a .env file" in result.stderr


@pytest.mark.os_agnostic
def test_the_callers_command_line_may_name_the_server(project: _Released, stub: GiteaStub, token_file: Path) -> None:
    result = project.run(
        "--set", f"gitea.forge.api_url={stub.api_url}", "--set", f"gitea.forge.token_file={token_file.as_posix()}"
    )

    assert result.exit_code == 0, result.stderr
    assert len(stub.releases) == 1


@pytest.mark.os_agnostic
@pytest.mark.parametrize("project", [_NUITKA], indirect=True)
@pytest.mark.parametrize("entry", ["none", "unreadable-token"])
def test_a_project_with_executables_is_refused_before_anything_is_pushed(
    project: _Released, stub: GiteaStub, token_file: Path, user_layer_config_file: Path, entry: str
) -> None:
    if entry == "unreadable-token":
        _configure(user_layer_config_file, stub.api_url, token_file)
        token_file.unlink()

    result = project.run()

    said = result.output + result.stderr
    assert result.exit_code == 1
    assert ("does not exist" if entry == "unreadable-token" else '[gitea."forge"]') in said
    assert "nothing was pushed or tagged" in said
    assert (project.tags(), stub.seen) == ([], [])


@pytest.mark.os_agnostic
@pytest.mark.parametrize("project", [_NUITKA], indirect=True)
def test_the_release_stage_itself_refuses_executables_it_cannot_attach(
    project: _Released, capsys: pytest.CaptureFixture[str]
) -> None:
    """The build stage refuses first; the release stage run alone has to do it as well."""
    _stage_one_file(project.project)

    assert _release.release(project_dir=project.project) == 1

    assert '[gitea."forge"]' in capsys.readouterr().err
    assert project.tags() == []


@pytest.mark.os_agnostic
@pytest.mark.parametrize("project", [_NUITKA], indirect=True)
def test_a_failed_upload_fails_the_release_and_the_next_run_replaces_the_file(
    project: _Released, stub: GiteaStub, token_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    size = _stage_one_file(project.project).stat().st_size
    release = stub.add_release("v1.2.3", ("tool.bin", 1))
    hosts = _hosts(token_file, "forge", api_url=stub.api_url)
    stub.reply("POST", "/assets", Reply(500, b'{"message": "disk full"}'))

    assert _release.release(project_dir=project.project, gitea=hosts) == 1

    said = capsys.readouterr().err
    assert "uploading the executables to v1.2.3 failed (POST " in said
    assert "answered 500: disk full); the tag is pushed, and make release again uploads them" in said
    assert project.tags() == ["v1.2.3"]
    assert stub.files(release) == [("tool.bin", 1)]

    stub.replies.clear()
    assert _release.release(project_dir=project.project, gitea=hosts) == 0
    assert [name for name, _size in stub.files(release)] == ["tool.bin", "SHA256SUMS"]
    assert stub.files(release)[0] == ("tool.bin", size)


@pytest.mark.os_agnostic
def test_a_server_that_refuses_the_entry_fails_the_release_after_the_tag(
    project: _Released, stub: GiteaStub, token_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stub.reply("POST", "/releases", Reply(403, b'{"message": "no write access"}'))

    assert _release.release(project_dir=project.project, gitea=_hosts(token_file, "forge", api_url=stub.api_url)) == 1

    said = capsys.readouterr().err
    assert "the release entry for v1.2.3 was not made (POST " in said
    assert "no write access); the tag is pushed, and make release again makes the entry" in said
    assert project.tags() == ["v1.2.3"]


def _stage_one_file(project: Path) -> Path:
    """Stage one executable the way the build stage does, and return it."""
    staging = release_staging_dir(project)
    tree = record.clean_tree(project)
    assert staging is not None
    assert tree is not None
    staging.mkdir(parents=True)
    binary = staging / "tool.bin"
    binary.write_bytes(b"an executable")
    size, sha256 = measure(binary)
    asset = StagedAsset(file=binary.name, target="linux-x86_64-debian", size=size, sha256=sha256, note="`tool.bin`")
    write_staged(staging, StagedRelease(tree=tree, version="1.2.3", assets=(asset,)))
    return binary
