"""After a takeover longer than the hold, or an ask that ran out, the chat goes on by itself.

``dashboard/browser_continue.py`` with a real chat slot whose turns are recorded: one turn
once the person is through and the chat is idle, and none when their own message, their
Stop, a usage limit or a closed chat comes first.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from chat_runner_coverage_helpers import (
    _complete,
    _quiet_sel,
    _runner_state,
    _set_stream,
    _settle,
    _slot,
)
from test_browser_ops_route import _request

from kiro_crew import usage_limit_pause
from kiro_crew.browser_harness import budgets
from kiro_crew.browser_harness import live_hub as lh
from kiro_crew.dashboard import browser_continue, chat_runner, gateway_wake, mate_welcome
from kiro_crew.dashboard.handlers import browser_ops, browser_windows
from kiro_crew.mcp_tools import browser as tool
from kiro_crew.providers.base import EVENT_TEXT_CHUNK, LLMEvent
from kiro_crew.testing.wait import async_wait_until, default_timeout

pytestmark = pytest.mark.asyncio
KEY = "chat-1"


class _Chat:
    def __init__(self, state: Any) -> None:
        self.state, self.slot = state, state.get_or_create_slot(name=KEY)
        self.turns: list[str] = []
        self.hub = lh.get_live_hub()
        self.now = 1000.0
        self.hub._clock = lambda: self.now

    async def held(self) -> None:
        """The person took over in a turn whose step is parked."""
        self.hub.turn_started(KEY, "t1")
        await self.hub.claim(KEY)
        self.hub.park(KEY)

    async def poll(self) -> dict[str, Any]:
        request = _request({"session_key": KEY})
        request.app.get.return_value = self.state
        self.hub._sleep = _instant
        answer: dict[str, Any] = json.loads((await browser_ops.api_browser_handback(request)).body)
        return answer

    async def ran_out(self) -> dict[str, Any]:
        await self.held()
        self.now += budgets.HOLD_TIMEOUT_S + 1
        self.hub.get(KEY).seen_at = self.now  # type: ignore[union-attr]  # their card is open
        answer = await self.poll()
        self.hub.turn_ended(KEY)
        return answer

    async def settled(self) -> None:
        """Every owed turn was started or dropped."""
        await async_wait_until(lambda: not browser_continue._all(self.state))


async def _instant(_seconds: float) -> None:
    await asyncio.sleep(0)


def _count(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> list[None]:
    """One entry per call of ``owner.name``, which still does its work."""
    calls: list[None] = []
    real = getattr(owner, name)

    def _counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(None)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, _counted)
    return calls


@pytest.fixture()
def chat(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Chat]:
    lh.reset_live_hub()
    chat = _Chat(_runner_state(tmp_path)[0])
    monkeypatch.setattr(
        browser_continue, "_LOOK_SECONDS", 0.001
    )  # flake-ok: a poll interval, not a bound
    monkeypatch.setattr(
        browser_continue, "_POLL_SECONDS", 0.001
    )  # flake-ok: a poll interval, not a bound
    monkeypatch.setattr(usage_limit_pause, "hold_in_force", lambda: False)

    def _turn(_state: Any, slot: Any, prompt: str, *, human_seen: bool) -> bool:
        assert slot is chat.slot and human_seen
        chat.turns.append(prompt)
        return True

    monkeypatch.setattr(mate_welcome, "dispatch_hidden_turn", _turn)
    yield chat
    lh.reset_live_hub()


async def test_the_hand_back_after_the_hold_starts_one_turn(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = await chat.ran_out()
    assert answer["hold_over"] is True and answer["continues"] is True
    again = await chat.poll()  # another call parked on the same hold
    assert again["continues"] is True
    looks = _count(monkeypatch, type(chat.hub), "wait_for_release")
    await async_wait_until(lambda: len(looks) > 2)
    assert chat.turns == [], "the person still has the browser"
    await chat.hub.release(KEY)
    assert chat.hub.resuming(KEY), "its window waits for the turn"
    await chat.settled()
    assert chat.turns == [browser_continue.HANDED_BACK] and chat.hub.resuming(KEY)
    chat.hub.turn_started(KEY, "t2")
    assert chat.hub.resuming(KEY), "until its first step had the window"
    await browser_windows.windows.window_lock(KEY).acquire()
    browser_windows.leave(KEY)
    assert not chat.hub.resuming(KEY)


async def test_a_person_who_went_away_hands_back_by_the_idle_bound(chat: _Chat) -> None:
    await chat.ran_out()
    chat.now += budgets.TAKEOVER_IDLE_S
    await chat.settled()
    assert chat.turns == [browser_continue.HANDED_BACK]


async def test_words_at_the_hand_back_are_the_turn(chat: _Chat) -> None:
    await chat.ran_out()
    assert await chat.hub.release(KEY, note="I signed in") == lh.DELIVERED_CHAT
    await chat.settled()
    assert chat.turns == []


async def test_words_given_between_the_end_of_the_hold_and_its_poll_are_the_turn(
    chat: _Chat,
) -> None:
    await chat.held()
    chat.now += budgets.HOLD_TIMEOUT_S + 1
    assert await chat.hub.release(KEY, note="Stop there") == lh.DELIVERED_CHAT
    await chat.poll()
    chat.hub.turn_ended(KEY)
    await chat.settled()
    assert chat.turns == []


async def test_it_waits_for_the_running_turn_to_end(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    chat.slot.task = asyncio.ensure_future(gate.wait())
    await chat.ran_out()
    await chat.hub.release(KEY)
    looks = _count(monkeypatch, gateway_wake, "idle")
    await async_wait_until(lambda: len(looks) > 2)
    assert chat.turns == []
    gate.set()
    await chat.settled()
    assert len(chat.turns) == 1


async def test_nothing_starts_after_a_stop_a_message_or_another_step(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.dashboard import chat_handlers
    from kiro_crew.dashboard.chat_api import turn_stop

    await chat.ran_out()

    async def _stop(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(chat_handlers, "stop_slot_turn", _stop)
    await turn_stop.stop_slot_turn_for_person(chat.state, chat.slot, person=True)
    assert not browser_continue._all(chat.state)
    await chat.hub.release(KEY)

    await chat.ran_out()
    await browser_ops.run_browser_op(
        f"dashboard:{KEY}", "snapshot", {}, state=chat.state, caller=_request({})
    )
    assert not browser_continue._all(chat.state)
    await chat.hub.release(KEY)
    await asyncio.sleep(0)
    assert chat.turns == []


async def test_a_stop_during_the_hold_calls_off_what_a_late_poll_would_owe(chat: _Chat) -> None:
    await chat.held()
    called_off = browser_continue.forget(chat.state, KEY)
    chat.now += budgets.HOLD_TIMEOUT_S + 1
    chat.hub.get(KEY).seen_at = chat.now  # type: ignore[union-attr]
    late = await chat.poll()
    assert late["hold_over"] is True and late["continues"] is False
    # A Stop that did not take gives it back.
    browser_continue.undo(chat.state, KEY, called_off)
    assert (await chat.poll())["continues"] is True


async def test_a_stop_that_is_declined_leaves_the_follow_up(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.dashboard import chat_handlers
    from kiro_crew.dashboard.chat_api import turn_stop

    async def _declined(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"compacting": True}

    monkeypatch.setattr(chat_handlers, "stop_slot_turn", _declined)
    await chat.ran_out()
    await turn_stop.stop_slot_turn_for_person(chat.state, chat.slot, person=True)
    await chat.hub.release(KEY)
    await chat.settled()
    assert chat.turns == [browser_continue.HANDED_BACK]
    # One hold, one turn: a call that polls it late starts no second one.
    assert (await chat.poll())["continues"] is False


async def test_a_person_who_takes_it_again_before_the_chat_is_idle_is_waited_for(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    chat.slot.task = asyncio.ensure_future(gate.wait())
    await chat.ran_out()
    await chat.hub.release(KEY)
    looks = _count(monkeypatch, gateway_wake, "idle")
    await async_wait_until(lambda: len(looks) > 1)
    chat.hub.turn_started(KEY, "t1")
    await chat.hub.claim(KEY)
    gate.set()
    waits = _count(monkeypatch, type(chat.hub), "wait_for_release")
    await async_wait_until(lambda: len(waits) > 2)
    assert chat.turns == []
    await chat.hub.release(KEY)
    await chat.settled()
    assert len(chat.turns) == 1


async def test_an_ask_opened_again_goes_from_the_card_once_its_turn_starts(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat.hub.turn_started(KEY, "t1")
    chat.hub.turn_ended(KEY)
    await chat.hub.ask_ran_out(KEY, {"id": "a", "kind": "text"})
    monkeypatch.setattr(usage_limit_pause, "hold_in_force", lambda: True)
    assert browser_continue.ask_again(chat.state, KEY, "text") == "usage_limit"
    assert chat.hub.get(KEY).ask_lapsed is not None  # type: ignore[union-attr]
    monkeypatch.setattr(usage_limit_pause, "hold_in_force", lambda: False)
    # A limit row that names no reset holds a turn nobody asked for, not this press.
    monkeypatch.setattr(gateway_wake, "limit_holds", lambda _slot: True)
    assert browser_continue.ask_again(chat.state, KEY, "text") == ""
    await async_wait_until(lambda: chat.hub.get(KEY).ask_lapsed is None)  # type: ignore
    assert chat.turns == [browser_continue.ASK_AGAIN.format(kind="text")]
    assert browser_continue.ask_again(chat.state, "gone", "text") == "stale"


async def test_a_usage_limit_and_a_closed_chat_start_nothing(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await chat.ran_out()
    monkeypatch.setattr(usage_limit_pause, "hold_in_force", lambda: True)
    await chat.hub.release(KEY)
    await chat.settled()
    monkeypatch.setattr(usage_limit_pause, "hold_in_force", lambda: False)
    await chat.ran_out()
    del chat.state._slots[KEY]
    await chat.hub.release(KEY)
    await chat.settled()
    assert chat.turns == [] and not chat.hub.resuming(KEY)


async def test_a_conversation_that_was_reset_is_owed_nothing(chat: _Chat) -> None:
    from kiro_crew.dashboard.terminal_run_output import drop

    await chat.ran_out()
    await chat.hub.ask_ran_out(KEY, {"id": "a", "kind": "text"})
    drop(chat.state, chat.slot)
    assert chat.hub.get(KEY).ask_lapsed is None  # type: ignore[union-attr]
    await chat.hub.release(KEY)
    await chat.settled()
    assert chat.turns == []


async def test_a_card_or_app_turn_goes_on_with_nothing_by_itself(chat: _Chat) -> None:
    """It takes no Trust of the chat's, and the turn that would follow does."""
    await chat.held()
    chat.slot._running_turn = SimpleNamespace(_card_origin=True)
    browser_continue.began(chat.state, KEY)
    sess = chat.hub.get(KEY)
    assert sess is not None
    chat.now += budgets.HOLD_TIMEOUT_S + 1
    assert browser_continue.owe(chat.state, KEY) is False
    await chat.hub.ask_ran_out(KEY, {"id": "a1", "kind": "text"})
    assert "ask_lapsed" not in lh.live_event(sess)
    assert browser_continue.ask_again(chat.state, KEY, "text") == "stale"
    chat.slot._running_turn = SimpleNamespace(_card_origin=False)
    browser_continue.began(chat.state, KEY)
    assert "ask_lapsed" in lh.live_event(sess)


