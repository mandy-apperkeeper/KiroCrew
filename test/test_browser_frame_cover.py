"""A frame nobody can look inside is blank in a screenshot, or there is no screenshot.

``browser_harness/frame_cover.py``. The decisions on fakes, then the pixels of real frames
in a real headless Chromium, pinned as in ``test_browser_walker_shadow.py``: a red page in
the frame, no red in the picture, and no picture where the page shows the frame again.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Any

import pytest
from test_browser_walker_held_frames import _Tab, _tab, _url, ports  # noqa: F401
from test_browser_walker_shadow import CHROMIUM_ENV

from kiro_crew.browser_harness import frame_cover, ops

real = pytest.mark.skipif(not os.environ.get(CHROMIUM_ENV), reason=f"{CHROMIUM_ENV} is not set")
pytestmark = pytest.mark.asyncio

RED = '<body style="margin:0;background:#f00"><input type="password" style="background:#f00">'


class _Page:
    """A page with *unread* frames of *owners*; *hides* and *held* are the cover's answers."""

    def __init__(self, tmp_path: Path, **over: Any) -> None:
        self.unread, self.seen, self.owners, self.closed, self.asked = 1, 1, 1, 0, 0
        self.hides: Any = 1
        self.held: Any = True
        self.calls: list[str] = []
        vars(self).update(over)
        self.ctx = ops.OpContext(
            helper=self.helper, screenshot_dir=tmp_path / "shots", staging_dir=tmp_path / "staged"
        )

    async def helper(self, name: str, **kw: Any) -> Any:
        if name == "current_tab":
            return {"url": "https://example.com/"}
        if name == "frame_owner_count":
            return self.owners
        if name == "closed_secret_count":
            return self.closed
        if name == "screenshot":
            self.calls.append("shot")
            Path(kw["path"]).write_bytes(b"\x89PNG")
            return kw["path"]
        assert name == "js_isolated", name
        expression = kw["expression"]
        if expression == frame_cover._COVER_JS:
            self.calls.append("hide")
            return self.hides
        for call in ("held", "show"):
            if f"__kcCover?.{call}" in expression:
                self.calls.append(call)
                return self.held if call == "held" else True
        method = expression.removeprefix(ops.WALKER_SOURCE).strip(".()")
        counts = {"unreadableFrames": self.unread, "framesSeen": self.seen}
        return {**counts, "askedValues": self.asked, "secretValues": 0}[method]


async def _shot(page: _Page) -> dict[str, Any]:
    return await ops.run_op("screenshot", {}, page.ctx)


async def test_the_frame_is_hidden_for_the_capture_and_the_result_says_so(tmp_path: Path) -> None:
    page = _Page(tmp_path)
    out = await _shot(page)
    assert out["ok"] is True and "1 frame is left blank" in out["warning"]
    assert page.calls == ["hide", "shot", "held", "show"]


async def test_a_page_with_no_such_frame_is_photographed_as_before(tmp_path: Path) -> None:
    page = _Page(tmp_path, unread=0, seen=0, owners=0)
    out = await _shot(page)
    assert out["ok"] is True and "warning" not in out and page.calls == ["shot"]


@pytest.mark.parametrize(
    ("over", "calls"),
    [
        # A frame the walk never reached: it sits in a closed root, or nobody can tell.
        ({"owners": 2}, []),
        ({"seen": None}, []),
        # Not every counted frame was hidden, or the page would not say.
        ({"hides": -1}, ["hide", "show"]),
        ({"hides": None}, ["hide", "show"]),
        # The page showed it again, or added one, while the picture was taken.
        ({"held": False}, ["hide", "shot", "held", "show"]),
        ({"held": None}, ["hide", "shot", "held", "show"]),
        # The page's own fields refuse the picture, whatever its frames.
        ({"asked": 1}, []),
        ({"closed": 1}, []),
    ],
)
async def test_what_is_not_sure_gives_no_picture_and_leaves_none(
    tmp_path: Path, over: dict[str, Any], calls: list[str]
) -> None:
    page = _Page(tmp_path, **over)
    out = await _shot(page)
    assert out["ok"] is False and page.calls == calls
    assert not list(tmp_path.rglob("*.png"))


