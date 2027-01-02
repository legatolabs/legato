"""Reading the model's reply: the `computer` tool it calls, the calls it made (native or written as JSON in
its text), and what it said when it ended."""
from __future__ import annotations

import json
import re

from legato.actions import Action
from legato.loop import plan as plans
from legato.tools import ToolCall


CLAUDE_STYLE_ACTIONS = ["left_click", "right_click", "double_click", "triple_click", "left_click_drag", "type", "key",
                        "scroll", "wait", "done", "fail"]


def computer_tool(actions: list[str] | None = None) -> dict:
    """The `computer` tool in OpenAI function format, with Claude computer-use action names."""
    return {"type": "function", "function": {
        "name": "computer",
        "description": "Act on the desktop: click, type, press keys, scroll, wait, or finish.",
        "parameters": {"type": "object", "required": ["action"], "properties": {
            "action": {"type": "string", "enum": actions or CLAUDE_STYLE_ACTIONS},
            "coordinate": {"type": "array", "items": {"type": "number"}, "description": "[x, y]"},
            "end_coordinate": {"type": "array", "items": {"type": "number"}, "description": "[x, y] for left_click_drag"},
            "text": {"type": "string"}, "keys": {"type": "string"},
            "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
            "amount": {"type": "integer"}}}}}


_NO_TOOLS = re.compile(r"support\w* (for )?(tool|function)|(tool|function)[\w \"'`-]{0,40}(not|un)\s?support|"
                       r"enable-auto-tool-choice|tool-call-parser", re.I)


def no_tool_calls(error: str) -> bool:
    """Does a failed call's error say the model or server takes no tool calls (OpenRouter's "No endpoints found that
    support tool use", vLLM without a tool-call parser, Ollama's "does not support tools")? Harness then asks for
    the actions as JSON in the reply (native_tools=False) instead."""
    return bool(_NO_TOOLS.search(error or "")) and not re.search(r"HTTP (401|403|429)\b", error or "")


def _text_calls(text: str, names: tuple = (), _retry: bool = False) -> list:
    """(tool name, arguments) pairs written as top-level {...} objects in a reply's text, in order. An object with an
    "action" is a `computer` call; {"name": n, "arguments": {...}} is a call to tool n, if n is in `names`;
    {"tool": n, ...} is a call to tool n with the other fields, or, if n is a screen action, done or fail, a `computer`
    call with that action. Calls written as <invoke> blocks are read instead where there are any."""
    invoked = plans._invoked(text)
    if invoked:
        return [(n, a) for n, a in invoked if n in names or (n == "computer" and "action" in a)]
    out, depth, start = [], 0, None
    for i, ch in enumerate(text):
        if ch == "{":
            depth, start = depth + 1, (i if depth == 0 else start)
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                try:
                    a = json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    continue
                if isinstance(a, dict):
                    if "action" not in a and a.get("name") in names and isinstance(a.get("arguments"), dict):
                        out.append((a["name"], a["arguments"]))
                        continue
                    if "action" not in a and isinstance(a.get("tool"), str):
                        # the shape past calls are written back in ({"tool": "bash", ...}), which models copy
                        name = a["tool"]
                        rest = a["arguments"] if isinstance(a.get("arguments"), dict) else \
                            {k: v for k, v in a.items() if k != "tool"}
                        if name in names:
                            out.append((name, rest))
                        elif name.lower() in CLAUDE_STYLE_ACTIONS:
                            out.append(("computer", {"action": name.lower(), **rest}))
                        continue
                    a = a.get("arguments", a) if "action" not in a else a
                    if isinstance(a, dict) and "action" in a:
                        out.append(("computer", a))
    if depth and start is not None and not _retry:
        # An object left open before the model's own closing tags, e.g. Qwen3.8-27B's
        # '{"action": "left_click", "coordinate": [806, 155] </parameter> </function> </tool_call>': the action is
        # complete but for its braces (12 of 866 executor turns did nothing for this).
        tail = text[start:]
        cut = min((tail.find(t) for t in ("</parameter>", "</function>", "</tool_call>") if t in tail), default=-1)
        if cut > 0:
            out += _text_calls(tail[:cut].rstrip().rstrip(",") + "}" * depth, names, _retry=True)
    return out