async def test_a_refused_step_leaves_what_the_chat_is_owed(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await chat.ran_out()

    async def _sites(*_a: Any, **_k: Any) -> tuple[str, ...]:
        return ("https://allowed.example",)

    monkeypatch.setattr(browser_ops, "slot_sites", _sites)
    monkeypatch.setattr(browser_ops, "_off_site_url", lambda *_a: "https://other.example")
    answer, _status = await browser_ops.run_browser_op(
        f"dashboard:{KEY}", "navigate", {}, state=chat.state, caller=_request({})
    )
    assert answer["code"] == "site_not_allowed" and browser_continue._all(chat.state)
    browser_continue.forget(chat.state, KEY)


async def test_a_run_with_no_chat_is_owed_nothing(chat: _Chat) -> None:
    assert browser_continue.owe(chat.state, "subagent_x") is False
    assert browser_continue.owe(None, KEY) is False
    browser_continue.forget(None, KEY)


async def test_the_agent_is_told_that_it_goes_on_only_where_it_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tool.mcp_core, "_post", lambda *a, **k: {})
    for payload, said in (
        ({"hold_over": True, "continues": True}, "started again by yourself"),
        # A gateway from before this answers without the word.
        ({"hold_over": True}, "Continue when they say they are done"),
    ):
        monkeypatch.setattr(tool, "_post_handback", lambda *a, _p=payload, **k: (200, _p))
        wait = tool._HandbackWait(
            op="click",
            op_args={},
            body_key=KEY,
            session_header="",
            timeout_s=default_timeout(),
            interrupted=False,
            interrupted_text="",
        )
        text = wait.step()
        assert text is not None and "user_in_control" in text and said in text


