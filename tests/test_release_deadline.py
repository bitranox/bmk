"""The bound on a whole request: it ends one that hangs and never one that moves."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING

import pytest

from bmk.adapters.stagerunner.release_host.deadline import GivenUpError, Progress, WatchedFile, finish_in_time

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.os_agnostic


def test_the_result_and_the_error_of_the_request_reach_the_caller() -> None:
    def fail(_progress: Progress) -> str:
        raise KeyError("why")

    assert finish_in_time(lambda _progress: "answer", total=60.0) == "answer"
    with pytest.raises(KeyError, match="why"):
        finish_in_time(fail, total=60.0)


def test_a_request_that_hangs_is_given_up_and_told_so() -> None:
    release = threading.Event()
    seen: list[Progress] = []

    def hang(progress: Progress) -> None:
        seen.append(progress)
        release.wait()

    with pytest.raises(GivenUpError):
        finish_in_time(hang, total=0.2)
    release.set()

    assert seen[0].given_up is True


def test_a_request_that_was_given_up_does_not_keep_the_program_alive() -> None:
    program = (
        "import threading\n"
        "from bmk.adapters.stagerunner.release_host.deadline import GivenUpError, finish_in_time\n"
        "try:\n"
        "    finish_in_time(lambda progress: threading.Event().wait(), total=0.2)\n"
        "except GivenUpError:\n"
        "    print('given up')\n"
    )

    # The timeout only ends a program that hangs: subprocess.run then kills it and raises.
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, check=True, timeout=60)

    assert done.stdout.strip() == "given up"


def test_a_request_goes_on_far_past_its_time_while_it_moves(tmp_path: Path) -> None:
    file = tmp_path / "file"
    file.write_bytes(b"x")
    total = 1.0

    def send(progress: Progress) -> float:
        started = time.monotonic()
        with WatchedFile(file, progress) as stream:
            while (taken := time.monotonic() - started) < 2 * total:
                stream.read(1)
        return taken

    assert finish_in_time(send, total=total) >= 2 * total


def test_a_file_is_not_read_on_for_a_request_that_was_given_up(tmp_path: Path) -> None:
    file = tmp_path / "file"
    file.write_bytes(b"ab")
    progress = Progress()

    with WatchedFile(file, progress) as stream:
        assert stream.read(1) == b"a"
        progress.given_up = True
        with pytest.raises(GivenUpError):
            stream.read(1)
