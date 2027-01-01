"""After a cloud task fails, nothing starts on the person's own computer until they agree."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("mcp")
import legato  # noqa: E402
from legato.mcp_server import build_server, consent  # noqa: E402
from test_mcp import a_model, png  # noqa: E402
from test_mcp_cloud import Cloud, scripted  # noqa: E402

pytestmark = pytest.mark.skipif(consent.Resolve is None, reason="needs an mcp 2 with Resolve")
NO_CREDIT = "the cloud desktop could not start: no credit"


class Mac:
    """A server that works this computer, whose cloud fails to start while `broken`."""

    def __init__(self, monkeypatch, broken=True, **options):
        a_model(monkeypatch)
        self.ran, self.opened, self.broken, self.cloud = scripted(monkeypatch), [], broken, Cloud()
        self.server = build_server(self.screen, cloud_factory=self.start_cloud, **{"own_screen": True, **options})

    def start_cloud(self, res):
        if self.broken:
            raise RuntimeError(NO_CREDIT)
        return self.cloud(res)

    def screen(self, res):
        self.opened.append("mac")
        env = legato.attach(screenshot=lambda: png(*res), execute=lambda a: None, fixed_wait_s=0.0)
        env.name = "mac"
        return None, env

    def calls(self, *calls, answer=None, mode="legacy"):
        """Make the calls as one client. answer: what the person clicks, or None for a client that cannot ask."""
        from mcp import Client
        from mcp.types import ElicitResult
        asked = []

        async def person(context, params):
            asked.append(params.message)
            return ElicitResult(action=answer, content={} if answer == "accept" else None)

        async def go():
            async with Client(self.server, mode=mode, elicitation_callback=person if answer else None) as client:
                return [await client.call_tool(name, arguments) for name, arguments in calls]
        replies = asyncio.run(go())
        self.server.close_left()
        return replies, asked


CLOUD = ("desktop_run_task", {"task": "read the price", "cloud": True})
HERE = ("desktop_run_task", {"task": "read the price"})
OPEN = ("desktop_open", {"url": "https://example.com"})


def text(reply):
    return reply.content[0].text


@pytest.mark.parametrize("mode", ["legacy", "auto"])            # a client of 2025's protocol, and of 2026's
@pytest.mark.parametrize("call", [HERE, OPEN, ("desktop_run_task", {"task": "read the price", "wait": False})])
def test_no_opens_nothing_on_this_computer(monkeypatch, call, mode):
    mac = Mac(monkeypatch)
    (failed, refused), asked = mac.calls(CLOUD, call, answer="decline", mode=mode)
    assert failed.is_error and refused.is_error and mac.opened == [] and mac.ran == []
    assert len(asked) == 1 and NO_CREDIT in asked[0] and "your own computer" in asked[0] and "real mouse" in asked[0]
    assert ("read the price" if call[0] == "desktop_run_task" else "https://example.com") in asked[0]
    assert len(asked[0].splitlines()) == 3              # Claude Code folds a longer question
    assert NO_CREDIT in text(refused) and "has not agreed" in text(refused)


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_yes_runs_one_task_here(monkeypatch, mode):
    mac = Mac(monkeypatch)
    (_, ran, again), asked = mac.calls(CLOUD, HERE, HERE, answer="accept", mode=mode)
    assert not ran.is_error and not again.is_error and mac.ran == ["mac", "mac"]
    assert len(asked) == 1                              # one failure, one question


def test_each_failure_needs_its_own_yes(monkeypatch):
    _, asked = Mac(monkeypatch).calls(CLOUD, CLOUD, HERE, HERE, HERE, answer="accept")
    assert len(asked) == 2


def test_a_cloud_task_that_ran_and_failed_asks_too(monkeypatch):
    mac = Mac(monkeypatch, broken=False)
    scripted(monkeypatch, status="failed")
    (_, _), asked = mac.calls(CLOUD, HERE, answer="decline")
    assert len(asked) == 1 and "it went wrong" in asked[0] and mac.opened == []


def test_a_handed_off_cloud_task_that_fails_asks_too(monkeypatch):
    mac = Mac(monkeypatch)

    async def go():
        t = (await mac.server.call_tool("desktop_run_task", {**CLOUD[1], "wait": False})).structured_content["task_id"]
        await mac.server.call_tool("desktop_task", {"task_id": t, "wait": True})
    asyncio.run(go())
    _, asked = mac.calls(HERE, answer="decline")
    assert len(asked) == 1 and mac.opened == []


def test_nothing_asks_while_the_cloud_works_or_for_the_cloud(monkeypatch):
    mac = Mac(monkeypatch, broken=False)
    (_, here, opened), asked = mac.calls(CLOUD, HERE, ("desktop_open", {}), answer="decline")
    assert not here.is_error and not opened.is_error and asked == []
    broken = Mac(monkeypatch)
    _, asked = broken.calls(CLOUD, CLOUD, answer="decline")
    assert asked == []


def test_a_client_that_cannot_ask_is_told_to_and_the_yes_from_the_chat_counts(monkeypatch):
    mac = Mac(monkeypatch)
    (_, refused, ran, after), _ = mac.calls(CLOUD, HERE, (HERE[0], {**HERE[1], "user_agreed": True}), HERE)
    assert refused.is_error and NO_CREDIT in text(refused) and "user_agreed=True" in text(refused)
    assert not ran.is_error and not after.is_error and mac.ran == ["mac", "mac"]


def test_with_mcp_1_the_coding_agent_asks_in_the_chat(monkeypatch):
    monkeypatch.setattr(consent, "Resolve", None)
    mac = Mac(monkeypatch)
    (_, refused, ran), asked = mac.calls(CLOUD, OPEN, (HERE[0], {**HERE[1], "user_agreed": True}), answer="accept")
    assert refused.is_error and "user_agreed=True" in text(refused) and not ran.is_error and asked == []


def test_a_sandbox_server_never_asks(monkeypatch):
    mac = Mac(monkeypatch, own_screen=False)
    (_, ran), asked = mac.calls(CLOUD, HERE, answer="decline")
    assert not ran.is_error and asked == []


def test_the_question_is_not_an_argument_the_model_sees(monkeypatch):
    async def go():
        return {t.name: t.input_schema["properties"] for t in await Mac(monkeypatch).server.list_tools()}
    tools = asyncio.run(go())
    for name in ("desktop_run_task", "desktop_open"):
        assert "consent" not in tools[name] and "user_agreed" in tools[name]
