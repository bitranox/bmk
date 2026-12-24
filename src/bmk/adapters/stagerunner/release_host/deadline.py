"""A bound on a whole request, which a library that limits only each step of it does not give.

A server that sends one byte every few seconds keeps every single read inside its limit and holds
the caller for ever. The request therefore runs in a thread of its own, and the caller stops
waiting when it is over time. An upload has no such bound while it moves: each piece read from the
file starts the time again, so neither the size of the file nor the speed of the line counts.

Contents:
    * :class:`Progress` - when a request last moved on, and whether anybody still waits for it.
    * :class:`WatchedFile` - a file whose every read is progress.
    * :func:`finish_in_time` - run a request, or give it up.
"""

from __future__ import annotations

import io
import queue
import threading
import time
from typing import TYPE_CHECKING, NoReturn, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["GivenUpError", "Progress", "WatchedFile", "finish_in_time"]

_Result = TypeVar("_Result")


class GivenUpError(Exception):
    """The request took too long and nobody waits for it any more."""


class Progress:
    """When a request last moved on, shared between the thread that sends it and the one that waits.

    Attributes:
        at: The clock (:func:`time.monotonic`) at the start or the last move.
        given_up: Nobody waits any more.
    """

    def __init__(self) -> None:
        self.at = time.monotonic()
        self.given_up = False

    def stop_if_given_up(self) -> None:
        """End the sending thread at its next step once nobody waits for it.

        Raises:
            GivenUpError: The request was given up.
        """
        if self.given_up:
            raise GivenUpError

    def move(self) -> None:
        """Start the time again.

        Raises:
            GivenUpError: The request was given up.
        """
        self.stop_if_given_up()
        self.at = time.monotonic()


class WatchedFile(io.FileIO):
    """A file opened for reading in binary, whose every read is progress of the request."""

    def __init__(self, path: Path, progress: Progress) -> None:
        super().__init__(path)
        self._progress = progress

    def read(self, size: int | None = -1, /) -> bytes:
        """Read up to ``size`` bytes and start the time again.

        Raises:
            GivenUpError: The request was given up.
        """
        self._progress.move()
        return super().read(size) or b""


def finish_in_time(send: Callable[[Progress], _Result], *, total: float) -> _Result:
    """Run ``send`` in a thread and return what it returns, or raise what it raises.

    Args:
        send: The request; it moves the given :class:`Progress` on.
        total: The seconds ``send`` may take from its start, and again from each move.

    Raises:
        GivenUpError: The time is over. The thread goes on until its next step, and as a daemon it
            does not hold the end of the process.

    Example:
        >>> finish_in_time(lambda progress: "answer", total=60.0)
        'answer'
    """
    # Only a thread also bounds looking up a server's name, which has no timeout of its own.
    progress = Progress()
    outcome: queue.SimpleQueue[Callable[[], _Result]] = queue.SimpleQueue()

    def run() -> None:
        try:
            result = send(progress)
        except BaseException as exc:  # raised again in the waiting thread
            outcome.put(_raising(exc))
        else:
            outcome.put(lambda: result)

    threading.Thread(target=run, daemon=True, name="release-request").start()
    while (left := progress.at + total - time.monotonic()) > 0:
        try:
            answer = outcome.get(timeout=left)
        except queue.Empty:
            continue  # it may have moved on meanwhile
        return answer()
    progress.given_up = True
    raise GivenUpError


def _raising(error: BaseException) -> Callable[[], NoReturn]:
    def answer() -> NoReturn:
        raise error

    return answer
