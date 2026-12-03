"""The Windows agent's two kinds of request: a test run and an executable build."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from bmk.adapters.stagerunner.windows.gate import AgentRequest, AgentResult, AgentStage, BuildAgentRequest

_COMMON = {"run_id": "r1", "share_unc": r"\\files\projects", "drive": "W:", "user": "builder"}


def _build(**overrides: object) -> BuildAgentRequest:
    fields: dict[str, object] = {
        **_COMMON,
        "source_rel": r"proj\.git\bmk\nuitka\work-r1\src",
        "out_rel": r"proj\.git\bmk\nuitka\work-r1\out",
        "name": "mytool",
        "entry_point": "mytool.cli:main",
        "python": "3.15",
        "nuitka_requirement": "nuitka>=4.4.1",
    }
    fields.update(overrides)
    return BuildAgentRequest.model_validate(fields)


@pytest.mark.os_agnostic
def test_a_test_request_names_its_mode() -> None:
    request = AgentRequest.model_validate(
        {
            **_COMMON,
            "project_rel": "proj",
            "venv_name": "proj-0123456789",
            "sync_args": ("sync",),
            "pytest_args": ("-q",),
        }
    )

    assert json.loads(request.model_dump_json())["mode"] == "test"


@pytest.mark.os_agnostic
def test_a_build_request_names_its_mode_and_carries_the_build() -> None:
    dumped = json.loads(_build(nuitka_args=("--lto=no",)).model_dump_json())

    assert dumped["mode"] == "build"
    assert dumped["nuitka_args"] == ["--lto=no"]
    assert dumped["source_rel"].endswith(r"work-r1\src")


@pytest.mark.os_agnostic
def test_a_build_request_refuses_an_unknown_field() -> None:
    with pytest.raises(ValidationError, match="pytest_args"):
        _build(pytest_args=("-q",))


@pytest.mark.os_agnostic
@pytest.mark.parametrize("stage", ["python", "build", "smoke", "copy"])
def test_the_build_stages_parse_from_the_agent(stage: str) -> None:
    assert AgentResult.model_validate({"stage": stage, "rc": 0}).stage is AgentStage(stage)