async def test_a_capture_that_fails_gives_the_page_its_style_back(tmp_path: Path) -> None:
    page = _Page(tmp_path)
    helper = page.helper

    async def broken(name: str, **kw: Any) -> Any:
        if name == "screenshot":
            raise RuntimeError("the browser stopped")
        return await helper(name, **kw)

    page.ctx.helper = broken
    with pytest.raises(RuntimeError):
        await _shot(page)
    assert page.calls == ["hide", "show"]


# ── real frames ──


def _reds(png: bytes) -> int:
    from PIL import Image

    image = Image.open(io.BytesIO(png)).convert("RGB")
    raw = image.tobytes()
    return sum(
        1 for i in range(0, len(raw), 3) if raw[i] > 200 and raw[i + 1] < 60 and raw[i + 2] < 60
    )


async def _picture(tab: _Tab, tmp_path: Path, **args: Any) -> tuple[dict[str, Any], int]:
    import base64

    helper = tab.helper

    async def with_shots(name: str, **kw: Any) -> Any:
        if name != "screenshot":
            return await helper(name, **kw)
        shot = await tab.relay.send(
            "Page.captureScreenshot",
            {"format": "png", "captureBeyondViewport": bool(kw.get("full"))},
            tab.sid,
        )
        Path(kw["path"]).write_bytes(base64.b64decode(shot["data"]))
        return kw["path"]

    ctx = ops.OpContext(
        helper=with_shots,
        frames=lambda: None,  # no live view holds the tab: nothing looks inside a frame
        screenshot_dir=tmp_path / "shots",
        staging_dir=tmp_path / "staged",
    )
    out = await ops.run_op("screenshot", args, ctx)
    return out, _reds(Path(out["path"]).read_bytes()) if out["ok"] else -1


#: The page around the frame *@*, and the frame's own style.
AROUND = {
    "plain": ("@", ""),
    "drawn twice": ("@", "-webkit-box-reflect:below"),
    "slow to change": ("@", "transition:all 9s;animation:none"),
    "in an open root": (
        "<div><template>@</template></div><script>const t=document.querySelector('template');"
        "t.parentNode.attachShadow({mode:'open'}).append(t.content)</script>",
        "",
    ),
    "hidden by the page": ("@", "display:none"),
    "beside a form that hides its own members": (
        "<form><input name=matches><input name=shadowRoot><input name=querySelector></form>@",
        "",
    ),
}


@real
@pytest.mark.parametrize("args", [{}, {"full": True}, {"region": [0, 0, 400, 400]}])
@pytest.mark.parametrize("around", AROUND)
async def test_none_of_the_frame_is_in_the_picture_and_the_page_is_as_it_was(
    tmp_path: Path, ports: tuple[int, int], around: str, args: dict[str, Any]  # noqa: F811
) -> None:
    page, style = AROUND[around]
    frame = f'<iframe style="width:300px;height:200px;{style}" src="{_url(ports, "localhost", RED)}"></iframe>'
    styles = "[...document.querySelectorAll('iframe')].map(f => f.getAttribute('style')).join()"
    async with _tab(tmp_path) as tab:
        await tab.open(_url(ports, "top", "<h1>Hi</h1>" + page.replace("@", frame)), 1)
        before = await tab.js(styles)
        out, red = await _picture(tab, tmp_path, **args)
        assert out["ok"] is True and "left blank" in out["warning"], out
        assert red == 0
        assert await tab.js(styles) == before


