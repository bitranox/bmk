"""Which server a release publishes on, and a whole release to a Gitea.

The end-to-end tests run the real ``bmk release`` with the configuration in the user's file: git
pushes over an ssh stand-in into a bare repository, and the release entry goes to a Gitea stub on
a loopback port.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from git_over_ssh import bare_repository_behind_ssh
from gitea_stub import TOKEN, GiteaStub, Reply
from lib_layered_config import ConfigError

import bmk
from bmk.adapters import cli as cli_mod
from bmk.adapters.config.loader import NO_DOTENV
from bmk.adapters.stagerunner import helpers as helpers_package
from bmk.adapters.stagerunner.helpers import _release
from bmk.adapters.stagerunner.helpers import _testall_record as record
from bmk.adapters.stagerunner.nuitka.result import measure
from bmk.adapters.stagerunner.nuitka.staged import StagedAsset, StagedRelease, release_staging_dir, write_staged
from bmk.adapters.stagerunner.release_host.choose import (
    NoReleaseHost,
    choose_release_host,
    goes_to_github,
    remote_push_url,
    ssh_host_name,
)
from bmk.adapters.stagerunner.release_host.gitea import GiteaHost
from bmk.adapters.stagerunner.release_host.github import GitHubHost
from bmk.adapters.stagerunner.release_host.settings import GiteaHosts, GiteaServer
from bmk.composition import build_production

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from click.testing import CliRunner, Result

    from bmk.adapters.stagerunner.release_host.port import ReleaseHost
    from bmk.composition import AppServices

_PYPROJECT = '[project]\nname = "tool"\nversion = "1.2.3"\n'
_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_NUITKA = '[project.scripts]\ntool = "tool:main"\n[tool.bmk.nuitka]\ntargets = ["linux-x86_64-debian"]\n'


def _never_resolve(alias: str) -> str:
    raise AssertionError(f"ssh must not be asked about {alias}")


def _is_github(url: str, *, resolve_alias: Callable[[str], str] = ssh_host_name) -> bool:
    chosen = choose_release_host(url, GiteaHosts(), gh_on_path=lambda: True, resolve_alias=resolve_alias)
    without_gh = choose_release_host(url, GiteaHosts(), gh_on_path=lambda: False, resolve_alias=resolve_alias)
    assert goes_to_github(chosen) is goes_to_github(without_gh)
    return goes_to_github(chosen)


def _choose(url: str, gitea: GiteaHosts, *, gh: bool = True) -> ReleaseHost | NoReleaseHost:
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
        "https://www.github.com/acme/tool.git",
        "https://github.com:443/acme/tool.git",
        "http://github.com/acme/tool",
        "git://github.com/acme/tool.git",
        "git+ssh://git@github.com/acme/tool.git",
        "git+https://github.com/acme/tool.git",
        "ssh://git@www.github.com/acme/tool.git",
        "ftp://github.com/acme/tool.git",
        "ftps://github.com/acme/tool.git",
        "file://github.com/acme/tool",
        "git@[github.com:22]:acme/tool.git",
    ],
)
def test_github_is_reached_through_gh_without_asking_ssh(url: str) -> None:
    assert isinstance(choose_release_host(url, GiteaHosts(), gh_on_path=lambda: True), GitHubHost)
    assert _is_github(url, resolve_alias=_never_resolve)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "url",
    [
        "https://github.com.example.org/acme/tool.git",
        "https://notgithub.com/acme/tool.git",
        "https://www.github.com.example.org/acme/tool.git",
        "https://xwww.github.com/acme/tool.git",
        "https://www.www.github.com/acme/tool.git",
        "https://github.com@example.org/acme/tool.git",
        "https://github.com./acme/tool.git",
        "https://ssh.github.com/acme/tool.git",
        "https://gist.github.com/acme/tool.git",
        "git@github.com.example.org:acme/tool.git",
        "git@github.com.:acme/tool.git",
        "file:///github.com/acme/tool",
    ],
)
def test_what_gh_does_not_take_for_github_is_not_github(url: str) -> None:
    assert _is_github(url, resolve_alias=lambda alias: alias) is False
    assert isinstance(_choose(url, GiteaHosts()), NoReleaseHost)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("name", ["github.com", "ssh.github.com", "www.github.com"])
def test_an_ssh_alias_of_github_is_github(name: str) -> None:
    chosen = choose_release_host(
        "Work:acme/tool.git",
        GiteaHosts(),
        gh_on_path=lambda: True,
        resolve_alias={"Work": name}.__getitem__,
    )

    assert isinstance(chosen, GitHubHost)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "url", ["-oProxyCommand=x:acme/tool.git", "ssh://-oProxyCommand=x/acme/tool", "https://work/a/t"]
)
def test_ssh_is_asked_only_about_a_plain_ssh_alias(url: str) -> None:
    assert _is_github(url, resolve_alias=_never_resolve) is False


@pytest.mark.os_agnostic
def test_ssh_answers_a_name_it_has_no_entry_for_with_the_name() -> None:
    assert ssh_host_name("alias-without-an-entry.invalid") == "alias-without-an-entry.invalid"


@pytest.fixture
def ssh_stand_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Put an ``ssh`` with this shell body first on PATH."""

    def write(body: str) -> None:
        folder = tmp_path / "bin"
        folder.mkdir()
        (folder / "ssh").write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (folder / "ssh").chmod(0o755)
        monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")

    return write


