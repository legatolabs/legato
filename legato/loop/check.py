"""Trying a model the way a run uses it (`legato setup` and `legato doctor`): one call with the agent's own prompt,
the test screenshot and a tool call that should click its red square.

Public as legato.config.check_model too (legato/__init__.py puts it there): it lives here, beside the harness it
runs, so legato.config does not import the loop that reads it."""
from __future__ import annotations

import re

from legato.claude_code import using
from legato.config import TEST_TARGET, TEST_TASK, check_image, click_convention, vision_models
from legato.loop.harness import Harness, _named_calls
from legato.model import PolicyError


def check_model(model: str, base_url: str, api_key: str = "", timeout_s: float = 60.0) -> dict:
    """Try what a run needs, with the agent's own prompt: one screenshot (the test image) and a tool call that clicks
    its red square. One model call when all is well; up to two more to say what is wrong.

    {"ok": can a run use it, "answers", "images": True | False | None (can't tell), "tool_calls": "native" | "json"
    (it takes none, so Legato asks for JSON in the reply) | None, "coords": "pixels" | "norm1000" | None (where its
    click landed), "coords_default": what Legato uses for this model's name, "click": [x, y] | None, "seconds",
    "reply", "error", "fix": one line, or None}. "sees_images" is "images" under its older name."""
    out: dict = {"ok": False, "model": model, "base_url": base_url, "answers": False, "images": None, "tool_calls": None,
                 "coords": None, "coords_default": None, "click": None, "seconds": None, "reply": "", "error": None,
                 "fix": None, "sees_images": None}
    try:
        h = Harness(model, base_url, api_key or "", step_timeout_s=timeout_s, retries=0, max_batch=1)
        out["coords_default"] = h.coords
        with using(h.client):
            ep = h.begin(TEST_TASK, check_image())
            try:
                plan = h.decide(ep)              # falls back to JSON actions by itself when tool calls are refused
                calls = _named_calls(plan.rec)
                if not calls and h.native_tools:     # it answered in words: ask once more, for JSON in the reply
                    h.native_tools = False
                    again = h.decide(ep)
                    if _named_calls(again.rec):
                        plan, calls = again, _named_calls(again.rec)
                    else:
                        h.native_tools = True
            except PolicyError as e:
                return _why_not(h, out, str(e))
    except (KeyError, ValueError) as e:
        return {**out, "error": str(e)[:300], "fix": "check the model name and the URL"}
    rec = plan.rec
    out.update(answers=True, seconds=round(rec.get("s", 0.0), 2), reply=(rec.get("content") or "").strip()[:120])
    if not calls:
        cut = rec.get("finish_reason") == "length"
        out.update(error=("it used its whole reply thinking and made no action" if cut else
                          f"it answered, but with no action Legato can run: {out['reply'] or '(an empty reply)'}"),
                   fix="choose a model that can act on a screenshot" + (f", such as {vision_models(base_url)}"
                                                                         if vision_models(base_url) else ""))
        return out
    out["tool_calls"] = "native" if h.native_tools else "json"
    xy = next((a.get("coordinate") for _, a in calls if isinstance(a.get("coordinate"), (list, tuple))), None)
    try:
        x, y = float(xy[0]), float(xy[1])
    except (TypeError, ValueError, IndexError):
        out.update(ok=True, fix="it acted, but not with a click on the test image, so where its clicks land is unchecked")
        return out
    how = click_convention(x, y)
    out.update(ok=True, click=[round(x, 3), round(y, 3)], images=True if how else None, sees_images=True if how else None)
    tx, ty = TEST_TARGET
    if how in ("pixels", "norm1000"):
        out["coords"] = how
    elif how == "fraction":
        out["fix"] = ("it gives coordinates as 0-1 fractions, which Legato does not read: its clicks will land in the "
                      "top-left corner. Choose another model")
    else:
        out["fix"] = (f"its click at [{x:g}, {y:g}] missed the test square (at [{tx}, {ty}] in pixels, [750, 250] on the "
                      "0-1000 grid): it may not see the screenshot well enough to click. Try a task, or another model")
    return out


def _why_not(h, out: dict, error: str) -> dict:
    """The call with the screenshot failed: does the model answer at all (one text-only call)? Then it is the image."""
    out["error"] = error[:300]
    names = vision_models(out["base_url"])
    if not re.search(r"HTTP (401|403|429)\b|did not answer|time limit", error):
        try:
            rec = h.client.chat([{"role": "user", "content": "Reply with the one word: ok"}], max_tokens=400,
                                temperature=0.0)
            out.update(answers=True, seconds=round(rec.get("s", 0.0), 2), reply=(rec.get("content") or "").strip()[:120])
        except PolicyError:
            pass
    if out["answers"] and re.search(r"image|vision|multi-?modal|text[- ]only|must be a string", error, re.I):
        out.update(images=False, sees_images=False,
                   fix="this model does not accept images; Legato needs a vision model"
                       + (f", for example {names}" if names else ""))
    elif out["answers"]:
        out["fix"] = ("it answers a text question but not one with a screenshot and a tool call (the error above); "
                      "Legato needs a vision model" + (f", for example {names}" if names else ""))
    elif "HTTP 404" in error or "not a valid model" in error:
        out["fix"] = "check the model's name at this provider"
    elif re.search(r"HTTP (401|403)\b", error):
        out["fix"] = "check the key"
    else:
        out["fix"] = "check the key, the model name and the URL"
    return out
