"""When the gateway starts :mod:`kiro_crew.dashboard.webhook_wake_inbox`.

Kept apart so a gateway with ``channel_servers.webhook_wake_inbox`` off, and no message
kept by an earlier life, never imports that module: ``POST /api/hooks/send`` then runs
exactly as it does without the setting.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

SWITCH_FIELD = "webhook_wake_inbox"
TEXTS_FILENAME = "wake-texts.db"


def texts_path() -> Path:
    """The hidden half of each kept message, in the webhooks folder the sandbox hides."""
    from kiro_crew import webhooks

    return Path(webhooks.config_dir()) / webhooks.SECRETS_DIRNAME / TEXTS_FILENAME


def has_texts() -> bool:
    """Whether an earlier life kept a message here. Blocking: one ``stat``."""
    return texts_path().exists()


def note_hard_stop(chat: str, at: float) -> None:
    """A hard Stop emptied *chat*'s queue at *at*: nothing kept of it from before runs in
    this process (``webhook_wake_inbox.note_hard_stop``)."""
    import sys

    started = sys.modules.get("kiro_crew.dashboard.webhook_wake_inbox")
    if started is not None:
        started.note_hard_stop(chat, at)


async def on_hard_stop(chat: str, at: float) -> bool:
    """Write that cutoff: also before the gateway's start opened the module, when a message
    an earlier life kept may wait. False when it could not be written."""
    import sys

    if sys.modules.get("kiro_crew.dashboard.webhook_wake_inbox") is None and not (
        await asyncio.to_thread(has_texts)
    ):
        return True  # Nothing was ever kept: nothing to stop.
    from kiro_crew.dashboard import webhook_wake_inbox

    return bool(await webhook_wake_inbox.on_hard_stop(chat, at))


def bot_reader_left() -> None:
    """The MCP event source stopped its Bot handler: a webhook to a Bot still needs one."""
    import sys

    started = sys.modules.get("kiro_crew.dashboard.webhook_wake_inbox")
    running = started.running() if started is not None else None
    if running is not None:
        running.ensure_bot_reader()


async def texts_gone(event_ids: list[str]) -> None:
    """These webhook messages' rows were acknowledged with no hand-over (a deleted Bot's,
    or one a look dropped): their texts go too, also while the reader is not up."""
    import sys

    if sys.modules.get("kiro_crew.dashboard.webhook_wake_inbox") is None and not (
        await asyncio.to_thread(has_texts)
    ):
        return  # Nothing was ever kept.
    from kiro_crew.dashboard import webhook_wake_inbox

    await webhook_wake_inbox.texts_gone(event_ids)


#: The type of a webhook message's row in a wake inbox.
EVENT_TYPE = "kiro.webhook.message"


async def takes(inbox: str, event: dict[str, Any]) -> bool:
    """Whether *event*, read from *inbox*, is a webhook row this gateway signed: the wake
    readers hand such a row to ``webhook_wake_inbox``. Any other row, an unsigned one of
    this type too, takes the path it takes today."""
    if event.get("type") != EVENT_TYPE:
        return False
    from kiro_crew.channel_host import wake_rights

    def signed() -> bool:
        # A row that cannot be checked now (the signing key is unreadable) is taken too:
        # its hand-over keeps it waiting, never shows it as an outside event.
        found = wake_rights.event_follows(inbox, event)
        return found is not None or not wake_rights.key_readable()

    return await asyncio.to_thread(signed)


def switched_on(cfg: Any) -> bool:
    return getattr(getattr(cfg, "channel_servers", None), SWITCH_FIELD, False) is True


def mark_starting(cfg: Any) -> None:
    """Before the dashboard listens: with the setting on, a message that comes before the
    channel start opened the inbox is refused (503), never held in memory only."""
    from kiro_crew.edition_locks import locked_off

    if switched_on(cfg) and not locked_off():
        from kiro_crew.dashboard import webhook_wake_inbox

        webhook_wake_inbox.mark_starting()


async def start(orch: Any, cfg: Any) -> None:
    """After the chat wakes started: the writer side with the setting on, and the reader
    side whenever a message an earlier life kept may wait."""
    on = switched_on(cfg)
    if not on and not await asyncio.to_thread(has_texts):
        return
    from kiro_crew.dashboard import webhook_wake_inbox
    from kiro_crew.scheduling.default_store import inbox

    found = inbox(
        getattr(getattr(cfg, "channel_servers", None), "wakes", {}),
        no_crons=getattr(orch, "_no_crons", False),
    )
    # A local chat inbox that should run: one that did not start is a failure, not "off".
    expected = found is not None and webhook_wake_inbox.local_entry(found.entry)
    await webhook_wake_inbox.start_webhook_wake_inbox(orch, switched_on=on, wakes_expected=expected)
