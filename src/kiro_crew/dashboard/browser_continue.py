"""The agent goes on by itself once the person is through with the browser.

A step waits for a person's takeover for ``budgets.HOLD_TIMEOUT_S`` and an ask for
``ASK_TIMEOUT_S``; past them the agent ends its turn. What comes later then starts one
turn in the chat, so nobody has to write "continue":

* :func:`owe`: the hold ran out. The turn starts once the browser is free
  again: they handed it back, or their card showed no sign of life for
  ``TAKEOVER_IDLE_S``. Words they gave as they handed back go to the chat as their own
  message, and that message is the turn;
* :func:`ask_again`: the person opened an ask, or a step's card, that ran out.

Neither where the turn took no grant of the chat's (``LiveSession.narrow``).

The turn is the gateway's (``dispatch_hidden_turn``): no user authority, and the chat's own
approval mode. It waits for the chat to be idle as a terminal command's does
(``gateway_wake.idle``). The person's own message, their Stop, a spent usage limit and a
closed chat end the wait (:func:`forget`; :func:`undo` where their Stop did not take), and so does a browser step of the agent, which
waits for them itself. It is kept in memory, so a restart starts nothing.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from kiro_crew.browser_harness.live_hub import get_live_hub

logger = logging.getLogger(__name__)

#: How often a held browser, and a chat that is busy with no running turn, is looked at.
_LOOK_SECONDS = 5.0
_POLL_SECONDS = 1.0
#: How long the window is kept for the first browser step of the turn that goes on.
_FIRST_STEP_SECONDS = 15 * 60.0

HANDED_BACK = (
    "[Browser handed back] The user no longer holds the browser. The step that waited for "
    "them did not run, or did not finish. Take a snapshot to see where the page is now, then go on with what you "
    "were doing. If nothing is left to do, say so in one sentence. This is no approval of "
    "anything."
)
ASK_AGAIN = (
    "[Browser ask opened again] The user is back and can answer your `{kind}` request that ran "
    "out. Take a snapshot and, if it is still needed, ask for it again with fresh refs, then go "
    "on. This is no answer and no approval yet."
)


@dataclass
class _Owed:
    """One turn that starts by itself. *words*: the hand-backs with words when the hold
    began, where a hand-back is waited for; ``None`` for an ask opened again."""

    prompt: str
    words: int | None
    task: asyncio.Task[None] | None = None


@dataclass
class Forgotten:
    """What :func:`forget` called off, for :func:`undo`."""

    settled: float
    owed: _Owed | None


def _all(state: Any) -> dict[str, _Owed]:
    owed = getattr(state, "_browser_continues", None)
    if not isinstance(owed, dict):
        owed = {}
        state._browser_continues = owed
    return owed


def _slot(state: Any, key: str) -> Any:
    return (getattr(state, "_slots", None) or {}).get(key)


def _start(state: Any, key: str, owed: _Owed) -> None:
    """One owed turn per chat, the newest."""
    waits = _all(state)
    before = waits.get(key)
    if before is not None and before.task is not None:
        before.task.cancel()
    task = asyncio.get_running_loop().create_task(_go_on(state, _slot(state, key), owed))
    owed.task, waits[key] = task, owed
    get_live_hub().resumes(key, float("inf"))  # its page stays for the turn that goes on

    def _over(_done: asyncio.Task[None]) -> None:
        if waits.get(key) is owed and owed.task is task:
            del waits[key]
            get_live_hub().resumes(key, 0)  # no turn came of it

    task.add_done_callback(_over)


def began(state: Any, key: str) -> None:
    """A step of *key*'s chat runs, which waits for the person itself. What it leaves open goes
    on by itself only where its turn may use the chat's own mode, as that turn would."""
    from kiro_crew.dashboard import background_tasks

    forget(state, key)
    slot, sess = _slot(state, key), get_live_hub().get(key)
    if sess is not None:
        card = getattr(getattr(slot, "_running_turn", None), "_card_origin", False) is True
        sess.narrow = card or background_tasks.running_wake_takes_no_grant(slot)


