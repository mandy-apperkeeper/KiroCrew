"""``POST /api/browser/handback``: a parked ``browser`` step's poll while the person has it."""

from __future__ import annotations

from typing import Any

from aiohttp import web

from kiro_crew.browser_harness.budgets import HANDBACK_WAIT_S, HOLD_TIMEOUT_S
from kiro_crew.browser_harness.live_hub import get_live_hub
from kiro_crew.dashboard import browser_continue


async def api_browser_handback(request: web.Request) -> web.Response:
    """POST /api/browser/handback -- has the person handed the browser back yet?

    The parked ``browser`` tool's poll while the person is in control. Same trust
    class as ``/api/browser/op`` (internal secret, strict path). Body
    ``{"session_key": str, "options"?: [str]}`` (``options``: up to four short
    hand-back choices the parked op offers the person). Waits at most
    ``HANDBACK_WAIT_S`` on the hub's release signal (a short long-poll, so a release
    lands within a second or two of the Esc) and answers ``{"released": bool}``,
    plus, once released, ``handed_back``: ``{"choice", "note"}`` the person gave as
    they handed back, or ``null``. That is the person's own words from the card's
    hand-back bar; a poll never carries anything read from the page.
    """
    from kiro_crew.dashboard.handlers import browser_ops as ops  # it imports this module

    if request.get("internal_auth") is not True:
        ops._audit(request, "denied", "internal-secret authentication required")
        return web.json_response({"error": "loopback only", "code": "loopback_only"}, status=403)
    try:
        body = await request.json()
    except Exception:
        body = None
    session_key = body.get("session_key") if isinstance(body, dict) else None
    if not isinstance(session_key, str) or not session_key:
        return web.json_response(
            {"error": "session_key required", "code": "session_key_required"}, status=400
        )
    if (mismatched := await ops.session_key_refusal(request, session_key)) is not None:
        return mismatched
    # A deny ends a parked op: the tool reads the code and stops waiting.
    denied = await ops.browse_refusal(session_key=session_key, audit=False)
    if denied is not None:
        return denied
    hub = get_live_hub()
    key = ops.live_session_key(session_key)
    if "options" in body:
        # The parked op's own hand-back choices, shown on the card's hand-back bar.
        hub.set_handback_options(key, body.get("options"))
    released = await hub.wait_for_release(key, HANDBACK_WAIT_S)
    if hub.hold_over(key):
        # The hub's hold ended with no hand-back inside it standing: what the person
        # said since went to chat, so the op stops here instead of running behind
        # it. A note given to this op before it was taken back again still reaches
        # it here. The end is left in place, so every call parked in this session
        # hears it.
        said = hub.take_handback(key)
        # The agent ends its turn now; once the person is through, the chat goes on.
        continues = browser_continue.owe(ops._request_state(request), key)
        return web.json_response(
            {
                "released": False,
                "hold_over": True,
                "hold_timeout_s": HOLD_TIMEOUT_S,
                "handed_back": said,
                "continues": continues,
            }
        )
    answer: dict[str, Any] = {"released": released, "hold_timeout_s": HOLD_TIMEOUT_S}
    if released:
        hub.handback_seen(key)
        # What the person said as they handed back: their own words, never page content.
        answer["handed_back"] = hub.take_handback(key)
    return web.json_response(answer)