@real
@pytest.mark.parametrize(
    "script",
    [
        # A frame of the page's own goes to the other site while the picture is taken.
        "const g = document.createElement('iframe'); document.body.append(g);"
        "new MutationObserver(() => { g.src = f.src; g.contentWindow.location = f.src })"
        ".observe(f, {attributes: true})",
        "const s = document.createElement('style'); document.head.append(s); s.textContent ="
        " '::view-transition-group(root) { animation-duration: 9999s }';"
        "document.startViewTransition(() => {})",
        "new MutationObserver(() => f.style.setProperty('visibility', 'visible', 'important'))"
        ".observe(f, {attributes: true})",
        "new MutationObserver(() => { const n = f.cloneNode(); n.removeAttribute('style');"
        " if (!window.done) { window.done = 1; document.body.append(n) } }).observe(f, {attributes: true})",
    ],
)
async def test_a_page_that_shows_the_frame_again_gets_no_picture(
    tmp_path: Path, ports: tuple[int, int], script: str  # noqa: F811
) -> None:
    frame = (
        f'<iframe id="f" width="300" height="200" src="{_url(ports, "localhost", RED)}"></iframe>'
    )
    async with _tab(tmp_path) as tab:
        await tab.open(_url(ports, "top", f"{frame}<script>{script}</script>"), 1)
        out, _red = await _picture(tab, tmp_path)
        assert out["code"] == "unreadable_frame_on_page", out
        assert not list(tmp_path.rglob("*.png"))


@real
async def test_a_style_the_page_sets_during_the_capture_stays(
    tmp_path: Path, ports: tuple[int, int]  # noqa: F811
) -> None:
    frame = f'<iframe id="f" style="height:200px" src="{_url(ports, "localhost", RED)}"></iframe>'
    script = (
        "new MutationObserver(() => { if (!window.done) { window.done = 1;"
        " f.style.height = '300px' } }).observe(f, {attributes: true})"
    )
    async with _tab(tmp_path) as tab:
        await tab.open(_url(ports, "top", f"{frame}<script>{script}</script>"), 1)
        out, _red = await _picture(tab, tmp_path)
        assert out["code"] == "unreadable_frame_on_page", out
        style = "[f.style.height, f.style.visibility, f.style.transitionProperty].join()"
        assert await tab.js(style.replace("f.", "document.getElementById('f').")) == "300px,,"


@real
async def test_a_player_in_an_open_root_or_in_another_sites_frame_is_known(
    tmp_path: Path, ports: tuple[int, int]  # noqa: F811
) -> None:
    from kiro_crew.browser_harness.relay import _MEDIA_PLAYING_JS

    page = "<div id=d></div><script>d.attachShadow({mode: 'open'}).append(document.createElement('video'))</script>"
    plays = "Object.defineProperty(d.shadowRoot.firstChild, 'paused', {value: false})"
    async with _tab(tmp_path) as tab:
        await tab.open(_url(ports, "top", page), 0)
        assert await tab.js(_MEDIA_PLAYING_JS, world=False) is False
        await tab.js(plays.replace("d.", "document.getElementById('d').", 1), world=False)
        assert await tab.js(_MEDIA_PLAYING_JS, world=False) is True
        src = _url(ports, "localhost", "<p>")
        await tab.open(_url(ports, "top", f'<iframe src="{src}"></iframe>'), 1)
        assert await tab.js(_MEDIA_PLAYING_JS, world=False) is None


#: A page and what was done on it, and whether it holds text that was not sent.
TYPED = {
    "typed": ('<input id="i">', "77", True),
    "typed in an editor": ('<div id="i" contenteditable="true"></div>', "77", True),
    "typed on a step that is hidden now": (
        '<input id="i" oninput="this.hidden=true">',
        "7",
        True,
    ),
    "typed, and locked for a last look": ('<input id="i" oninput="this.readOnly=true">', "7", True),
    "a date": ('<input id="i" type="date" onfocus="this.value=\'2027-01-02\'">', "7", True),
    "a chosen file": ('<input id="i" type="file">', "", True),
    "half a number": ('<input id="i" type="number">', "1e", True),
    "typed, then sent": (
        '<form onsubmit="i.value=\'\';return false"><input id="i"></form>',
        "77\r",
        False,
    ),
    "only filled by the page": ('<input id="i" value="77">', "", False),
    "typed, written back as the default": (
        '<input id="i" oninput="this.defaultValue = this.value">',
        "77",
        True,
    ),
    "a filled field cleared": ('<input id="i" value="7" oninput="this.value=\'\'">', "x", True),
}