def _named_calls(rec: dict, names: tuple = ()) -> list:
    """(tool name, arguments) pairs from a reply, in the order the model gave them: calls written as JSON in the text,
    then the native tool_calls. A model that writes two steps and calls the tool for the third means all three.
    `names` are the extra tools that may be called from the text."""
    native = []
    for tc in rec.get("tool_calls") or []:
        fn = tc.get("function") or {}
        a = fn.get("arguments")
        if isinstance(a, str):
            try:
                a = json.loads(a)
            except json.JSONDecodeError:
                continue
        if isinstance(a, dict):
            native.append((fn.get("name") or "computer", a))
    content = rec.get("content") or ""
    if isinstance(content, list):
        content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
    written = [c for c in _text_calls(content, names) if c not in native]   # the same call said and made: once
    return written + native


def _said(text: str) -> str:
    """What a reply says before the calls written in it. It is all that is left of a screen once its screenshot is
    dropped from the history."""
    return re.split(r"\{|<invoke ", text, maxsplit=1)[0].strip()


def _calls(rec: dict) -> list:
    """Tool-call argument dicts from a reply, in the order the model gave them (see `_named_calls`)."""
    return [a for _, a in _named_calls(rec)]


def _progress(rec: dict) -> str | None:
    """The `progress` line of a reply's plan call, if any."""
    for c in rec.get("tool_calls") or []:
        f = c.get("function") or {}
        if f.get("name") != "plan":
            continue
        try:
            args = json.loads(f.get("arguments") or "{}")
        except ValueError:
            continue
        if isinstance(args, dict) and isinstance(args.get("progress"), str) and args["progress"].strip():
            return args["progress"].strip()
    return None


# Added to a task that asks for information, so the answer comes back in done's text (legato.run, `legato run` and
# desktop_run_task add it to every task; Harness.run to one whose words ask).
ANSWER_NOTE = ("\n\nIf the task asks for information, finish with done and put the answer itself in done's text "
               "(the number, name or sentence asked for). If any part of the task couldn't be done, finish with fail "
               "and say what didn't work.")


# words that ask for an answer: a done without one then gets one more turn (Harness(ask_answer=...))
_ASKS = re.compile(r"\?|\b(tell me|what|which|who|whose|when|where|why|how (many|much|long|old|far|big)|find out|"
                   r"look up|check (if|whether)|is there|are there)\b", re.I)


def asks_for_information(task: str) -> bool:
    """Does `task` ask for an answer ("what is ...", "tell me ...", "how many ...")? A guess from its words: a wrong
    yes costs one more model call, and only after a done that came without text."""
    return bool(_ASKS.search(task.replace(ANSWER_NOTE, "")))


def _answer(rec: dict, actions: list) -> str:
    """What the model said when it ended: the text of its done (or fail) step, else its reply without the tool calls
    some models write into it."""
    said = [a.text for a in actions if isinstance(a, Action) and a.done and a.text]
    if not said:
        try:
            said = [st["text"] for st in plans.plan_steps(rec) or []
                    if st.get("action") in ("done", "fail") and isinstance(st.get("text"), str) and st["text"].strip()]
        except Exception:  # noqa: BLE001 - an odd reply: fall back to its text
            said = []
    if said:
        return said[-1].strip()[:2000]
    text = rec.get("content") if isinstance(rec.get("content"), str) else ""
    text = re.sub(r"<tool_call>.*?(</tool_call>|$)|<function.*?(</function>|$)", "", text, flags=re.S)
    tools = {a.name for a in actions if isinstance(a, ToolCall)}

    def strip_call(match: re.Match) -> str:
        raw = match.group("fenced") if match.group("fenced") is not None else match.group("line")
        try:
            obj = json.loads(raw)
        except ValueError:
            return match.group()
        steps = plans.plan_steps({"content": raw}) if isinstance(obj, dict) else None
        if steps and all(isinstance(step.get("action"), str)
                     and (step["action"] in plans.STEP_ACTIONS + plans.VALUE_ACTIONS or step["action"] in tools) for step in steps):
            return ""
        return match.group()

    # A reply may itself contain JSON, including a fenced example or a multi-line object.
    text = re.sub(r"```(?:json)?[ \t]*\n?(?P<fenced>.*?)```|^[ \t]*(?P<line>\{[^\n]*\})[ \t]*$",
                  strip_call, text, flags=re.M | re.S)
    return text.strip()[:2000]