def owe(state: Any, key: str) -> bool:
    """The hold of a step of *key*'s chat ran out while the person has the browser. Once per
    hold: ``False`` when it was called off, or no chat of a person runs on *key*."""
    sess = get_live_hub().get(key)
    if sess is None or sess.narrow or _slot(state, key) is None:
        return False
    if sess.hold_settled != sess.parked_until:
        sess.hold_settled = sess.parked_until
        _start(state, key, _Owed(HANDED_BACK, sess.hold_words))
    return key in _all(state)


def _limited(slot: Any, asked: bool) -> bool:
    """Whether a spent usage limit keeps the turn from starting. One the person *asked* for
    waits as long as their own next message would."""
    from kiro_crew import usage_limit_pause
    from kiro_crew.dashboard import gateway_wake, limit_continue

    if not asked:
        return gateway_wake.limit_holds(slot)
    return usage_limit_pause.hold_in_force() or limit_continue.limit_hold_left(slot.messages) > 0


def ask_again(state: Any, key: str, kind: str) -> str:
    """The person wants to answer *kind*, which ran out. ``""``, or why no turn can start."""
    slot, sess = _slot(state, key), get_live_hub().get(key)
    if slot is None or (sess is not None and sess.narrow):
        return "stale"
    if _limited(slot, asked=True):
        return "usage_limit"
    _start(state, key, _Owed(ASK_AGAIN.format(kind=kind), None))
    return ""


def forget(state: Any, key: str) -> Forgotten | None:
    """The chat goes on another way, or not at all: nothing starts by itself, also not for
    a hold that has not run out yet."""
    sess = get_live_hub().get(key)
    owed = (getattr(state, "_browser_continues", None) or {}).pop(key, None)
    if owed is not None and owed.task is not None:
        owed.task.cancel()
        get_live_hub().resumes(key, 0)
    if sess is None:
        return None
    before, sess.hold_settled = sess.hold_settled, sess.parked_until
    return Forgotten(before, owed)


def undo(state: Any, key: str, forgotten: Forgotten | None) -> None:
    """Take back a :func:`forget` whose Stop never took effect."""
    sess = get_live_hub().get(key)
    if forgotten is None or sess is None or _slot(state, key) is None:
        return
    sess.hold_settled = forgotten.settled
    if forgotten.owed is not None:
        _start(state, key, forgotten.owed)


def discard(state: Any, key: str) -> None:
    """The conversation was reset: what it owed, and an ask it could open again, are gone."""
    forget(state, key)
    get_live_hub().ask_dropped(key)


async def _go_on(state: Any, slot: Any, owed: _Owed) -> None:
    """Start the owed turn once nobody holds the browser and the chat is idle."""
    from kiro_crew.dashboard import gateway_wake
    from kiro_crew.dashboard.mate_welcome import dispatch_hidden_turn

    hub, key = get_live_hub(), slot.key
    try:
        while True:
            # Asked on every pass: they can take the browser again while the chat is busy.
            while hub.get(key) is not None and not await hub.wait_for_release(key, _LOOK_SECONDS):
                pass
            async with slot._lock:
                sess = hub.get(key)
                if sess is None or state._slots.get(key) is not slot or slot.is_closing:
                    return
                if owed.words is not None and sess.chat_words != owed.words:
                    return  # what they said on the way is their own message
                if not slot.running and _limited(slot, asked=owed.words is None):
                    return
                if not hub.in_control(key) and gateway_wake.idle(state, slot):
                    _all(state).pop(key, None)  # the turn below is not this task's to end
                    hub.resumes(key, _FIRST_STEP_SECONDS)
                    dispatch_hidden_turn(state, slot, owed.prompt, human_seen=True)
                    break
            await asyncio.sleep(_POLL_SECONDS)
        if owed.words is None:
            await hub.ask_ran_out(key, None)
    except Exception:
        logger.warning("the browser's follow-up turn on %s was not started", key, exc_info=True)


__all__ = ["ASK_AGAIN", "HANDED_BACK", "ask_again", "began", "discard", "forget", "owe", "undo"]
