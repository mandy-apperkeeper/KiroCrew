"""A chat's browser window stays as long as its chat; one that nobody uses makes room.

``browser_windows.make_room``: past the window cap, and while memory is short, the window
unused for the longest time goes, and never one that is in use, watched, playing, or holds
text that was typed and not sent.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from kiro_crew.browser_harness import live_hub as hub_mod
from kiro_crew.browser_harness import windows
from kiro_crew.dashboard.handlers import browser_live, browser_windows
from kiro_crew.testing.wait import async_wait_until

pytestmark = pytest.mark.asyncio
_LIMITS = windows.limits


class _Relay:
    closed = False

    def __init__(self) -> None:
        self.tabs = ["a", "b", "c", "d"]
        self.playing: dict[str, bool | None] = {}
        #: tab -> what the page answers of unsent text; an exception is no answer.
        self.text: dict[str, Any] = {}

    def agent_targets(self) -> list[str]:
        return self.tabs

    def opener_of(self, target: str) -> str | None:
        return "b" if target == "popup" else None

    async def media_playing(self, target: str) -> bool | None:
        return self.playing.get(target, False)

    async def holds_typed_text(self, target: str, typed_ms: float) -> bool | None:
        answer = self.text.get(target, False)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, Iterator):
            return bool(next(answer))
        return answer


@pytest.fixture()
def relay(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Relay]:
    hub_mod.reset_live_hub()
    relay = _Relay()

    async def _close(key: str, *, unless: Any) -> bool:
        if await unless():
            return False
        windows.closed(key)
        return True

    monkeypatch.setattr(browser_windows, "close_window", _close)
    monkeypatch.setattr(browser_live, "_current_relay", lambda: relay)
    monkeypatch.setattr(browser_windows, "_RELIEVED_AT", [])
    monkeypatch.setattr(browser_windows, "_memory_short", lambda: False)
    monkeypatch.setattr(windows, "limits", lambda: (3, 0.0))
    yield relay
    hub_mod.reset_live_hub()


async def _open(relay: Any, **idle: float) -> None:
    """Windows whose chats' turns are over, each unused for so many seconds."""
    hub, now = hub_mod.get_live_hub(), asyncio.get_running_loop().time()
    for key, seconds in idle.items():
        assert await windows.admit(key, relay, now, 16) is None
        hub.turn_started(key, "t")
        hub.bind_target(key, key)
        hub.turn_ended(key)
        windows._OPEN[key].last_used -= seconds


async def _enter(relay: Any, key: str = "new") -> dict[str, Any] | None:
    busy = await browser_windows.enter(key, SimpleNamespace(relay=relay))
    if busy is None:
        browser_windows.leave(key, relay)
    return busy


async def test_the_longest_unused_window_gives_its_place_at_once(relay: _Relay) -> None:
    await _open(relay, a=100.0, b=5000.0, c=10.0)
    assert await _enter(relay) is None
    assert windows.open_keys(relay) == ["a", "c", "new"]


async def test_below_the_cap_nothing_closes_however_long_it_is_unused(relay: _Relay) -> None:
    await _open(relay, a=9e6, b=9e6)
    assert await _enter(relay) is None
    assert windows.open_keys(relay) == ["a", "b", "new"]


def _working(hub: Any, _relay: _Relay) -> None:
    hub.turn_started("b", "t2")


def _held(hub: Any, _relay: _Relay) -> None:
    sess = hub.get("b")
    sess.lock.claim(hub_mod.USER)
    sess.claim_turn, sess.seen_at = sess.turn_id, hub._clock()  # their card is open


def _asking(hub: Any, _relay: _Relay) -> None:
    hub.get("b").ask = SimpleNamespace(outcome="")


def _watched(hub: Any, _relay: _Relay) -> None:
    hub.get("b").stream = object()


def _watched_again(hub: Any, _relay: _Relay) -> None:
    windows._OPEN["b"].last_used -= browser_windows.KEEP_S
    hub.get("b").stream, hub.get("b").seen_at = object(), hub._clock()