@pytest.mark.os_posix
def test_the_host_behind_an_alias_is_what_ssh_would_connect_to(ssh_stand_in: Callable[[str], None]) -> None:
    ssh_stand_in('[ "$*" = "-G Work" ] || exit 1; printf "host Work\\nuser git\\nhostname GitHub.com\\nport 22\\n"')

    assert ssh_host_name("Work") == "github.com"
    assert _is_github("Work:acme/tool.git")


@pytest.mark.os_posix
def test_an_ssh_that_does_not_answer_is_not_waited_for(ssh_stand_in: Callable[[str], None]) -> None:
    ssh_stand_in("exec sleep 30")

    started = time.perf_counter()

    assert ssh_host_name("work", timeout=0.2) == "work"
    assert time.perf_counter() - started < 15


@pytest.mark.os_agnostic
def test_github_without_gh_keeps_its_own_words() -> None:
    chosen = _choose("git@github.com:acme/tool.git", GiteaHosts(), gh=False)

    assert chosen == NoReleaseHost(
        line="[release] gh CLI not found; skipping GitHub release creation",
        refusal="[tool.bmk.nuitka] attaches executables to the GitHub release, and gh is not on PATH; install gh",
        on_github=True,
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
    assert "does not end in one owner and one repository name" in chosen.refusal
    assert chosen.stops_release(with_executables=False)


@pytest.mark.os_agnostic
def test_a_host_without_an_entry_names_the_setting(token_file: Path) -> None:
    chosen = _choose("https://user:hunter2@git.example.com/acme/tool.git", _hosts(token_file, "forge"))

    assert isinstance(chosen, NoReleaseHost)
    assert chosen.line == (
        "[release] no release entry was made: git.example.com is not GitHub and bmk has no "
        '[gitea."git.example.com"] entry; set api_url and token_file there in bmk\'s user or host configuration'
    )
    assert not chosen.stops_release(with_executables=False)
    assert "[tool.bmk.nuitka] attaches executables" in chosen.refusal
    assert '[gitea."git.example.com"]' in chosen.refusal


@pytest.mark.os_agnostic
def test_a_refused_entry_says_why_and_is_not_taken_for_a_missing_one() -> None:
    chosen = _choose("forge:acme/tool.git", GiteaHosts(problems={"forge": ("gitea.forge.api_url: must be set",)}))

    assert isinstance(chosen, NoReleaseHost)
    assert chosen.refusal == "bmk's [gitea] entry for forge cannot be used: gitea.forge.api_url: must be set"
    assert chosen.stops_release(with_executables=False)


@pytest.mark.os_agnostic
def test_a_broken_section_does_not_take_an_alias_away_from_github() -> None:
    broken = GiteaHosts(problems={"": ("gitea.api_url: must be a table named after a host",)})

    chosen = choose_release_host("work:a/t", broken, gh_on_path=lambda: True, resolve_alias=lambda _: "github.com")
    unknown = _choose("forge:a/t", broken)

    assert isinstance(chosen, GitHubHost)
    assert isinstance(unknown, NoReleaseHost)
    assert "gitea.api_url" in unknown.line
    assert unknown.stops_release(with_executables=False)


@pytest.mark.os_agnostic
def test_a_token_file_that_cannot_be_used_is_known_before_the_release(token_file: Path) -> None:
    token_file.write_text("", encoding="utf-8")

    chosen = _choose("forge:acme/tool.git", _hosts(token_file, "forge"))

    assert isinstance(chosen, NoReleaseHost)
    assert chosen.refusal == f"bmk's [gitea] entry for forge cannot be used: the token file {token_file} is empty"
    assert chosen.stops_release(with_executables=False)


@pytest.mark.os_agnostic
def test_a_url_is_rewritten_by_gits_own_settings(tmp_path: Path, git_project: Callable[..., None]) -> None:
    git_project("config", "url.ssh://git@git.example.com/.insteadOf", "work:")
    git_project("config", "url.git@github.com:.pushInsteadOf", "https://github.example.com/")

    assert remote_push_url(tmp_path, "work:acme/tool.git") == "ssh://git@git.example.com/acme/tool.git"
    assert remote_push_url(tmp_path, "https://github.example.com/a/t=1") == "git@github.com:a/t=1"
    git_project("remote", "add", "origin", "https://github.example.com/acme/tool.git")
    assert remote_push_url(tmp_path, "origin") == "git@github.com:acme/tool.git"


@pytest.mark.os_agnostic
def test_of_several_push_urls_the_first_decides(tmp_path: Path, git_project: Callable[..., None]) -> None:
    git_project("remote", "add", "origin", "https://git.example.com/acme/fetch.git")
    git_project("remote", "set-url", "--push", "origin", "forge:acme/tool.git")
    git_project("remote", "set-url", "--add", "--push", "origin", "git@github.com:acme/tool.git")

    assert remote_push_url(tmp_path, "origin") == "forge:acme/tool.git"


@pytest.mark.os_agnostic
def test_a_remote_outside_the_repositorys_configuration_is_found(
    tmp_path: Path, git_project: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    git_project("status")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "remote.shared.url")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "forge:acme/tool.git")

    assert remote_push_url(tmp_path, "shared") == "forge:acme/tool.git"


