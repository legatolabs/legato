"""MCP tools for long tasks on fake desktops: desktop_focus, desktop_verify, and requirements in desktop_run_task."""
from __future__ import annotations

import asyncio
import io
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("mcp")
import legato  # noqa: E402
from legato.mcp_server import build_server, file_text, seed_requirements  # noqa: E402
from test_mcp import a_model, png  # noqa: E402
from test_point import Scripted, act, at, desktop  # noqa: E402


def server(env):
    return build_server(lambda res: (None, env))


async def opened(srv) -> str:
    return (await srv.call_tool("desktop_open", {})).content[0].text.split()[1]


def test_focus_brings_a_window_up_and_names_the_open_ones_when_none_matches():
    env = legato.attach(screenshot=lambda: png(), execute=lambda a: None, fixed_wait_s=0.0)
    asked = []

    def focus_window(title):
        asked.append(title)
        return "focused Deal.xlsx - Excel" if title == "Excel" else f"not found: {title}; open windows: Excel, Mail"
    env.focus_window = focus_window
    srv = server(env)

    async def go():
        did = await opened(srv)
        r = await srv.call_tool("desktop_focus", {"desktop_id": did, "window": " Excel "})
        assert r.content[0].text == "focused Deal.xlsx - Excel"
        with pytest.raises(Exception, match="not found: Keynote; open windows: Excel, Mail"):
            await srv.call_tool("desktop_focus", {"desktop_id": did, "window": "Keynote"})
        with pytest.raises(Exception, match="name the window"):
            await srv.call_tool("desktop_focus", {"desktop_id": did, "window": " "})
    asyncio.run(go())
    assert asked == ["Excel", "Keynote"]


def test_focus_on_a_desktop_that_cannot_says_so():
    srv = server(legato.attach(screenshot=lambda: png(), execute=lambda a: None, fixed_wait_s=0.0))

    async def go():
        did = await opened(srv)
        with pytest.raises(Exception, match="focus_window is not available on this desktop"):
            await srv.call_tool("desktop_focus", {"desktop_id": did, "window": "Excel"})
    asyncio.run(go())


def test_verify_reads_the_window_and_reports_present_missing_and_close_misses():
    env = legato.attach(screenshot=lambda: png(), execute=lambda a: None, fixed_wait_s=0.0)
    env.read = lambda *, max_chars: 'window "Deck"\n- text "Ticker: KSTR"\n- text "Total 4.2m"'
    srv = server(env)

    async def go():
        did = await opened(srv)
        env.observe = lambda: pytest.fail("verify took a screenshot")
        r = await srv.call_tool("desktop_verify", {"desktop_id": did, "expect": ["4.2m", "KSTL", "Gull"]})
        assert r.content[0].text == ("1 of 3 present in the window\npresent: '4.2m'\n"
                                     "missing: 'KSTL', close miss 'KSTR'\nmissing: 'Gull'")
        with pytest.raises(Exception, match="exact strings"):
            await srv.call_tool("desktop_verify", {"desktop_id": did, "expect": []})
    asyncio.run(go())


