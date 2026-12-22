import asyncio
import json
import sys
from dataclasses import replace

from conftest import update
from codex_bridge import ipc
from codex_bridge.mcp_controller import MCPController
from codex_bridge.storage import Store


async def test_mcp_stdio_roundtrip(controller):
    bridge = MCPController(replace(controller.config, backend="mcp"), controller.user_id, controller.store)
    socket = controller.config.runtime / "local.sock"
    server = await ipc.serve(socket, lambda op, data: bridge.handle(op, data, local=True))
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import asyncio,sys; from pathlib import Path; from codex_bridge.mcp import MCPServer; asyncio.run(MCPServer('a',Path(sys.argv[1])).run())", str(socket),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    async def send(rid, method, params=None):
        process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}).encode() + b"\n")
        await process.stdin.drain()

    async def receive():
        return json.loads(await asyncio.wait_for(process.stdout.readline(), 5))

    try:
        await send(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
        assert (await receive())["result"]["serverInfo"]["name"] == "telegram-bridge"
        process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        await send(2, "tools/list")
        assert "bridge_connect" in {t["name"] for t in (await receive())["result"]["tools"]}
        await send(20, "tools/call", {"name": "bridge_connect", "arguments": {"cwd": str(controller.config.projects[0].path)}})
        assert json.loads((await receive())["result"]["content"][0]["text"])["connected"]
        (controller.config.projects[0].path / 'report.md').write_text('# Document from MCP\n')
        await send(21, 'tools/call', {'name': 'bridge_send_file', 'arguments': {'path': 'report.md'}})
        assert json.loads((await receive())['result']['content'][0]['text'])['queued']
        notice = (await bridge.handle('events', {}))[0]
        assert notice['filename'] == 'report.md' and (controller.config.outbox / notice['document']).read_text() == '# Document from MCP\n'
        await bridge.handle('ack', {'id': notice['id'], 'message_id': 100})
        await send(3, "tools/call", {"name": "bridge_receive", "arguments": {"wait_seconds": 2}})
        await send(4, "ping")
        assert (await receive())["id"] == 4
        await bridge.handle("update", {"update": update("Отвечай BRIDGE_OK", 1)})
        reply = await receive()
        assert reply["id"] == 3
        task = json.loads(reply["result"]["content"][0]["text"])["task"]
        await send(5, "tools/call", {"name": "bridge_reply", "arguments": {"task_id": task["id"], "text": "BRIDGE_OK"}})
        assert "isError" not in (await receive())["result"]
        notices = await bridge.handle("events", {})
        assert any("BRIDGE_OK" in body["text"] for body in notices)
        # Cancellation must keep the transport usable and not generate a task.
        await send(6, "tools/call", {"name": "bridge_receive", "arguments": {"wait_seconds": 30}})
        process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":6}}\n')
        await send(7, "ping")
        assert (await receive())["id"] == 7
        process.stdin.write(b'not-json\n')
        await process.stdin.drain()
        assert (await receive())["error"]["code"] == -32700
    finally:
        process.stdin.close()
        await asyncio.wait_for(process.wait(), 5)
        assert process.returncode == 0
        assert not await process.stderr.read()
        server.close()
        await server.wait_closed()


async def test_mcp_runtime_recovery_without_codex(controller, monkeypatch):
    config = replace(controller.config, backend="mcp")
    async def no_codex(*args, **kwargs):
        raise AssertionError("MCP must not launch Codex or any model")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_codex)
    async def start():
        bridge = MCPController(config, controller.user_id, Store(config.state / "metadata.db"))
        running = asyncio.create_task(bridge.run())
        for _ in range(100):
            if (config.runtime / "local.sock").exists():
                try:
                    await ipc.call(config.runtime / "local.sock", "mcp_projects")
                    return bridge, running
                except OSError:
                    pass
            if running.done():
                await running
            await asyncio.sleep(.01)
        raise AssertionError("MCP runtime did not start")
    first, running = await start()
    await first.handle("update", {"update": update("do not repeat", 1)})
    await first.handle("mcp_receive", {"project": "a", "owner": "a" * 32}, local=True)
    await first.handle("update", {"update": update("still queued", 2)})
    first.stop.set()
    await running
    second, running = await start()
    try:
        state = await second.handle("mcp_status", {"project": "a"}, local=True)
        assert state["state"] == "unknown" and state["queued"] == 1
        response = await second.handle("mcp_receive", {"project": "a", "owner": "b" * 32}, local=True)
        assert response["blocked"] and response["task"] is None
    finally:
        second.stop.set()
        await running


async def test_claude_channel_stdio(controller):
    bridge = MCPController(replace(controller.config, backend="mcp"), controller.user_id, controller.store)
    socket = controller.config.runtime / "local.sock"
    server = await ipc.serve(socket, lambda op, data: bridge.handle(op, data, local=True))
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import asyncio,sys; from pathlib import Path; from codex_bridge.mcp import MCPServer; asyncio.run(MCPServer('a',Path(sys.argv[1]),channel=True).run())", str(socket),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        process.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"claude-code","version":"test"}}}\n')
        await process.stdin.drain()
        initialized = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
        assert initialized["result"]["capabilities"]["experimental"] == {"claude/channel": {}, "claude/channel/permission": {}}
        process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        await process.stdin.drain()
        # No model polling or tool call: a Telegram task becomes an inbound event.
        await bridge.handle("update", {"update": update("automatic channel task", 1)})
        event = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
        assert event["method"] == "notifications/claude/channel"
        assert event["params"]["content"] == "automatic channel task"
        tid = event["params"]["meta"]["task_id"]
        request = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "bridge_reply", "arguments": {"task_id": tid, "text": "channel answer"}}}
        process.stdin.write(json.dumps(request).encode() + b"\n")
        await process.stdin.drain()
        assert "isError" not in json.loads(await asyncio.wait_for(process.stdout.readline(), 5))["result"]
        assert "channel answer" in str(await bridge.handle("events", {}))
        # A host approval prompt reaches Telegram and the owner's button returns a verdict.
        prompt = {"jsonrpc": "2.0", "method": "notifications/claude/channel/permission_request", "params": {
            "request_id": "abcde", "tool_name": "Bash", "description": "List files", "input_preview": '{"command":"ls"}'}}
        process.stdin.write(json.dumps(prompt).encode() + b"\n")
        await process.stdin.drain()
        for _ in range(50):
            asked = [e for e in await bridge.handle("events", {}) if e.get("buttons")]
            if asked:
                break
            await asyncio.sleep(.1)
        await bridge.handle("update", {"update": update(number=2, callback=asked[0]["buttons"][0][0][1])})
        verdict = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
        assert verdict == {"jsonrpc": "2.0", "method": "notifications/claude/channel/permission", "params": {"request_id": "abcde", "behavior": "allow"}}
    finally:
        process.stdin.close()
        await asyncio.wait_for(process.wait(), 5)
        assert process.returncode == 0
        assert not await process.stderr.read()
        server.close()
        await server.wait_closed()
