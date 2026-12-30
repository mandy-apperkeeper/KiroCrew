"""The op route's side of chat windows (``browser_harness.windows``).

Every browser op of a chat runs on that chat's own window: its own daemon owner
and helper worker (:func:`window_call`), under its own lock, admitted under the
``browser.windows.max_open`` cap (:func:`enter`). Different chats' ops run at the
same time. A window closes when its chat ends (``browser_ops.close_chat_tabs``), when
another chat needs its place or memory is short (:func:`make_room`), and, where the owner
set ``browser.windows.idle_minutes``, after that long without an op (:func:`_close_idle`).
:func:`close_window` frees all of it: the stream, the tabs, the chat's browser
context under ``per_session``, the worker and the slot.

A chat sees and drives only its own window. The one widening is read-only: a
chat's ``tabs list`` also names the tabs of the sub-agents that report to it
(:func:`reporting_tabs`), each of which browses in a window of its own.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from kiro_crew.browser_harness import windows
from kiro_crew.browser_harness.budgets import LOCK_WAIT_S, OP_TIMEOUT_S
from kiro_crew.browser_harness.live_hub import get_live_hub
from kiro_crew.browser_harness.supervisor import BrowserRestarted

logger = logging.getLogger(__name__)


def window_call(
    supervisor: Any,
    key: str,
    hub: Any = None,
    *,
    gate: Callable[[], Awaitable[None]] | None = None,
    tag: str = "",
) -> Any:
    """The helper call of *key*'s window: its own owner and worker, and its own tab opens.

    *tag* is the caller a tab this call opens is for (``CdpRelay.open_tag``).

    With *gate* (``browser_ops.caller_checked_call``: the caller's ceiling), every
    helper first awaits it, and is pinned to the relay the window's bind recorded
    (``LiveHub.bound_relay``), so a daemon restart between the bind and a later step
    refuses the op (``BrowserRestarted``) instead of driving the new browser's
    default context. ``new_tab`` opens the tab through the relay, in the window's
    context and a new window (``windows.open_tab``), never through the daemon. A
    supervisor with no ``owner_call`` (a single-worker double) runs every helper on
    its one worker.
    """

    async def _raw(helper: str, **kwargs: Any) -> Any:
        if gate is not None:
            await gate()
            relay = hub.bound_relay(key) if hub is not None else None
            if relay is not None:
                kwargs["relay"] = relay
        owner_call = getattr(supervisor, "owner_call", None)
        if callable(owner_call) and key:
            return await owner_call(windows.owner_for(key))(helper, **kwargs)
        return await supervisor.call(helper, **kwargs)

    async def _call(helper: str, **kwargs: Any) -> Any:
        if helper != "new_tab":
            return await _raw(helper, **kwargs)
        # The relay the op's gate judged (``browser_op_pin``) and the one the window's
        # bind recorded: the tab opens only on the browser both still name, and every
        # helper of the open carries that pin.
        judged = kwargs.get("relay")
        bound = hub.bound_relay(key) if hub is not None else None
        live = getattr(supervisor, "relay", None)
        if any(pin is not None and pin is not live for pin in (judged, bound)):
            # The browser restarted since the check or the bind: both are stale.
            raise BrowserRestarted("the browser restarted during the op; its context is gone")
        relay = judged or bound or live

        async def _pinned(name: str, **kw: Any) -> Any:
            if judged is not None:
                kw.setdefault("relay", judged)
            return await _raw(name, **kw)

        context = hub.context_of(key) if hub is not None else ""
        url = str(kwargs.get("url") or "about:blank")
        own = hub.tab_claimer(key) if hub is not None else None
        return await windows.open_tab(_pinned, relay, context, url, tag, own)

    return _call


#: The window-key prefixes of a sub-agent run and a cron run (``live_session_key``).
_RUN_PREFIXES = ("subagent_", "cron_")


def _busy(text: str) -> dict[str, Any]:
    return {"ok": False, "code": "browser_busy", "error": text}


async def enter(key: str, supervisor: Any, state: Any = None) -> dict[str, Any] | None:
    """Admit *key*'s window and take its lock; the ``browser_busy`` answer if not.

    One deadline from arrival, :data:`LOCK_WAIT_S`, covers both waits: for a free
    window under the cap (:func:`make_room` closes one that nobody uses), then for this chat's own earlier op. The windows of
    sub-agent and cron runs that have ended are closed first (:func:`reap_ended`),
    so a finished run never holds a slot. A window a close took away while this op
    waited for its lock is admitted again before the op runs. :func:`leave` lets go.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LOCK_WAIT_S
    max_open, idle_s = await asyncio.to_thread(windows.limits)

    def live() -> Any:
        # Read on every pass: a wait may outlast the browser it began on.
        return getattr(supervisor, "relay", None)

    def wanted() -> bool:
        now = live()
        return not windows.is_open(key, now) and len(windows.open_keys(now)) >= max_open

    async def room() -> bool:
        return await make_room(live(), keep=key, deadline=deadline, wanted=wanted)

    await reap_ended(state, live(), keep=key)
    if not windows.is_open(key, live()):
        await _relieve(live(), keep=key, deadline=deadline)
    full = await windows.admit(key, live(), deadline, max_open, current=live, make_room=room)
    if full is not None:
        return _busy(windows.FULL_TEXT.format(n=full))
    lock = windows.window_lock(key)
    try:
        # A 1 ms floor: ``wait_for(timeout=0)`` cancels the acquire before it runs.
        await asyncio.wait_for(lock.acquire(), timeout=max(0.001, deadline - loop.time()))
    except asyncio.TimeoutError:
        return _busy(windows.BUSY_TEXT)
    if not windows.is_open(key, live()):
        try:
            full = await windows.admit(
                key, live(), deadline, max_open, current=live, make_room=room
            )
        except BaseException:
            # A cancel while waiting for a slot: no ``leave`` follows, so let go here.
            lock.release()
            raise
        if full is not None:
            lock.release()
            return _busy(windows.FULL_TEXT.format(n=full))
    # Recorded only once the lock is held, so each entry has the ``leave`` that pops it.
    _IDLE_S[key] = idle_s
    return None


#: The idle timeout ``enter`` last read for each window, so ``leave`` reads no config.
_IDLE_S: dict[str, float] = {}


def leave(key: str, relay: Any = None) -> None:
    """Release *key*'s window lock and restart its timer: the owner's idle time, or the
    look at the memory.

    *relay* is the browser the op ran on: a window admitted before the browser was up
    is recorded on it, so it counts, and is closed, like any other.
    """
    # Touched before the lock goes, so a close queued behind this op sees it ran.
    windows.touch(key, relay)
    windows.clear_media_holds(key)  # an op: the idle periods count again from here
    get_live_hub().resumes(key, 0)  # the turn that goes on is in its window: ops count from here
    windows.window_lock(key).release()
    idle_s = _IDLE_S.pop(key, 0.0)
    if idle_s:
        windows.arm_idle(key, idle_s, _close_idle)
    else:
        windows.arm_idle(key, MEMORY_LOOK_S, _close_if_short)


def _held_by(key: str, live: frozenset[str]) -> bool:
    """Whether *key* is one of the *live* window keys, or a session under one of them.

    A cron run browses as ``cron:<job>`` or as ``cron:<job>:<run>`` and
    ``cron:<job>:<agent>``; each folds to the job's key plus ``_``.
    """
    return any(key == k or key.startswith(k + "_") for k in live)


def _ended_run(state: Any, key: str, running_cron: frozenset[str]) -> bool:
    """Whether *key* names a sub-agent or cron run that has ended.

    It has ended only when no run in flight browses on *key*: a sub-agent run is
    matched by the session it runs on (a continuation runs on the conversation of
    the run it continues), a cron run by its job. A key the fold shortened cannot be
    matched to its run, so it is never taken as ended; :func:`make_room` closes it. A
    person's chat is never one: it closes its window when the chat ends.
    """
    from kiro_crew.dashboard.state import _SLOT_KEY_KEEP_CHARS

    if len(key) > _SLOT_KEY_KEEP_CHARS:
        return False
    if key.startswith(_RUN_PREFIXES[0]):
        live = _running_subagent_keys(state)
        return live is not None and not _held_by(key, live)
    if key.startswith(_RUN_PREFIXES[1]):
        return not _held_by(key, running_cron)
    return False


def _run_session(info: Any, run_id: str) -> str:
    """The session a sub-agent run browses on: a continuation runs on the one it continues."""
    return str(getattr(info, "conversation_key", "") or "") or f"subagent:{run_id}"


def _running_subagent_keys(state: Any) -> frozenset[str] | None:
    """The window keys of the sub-agent runs in flight; ``None`` when none can be read.

    ``SubagentManager.running`` is a property holding a list.
    """
    from kiro_crew.dashboard.handlers.browser_ops import live_session_key

    subagents = getattr(state, "subagents", None)
    if subagents is None:
        return None
    running = getattr(subagents, "running", None)
    if not isinstance(running, (list, tuple)):
        return None
    return frozenset(live_session_key(_run_session(info, str(info.id))) for info in running)


def _running_cron_keys() -> frozenset[str]:
    """The window keys of the cron jobs with a run in flight now (their markers). Blocking."""
    from kiro_crew import cron_inflight
    from kiro_crew.config.paths import config_dir
    from kiro_crew.dashboard.handlers.browser_ops import live_session_key

    return frozenset(
        live_session_key(f"cron:{job}") for job in cron_inflight.running_since_by_job(config_dir())
    )


async def reap_ended(state: Any, relay: Any, *, keep: str = "") -> list[str]:
    """Close the open windows of sub-agent and cron runs that ended; the keys closed.

    A window in use (its lock held or awaited, read again just before each close) is
    left to its op, so the caller never waits on another chat; *keep* is the caller's
    own. Each one is judged again once its lock is held (:func:`_still_ended`): a run of
    the same job can start on the key while the reaper waits, and its window is kept.
    """
    used = {
        k: windows.uses(k)
        for k in windows.open_keys(relay)
        if k != keep and k.startswith(_RUN_PREFIXES) and not windows.busy(k)
    }
    if not used:
        return []
    cron: frozenset[str] = frozenset()
    if any(k.startswith(_RUN_PREFIXES[1]) for k in used):
        cron = await asyncio.to_thread(_running_cron_keys)
    closed: list[str] = []
    for key, seen in used.items():
        # Read again with no await before the acquire below: a window an op took while
        # the reaper closed another is skipped at once, so the caller never waits on it.
        if not _ended_run(state, key, cron) or windows.busy(key):
            continue
        try:
            async with windows.window_lock(key):
                if not await _still_ended(state, key, relay, seen):
                    continue
                await close_window(key)
        except Exception:  # noqa: BLE001 - another chat's op is waiting; its slot is freed
            logger.warning(
                "browser: closing the window of the ended run %s failed", key, exc_info=True
            )
        closed.append(key)
        logger.info("browser: closed the window of the ended run %s", key)
    return closed


async def _still_ended(state: Any, key: str, relay: Any, seen: int | None) -> bool:
    """Under *key*'s lock: its window is open, unused since *seen*, and its run ended.

    The run is read again here, not from the reaper's earlier snapshot.
    """
    if not windows.is_open(key, relay) or windows.uses(key) != seen:
        return False
    cron: frozenset[str] = frozenset()
    if key.startswith(_RUN_PREFIXES[1]):
        cron = await asyncio.to_thread(_running_cron_keys)
    return _ended_run(state, key, cron)


def _asking(hub: Any, key: str) -> bool:
    """Whether *key*'s chat has a quick ask, or a step's card, that waits for the person."""
    sess = hub.get(key)
    ask = getattr(sess, "ask", None)
    return (ask is not None and not getattr(ask, "outcome", None)) or bool(
        getattr(sess, "cards", None)
    )


#: How many idle periods media still playing may hold a window open, in a row. A page
#: that plays on with nobody there (a looping clip) cannot hold a slot for good.
MEDIA_HOLD_MAX = 8


async def _ask_tabs(
    hub: Any, key: str, relay: Any, ask: Callable[[str], Awaitable[Any]], wait_s: float
) -> dict[str, Any]:
    """What each tab of *key* that the agent owns answers to *ask*, all asked at once. An
    exception stands for a tab that gave no answer in *wait_s*."""
    owned = set(relay.agent_targets()) if relay is not None else set()
    targets = [t for t in hub.targets_of(key) if t in owned]
    answers = await asyncio.gather(
        *(asyncio.wait_for(ask(t), wait_s) for t in targets), return_exceptions=True
    )
    return dict(zip(targets, answers))


async def _playing(
    key: str, wait_s: float = OP_TIMEOUT_S, *, relay: Any = None, unsure: bool = False
) -> bool:
    """Whether any of *key*'s tabs plays media a person can hear (``media_playing``).

    Each tab the chat owns is asked on the relay's own session, so the chat's current
    tab stays where it is. A tab that does not answer, or cannot tell, counts as
    *unsure* says.
    """
    from kiro_crew.dashboard.handlers import browser_live

    relay = relay if relay is not None else browser_live._current_relay()
    ask = getattr(relay, "media_playing", None)
    if not callable(ask):
        return False
    answers = await _ask_tabs(get_live_hub(), key, relay, ask, wait_s)
    return any(a is True or (a is not False and unsure) for a in answers.values())


async def _close_idle(key: str) -> None:
    """The idle timer fired: close the window, unless it is in use now."""
    hub = get_live_hub()
    _max_open, idle_s = await asyncio.to_thread(windows.limits)
    if not idle_s:  # the owner took the setting back
        windows.arm_idle(key, MEMORY_LOOK_S, _close_if_short)
        return
    if (
        windows.busy(key)
        or hub.in_control(key)
        or _asking(hub, key)
        or windows.idle_for(key) < idle_s - 1.0
    ):
        windows.arm_idle(key, idle_s, _close_idle)
        return
    try:
        async with windows.window_lock(key):
            held = windows.media_holds(key) < MEDIA_HOLD_MAX and await _playing(key)
            if held:
                windows.count_media_hold(key)
            closed = not held and await close_window(key, unless_in_control=True)
    except Exception:  # noqa: BLE001 - a timer task: nobody awaits it, so log it here
        logger.warning("browser: closing the idle window of %s failed", key, exc_info=True)
        return
    if not closed:
        windows.arm_idle(key, idle_s, _close_idle)
        return
    logger.info("browser: closed the idle window of %s", key)


#: How long a window counts as at work after its last op, while its chat's turn goes on or
#: nobody can tell (a run's window, an app's). Also how long one must be unused before
#: short memory closes it.
ACTIVE_S = 15 * 60.0
#: How long a view keeps its window from :func:`make_room` after the last sign that somebody
#: has it on a screen.
KEEP_S = 2 * 3600.0
#: How often a window looks whether memory is short.
MEMORY_LOOK_S = 60.0
#: How long :func:`make_room` waits for one tab's answer: an op waits for it.
_TAB_ANSWER_S = 2.0
#: When :func:`_relieve` last looked: one window at a time, so the memory can recover.
_RELIEVED_AT: list[float] = []


def _in_use(hub: Any, key: str) -> bool:
    """Whether somebody is at *key*'s window now: the person, or its chat's turn."""
    if hub.in_control(key) or _asking(hub, key) or hub.resuming(key):
        return True
    sess, idle = hub.get(key), windows.idle_for(key)
    if sess is not None and sess.stream is not None and sess.visible:
        # Somebody watches it, during the turn or in a view opened again after it.
        if min(idle, hub.seen_for(key)) < KEEP_S:
            return True
    if sess is not None and sess.turn_id and sess.turn_over:
        return False
    return idle < ACTIVE_S


def _tabs(hub: Any, key: str, relay: Any) -> set[str]:
    """Every tab a close of *key*'s window takes, a popup nobody listed yet included."""
    from kiro_crew.dashboard.handlers import browser_ops

    browser_ops.claim_popups(hub, key, relay)
    return set(hub.targets_of(key))


async def _unsent(key: str, relay: Any, wait_s: float) -> bool:
    """Whether a page of *key*'s holds text that was typed there and not sent
    (``CdpRelay.holds_typed_text``). A tab that gives no answer counts once something was
    typed in it."""
    ask = getattr(relay, "holds_typed_text", None)
    if not callable(ask):
        return False
    hub = get_live_hub()
    sess = hub.get(key)
    typed: dict[str, float] = dict(sess.typed_ms) if sess is not None else {}
    answers = await _ask_tabs(hub, key, relay, lambda t: ask(t, typed.get(t, 0.0)), wait_s)
    return any(a is True or (a is not False and t in typed) for t, a in answers.items())


def _left(deadline: float | None) -> float:
    """How long a tab's answer is waited for before the loop time *deadline*."""
    if deadline is None:
        return _TAB_ANSWER_S
    return min(_TAB_ANSWER_S, deadline - asyncio.get_running_loop().time())


#: The name of the lock one :func:`make_room` holds, which no chat's key is.
_ROOM = "\0room"


async def make_room(
    relay: Any,
    *,
    keep: str = "",
    unused_s: float = 0.0,
    deadline: float | None = None,
    wanted: Callable[[], bool] = lambda: True,
) -> bool:
    """Close the window nobody used for the longest time; ``False`` when none can go.

    Never one that is in use (:func:`_in_use`), one with text that was not sent
    (:func:`_unsent`), one that plays something, *keep*, or one used in the last
    *unused_s*. All of it is judged again under its lock and the takeover fence, and so is
    whether the place is still *wanted*. One call at a time, and past the loop time
    *deadline* nothing closes.
    """
    hub, lock = get_live_hub(), windows.window_lock(_ROOM)
    if lock.locked():
        return False  # the place that call makes may do for this one too
    async with lock:
        for key in sorted(windows.open_keys(relay), key=windows.idle_for, reverse=True):
            if not wanted():
                return True
            idle, seen = windows.idle_for(key), windows.uses(key)
            if key == keep or idle < unused_s or windows.busy(key) or _in_use(hub, key):
                continue
            tabs, unsure = _tabs(hub, key, relay), idle < ACTIVE_S
            if await _playing(key, _left(deadline), relay=relay, unsure=unsure):
                continue
            if await _unsent(key, relay, _left(deadline)) or windows.busy(key):
                continue
            if _left(deadline) <= 0:
                return False

            async def needed(key: str = key, tabs: set[str] = tabs, unsure: bool = unsure) -> bool:
                # The awaits first: what follows them is judged with nothing in between.
                wait_s = _left(deadline)
                return (
                    wait_s <= 0
                    or await _unsent(key, relay, wait_s)
                    or await _playing(key, _left(deadline), relay=relay, unsure=unsure)
                    or _left(deadline) <= 0
                    or windows.window_lock(key).users > 1  # an op of its chat waits for it
                    or not wanted()
                    or _in_use(hub, key)
                    or _tabs(hub, key, relay) != tabs
                )

            try:
                async with windows.window_lock(key):
                    if not windows.is_open(key, relay) or windows.uses(key) != seen:
                        continue
                    if not await close_window(key, unless=needed):
                        continue
            except Exception:  # noqa: BLE001 - another chat's op is waiting; the slot is freed
                logger.warning(
                    "browser: closing the unused window of %s failed", key, exc_info=True
                )
            logger.info("browser: closed the window of %s, unused for %.0f s", key, idle)
            return True
    return False


def _memory_short() -> bool:
    """BLOCKING. Whether the computer is short of memory: the macOS kernel's own word, or
    elsewhere the figure every other part of Kiro Crew calls critical."""
    from kiro_crew import resource_status

    level = resource_status.read_memory_pressure_level()
    if level is not None:
        return resource_status.pressure_level_held(level)
    return resource_status.probe().posture == resource_status.POSTURE_CRITICAL


async def _relieve(relay: Any, *, keep: str = "", deadline: float | None = None) -> None:
    """While memory is short, close one window that was not used for :data:`ACTIVE_S`. Asked
    once per :data:`MEMORY_LOOK_S`, whoever asks."""
    now = time.monotonic()
    if _RELIEVED_AT and now - _RELIEVED_AT[0] < MEMORY_LOOK_S:
        return
    if all(k == keep or windows.idle_for(k) < ACTIVE_S for k in windows.open_keys(relay)):
        return
    _RELIEVED_AT[:] = [now]  # before the wait: two looks at once would close two
    try:
        if await asyncio.to_thread(_memory_short):
            await make_room(relay, keep=keep, unused_s=ACTIVE_S, deadline=deadline)
    except Exception:  # noqa: BLE001 - an unreadable figure closes nothing
        logger.debug("browser: the memory could not be read", exc_info=True)


async def _close_if_short(key: str) -> None:
    """The look at the memory of *key*'s window; it goes on for as long as that is open, or
    until the owner sets an idle time, which counts from the window's last op."""
    _max_open, idle_s = await asyncio.to_thread(windows.limits)
    if idle_s:
        windows.arm_idle(key, idle_s - windows.idle_for(key), _close_idle)
        return
    relay = windows.relay_of(key)
    if not windows.is_open(key, relay):
        return  # its browser is gone; the next op looks again
    await _relieve(relay)
    windows.arm_idle(key, MEMORY_LOOK_S, _close_if_short)


def running_supervisor() -> Any:
    """The gateway's supervisor when its browser is up, else ``None``. Starts nothing."""
    from kiro_crew.config.paths import config_dir
    from kiro_crew.dashboard.handlers import browser_live

    if browser_live._current_relay() is None:
        return None
    sup = importlib.import_module("kiro_crew.browser_harness.supervisor")
    return sup.get_supervisor(config_dir())


async def close_window(
    key: str,
    *,
    unless_in_control: bool = False,
    unless: Callable[[], Awaitable[bool]] | None = None,
) -> bool:
    """Close *key*'s window: stream, tabs, context, worker and slot. Under its lock.

    It holds the takeover fence (``LiveHub.op_fence``) throughout, so a person's
    claim either lands first or is refused once this is done (``window_closing``).
    With *unless_in_control*, a window the person holds is kept: ``False``. So is one
    *unless* says yes for, asked with the fence held.
    Best effort beside a close that already committed; the slot is freed whatever
    fails, so a broken window never holds the cap.
    """
    hub = get_live_hub()
    async with hub.op_fence(key):
        if (unless_in_control and hub.in_control(key)) or (unless is not None and await unless()):
            return False
        hub.window_closing(key)
        await _close_fenced(hub, key)
    return True


async def _close_fenced(hub: Any, key: str) -> None:
    from kiro_crew.dashboard.handlers import browser_live, browser_ops

    try:
        try:
            await hub.stop_stream(key)
            relay = browser_live._current_relay()
            if relay is not None:
                browser_ops.claim_popups(hub, key, relay)
                try:
                    await relay.close_agent_targets(hub.targets_of(key))
                finally:
                    await relay.dispose_session_context(key)
        finally:
            # The worker stops even when the browser side failed: once the slot goes,
            # nothing comes back to it.
            supervisor = running_supervisor()
            release = getattr(supervisor, "release_owner", None)
            if callable(release):
                await release(windows.owner_for(key))
    finally:
        windows.closed(key)


async def reporting_tabs(
    state: Any, hub: Any, session_key: str, relay: Any
) -> list[dict[str, Any]]:
    """The open tabs of the sub-agents running for *session_key*: ``tabs list`` shows them.

    Read from the browser itself (``Target.getTargets``), not through the sub-agent's
    worker, and only tabs the relay's ledger holds as agent tabs. The caller's gate
    judges each URL before it is shown. Nothing here can switch to or act on one.
    """
    from kiro_crew.dashboard.handlers.browser_ops import live_session_key

    subagents = getattr(state, "subagents", None)
    running = getattr(subagents, "running_agents_for", None)
    if relay is None or not callable(running):
        return []
    children = [str(a.get("id") or "") for a in (running(session_key) or [])]
    lookup = getattr(subagents, "get", None)
    owned = set(relay.agent_targets())
    wanted: dict[str, str] = {}
    for child in filter(None, children):
        info = lookup(child) if callable(lookup) else None
        for target in hub.targets_of(live_session_key(_run_session(info, child))):
            if target in owned:
                wanted[target] = child
    if not wanted:
        return []
    try:
        got = await relay.send("Target.getTargets", {})
    except Exception:  # noqa: BLE001 - the list is a courtesy beside the chat's own tabs
        return []
    return [
        {
            "target_id": info.get("targetId"),
            "url": info.get("url"),
            "title": info.get("title"),
            "from": f"subagent:{wanted[info['targetId']]}",
        }
        for info in got.get("targetInfos") or []
        if isinstance(info, dict) and info.get("targetId") in wanted
    ]


__all__ = [
    "close_window",
    "enter",
    "leave",
    "make_room",
    "reporting_tabs",
    "running_supervisor",
    "window_call",
]
