"""What the model is sent: the system prompt, and the history of turns with its screenshots, made into the
messages of each call. Old screenshots go in chunks (`fold`), so the prompt's prefix stays the same for several
turns and the model server's cache keeps hitting."""
from __future__ import annotations

import base64
import io
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from legato.desktops.env import decoded, png_size, resize_png
from legato.loop import plan as plans
from legato.loop.prompt import COORDS
from legato.loop.requirements import NOTE as REQUIREMENTS_NOTE
from legato.loop.requirements import Requirements, watches

if TYPE_CHECKING:
    from legato.loop.decide import Plan


SYSTEM = """You control a computer desktop ({w}x{h} pixels) to complete the user's task. Each turn you see the \
current screenshot. Act by calling the `computer` tool.
{coords}
Actions: left_click, right_click, double_click, triple_click (coordinate; triple_click selects a line or field; \
left_click with keys "shift" or "cmd" holds that key, to select several items); \
left_click_drag (coordinate to end_coordinate); type (text, into the focused field); key (keys, e.g. "ctrl+s", \
"Return", "Tab"); scroll (coordinate, direction up/down/left/right, amount); wait; done (the task is complete and \
saved); fail (the task cannot be done).
You may call the tool up to {batch} times in one turn when you are sure of the sequence without seeing the screen \
in between (for example: click a field, type, press Return). Otherwise call it once.
Keep any text before your tool calls to one short sentence.
Prefer reliable keyboard shortcuts. Save files in their current format."""


# The computer-use parts of the reference implementation's system prompt (computer_use_demo/loop.py), with the
# bash-tool and browser lines dropped because this harness gives the model only the `computer` tool.
REFERENCE_SYSTEM = """<SYSTEM_CAPABILITY>
* You are utilising an Ubuntu virtual machine ({w}x{h} screenshots) through the `computer` tool.
* {coords}
* Actions: screenshot; left_click, right_click, double_click (coordinate); left_click_drag (coordinate to \
end_coordinate); type (text); key (keys, e.g. "ctrl+s"); scroll (coordinate, direction, amount); wait; done when \
the task is complete; fail if it cannot be done.
* When viewing a page it can be helpful to zoom out so that you can see everything on the page.  Either that, or \
make sure you scroll down to see everything before deciding something isn't available.
* When using your computer function calls, they take a while to run and send back to you.  Where possible/feasible, \
try to chain multiple of these calls all into one function calls request.
</SYSTEM_CAPABILITY>"""


# Added to the system prompt for a model without tool calls (native_tools=False): how to write the call instead.
JSON_NOTE = ("\nThis model has no tool calling here, so write each `computer` call as one JSON object in your reply "
             'instead, for example {"action": "left_click", "coordinate": [x, y]} or {"action": "type", "text": "hello"} '
             'or {"action": "done", "text": "the answer"}. Write nothing after the last object.')
PLAN_JSON_NOTE = ("\nThis model has no tool calling here, so write the `plan` call as one JSON object in your reply "
                  'instead: {"steps": [{"action": "left_click", "coordinate": [x, y], "text": "label"}, ...]}. Write '
                  "nothing after it.")


CUT_OFF_NOTE = ("Your last reply reached the token limit before you called the tool, so nothing happened. Keep your "
                "reasoning short and call the tool now.")


# Screenshot sizes Anthropic recommends for Claude computer use (the reference implementation scales to these).
CLAUDE_TARGETS = [(1024, 768), (1280, 800), (1366, 768)]


def is_claude(model: str) -> bool:
    m = model.lower()
    return "claude" in m or m.startswith("anthropic/")


def claude_size(w: int, h: int) -> tuple[int, int]:
    """The reference implementation's screenshot size for a w x h screen: the recommended size with the same aspect
    ratio, if it is smaller than the screen; else the screen itself."""
    for tw, th in CLAUDE_TARGETS:
        if abs(tw / th - w / h) < 0.02:
            return (tw, th) if tw < w else (w, h)
    return w, h


def jpeg_b64(png_b64: str, quality: int = 85) -> str:
    """A base64 PNG screenshot as base64 JPEG: the same size and pixels in about a fifth of the bytes."""
    from PIL import Image
    buf = io.BytesIO()
    Image.open(io.BytesIO(base64.b64decode(png_b64))).convert("RGB").save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode()


class _Jpeg(str):
    """A screenshot in an episode's history that is base64 JPEG already, sent as it is."""


def _jpeg_at(png: bytes, size: tuple[int, int] | None, quality: int) -> _Jpeg:
    """A capture as the model gets it: scaled to `size` (None: as it is), as base64 JPEG. The same bytes as
    jpeg_b64(resize_png(png, size)), from one decode, without encoding and decoding a PNG in between."""
    from PIL import Image
    im = decoded(png)
    if im.mode != "RGB":
        im = im.convert("RGB")
    if size is not None and im.size != tuple(size):
        im = im.resize(size, Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality)
    return _Jpeg(base64.b64encode(buf.getvalue()).decode())