def _watched_in_a_long_turn(hub: Any, _relay: _Relay) -> None:
    hub.turn_started("b", "t2")
    windows._OPEN["b"].last_used -= browser_windows.ACTIVE_S
    hub.get("b").stream = object()


def _step_card(hub: Any, _relay: _Relay) -> None:
    hub.get("b").cards.add(object())


def _plays(_hub: Any, relay: _Relay) -> None:
    relay.playing["b"] = True


def _plays_for_hours(_hub: Any, relay: _Relay) -> None:
    windows._OPEN["b"].last_used -= browser_windows.KEEP_S
    relay.playing["b"] = True


def _goes_on_by_itself(hub: Any, _relay: _Relay) -> None:
    hub.resumes("b", 60)


def _another_sites_player(_hub: Any, relay: _Relay) -> None:
    relay.playing["b"] = None


def _popup_text(_hub: Any, relay: _Relay) -> None:
    relay.tabs.append("popup")  # opened since the last op, so no chat lists it yet
    relay.text["popup"] = True


def _text(_hub: Any, relay: _Relay) -> None:
    relay.text["b"] = True


def _typed_while_it_was_judged(_hub: Any, relay: _Relay) -> None:
    relay.text["b"] = iter([False, True])  # in the browser's own window, after the first look


def _typed_and_silent(hub: Any, relay: _Relay) -> None:
    hub.typed("b")
    relay.text["b"] = RuntimeError("the page does not answer")


@pytest.mark.parametrize(
    "state",
    [
        _working,
        _held,
        _asking,
        _step_card,
        _watched,
        _watched_again,
        _watched_in_a_long_turn,
        _plays,
        _plays_for_hours,
        _goes_on_by_itself,
        _another_sites_player,
        _text,
        _popup_text,
        _typed_and_silent,
        _typed_while_it_was_judged,
    ],
)
async def test_a_window_somebody_needs_stays_and_the_next_one_goes(
    relay: _Relay, state: Any
) -> None:
    await _open(relay, a=100.0, b=600.0, c=10.0)
    state(hub_mod.get_live_hub(), relay)
    assert await _enter(relay) is None
    assert windows.open_keys(relay) == ["b", "c", "new"]
    hub_mod.get_live_hub().get("b").stream = None


async def test_with_every_window_needed_the_op_waits_and_says_why(
    relay: _Relay, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser_windows, "LOCK_WAIT_S", 0.01)  # flake-ok: none is ever freed
    await _open(relay, a=100.0, b=5000.0, c=10.0)
    relay.text = {"a": True, "b": True, "c": True}
    busy = await _enter(relay)
    assert busy is not None and busy["code"] == "browser_busy"
    assert "typed and not sent" in busy["error"] and "idle_minutes" not in busy["error"]
    assert windows.open_keys(relay) == ["a", "b", "c"]