#: Two fields: text goes into the first, *then* runs, and the focus is in the second.
LEFT = {
    "written back as the default": (
        '<input id="i" oninput="this.value = this.value; this.defaultValue = this.value"><input id="j">',
        "",
        True,
    ),
    "a message sent and emptied, beside a field the page filled": (
        '<textarea id="i"></textarea><input id="p" value="Berlin"><input id="j">',
        "i.value = ''",
        False,
    ),
}


@real
@pytest.mark.parametrize("how", ["keys", "insertText", "an ask's fill"])
@pytest.mark.parametrize("case", LEFT)
async def test_a_field_that_was_left_is_known_by_its_own_mark(
    tmp_path: Path, ports: tuple[int, int], case: str, how: str  # noqa: F811
) -> None:
    import time

    from kiro_crew.browser_harness.quick_ask import _PREPARE_JS
    from kiro_crew.browser_harness.relay import _TYPED_TEXT_JS

    html, then, held = LEFT[case]
    async with _tab(tmp_path) as tab:
        await tab.open(_url(ports, "top", html), 0)
        await tab.js("document.getElementById('i').focus()")
        if how == "keys":
            for char in "77":
                key = {"type": "keyDown", "key": char, "text": char}
                await tab.relay.send("Input.dispatchKeyEvent", key, tab.sid)
        elif how == "insertText":
            await tab.relay.send("Input.insertText", {"text": "77"}, tab.sid)
        else:
            await tab.js(f"({_PREPARE_JS}).call(document.getElementById('i'))")
            await tab.js("document.execCommand('insertText', false, '77')")
        await tab.js(f"{then}; j.focus()", world=False)
        # Typed in the browser's own window, and through Kiro Crew: the same answer. An ask's
        # fill is always the latter.
        for typed_ms in (time.time() * 1000, *([] if how.startswith("an ask") else [0.0])):
            assert await tab.js(f"{_TYPED_TEXT_JS}({typed_ms!r})", world=False) is held


@real
@pytest.mark.parametrize("case", TYPED)
async def test_text_that_was_typed_and_not_sent_is_known(
    tmp_path: Path, ports: tuple[int, int], case: str  # noqa: F811
) -> None:
    import time

    from kiro_crew.browser_harness.relay import _TYPED_TEXT_JS

    html, text, held = TYPED[case]
    async with _tab(tmp_path) as tab:
        await tab.open(_url(ports, "top", html), 0)
        await tab.js("document.getElementById('i').focus()")
        typed_ms = time.time() * 1000 if text else 0.0
        for char in text:
            key = {"type": "keyDown", "key": "Enter" if char == "\r" else char, "text": char}
            await tab.relay.send("Input.dispatchKeyEvent", key, tab.sid)
        if case == "a chosen file":
            await tab.js(
                "(() => { const d = new DataTransfer(); d.items.add(new File(['x'], 'a.txt'));"
                " document.getElementById('i').files = d.files })()",
                world=False,
            )
        assert await tab.js(f"{_TYPED_TEXT_JS}({typed_ms!r})", world=False) is held
        if case in ("typed", "typed in an editor", "typed, written back as the default"):
            # Typed in the browser's own window, nobody told the gateway: the value says it.
            assert await tab.js(f"{_TYPED_TEXT_JS}(0)", world=False) is True
        # Another document: what was typed before it is not in it.
        await tab.open(_url(ports, "top", '<input value="77">'), 0)
        assert await tab.js(f"{_TYPED_TEXT_JS}({typed_ms!r})", world=False) is False