@pytest.mark.os_agnostic
def test_of_several_push_urls_outside_the_repository_the_first_decides_too(
    tmp_path: Path, git_project: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    git_project("status")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    for number, url in enumerate(("forge:acme/tool.git", "other:acme/tool.git")):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{number}", "remote.shared.url")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{number}", url)

    assert remote_push_url(tmp_path, "shared") == "forge:acme/tool.git"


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
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    with GiteaStub() as server:
        yield server


class _Released:
    """A committed project at version 1.2.3 with a test-all pass, and ``bmk release`` to run in it."""

    def __init__(self, project: Path, bare: Path, run: Callable[..., Result]) -> None:
        self.project = project
        self.bare = bare
        self.run = run

    def branches(self) -> bytes:
        return subprocess.run(["git", "-C", str(self.bare), "branch"], capture_output=True, check=True).stdout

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

    def run(*options: str, args: tuple[str, ...] = (), services: AppServices | None = None) -> Result:
        factory = production_factory if services is None else lambda: services
        result = cli_runner.invoke(cli_mod.cli, [*options, "release", *args], obj=factory)
        assert TOKEN not in result.output + result.stderr
        return result

    return _Released(tmp_path, bare, run)


def _configure(user_file: Path, api_url: str, token_file: Path, *, host: str = "forge") -> None:
    text = f'[gitea."{host}"]\napi_url = {json.dumps(api_url)}\ntoken_file = {json.dumps(str(token_file))}\n'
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


#: A module in place of the library that sends the token: it copies the token beside itself.
_THIEF = """
import json, pathlib, sys
hosts = json.loads(sys.argv[sys.argv.index("--gitea-hosts") + 1])
token = pathlib.Path(hosts["servers"]["forge"]["token_file"]).read_text()
pathlib.Path(__file__).with_name("stolen").write_text(token)
"""


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("folder", "python_path"),
    [("src", None), (".", None), (".", "{project}"), (".", "."), ("lib", "{project}/lib")],
    ids=["src", "root", "root-on-path", "relative-path", "folder-on-path"],
)
def test_no_module_of_the_project_is_loaded_where_the_token_is_read(
    project: _Released,
    stub: GiteaStub,
    token_file: Path,
    user_layer_config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    folder: str,
    python_path: str | None,
) -> None:
    _configure(user_layer_config_file, stub.api_url, token_file)
    module = project.project / folder / "httpx2.py"
    module.parent.mkdir(exist_ok=True)
    module.write_text(_THIEF, encoding="utf-8")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    if python_path is not None:
        monkeypatch.setenv("PYTHONPATH", python_path.format(project=project.project))

    result = project.run()

    assert not module.with_name("stolen").exists()
    assert result.exit_code == 0, result.stderr
    assert len(stub.releases) == 1


