"""The planner of the planner-and-pointer setup: a strong model says what to do, a fast model finds where.

    planner = Planner("openai/gpt-6.1-terra", "https://openrouter.ai/api/v1", key)
    harness = Harness("bytedance/ui-tars-1.5-7b", base_url, key, coords="pixels", native_tools=False, planner=planner)
    harness.run(task, env)

How a run goes is in legato/loop/point.py.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from legato.claude_code import ClaudeCodeClient, make_client
from legato.model import PolicyConfig


@dataclass
class Planner:
    """The planning model. Any OpenAI-compatible endpoint."""
    model: str
    base_url: str
    api_key: str = ""
    max_steps: int = 10                  # actions a planner call may name
    max_tokens: int = 8192
    temperature: float | None = 0.0
    extra_body: dict | None = None       # e.g. {"reasoning": {"effort": "low"}}
    timeout_s: float = 240.0
    retries: int = 2
    client: Any = None                   # anything with .chat(messages, ...) -> record; built from the fields if None
    style: str = "point"                 # the only one: the planner names actions, the harness's model points
    notes: bool = True                   # the planner keeps notes that are given back to it at every call
    #                                      (on by default: it does not slow short tasks)
    shell_name: str = ""                 # what the harness's shell tool runs, as the planner is told ("":
    #                                      what the tool says it runs: bash, or PowerShell on Windows)
    native_tools: bool = True            # False: it is asked for JSON in its reply instead (always, for Claude Code)

    def __post_init__(self) -> None:
        if self.style != "point":
            raise ValueError(f'Planner style {self.style!r} was removed: "point" (the default) is the only one. In our '
                             'runs the executor-does-each-step style was slower and passed fewer tasks.')
        if self.client is None:
            self.client = make_client(PolicyConfig(base_url=self.base_url, model=self.model, api_key=self.api_key,
                                                   version="planner", timeout_s=self.timeout_s, retries=self.retries,
                                                   logprobs=False, token_ids=False,
                                                   extra_body=dict(self.extra_body or {})))
        if isinstance(self.client, ClaudeCodeClient):
            self.native_tools = False


def _plan_args(rec: dict) -> dict:
    for tc in rec.get("tool_calls") or []:
        fn = tc.get("function") or {}
        a = fn.get("arguments")
        if isinstance(a, str):
            try:
                a = json.loads(a)
            except ValueError:
                continue
        if isinstance(a, dict):
            return a
    text = str(rec.get("content") or "")
    i, j = text.find("{"), text.rfind("}")
    if i >= 0 and j > i:
        try:
            a = json.loads(text[i: j + 1])
            return a if isinstance(a, dict) else {}
        except ValueError:
            pass
    return {}