def docx(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", f"<w:document><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:document>")
    return buf.getvalue()


def test_verify_reads_a_file_through_the_desktops_shell():
    import base64
    files = {"/tmp/memo.txt": "To: ana@example.com\nKSTL up 3%".encode(), "/tmp/deck.docx": docx("Gull &amp; Kestrel")}
    ran = []

    def shell(cmd, timeout_s=30.0):
        ran.append(cmd)
        path = cmd.split("< ")[1].split(" |")[0].strip("'")
        if path not in files:
            return "base64: No such file or directory\n[exit 1]\n"
        return base64.b64encode(files[path]).decode() + "[exit 0]\n"
    env = legato.attach(screenshot=lambda: png(), execute=lambda a: None, fixed_wait_s=0.0)
    env.shell = shell
    srv = server(env)

    async def go():
        did = await opened(srv)
        r = await srv.call_tool("desktop_verify", {"desktop_id": did, "expect": ["KSTL", "ana@example.com"],
                                                   "file": "/tmp/memo.txt"})
        assert r.content[0].text.startswith("2 of 2 present in /tmp/memo.txt")
        r = await srv.call_tool("desktop_verify", {"desktop_id": did, "expect": ["Gull & Kestrel"],
                                                   "file": "/tmp/deck.docx"})
        assert r.content[0].text.startswith("1 of 1 present")
        with pytest.raises(Exception, match="could not read /tmp/none.txt: base64: No such file"):
            await srv.call_tool("desktop_verify", {"desktop_id": did, "expect": ["x"], "file": "/tmp/none.txt"})
    asyncio.run(go())
    assert ran[0] == "base64 < /tmp/memo.txt | tr -d '\\n'"


def test_verify_on_windows_passes_the_path_as_base64(monkeypatch):
    import base64

    import legato.mcp_server as mcp_server
    path = "C:\\Deals\\a’; Remove-Item x; ’.txt"
    sent = []
    env = legato.attach(screenshot=lambda: png(), execute=lambda a: None, fixed_wait_s=0.0)
    env.shell = lambda cmd, timeout_s=30.0: sent.append(cmd) or base64.b64encode(b"KSTL").decode() + "\r\n[exit 0]\n"
    monkeypatch.setattr(mcp_server, "windows_screen", lambda e: True)
    srv = server(env)

    async def go():
        did = await opened(srv)
        return await srv.call_tool("desktop_verify", {"desktop_id": did, "expect": ["KSTL"], "file": path})
    assert asyncio.run(go()).content[0].text.startswith("1 of 1 present")
    assert "Remove-Item" not in sent[0] and base64.b64encode(path.encode()).decode() in sent[0]


def test_file_text_and_seeded_requirements():
    assert "Gull & Kestrel" in file_text(docx("Gull &amp; Kestrel"))
    split = docx('KS</w:t></w:r><w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">TL 42.10')
    assert "KSTL 42.10" in file_text(split)
    empty = docx('<w:rPr/>Gull</w:t></w:r><w:r><w:rPr><w:i/></w:rPr><w:t>Kestrel')
    assert "Gull" in file_text(empty) and "Kestrel" in file_text(empty)
    assert file_text("KSTL".encode("utf-16")) == "KSTL" and file_text(b"PK not a zip") == "PK not a zip"
    assert seed_requirements(["ticker KSTL in the deck", {"id": "send", "text": "mail it", "values": {"to": "a@b.c"}}]) \
        == [{"text": "ticker KSTL in the deck", "id": "R1"}, {"id": "send", "text": "mail it", "values": {"to": "a@b.c"}}]
    assert seed_requirements(None) == []
    with pytest.raises(Exception, match="requirement 1 needs a text"):
        seed_requirements([{"values": {}}])
    with pytest.raises(Exception, match="same id"):
        seed_requirements(["a", {"id": "R1", "text": "b"}])


def test_run_task_seeds_requirements_and_reports_each_ones_status(monkeypatch):
    """The caller's requirements are in the planner's first call; done is refused until each is verified, and the
    reply gives each one's status and evidence, refused_done and what is left unverified."""
    a_model(monkeypatch)
    import legato.agent
    from legato.delegate import Planner
    planner = Scripted([
        act("continue", {"click": "the ticker cell"}, {"type_value": "R1.ticker"}),
        act("done"),
        rec_with_requirements("done", [{"id": "R1", "status": "verified", "evidence": "cell B2 reads KSTL"}]),
        act("done"), act("done"),
    ])

    def agent_for(env, **kw):
        h = legato.Harness("small", "http://x/v1", planner=Planner("big", "http://x/v1", client=planner, style="point"))
        h.client = Scripted([at(10, 10)])
        return h
    monkeypatch.setattr(legato.agent, "agent_for", agent_for)
    log: list = []
    srv = server(desktop(log))

    async def go():
        did = await opened(srv)
        return await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": "put the ticker in", "requirements": [
            {"id": "R1", "text": "ticker in B2", "values": {"ticker": "KSTL"}}, "save the file"]})
    r = asyncio.run(go())
    first = planner.sent[0]["messages"][1]["content"][0]["text"]
    assert '- R1 [todo] ticker in B2; values: ticker="KSTL"' in first and "- R2 [todo] save the file" in first
    assert [a.text for a in log if a.type == "type"] == ["KSTL"]
    out = r.structured_content
    assert out["status"] == "done", r.content[0].text
    assert out["refused_done"] == 3 and out["unverified"] == ["R2"]
    assert out["requirements"][0] == {"id": "R1", "text": "ticker in B2", "status": "verified",
                                      "evidence": "cell B2 reads KSTL", "cancelled_by": "", "values": {"ticker": "KSTL"}}
    assert out["requirements"][1]["status"] == "todo"
    assert "unverified: R2" in r.content[0].text and "- R1 [verified] ticker in B2 (evidence: cell B2 reads KSTL)" \
        in r.content[0].text