@pytest.mark.parametrize(("actor", "kept"), [("", False), ("gateway", True)])
async def test_only_the_persons_own_message_drops_the_owed_turn(
    tmp_path: Any, actor: str, kept: bool
) -> None:
    state, client = _runner_state(tmp_path)
    state._slots[KEY] = slot = _slot(KEY)
    owed = asyncio.ensure_future(asyncio.Event().wait())
    state._browser_continues = {KEY: browser_continue._Owed("", None, owed)}
    _set_stream(client, [LLMEvent(kind=EVENT_TEXT_CHUNK, text="Yes."), _complete()])
    with _quiet_sel():
        await chat_runner._run_chat(
            state, slot, "go on", _turn_actor=actor, _directive_user_origin=not actor
        )
    await _settle(slot)
    assert (KEY in state._browser_continues) is kept
    owed.cancel()


@pytest.mark.parametrize(("person", "kept"), [(True, False), (False, True)])
async def test_the_persons_words_steered_into_the_turn_drop_the_owed_turn(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, person: bool, kept: bool
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from chat_test_helpers import _make_state
    from steer_requeue_helpers import _running_slot

    from kiro_crew.dashboard.chat_delivery import steer_into_running_turn

    monkeypatch.setattr("kiro_crew.dashboard.state.config_dir", lambda: tmp_path)
    state = _make_state(tmp_path)
    state.broadcast_ws = MagicMock()
    slot = _running_slot(state)
    slot._acp_client = MagicMock(supports_steer=True, steer=AsyncMock(return_value=True))
    owed = asyncio.ensure_future(asyncio.Event().wait())
    state._browser_continues = {slot.key: browser_continue._Owed("", None, owed)}
    await steer_into_running_turn(state, slot, "leave it there", user_origin=person)
    assert (slot.key in state._browser_continues) is kept
    owed.cancel()