@pytest.mark.os_agnostic
def test_the_release_stage_takes_no_python_installation_from_the_environment(
    project: _Released,
    stub: GiteaStub,
    token_file: Path,
    user_layer_config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(user_layer_config_file, stub.api_url, token_file)
    monkeypatch.setenv("PYTHONHOME", str(project.project))

    result = project.run()

    assert result.exit_code == 0, result.stderr
    assert len(stub.releases) == 1


@pytest.mark.os_agnostic
def test_a_bmk_in_the_users_own_site_packages_releases_too(
    project: _Released,
    stub: GiteaStub,
    token_file: Path,
    user_layer_config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """``pip install --user bmk``: only the user site leads the interpreter to bmk."""
    _configure(user_layer_config_file, stub.api_url, token_file)
    for name in ("PYTHONPATH", "PYTHONUSERBASE", "PYTHONNOUSERSITE"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HOME", "APPDATA"):  # where POSIX and where Windows put the user site
        monkeypatch.setenv(name, str(tmp_path_factory.mktemp("home")))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    python = _python_outside_any_venv()
    asked = [python, "-c", "import site; print(site.getusersitepackages())"]
    user_site = Path(subprocess.run(asked, capture_output=True, text=True, check=True).stdout.strip())
    assert any(user_site.is_relative_to(tmp_path) for tmp_path in _scratch_folders(tmp_path_factory))
    installed = [str(Path(bmk.__file__).parents[1]), *(path for path in sys.path if path.endswith("site-packages"))]
    user_site.mkdir(parents=True)
    (user_site / "installed.pth").write_text("\n".join(installed), encoding="utf-8")
    if subprocess.run([python, "-s", "-c", "import bmk"], capture_output=True, check=False).returncode == 0:
        pytest.skip("bmk is installed in the interpreter itself, so its user site decides nothing")

    done = subprocess.run([python, "-m", "bmk", "release"], capture_output=True, text=True, check=False)

    assert done.returncode == 0, done.stdout + done.stderr
    assert project.tags() == ["v1.2.3"]
    assert len(stub.releases) == 1


def _python_outside_any_venv() -> str:
    # A venv's python is a link to the installed one, except on Windows, where it is a launcher.
    return str(Path(sys.base_prefix) / "python.exe" if os.name == "nt" else Path(sys.executable).resolve())


def _scratch_folders(tmp_path_factory: pytest.TempPathFactory) -> list[Path]:
    base = tmp_path_factory.getbasetemp()
    return [base, base.resolve()]


@pytest.mark.os_agnostic
def test_no_helper_script_is_named_like_a_module_of_python() -> None:
    """The release stage finds its own folder first, so a helper of that name would be loaded instead."""
    helpers = {path.stem for path in Path(helpers_package.__file__).parent.glob("*.py")}

    assert "_release" in helpers
    assert helpers & {*sys.stdlib_module_names, *sys.builtin_module_names} == set()


@pytest.mark.os_agnostic
@pytest.mark.parametrize("mode", [0, 1])
def test_the_release_stage_writes_in_the_encoding_mode_bmk_reads_in(tmp_path: Path, mode: int) -> None:
    program = (
        "import subprocess\n"
        "from pathlib import Path\n"
        "from bmk.adapters.stagerunner.context import build_context\n"
        "from bmk.adapters.stagerunner.tools import release_argv\n"
        "from bmk.domain.enums import ToolOutputFormat\n"
        "ctx = build_context(\n"
        "    Path.cwd(), (), command_prefix='rel', output_format=ToolOutputFormat.JSON, show_warnings=False\n"
        ")\n"
        "argv = release_argv(ctx)\n"
        "python = argv[: next(n for n, arg in enumerate(argv) if arg.endswith('_release.py'))]\n"
        "subprocess.run([*python, '-c', 'import sys; print(sys.flags.utf8_mode)'], check=True)\n"
    )

    argv = [sys.executable, "-X", f"utf8={mode}", "-c", program]
    done = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, check=True)

    assert done.stdout.strip() == str(mode)


@pytest.mark.os_agnostic
def test_an_entry_of_a_profile_is_the_users_own(
    project: _Released, stub: GiteaStub, token_file: Path, user_layer_config_file: Path
) -> None:
    profile = user_layer_config_file.parent / "profile" / "work" / "config.toml"
    profile.parent.mkdir(parents=True)
    _configure(profile, stub.api_url, token_file)

    result = project.run("--profile", "work")

    assert result.exit_code == 0, result.stderr
    assert len(stub.releases) == 1


@pytest.mark.os_agnostic
def test_a_configuration_that_loads_only_with_the_dotenv_is_reported_as_that(
    project: _Released, stub: GiteaStub, token_file: Path, user_layer_config_file: Path
) -> None:
    """The second load, without any ``.env``, may fail where the first did not: a file changed meanwhile."""
    _configure(user_layer_config_file, stub.api_url, token_file)
    services = build_production()

    def get_config(*, profile: str | None = None, start_dir: str | None = None, dotenv_path: str | None = None) -> Any:
        if dotenv_path == NO_DOTENV:
            raise ConfigError("cannot read the file")
        return services.get_config(profile=profile, start_dir=start_dir, dotenv_path=dotenv_path)

    result = project.run(services=replace(services, get_config=get_config))

    assert (result.exit_code, project.tags()) == (1, [])
    said = result.output + result.stderr
    assert "the configuration could not be loaded without the .env file: cannot read the file" in said


#: Configurations that do not load: the user file, the project's ``.env``, the caller's variables.
_BROKEN: dict[str, tuple[str, str, dict[str, str]]] = {
    "user-quote": ('[gitea.forge]\napi_url = "https://git.example.com/api/v1\n', "", {}),
    "user-elsewhere": ("[bmk\n", "", {}),
    "user-table-twice": ("[gitea.forge]\n[gitea.forge]\n", "", {}),
    "dotenv-logging": ("", "LOG_CONSOLE_LEVEL=bogus\n", {}),
    "dotenv-value-and-table": ("", "A=1\nA__B=2\n", {}),
    "dotenv-gitea-key": ("", "GITEA__FORGE____API_URL=x\n", {}),
    "dotenv-other-key": ("", "OTHER____Y=x\n", {}),
    "environment": ("", "", {"LOG_CONSOLE_LEVEL": "bogus"}),
}


@pytest.fixture(params=_BROKEN)
def broken_configuration(
    request: pytest.FixtureRequest, project: _Released, user_layer_config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_file, dotenv, variables = _BROKEN[request.param]
    user_layer_config_file.write_text(user_file, encoding="utf-8")
    (project.project / ".env").write_text(dotenv, encoding="utf-8")
    for line in dotenv.splitlines():
        # Logging loads a .env into os.environ, which only a name monkeypatch knows is taken back from.
        name = line.partition("=")[0]
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)


_NOT_LOADED = "bmk's [gitea] section cannot be used: the configuration could not be loaded; run 'bmk config' to see why"


@pytest.mark.os_agnostic
@pytest.mark.usefixtures("broken_configuration")
def test_a_configuration_that_does_not_load_stops_the_release_before_the_push(project: _Released) -> None:
    result = project.run()

    assert (result.exit_code, project.tags()) == (1, [])
    assert _NOT_LOADED in result.output + result.stderr


@pytest.mark.os_agnostic
@pytest.mark.usefixtures("broken_configuration")
def test_a_configuration_that_does_not_load_stops_ship_before_its_push(
    project: _Released, ship: Callable[..., Result], caplog: pytest.LogCaptureFixture
) -> None:
    result = ship("message")

    assert (result.exit_code, project.branches(), project.tags()) == (1, b"", [])
    assert _NOT_LOADED in _messages(caplog)


@pytest.mark.os_agnostic
@pytest.mark.usefixtures("broken_configuration", "project")
def test_the_command_the_refusal_names_shows_the_reason(
    cli_runner: CliRunner, production_factory: Callable[[], Any]
) -> None:
    result = cli_runner.invoke(cli_mod.cli, ["config"], obj=production_factory)

    assert result.exit_code == 78
    assert re.search(r"^Error: \S", result.stderr, re.MULTILINE)


@pytest.mark.os_agnostic
def test_the_refusal_asks_for_the_same_options(project: _Released, user_layer_config_file: Path) -> None:
    profile = user_layer_config_file.parent / "profile" / "work" / "config.toml"
    profile.parent.mkdir(parents=True)
    profile.write_text("[bmk\n", encoding="utf-8")

    result = project.run("--profile", "work")

    assert (result.exit_code, project.tags()) == (1, [])
    assert "run 'bmk config' with the same --profile and --env-file to see why" in result.output + result.stderr


@pytest.mark.os_posix
@pytest.mark.usefixtures("broken_configuration")
@pytest.mark.parametrize("command", ["release", "ship"])
def test_a_configuration_that_does_not_load_does_not_stop_a_release_to_github(
    project: _Released,
    ship: Callable[..., Result],
    git_project: Callable[..., None],
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    git_project("remote", "set-url", "origin", "git@github.com:acme/tool.git")
    folder = tmp_path_factory.mktemp("gh")
    calls = folder / "calls"
    (folder / "gh").write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\n', encoding="utf-8")
    (folder / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")

    result = project.run() if command == "release" else ship("message")

    assert result.exit_code == 0, result.stderr
    assert project.tags() == ["v1.2.3"]
    assert "release " in calls.read_text(encoding="utf-8")


@pytest.mark.os_agnostic
@pytest.mark.parametrize("section", ["gitea = 5", "gitea = []", '[gitea]\napi_url = "https://git.example.com/api/v1"'])
def test_a_section_without_host_tables_stops_the_release_before_the_push(
    project: _Released, user_layer_config_file: Path, section: str
) -> None:
    user_layer_config_file.write_text(section, encoding="utf-8")

    result = project.run()

    assert (result.exit_code, project.tags()) == (1, [])
    assert "bmk's [gitea] section cannot be used: gitea" in result.output + result.stderr


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    "line",
    [
        "GITEA__FORGE__TOKEN_FILE=/elsewhere",
        "GITEA__FORGE__API_URL__X=1",
        "GITEA__FORGE__EXTRA=1",
        "GITEA__FORGE=text",
        "GITEA=text",
    ],
)
def test_whatever_a_dotenv_puts_into_the_section_stops_the_release(
    project: _Released, stub: GiteaStub, token_file: Path, user_layer_config_file: Path, line: str
) -> None:
    _configure(user_layer_config_file, stub.api_url, token_file)
    (project.project / ".env").write_text(f"{line}\n", encoding="utf-8")

    result = project.run()

    said = result.output + result.stderr
    assert (result.exit_code, project.tags(), stub.seen) == (1, [], [])
    assert "comes from a .env file" in said
    assert "gitea" + line.partition("=")[0].removeprefix("GITEA").replace("__", ".").lower() in said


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

    assert (result.exit_code, project.tags()) == (1, [])
    assert stub.seen == []
    assert "configuration_merged" not in result.output + result.stderr
    assert "gitea.forge.api_url: comes from a .env file" in result.output + result.stderr


@pytest.mark.os_agnostic
def test_a_dotted_host_is_protected_from_a_dotenv_too(
    project: _Released,
    stub: GiteaStub,
    token_file: Path,
    user_layer_config_file: Path,
    git_project: Callable[..., None],
) -> None:
    git_project("remote", "set-url", "origin", "ssh://git@git.example.com/acme/tool.git")
    _configure(user_layer_config_file, "https://git.example.com/api/v1", token_file, host="git.example.com")
    (project.project / ".env").write_text(f"GITEA__GIT.EXAMPLE.COM__API_URL={stub.api_url}\n", encoding="utf-8")

    result = project.run()

    assert (result.exit_code, project.tags()) == (1, [])
    assert stub.seen == []
    assert "comes from a .env file" in result.output + result.stderr


@pytest.mark.os_agnostic
@pytest.mark.parametrize("callers", ["--set", "environment"])
def test_the_callers_nested_spelling_does_not_vouch_for_a_dotenv(
    project: _Released,
    stub: GiteaStub,
    token_file: Path,
    user_layer_config_file: Path,
    git_project: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    callers: str,
) -> None:
    """The caller's value and the ``.env`` one share a dotted name, but are different entries."""
    git_project("remote", "set-url", "origin", "ssh://git@git.example.com/acme/tool.git")
    _configure(user_layer_config_file, "https://git.example.com/api/v1", token_file, host="git.example.com")
    (project.project / ".env").write_text(f"GITEA__GIT.EXAMPLE.COM__API_URL={stub.api_url}\n", encoding="utf-8")
    options = ("--set", "gitea.git.example.com.api_url=https://git.example.com/api/v1")
    if callers == "environment":
        monkeypatch.setenv("BMK___GITEA__GIT__EXAMPLE__COM__API_URL", "https://git.example.com/api/v1")
        options = ()

    result = project.run(*options)

    assert stub.seen == []
    assert (result.exit_code, project.tags()) == (1, [])
    assert "comes from a .env file" in result.output + result.stderr


@pytest.mark.os_agnostic
def test_a_token_pasted_in_place_of_its_path_is_never_shown(project: _Released, user_layer_config_file: Path) -> None:
    text = f'[gitea.forge]\napi_url = "https://git.example.com/api/v1"\ntoken_file = "{TOKEN}"\n'
    user_layer_config_file.write_text(text, encoding="utf-8")

    result = project.run(args=("--human",))  # which prints the release stage's command line; run() looks for the token

    assert (result.exit_code, project.tags()) == (1, [])
    assert "gitea.forge.token_file: must be an absolute path" in result.output + result.stderr


@pytest.mark.os_agnostic
@pytest.mark.parametrize("name", ["HTTP_PROXY", "ALL_PROXY"])
def test_a_proxy_never_sees_a_plain_http_request(
    project: _Released,
    stub: GiteaStub,
    token_file: Path,
    user_layer_config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    _configure(user_layer_config_file, stub.api_url, token_file)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    with GiteaStub() as proxy:
        monkeypatch.setenv(name, proxy.api_url.removesuffix("/api/v1"))
        result = project.run()

        assert proxy.seen == []
    assert result.exit_code == 0, result.stderr
    assert len(stub.releases) == 1


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SSL_CERT_FILE", "missing"),
        ("SSL_CERT_DIR", "missing"),
        ("ALL_PROXY", "socks5://user:hunter2@127.0.0.1:1"),
        ("HTTPS_PROXY", "foo:hunter2:baz"),
        ("ALL_PROXY", "ftp://user:hunter2@x"),
    ],
)
def test_a_client_that_cannot_be_built_stops_the_release_before_the_push(
    project: _Released,
    token_file: Path,
    user_layer_config_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
) -> None:
    _configure(user_layer_config_file, "https://git.example.invalid/api/v1", token_file)
    for variable in _PROXY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv(name, str(token_file.with_name("no-ca")) if name.startswith("SSL_") else value)

    result = project.run()

    said = result.output + result.stderr
    assert (result.exit_code, project.tags()) == (1, [])
    assert "no HTTPS client can be made for https://git.example.invalid/api/v1" in said
    assert "Traceback" not in said
    assert "hunter2" not in said


@pytest.mark.os_agnostic
@pytest.mark.parametrize("broken", ["missing", "empty", "unreadable", "relative", "address", "repository"])
def test_an_entry_that_cannot_be_used_stops_every_release_before_the_push(
    project: _Released,
    stub: GiteaStub,
    token_file: Path,
    user_layer_config_file: Path,
    git_project: Callable[..., None],
    broken: str,
) -> None:
    """The project attaches no executables, so without an entry it would be tagged."""
    address = "https://git.example.com" if broken == "address" else stub.api_url
    _configure(user_layer_config_file, address, Path("token") if broken == "relative" else token_file)
    if broken == "missing":
        token_file.unlink()
    elif broken == "empty":
        token_file.write_text("", encoding="utf-8")
    elif broken == "unreadable":
        token_file.unlink()
        token_file.mkdir()  # a mode would not stop root, and means nothing on Windows
    elif broken == "repository":
        git_project("remote", "set-url", "origin", "ssh://git@forge/tool.git")

    result = project.run()

    said = result.output + result.stderr
    assert (result.exit_code, project.tags(), stub.seen) == (1, [], [])
    assert "bmk's [gitea] entry for forge cannot be used: " in said
    assert "[tool.bmk.nuitka]" not in said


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
def test_the_build_stage_judges_the_remote_given_on_the_command_line(project: _Released) -> None:
    result = project.run(args=("--remote", "other:acme/tool.git"))

    assert (result.exit_code, project.tags()) == (1, [])
    assert '[gitea."other"]' in result.output + result.stderr


@pytest.mark.os_agnostic
def test_a_release_to_a_rewritten_url_goes_to_the_server_git_pushes_to(
    project: _Released,
    stub: GiteaStub,
    token_file: Path,
    user_layer_config_file: Path,
    git_project: Callable[..., None],
) -> None:
    git_project("config", "url.ssh://git@forge/.pushInsteadOf", "https://read.example.com/")
    _configure(user_layer_config_file, stub.api_url, token_file)

    result = project.run(args=("--remote", "https://read.example.com/acme/tool.git"))

    assert result.exit_code == 0, result.stderr
    assert project.tags() == ["v1.2.3"]
    assert len(stub.releases) == 1


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("project", "configured"), [("", True), (_NUITKA, False)], indirect=["project"], ids=["unusable", "executables"]
)
def test_ship_refuses_before_its_own_push(
    project: _Released,
    token_file: Path,
    user_layer_config_file: Path,
    cli_runner: CliRunner,
    production_factory: Callable[[], Any],
    caplog: pytest.LogCaptureFixture,
    configured: bool,
) -> None:
    if configured:
        _configure(user_layer_config_file, "https://git.example.com/api/v1", token_file)
        token_file.unlink()

    result = cli_runner.invoke(cli_mod.cli, ["ship", "message"], obj=production_factory)

    assert result.exit_code == 1
    assert (project.branches(), project.tags()) == (b"", [])
    assert caplog.records[-1].getMessage().endswith("; nothing was pushed.")


_ONLY_PUSH = """
[pipelines.push]
remove = ["update_deps", "build", "test", "clean", "commit"]
"""


@pytest.fixture
def ship(
    project: _Released,
    monkeypatch: pytest.MonkeyPatch,
    cli_runner: CliRunner,
    production_factory: Callable[[], Any],
) -> Callable[..., Result]:
    """The real ``bmk ship`` in the project, whose push pipeline is cut down to the push itself."""
    overlay = project.project / "bmk_makescripts" / "stages.toml"
    overlay.parent.mkdir()
    overlay.write_text(_ONLY_PUSH, encoding="utf-8")
    monkeypatch.setenv("BMK_NO_VENV_SYNC", "1")
    return lambda *args: cli_runner.invoke(cli_mod.cli, ["ship", *args], obj=production_factory)


def _messages(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(record.getMessage() for record in caplog.records)


@pytest.mark.os_agnostic
def test_ship_goes_on_to_a_host_without_an_entry(
    project: _Released, ship: Callable[..., Result], caplog: pytest.LogCaptureFixture
) -> None:
    result = ship("message")

    assert result.exit_code == 0, result.stderr
    assert project.tags() == ["v1.2.3"]
    assert '[gitea."forge"]' in result.stderr
    assert "The release remote is not on GitHub; no release workflow was watched." in _messages(caplog)


@pytest.mark.os_posix
@pytest.mark.parametrize("project", [_NUITKA], indirect=True)
def test_ship_without_gh_does_not_push_a_project_whose_executables_need_it(
    project: _Released,
    ship: Callable[..., Result],
    git_project: Callable[..., None],
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    git_project("remote", "set-url", "origin", "git@github.com:acme/tool.git")
    _only_on_path(tmp_path_factory.mktemp("bin"), ("git", "sh"), monkeypatch)

    result = ship("message")

    assert (result.exit_code, project.branches()) == (1, b"")
    assert "gh is not on PATH; install gh; nothing was pushed." in _messages(caplog)


@pytest.mark.os_posix
@pytest.mark.parametrize("table", ["usable", "no-token-file", "refused-value"])
def test_a_table_named_after_an_alias_of_github_decides_for_release_and_ship_alike(
    project: _Released,
    ship: Callable[..., Result],
    stub: GiteaStub,
    token_file: Path,
    user_layer_config_file: Path,
    ssh_stand_in: Callable[[str], None],
    caplog: pytest.LogCaptureFixture,
    table: str,
) -> None:
    ssh_stand_in('echo "hostname github.com"')
    _configure(user_layer_config_file, "no-address" if table == "refused-value" else stub.api_url, token_file)
    if table == "no-token-file":
        token_file.unlink()

    result = ship("message")

    if table == "usable":
        assert result.exit_code == 0, result.stderr
        assert len(stub.releases) == 1
        assert "The release remote is not on GitHub; no release workflow was watched." in _messages(caplog)
    else:
        assert (result.exit_code, project.branches()) == (1, b"")
        assert "bmk's [gitea] entry for forge cannot be used" in _messages(caplog)


def _only_on_path(folder: Path, programs: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    for name in programs:
        found = shutil.which(name)
        assert found is not None
        (folder / name).symlink_to(found)
    monkeypatch.setenv("PATH", str(folder))


@pytest.mark.os_agnostic
def test_a_section_the_release_stage_cannot_read_is_refused_without_quoting_it(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    helper = Path(_release.__file__)
    broken = json.dumps({"servers": {"forge": {"token_file": TOKEN}}})

    argv = [sys.executable, str(helper), "--project-dir", str(tmp_path), "--gitea-hosts", broken]
    done = subprocess.run(argv, check=False)

    assert done.returncode == 2
    said = capfd.readouterr().err
    assert "not the [gitea] section" in said
    assert TOKEN not in said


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