def rec_with_requirements(status: str, items: list) -> dict:
    from test_point import call, rec
    return rec([call("act", {"status": status, "actions": [], "requirements": items})])


def test_run_task_without_a_planner_lists_requirements_in_the_task(monkeypatch):
    a_model(monkeypatch)
    import legato.agent
    from legato.harness import RunResult
    got = []

    class Agent:
        model, planner, plan_mode = "m", None, False

        def run(self, task, env, **kw):
            got.append((task, kw.get("requirements")))
            return RunResult(task, status="done", done=True, requirements=[
                {"id": "R1", "text": "a", "values": {}, "status": "todo", "evidence": "", "cancelled_by": ""}])
    monkeypatch.setattr(legato.agent, "agent_for", lambda env, **kw: Agent())
    srv = server(legato.attach(screenshot=lambda: png(), execute=lambda a: None, fixed_wait_s=0.0))

    async def go():
        did = await opened(srv)
        r = await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": "t",
                                                     "requirements": [{"text": "a", "values": {"n": "KSTL"}}]})
        plain = await srv.call_tool("desktop_run_task", {"desktop_id": did, "task": "t"})
        return r, plain
    r, plain = asyncio.run(go())
    assert "Requirements:\n- R1: a (n=KSTL)" in got[0][0] and got[0][1] == [{"text": "a", "values": {"n": "KSTL"}, "id": "R1"}]
    assert got[1][1] is None and "Requirements:" not in got[1][0]
    assert r.structured_content["unverified"] == ["R1"]
    assert "requirements" in plain.structured_content     # what the run returned is reported either way




def test_verify_on_an_attached_windows_desktop_uses_powershell():
    import base64
    sent = []
    env = legato.attach(screenshot=lambda: png(), execute=lambda a: None, fixed_wait_s=0.0,
                        powershell=lambda cmd, timeout_s=30.0: sent.append(cmd) or
                        base64.b64encode(b"KSTL").decode() + "\r\n[exit 0]\n")
    srv = server(env)

    async def go():
        did = await opened(srv)
        return await srv.call_tool("desktop_verify", {"desktop_id": did, "expect": ["KSTL"], "file": "C:\\a.txt"})
    assert asyncio.run(go()).content[0].text.startswith("1 of 1 present")
    assert "ReadAllBytes" in sent[-1] and "base64 <" not in sent[-1]


def test_verify_of_a_private_file_on_this_computer_asks_first_like_desktop_shell(monkeypatch):
    """desktop_verify(file=) on this computer reads through the shell, so ~/.ssh/id_rsa is refused under
    `legato mcp` without --yes, as `cat ~/.ssh/id_rsa` is in desktop_shell."""
    import importlib
    from legato import safety
    local_mod = importlib.import_module("legato.local")
    ran = []
    env = legato.attach(screenshot=lambda: png(), execute=lambda a: None, fixed_wait_s=0.0)
    env.shell = lambda cmd, timeout_s=30.0: ran.append(cmd) or "S1NUTA==[exit 0]\n"
    env.confirm = safety.deny
    srv = server(env)
    did = asyncio.run(opened(srv))
    monkeypatch.setattr(local_mod, "LocalEnv", type(env))     # from here this desktop counts as this computer

    def go(path):
        return asyncio.run(srv.call_tool("desktop_verify", {"desktop_id": did, "expect": ["KSTL"], "file": path}))
    with pytest.raises(Exception, match="reads private data"):
        go("/home/me/.ssh/id_rsa")
    assert ran == []
    assert go("/home/me/deal/memo.txt").content[0].text.startswith("1 of 1 present")
    assert go("/home/me/sudo guide.txt").content[0].text.startswith("1 of 1 present")   # only the path is checked
