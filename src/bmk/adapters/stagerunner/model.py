"""Stage model: the data a pipeline stage is made of, and its execution context."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol

from bmk.domain.enums import VenvProvisioning

from .helpers._supply_chain import SupplyChainSettings
from .release_host.settings import GiteaHosts
from .windows.settings import WindowsConfig

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from bmk.domain.enums import ToolOutputFormat

    from .output import OutputSink


#: An absent configuration section, as the loader returns one.
_NO_SECTION: Mapping[str, object] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class StageContext:
    """Everything a stage action needs to run, resolved once per pipeline.

    ``env`` is the fully-built environment mapping (project dir, venv pinning,
    output format) passed to any subprocess a stage spawns, on top of the caller's own
    environment; ``env_unset`` names the caller's variables the child must NOT inherit
    (``VIRTUAL_ENV`` when the project has no venv). A child never starts from ``env`` alone:
    a mapping built without the caller's environment lacks ``SystemRoot`` on Windows, and the
    child then dies before it runs. ``venv_provisioning`` is what
    provisioning the project venv did before the pipeline started. ``windows`` is bmk's
    ``[windows]`` section, read by the CLI dispatcher for the Windows test gate and the Windows
    executable build. ``nuitka`` is bmk's raw ``[nuitka]`` section, validated only by the release
    stage that builds executables, so a bad section stops that stage and nothing else.
    ``gitea`` is bmk's ``[gitea]`` section: where the release stages make a release entry for a
    remote that is not on GitHub.
    """

    project_dir: Path
    args: tuple[str, ...]
    output_format: ToolOutputFormat
    python_cmd: str
    package_name: str
    env: Mapping[str, str]
    show_warnings: bool
    env_unset: frozenset[str] = frozenset()
    supply_chain: SupplyChainSettings = field(default_factory=SupplyChainSettings)
    venv_provisioning: VenvProvisioning = VenvProvisioning.NOT_ATTEMPTED
    windows: WindowsConfig = field(default_factory=WindowsConfig)
    nuitka: object = field(default_factory=lambda: _NO_SECTION)
    gitea: GiteaHosts = field(default_factory=GiteaHosts)


class StageAction(Protocol):
    """Callable that performs a stage's work and returns an exit code."""

    def __call__(self, ctx: StageContext, sink: OutputSink) -> int: ...


@dataclass(frozen=True, slots=True)
class Stage:
    """A single unit of pipeline work.

    ``order`` groups stages into sequential batches; stages sharing an ``order``
    run in parallel. ``interactive`` stages bypass output capture so prompts
    (e.g. a commit message) remain visible.
    """

    name: str
    order: int
    action: StageAction
    interactive: bool = False