@dataclass
class Episode:
    """One task's conversation: the screen size, the size the model sees, and the turns so far."""
    task: str
    w: int
    h: int
    mw: int
    mh: int
    turns: list = field(default_factory=list)   # {"role": "user", "pngs": [b64...]} / {"role": "assistant", "text"}
    requirements: Requirements = field(default_factory=Requirements)   # plan mode: kept and shown at every call
    pinned: str = ""        # Claude Code: the requirements as last shown, in the turn they changed (Decide.decide)


class History:
    """Harness's history and prompt: the size the model sees, each screenshot as it is sent, the messages."""

    # ------------------------------------------------------------ prompt
    def _size(self, w: int, h: int) -> tuple[int, int]:
        if self.model_size == "auto":
            return claude_size(w, h) if self.claude else (w, h)
        if self.model_size:
            return tuple(self.model_size)
        return w, h

    def _frame_size(self, ep: Episode, png: bytes) -> None:
        """A window can resize between decisions. Map coordinates against the frame the model now sees."""
        w, h = png_size(png)
        if (w, h) != (ep.w, ep.h):
            ep.w, ep.h = w, h
            ep.mw, ep.mh = self._size(w, h)

    def _png(self, ep: Episode, png: bytes) -> str:
        if (ep.mw, ep.mh) != (ep.w, ep.h):
            png = resize_png(png, (ep.mw, ep.mh))
        return base64.b64encode(png).decode()

    def _shot(self, ep: Episode, png: bytes) -> str:
        """A screenshot as the history keeps it: what the model gets, as JPEG straight from the capture when it goes
        as JPEG and no lossless copy is needed later (history_scale); else base64 PNG at the size the model sees."""
        if self.image_format == "jpeg" and not self.history_scale:
            return self._encoded(png, (ep.mw, ep.mh)) or self._png(ep, png)
        return self._png(ep, png)

    def _encoded(self, png: bytes, size: tuple[int, int] | None = None) -> str:
        """A capture in image_format at `size` (None: as it is), for _image_url; JPEG from one decode. "" for PNG
        output or an image Pillow can't read (the PNG path then decides, as before)."""
        if self.image_format == "jpeg":
            try:
                return _jpeg_at(png, size, self.jpeg_quality)
            except Exception:  # noqa: BLE001 - not an image Pillow reads
                pass
        return ""

    def _messages(self, task: str, w: int, h: int, turns: list, pinned: str = "") -> list:
        """System + task, then one user turn per observation and one assistant turn per reply. Old screenshots are
        replaced by a placeholder `fold` at a time, so the prefix stays identical for several turns."""
        if self.plan_mode:
            sys_text = self.system or plans.PLAN_SYSTEM
            if self.strict_done:
                sys_text = plans.strict_system(sys_text)
            sys_text = plans.fit_system(sys_text, *self._plan_can()).format(
                w=w, h=h, coords=COORDS[self.coords], batch=self.plan_max)
            if self.on_auth_handoff is not None:
                sys_text += ("\nUse the signed-in session when available. Continue through ordinary sign-in "
                             "navigation, including a known account choice. When the next step needs the person "
                             "to enter private information, approve a passkey or complete a verification challenge, "
                             "end the plan with auth_handoff. The person completes it in the app.")
            if self.progress_note:
                sys_text += plans.PROGRESS_NOTE
            sys_text += REQUIREMENTS_NOTE.format(action='a type_value step (ref "R1.ticker")')
        else:
            sys_text = (self.system or SYSTEM).format(w=w, h=h, coords=COORDS[self.coords], batch=self.max_batch or "several")
        if not self.native_tools:
            sys_text += PLAN_JSON_NOTE if self.plan_mode else JSON_NOTE
        if self.tools and not self.plan_mode:
            sys_text += "\n" + self._tools_prompt()
        n_img = sum(len(t.get("pngs") or [t["png_b64"]]) for t in turns if t["role"] == "user")
        excess = max(0, n_img - self.image_max) if self.image_max is not None else 0
        # round up to a whole chunk, but never past the newest screenshot: with image_max below fold a whole chunk
        # used to drop every screenshot on some turns, and the model spent those turns asking for one
        chunk = max(1, min(self.fold, self.image_max or 1))
        drop = min(-(-excess // chunk) * chunk, n_img - 1) if excess else 0
        msgs, seen, first = [{"role": "system", "content": sys_text}], 0, True
        for t in turns:
            if t["role"] == "user":
                parts = [{"type": "text", "text": f"Task: {task}" + (f"\n\n{pinned}" if pinned else "")}] if first else []
                first = False
                if t.get("note"):
                    parts.append({"type": "text", "text": t["note"]})
                for text in t.get("results") or []:
                    parts.append({"type": "text", "text": text})
                if t.get("pinned"):
                    parts.append({"type": "text", "text": t["pinned"]})
                pngs = t.get("pngs") or [t["png_b64"]]
                for j, b64 in enumerate(pngs):
                    seen += 1
                    if len(pngs) > 1:
                        parts.append({"type": "text", "text": f"(screenshot after action {j + 1})"})
                    if seen <= drop:
                        parts.append({"type": "text", "text": "(older screenshot omitted)"})
                    elif self.history_scale and seen < n_img:
                        parts.append({"type": "image_url", "image_url": {"url": self._scaled_url(b64)}})
                    else:
                        parts.append({"type": "image_url", "image_url": {"url": self._image_url(b64)}})
                msgs.append({"role": "user", "content": parts})
            else:
                msgs.append({"role": "assistant", "content": t["text"]})
        return msgs

    def _scaled_url(self, b64: str) -> str:
        """An older kept screenshot at history_scale of its size, in image_format."""
        key = (b64, self.history_scale, self.image_format)
        out = self._scaled.get(key)
        if out is None:
            from PIL import Image
            im = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
            im = im.resize((max(1, round(im.width * self.history_scale)), max(1, round(im.height * self.history_scale))),
                           Image.LANCZOS)
            buf = io.BytesIO()
            if self.image_format == "jpeg":
                im.save(buf, format="JPEG", quality=self.jpeg_quality)
            else:
                im.save(buf, format="PNG")
            out = base64.b64encode(buf.getvalue()).decode()
            if len(self._scaled) >= 32:
                self._scaled.pop(next(iter(self._scaled)))
            self._scaled[key] = out
        return f"data:image/{'jpeg' if self.image_format == 'jpeg' else 'png'};base64," + out

    def _image_url(self, b64: str) -> str:
        if isinstance(b64, _Jpeg):
            return "data:image/jpeg;base64," + b64
        if self.image_format != "jpeg":
            return "data:image/png;base64," + b64
        out = self._jpeg.get(b64)
        if out is None:
            try:
                out = jpeg_b64(b64, self.jpeg_quality)
            except Exception:                         # not an image Pillow reads: send it as it came, never fail a turn
                out = ""
            if len(self._jpeg) >= 32:                 # more than any prompt keeps; the oldest goes first
                self._jpeg.pop(next(iter(self._jpeg)))
            self._jpeg[b64] = out
        return "data:image/jpeg;base64," + out if out else "data:image/png;base64," + b64

    def _tools_prompt(self) -> str:
        """The system-prompt lines for the extra tools. Without native tool calls the model gets no tool specs, so it
        is told each tool's parameters and the JSON form to write, which `_named_calls` reads."""
        if self.native_tools:
            return "Besides `computer` you have: " + "; ".join(f"`{t.name}` ({t.description})"
                                                               for t in self.tools.values())
        lines = ['Besides `computer` you have these tools. Call one by writing {"name": "<tool>", "arguments": {...}}:']
        lines += [f"- {t.name}: {t.description} Parameters: {json.dumps(t.parameters)}" for t in self.tools.values()]
        return "\n".join(lines)

    # ------------------------------------------------------------ turn API (used by run() and by benchmark adapters)
    def begin(self, task: str, png: bytes) -> Episode:
        w, h = png_size(png)
        mw, mh = self._size(w, h)
        ep = Episode(task, w, h, mw, mh, requirements=Requirements(watch=watches(task)))
        ep.turns.append({"role": "user", "pngs": [self._shot(ep, png)]})
        return ep

    def feed(self, ep: Episode, plan: Plan, pngs: list[bytes], results: list[str] | None = None,
             note: str | None = None) -> None:
        """Record the turn: the model's reply, then the tool results (text) and the screenshot(s) taken after its
        actions. `note` is text the model reads with them (an action the person did not allow)."""
        ep.turns.append({"role": "assistant", "text": "\n".join(plan.reply) or "(no action)"})
        keep = pngs if self.screenshot_each_action else pngs[-1:]
        encoded = []
        for png in keep:
            self._frame_size(ep, png)
            encoded.append(self._shot(ep, png))
        turn = {"role": "user", "pngs": encoded}
        if results:
            turn["results"] = list(results)
        if plan.cut_off:            # a thinking model ran out of tokens mid-reasoning on 22% of turns (docs/benchmarks.md)
            turn["note"] = CUT_OFF_NOTE
        if note:
            turn["note"] = note
        ep.turns.append(turn)