async def test_a_turn_that_ends_while_the_op_waits_lets_it_in(
    relay: _Relay, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(windows, "ROOM_LOOK_S", 0.001)  # flake-ok: a poll interval, not a bound
    await _open(relay, a=100.0, b=600.0, c=10.0)
    hub = hub_mod.get_live_hub()
    for key in "abc":
        hub.turn_started(key, "t2")
    waiting = asyncio.ensure_future(_enter(relay))
    await async_wait_until(lambda: windows._WAITERS or waiting.done())
    hub.turn_ended("c")
    assert await waiting is None
    assert windows.open_keys(relay) == ["a", "b", "new"]


@pytest.mark.parametrize("change", ["op", "waiting op", "playing", "view", "tab"])
async def test_a_window_somebody_took_meanwhile_is_kept(
    relay: _Relay, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    await _open(relay, a=100.0, b=5000.0, c=10.0)

    changes = {
        "op": lambda: windows.touch("b", relay),
        "waiting op": lambda: setattr(windows.window_lock("b"), "users", 2),
        "playing": lambda: relay.playing.__setitem__("b", True),
        "view": lambda: setattr(hub_mod.get_live_hub().get("b"), "stream", object()),
        "tab": lambda: hub_mod.get_live_hub().add_target("b", "popup"),
    }

    async def _then_changed(key: str, *_a: Any) -> bool:
        if key == "b":
            changes[change]()
        return False

    monkeypatch.setattr(browser_windows, "_unsent", _then_changed)
    assert await browser_windows.make_room(relay) is True
    assert windows.open_keys(relay) == ["b", "c"]
    hub_mod.get_live_hub().get("b").stream = None
    windows.window_lock("b").users = 0


async def test_one_window_goes_for_two_calls_of_one_new_chat(relay: _Relay) -> None:
    await _open(relay, a=100.0, b=5000.0, c=10.0)
    assert await asyncio.gather(_enter(relay), _enter(relay)) == [None, None]
    assert windows.open_keys(relay) == ["a", "c", "new"]


async def test_none_goes_once_another_one_closed_by_itself(
    relay: _Relay, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _open(relay, a=100.0, b=5000.0, c=10.0)

    async def _closes(*_a: Any, **_kw: Any) -> bool:
        windows.closed("c")  # its chat ended while the tabs of b were asked
        return False

    monkeypatch.setattr(browser_windows, "_playing", _closes)
    assert await _enter(relay) is None
    assert windows.open_keys(relay) == ["a", "b", "new"]


async def test_nothing_closes_for_an_op_whose_time_is_over(relay: _Relay) -> None:
    await _open(relay, a=100.0)
    now = asyncio.get_running_loop().time()
    assert await browser_windows.make_room(relay, deadline=now) is False  # flake-ok: over already
    assert windows.open_keys(relay) == ["a"]


async def test_short_memory_closes_one_long_unused_window_a_minute(
    relay: _Relay, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _open(relay, a=browser_windows.ACTIVE_S + 60, b=browser_windows.ACTIVE_S + 90, c=60.0)
    await browser_windows._close_if_short("a")
    assert windows.open_keys(relay) == ["a", "b", "c"], "memory is fine"
    monkeypatch.setattr(browser_windows, "_memory_short", lambda: True)
    browser_windows._RELIEVED_AT.clear()
    # Two windows look at the same moment: one closes.
    await asyncio.gather(browser_windows._close_if_short("a"), browser_windows._close_if_short("c"))
    assert windows.open_keys(relay) == ["a", "c"]
    assert windows._OPEN["a"].idle is not None, "the look goes on"
    windows._OPEN["a"].idle.cancel()
    windows._OPEN["a"].idle = None
    relay.closed = True
    await browser_windows._close_if_short("a")
    assert windows._OPEN["a"].idle is None, "not for a browser that is gone"
    relay.closed = False
    browser_windows._RELIEVED_AT.clear()
    await browser_windows._relieve(relay)
    browser_windows._RELIEVED_AT.clear()
    await browser_windows._relieve(relay)
    assert windows.open_keys(relay) == ["c"], "one used a minute ago stays"


async def test_the_memory_question_is_the_kernels_on_a_mac_and_the_posture_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kiro_crew import resource_status as rs

    level: int | None = 2
    posture = rs.POSTURE_CRITICAL
    monkeypatch.setattr(rs, "read_memory_pressure_level", lambda: level)
    monkeypatch.setattr(rs, "probe", lambda: SimpleNamespace(posture=posture))
    assert browser_windows._memory_short() is True
    level = 1
    assert browser_windows._memory_short() is False
    level = None
    assert browser_windows._memory_short() is True
    posture = rs.POSTURE_TIGHT
    assert browser_windows._memory_short() is False


@pytest.mark.parametrize(("minutes", "timer"), [(None, 60.0), (7, 420.0)])
async def test_only_the_owners_own_time_closes_a_window_by_the_clock(
    relay: _Relay, monkeypatch: pytest.MonkeyPatch, minutes: int | None, timer: float
) -> None:
    from kiro_crew.config.sections_browser import BrowserWindowsConfig

    monkeypatch.setattr(windows, "limits", _LIMITS)
    config = SimpleNamespace(
        browser=SimpleNamespace(windows=BrowserWindowsConfig.from_raw({"idle_minutes": minutes}))
    )
    monkeypatch.setattr("kiro_crew.config.KiroCrewConfig.load", lambda: config)
    assert windows.limits() == (4, (minutes or 0) * 60.0)
    armed: list[tuple[float, Any]] = []
    monkeypatch.setattr(windows, "arm_idle", lambda _key, s, then: armed.append((s, then)))
    assert await _enter(relay) is None
    closes = browser_windows._close_idle if minutes else browser_windows._close_if_short
    assert armed == [(timer, closes)]
    # An owner who sets it while the window is unused: it counts from the last op.
    windows._OPEN["new"].last_used -= 60
    await browser_windows._close_if_short("new")
    assert armed[-1] == (pytest.approx(timer - 60 if minutes else timer, abs=30), closes)


async def test_typing_is_remembered_from_the_agent_and_the_person() -> None:
    hub_mod.reset_live_hub()
    hub = hub_mod.get_live_hub()
    hub.turn_started("k", "t")
    sess = hub.get("k")
    assert sess is not None and not sess.typed_ms
    sess.stream = SimpleNamespace(session_id="s", target_id="T", note_input=lambda: None)  # type: ignore
    sess.lock.claim(hub_mod.USER)
    sent: list[Any] = []

    async def _send(*args: Any, **_kw: Any) -> int:
        sent.append(args)
        return 1

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(hub_mod, "dispatch_input", _send)
        sess.stream.relay = None  # type: ignore[attr-defined]
        await hub.input_event("k", {"type": "key", "action": "press", "key": "Enter", "code": ""})
        assert not sess.typed_ms, "Enter sends text, it is none"
        await hub.input_event("k", {"type": "key", "action": "press", "key": "a", "text": "a"})
    assert list(sess.typed_ms) == ["T"] and len(sent) == 2
    assert windows.puts_text("type", {}) and windows.puts_text("press_key", {"key": "a"})
    assert not windows.puts_text("press_key", {"key": "Escape"})
    assert not windows.puts_text("press_key", {"key": "c", "modifiers": ["meta"]})
    assert windows.puts_text("press_key", {"key": "C", "modifiers": ["shift"]})
    assert not windows.puts_text("click", {})
    sess.stream = None
    hub_mod.reset_live_hub()


def test_the_stored_default_goes_once_and_an_owners_number_stays() -> None:
    """A whole-config save of an earlier build wrote 15 for everybody."""
    from kiro_crew.config import superseded_defaults as sd
    from kiro_crew.config.loader import KiroCrewConfig

    def _goes(minutes: Any, stamp: str = "0.18.0", **ledger: Any) -> list[str]:
        base = {"browser": {"windows": {"max_open": 4, "idle_minutes": minutes}}}
        base["meta"] = {"lastTouchedVersion": stamp}
        return [
            e.dotted_key for e in sd.auto_adoptable(base, **{"acked": {}, "adopted": {}, **ledger})
        ]

    key = "browser.windows.idle_minutes"
    assert _goes(15) == [key]
    assert _goes(30) == [] and _goes(None) == []
    assert _goes(15, "0.19.0-nightly.20261203t120000") == [key]
    # In a file this build or a person wrote it is a choice.
    assert _goes(15, "0.19.0") == [] and _goes(15, "") == []
    # Written by the owner since, or set back after it went once.
    assert _goes(15, acked={key: 15}) == [] and _goes(15, adopted={key: 15}) == []
    # What is saved now: a build before it reads null as its own default.
    assert KiroCrewConfig().to_dict()["browser"]["windows"]["idle_minutes"] is None
