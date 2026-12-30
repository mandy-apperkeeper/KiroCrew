"""Frames that nobody can look inside, left blank for one ``screenshot``.

``frame_check`` counts the frames whose fields no guard can check for a password. Such a
frame does not refuse the picture: it is blank in it. The frame's own element is made
invisible for the moment of the capture, so nothing of it is painted anywhere, wherever the
page moves it and whatever it draws of it (a reflection, a transition). A box painted over
the finished image would need the frame's place at the very moment of the capture, which
nobody can know.

It holds for sure, or there is no picture (``ops._screenshot`` refuses as it does for a
page it cannot check):

* only where the walk reached every frame the browser counts, so each one of them is
  known here, and each is of a kind this hides (not a frameset's);
* the style is the element's own and ``!important``, which only a change of that very
  element undoes, and its transitions and animations are off;
* a watch in the walker's isolated world, which no page script can see or stop, records
  every change of a hidden element and every frame that comes, goes or moves in the
  document until the capture is done, and the frames are walked again after it, so one that
  went to another page is known too. One such change and the picture is dropped;
* no view transition runs, which paints a picture of the page from before the hiding.

The page gets its own style back right after, or by itself when nobody asks for it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from kiro_crew.browser_harness import ops as _ops

#: After this long the page takes its own style back by itself: the gateway went away.
RESTORE_MS = 20_000

#: Run in the walker's isolated world (``js_isolated``). ``hide`` answers how many frames it
#: hid, or -1; ``held`` answers ``true`` while nothing undid it, and ``show`` gives the page
#: its own style back. One hide at a time: a second one first ends the first.
_COVER_JS = """(() => {
  const FRAMES = "iframe,frame,object,embed";
  const STYLE = {
    visibility: "hidden", "transition-property": "none", "animation-name": "none"
  };
  const inner = el => { try { return el.contentDocument; } catch (e) { return null; } };
  // Read as every element's own class does: a form hides a member behind a control of that name.
  const E = Element.prototype;
  const isFrame = el => E.matches.call(el, FRAMES);
  const shadow = el => Reflect.get(E, "shadowRoot", el);
  const walk = (root, depth, { roots, unread }) => {
    roots.push(root);
    for (const el of root.querySelectorAll("*")) {
      const frame = isFrame(el), doc = frame ? inner(el) : null;
      if (frame && (!doc || !["iframe", "frame"].includes(el.localName))) unread.push(el);
      for (const next of [shadow(el), doc]) if (next) {
        if (depth >= 8) return unread.push(null);
        walk(next, depth + 1, { roots, unread });
      }
    }
  };
  const look = () => { const seen = { roots: [], unread: [] }; walk(document, 0, seen); return seen; };
  const same = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);
  // A view transition paints a picture the page took of itself earlier.
  const replayed = root => {
    try { return !!root.querySelector(":active-view-transition"); }
    catch (e) { return !!document.startViewTransition; }
  };
  const hidden = el => el.isConnected &&
    el.ownerDocument.defaultView.getComputedStyle(el).visibility === "hidden";
  const changed = list => list.some(r => r.type === "attributes" ||
    [...r.addedNodes, ...r.removedNodes].some(n =>
      n.nodeType === 1 && (isFrame(n) || shadow(n) || E.querySelector.call(n, FRAMES))));
  window.__kcCover?.show();
  return {
    hide() {
      const { roots, unread } = look();
      if (unread.some(el => !el || el.localName === "frame")) return -1;
      const still = () => {
        const now = look();
        return same(now.roots, roots) && same(now.unread, unread) && !roots.some(replayed);
      };
      const state = { broken: false, watch: null, was: [], focus: null };
      const show = () => {
        clearTimeout(state.timer);
        state.watch?.disconnect();
        for (const { el, style, ours, props } of state.was) {
          if (el.getAttribute("style") === ours) el.setAttribute("style", style ?? "");
          // The page changed its style meanwhile: that stays, and only what is ours goes.
          else for (const [name, value, priority] of props)
            if (el.style.getPropertyValue(name) === STYLE[name])
              el.style.setProperty(name, value, priority);
          if (style === null && !el.getAttribute("style")) el.removeAttribute("style");
        }
        state.focus?.focus({ preventScroll: true });
        window.__kcCover = null;
        return true;
      };
      for (const el of unread) {
        if (el === el.getRootNode().activeElement) state.focus = el;
        const style = el.getAttribute("style");
        const props = Object.keys(STYLE).map(name =>
          [name, el.style.getPropertyValue(name), el.style.getPropertyPriority(name)]);
        for (const name in STYLE) el.style.setProperty(name, STYLE[name], "important");
        state.was.push({ el, style, props, ours: el.getAttribute("style") });
      }
      state.watch = new MutationObserver(list => { state.broken ||= changed(list); });
      for (const root of roots) state.watch.observe(root, { childList: true, subtree: true });
      for (const el of unread) state.watch.observe(el, { attributes: true });
      state.timer = setTimeout(show, RESTORE_MS);
      window.__kcCover = {
        show,
        held: () => !(state.broken ||= changed(state.watch.takeRecords()) || !still()) &&
          unread.every(hidden)
      };
      if (window.__kcCover.held()) return unread.length;
      show();
      return -1;
    }
  };
})().hide()""".replace("RESTORE_MS", str(RESTORE_MS))


async def to_cover(ctx: _ops.OpContext, frames: tuple[int | None, str]) -> int:
    """How many of the frames *frames* counts (``ops._frame_check``) a picture has to leave
    blank, or 0: none, or the picture is refused."""
    unread = frames[0]
    return unread if unread and await can_cover(ctx, unread) else 0


async def take(
    ctx: _ops.OpContext, count: int, capture: Callable[[], Awaitable[None]], notes: list[str]
) -> bool | None:
    """Run *capture* with the *count* frames blank (0: as the page is) and add to *notes* what
    the picture lacks. ``False``: one of them did not stay hidden, so the picture is not to be
    kept. ``None``: they could not be hidden, and nothing was captured."""
    if not count:
        await capture()
        return True
    if not await hide(ctx, count):
        return None
    notes.append(note(count))
    try:
        await capture()
        # Asked before the page gets its own style back: from the hiding until here.
        return await held(ctx)
    finally:
        await show(ctx)


def refused() -> dict[str, Any]:
    """The answer when the page did not leave its frames as they were for the picture."""
    return _ops.refusal(
        "unreadable_frame_on_page",
        "the page embeds a frame from another site that cannot be checked for secret fields, "
        "and it changed while it was left out of the picture, so the image was discarded; try "
        "again, or use snapshot instead",
    )


async def can_cover(ctx: _ops.OpContext, unread: int) -> bool:
    """Whether the *unread* frames of the page can all be hidden here: the walk reached every
    frame the browser counts (one in a closed shadow root is out of its reach)."""
    seen = await _ops._isolated_count(ctx, "framesSeen")
    try:
        owners = await ctx.helper("frame_owner_count")
    except Exception:  # noqa: BLE001 - no tree: nothing is known for sure
        return False
    return unread > 0 and seen is not None and seen == owners


async def hide(ctx: _ops.OpContext, unread: int) -> bool:
    """Hide the *unread* frames the guards counted; ``False`` when it is not all of them,
    and then nothing stays hidden."""
    try:
        hid = await ctx.helper("js_isolated", expression=_COVER_JS)
    except Exception:  # noqa: BLE001 - nothing is known to be hidden
        hid = None
    if hid == unread and hid is not False:
        return True
    await show(ctx)
    return False


async def held(ctx: _ops.OpContext) -> bool:
    """Whether every hidden frame stayed hidden from :func:`hide` until now."""
    try:
        value = await ctx.helper("js_isolated", expression="!!window.__kcCover?.held()")
    except Exception:  # noqa: BLE001 - it cannot be told
        return False
    return value is True


async def show(ctx: _ops.OpContext) -> None:
    """Give the page its own style back. Its own timer does it when this cannot."""
    try:
        await ctx.helper("js_isolated", expression="!!window.__kcCover?.show()")
    except Exception:  # noqa: BLE001 - the page went away, or its timer does it
        pass


def note(count: int) -> str:
    """What the result says of the *count* frames that are blank in the picture."""
    many = "1 frame is" if count == 1 else f"{count} frames are"
    return (
        f"{many} left blank in the picture: its page could not be checked for secret fields. "
        "Use snapshot for what is around, or ask the user to look at it"
    )
