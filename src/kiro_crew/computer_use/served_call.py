"""What a driver may ask of the call it serves, without knowing the caller.

``tools`` opens a :func:`serving` block around the driver call; a driver reads
:func:`current` on the same thread. It carries two questions no driver argument has a
place for, since every driver shares the verbs' signatures: may the call still act
(:func:`check`, right before each thing that reaches the app, because a driver reads and
waits first and a person can press Stop meanwhile), and how to record a borrowed window.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable, Final, Iterator

from kiro_crew.computer_use.types import ComputerUseError

#: How long a call waits for another one's lock.
TURN_WAIT_SECS: Final = 3.0
_ERR_TURN: Final = (
    "nothing was sent: another call is typing or clicking on this Mac. Wait a moment and "
    "try again"
)


@dataclass(frozen=True)
class ServedCall:
    #: Why the call may not act any more, or ``None``: the person pressed Stop, say. It can ask
    #: the app something, which takes as long as the app needs.
    refusal: "Callable[[], str | None]" = lambda: None
    #: The part of it that does not wait for the app: the request is over, or the person did
    #: something since *refusal* was asked that makes a point worthless. ``None``: all of it.
    over: "Callable[[], str | None] | None" = None
    #: The call can have waited for the person, who can have flipped the switch it presses.
    waits: bool = False
    #: Records that the target's window takes the keys while another app is in front.
    borrowed: "Callable[[], None]" = lambda: None


_CURRENT: "ContextVar[ServedCall]" = ContextVar("served_call", default=ServedCall())


def current() -> ServedCall:
    """The call being served, or one that may always act and records nothing."""
    return _CURRENT.get()


@contextmanager
def serving(call: ServedCall) -> "Iterator[None]":
    token = _CURRENT.set(call)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def check() -> None:
    """Raise the call's refusal when it may not act any more."""
    refusal = current().refusal()
    if refusal:
        raise ComputerUseError(refusal)


def why_over() -> "str | None":
    """The call's refusal without its slow part."""
    call = current()
    return (call.over or call.refusal)()


def check_over() -> None:
    """:func:`check` once more without its slow part, for a driver whose own last look at the
    screen comes after that one."""
    refusal = why_over()
    if refusal:
        raise ComputerUseError(refusal)


def ends_after(made: int) -> bool:
    """:func:`check` for a verb of several steps: once it *made* some it ends without an error,
    so that its answer tells how many."""
    if not made:
        check()
        return False
    return bool(current().refusal())


@contextmanager
def turn(lock: threading.Lock) -> "Iterator[None]":
    """Hold *lock* for the block. A call that waits too long raises with nothing sent."""
    if not lock.acquire(timeout=TURN_WAIT_SECS):
        raise ComputerUseError(_ERR_TURN)
    try:
        yield
    finally:
        lock.release()


__all__ = [
    "TURN_WAIT_SECS",
    "ServedCall",
    "check",
    "check_over",
    "current",
    "ends_after",
    "serving",
    "turn",
    "why_over",
]
