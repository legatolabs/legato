"""Exercise the installed SDK, CLI, generated starter and MCP stdio server without model or cloud credentials."""
import asyncio
import base64
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

import legato

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aVcQAAAAASUVORK5CYII=")


def desktop(width, height):
    # The factory is also imported in the CLI and MCP server processes.
    def write(action):
        assert action.type == "type"
        Path("received.txt").write_text(action.text, encoding="utf-8")

    def read_file(command, timeout_s):
        assert command == "cat received.txt"
        return Path("received.txt").read_text(encoding="utf-8") + "\n[exit 0]"

    env = legato.attach(screenshot=lambda: PNG, execute=write, fixed_wait_s=0)
    env.shell = read_file
    return lambda: Path("closed").touch(), env


class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        action = {"action": "done"} if Path("received.txt").exists() else {"action": "type", "text": "wheel smoke"}
        call = {"type": "function", "id": "call", "function": {"name": "computer", "arguments": json.dumps(action)}}
        response = json.dumps({"choices": [{"message": {"content": "", "tool_calls": [call]}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


async def mcp(*, delegated: bool):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    cfg = Path(os.environ["LEGATO_CONFIG"])
    if not delegated:
        direct = cfg.with_name("direct.json")
        direct.write_text(json.dumps({"desktop": json.loads(cfg.read_text())["desktop"]}))
        cfg = direct
    params = StdioServerParameters(command=sys.executable, args=["-m", "legato", "mcp"],
                                   env={"LEGATO_CONFIG": str(cfg)})
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        hello = await client.initialize()
        first = "desktop_run_task" if delegated else "desktop_open"
        hint = f"Start a GUI task with {first}"
        assert hint in hello.instructions
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert hint in tools[first].description
        if delegated:
            result = await client.call_tool(first, {"task": "Type wheel smoke"})
            report = result.content[0].text
            assert report.startswith("status: done") and not Path("closed").exists()
            did = report.split("desktop_id: ")[1].splitlines()[0]
            exported = await client.call_tool("desktop_shell", {"desktop_id": did, "command": "cat received.txt"})
            assert exported.content[0].text == "wheel smoke\n[exit 0]"
            await client.call_tool("desktop_close", {"desktop_id": did})
            assert Path("closed").exists()
            return
        opened = await client.call_tool("desktop_open", {})
        did = opened.content[0].text.split("desktop_id: ")[1].split()[0]
        acted = await client.call_tool("desktop_act", {"desktop_id": did, "action": "type", "text": "wheel smoke"})
        assert any(item.type == "image" for item in acted.content)
        await client.call_tool("desktop_close", {"desktop_id": did})


async def mac_background_policy():
    """Check the installed resolver and the server's refusal without opening a window or requesting AX permission."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from legato.desktops.background import bundle_id_for_name

    assert bundle_id_for_name("TextEdit") == "com.apple.TextEdit"
    args = ["-m", "legato", "mcp", "--background", "--allow-app", "TextEdit"]
    async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            assert "desktop_shell" not in {tool.name for tool in (await client.list_tools()).tools}
            denied = await client.call_tool("desktop_open", {"app": "Safari"})
            assert any("not allowed" in getattr(item, "text", "") for item in denied.content)


def main():
    from legato import config
    if sys.platform in ("darwin", "win32"):
        # Use the native API directly so an unavailable power service fails this smoke test.
        from legato.desktops import power
        acquire = power._mac_activity if sys.platform == "darwin" else power._windows_activity
        release = acquire()
        try:
            other = acquire()
            other()
        finally:
            release()

    spec = f"{Path(__file__).resolve()}:desktop"
    previous = Path.cwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            os.environ["LEGATO_CONFIG"] = str(Path(tmp) / "config.json")
            if sys.platform == "darwin":
                asyncio.run(mac_background_policy())
            with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    config.save(config.Config(provider="custom", base_url=f"http://127.0.0.1:{server.server_port}/v1",
                                              model="smoke", desktop=spec))
                    subprocess.run(["legato", "init", "--yes"], check=True, timeout=30)
                    for path in ("sdk", "cli", "starter", "mcp-direct", "mcp-delegated"):
                        if path == "sdk":
                            assert legato.run("Type wheel smoke", max_steps=3).done
                        elif path.startswith("mcp-"):
                            asyncio.run(mcp(delegated=path == "mcp-delegated"))
                        else:
                            cmd = ["legato", "run", "--desktop", spec] if path == "cli" else [sys.executable, "agent.py"]
                            subprocess.run([*cmd, "Type wheel smoke"], check=True, timeout=45)
                        assert Path("received.txt").read_text(encoding="utf-8") == "wheel smoke", path
                        Path("received.txt").unlink()
                        Path("closed").unlink()
                        print(f"{path}: correct input and desktop closed")
                finally:
                    server.shutdown()
                    thread.join()
        finally:
            os.chdir(previous)


if __name__ == "__main__":
    main()
