import asyncio
import json
from dataclasses import replace

import pytest

from conftest import update
from codex_bridge import ipc
from codex_bridge.mcp import MCPServer
from codex_bridge.mcp_controller import MCPController
from codex_bridge.security import Rejected


@pytest.fixture
def bridge(controller):
    bridge = MCPController(replace(controller.config, backend="mcp"), controller.user_id, controller.store)
    bridge.rpc = controller.rpc
    return bridge


@pytest.fixture
def client(bridge, monkeypatch):
    async def call(path, op, data=None, **kwargs):
        ipc.validate({"op": op, "data": data or {}})
        return await bridge.handle(op, data or {}, local=True)
    monkeypatch.setattr(ipc, "call", call)
    return MCPServer("a")


async def test_receive_reply_clear_and_second_client(bridge, client):
    original = bridge.store.project("a")
    await bridge.handle("update", {"update": update("Первая задача", 1)})
    received = await client.call_tool("bridge_receive", {"wait_seconds": 0})
    task = received["task"]
    assert task["text"] == "Первая задача" and not received["already_claimed"]
    assert (await client.call_tool("bridge_receive", {}))["already_claimed"]
    other = MCPServer("a")
    blocked = await other.call_tool("bridge_receive", {"wait_seconds": 0})
    assert blocked["blocked"] and blocked["task"] is None
    with pytest.raises(Rejected):
        await other.call_tool("bridge_reply", {"task_id": task["id"], "text": "wrong client"})
    await client.call_tool("bridge_reply", {"task_id": task["id"], "text": "Готово"})
    with pytest.raises(Rejected):
        await client.call_tool("bridge_reply", {"task_id": task["id"], "text": "duplicate"})
    assert bridge.store.db.execute("SELECT text FROM tasks WHERE id=?", (task["id"],)).fetchone()[0] is None
    await bridge.command(bridge.current(), "/clear")
    assert bridge.store.project("a")["thread"] == original["thread"]
    await bridge.handle("update", {"update": update("Вторая задача", 2)})
    assert (await other.call_tool("bridge_receive", {"wait_seconds": 0}))["task"]["text"] == "Вторая задача"
    assert not bridge.rpc.calls
    assert "Готово" in str(await bridge.handle("events", {}))


async def test_project_selection_and_reply_stay_bound(bridge, client):
    await bridge.handle("update", {"update": update("project a", 1)})
    task = (await client.call_tool("bridge_receive", {"wait_seconds": 0}))["task"]
    await bridge.handle("update", {"update": update("/project b", 2)})
    await bridge.handle("update", {"update": update("project b", 3)})
    await client.call_tool("bridge_reply", {"task_id": task["id"], "text": "answer a"})
    notices = await bridge.handle("events", {})
    assert next(n for n in notices if "answer a" in n["text"])["project"] == "a"
    with pytest.raises(Rejected):
        await bridge.command(bridge.current(), "/project missing")
    assert bridge.current()["id"] == "b"


async def test_pause_cancel_progress_and_recovery(bridge, client):
    await bridge.handle("update", {"update": update("task", 1)})
    await bridge.command(bridge.current(), "/pause")
    assert (await client.call_tool("bridge_receive", {"wait_seconds": 0}))["task"] is None
    await bridge.command(bridge.current(), "/resume")
    task = (await client.call_tool("bridge_receive", {"wait_seconds": 0}))["task"]
    await client.call_tool("bridge_reply", {"task_id": task["id"], "text": "working", "state": "progress"})
    assert bridge.store.active("a")
    await bridge.command(bridge.current(), "/cancel")
    assert (await client.call_tool("bridge_status", {}))["cancel_requested"]
    await client.call_tool("bridge_reply", {"task_id": task["id"], "text": "stopped safely", "state": "cancelled"})
    assert not bridge.store.active("a")
    await bridge.handle("update", {"update": update("uncertain", 2)})
    task = (await client.call_tool("bridge_receive", {"wait_seconds": 0}))["task"]
    bridge.store.recover()
    blocked = await client.call_tool("bridge_receive", {"wait_seconds": 0})
    assert blocked["blocked"] and blocked["task"] is None
    with pytest.raises(Rejected):
        await client.call_tool("bridge_reply", {"task_id": task["id"], "text": "unverified"})
    with pytest.raises(Rejected):
        await bridge.handle("reconcile", {"project": "a"}, local=True)


async def test_replies_are_atomic_and_secret_checked(bridge, client, monkeypatch):
    await bridge.handle("update", {"update": update("task", 1)})
    task = (await client.call_tool("bridge_receive", {"wait_seconds": 0}))["task"]
    with pytest.raises(Rejected):
        await client.call_tool("bridge_reply", {"task_id": task["id"], "text": "password=private-value"})
    count = bridge.store.db.execute("SELECT COUNT(*) FROM notices").fetchone()[0]
    def fail(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(bridge.store, "task_state", fail)
    with pytest.raises(OSError):
        await client.call_tool("bridge_reply", {"task_id": task["id"], "text": "not delivered"})
    assert bridge.store.db.execute("SELECT COUNT(*) FROM notices").fetchone()[0] == count
    assert bridge.store.active("a")["state"] == "running"


@pytest.mark.parametrize("op", ["mcp_connect", "mcp_projects", "mcp_receive", "mcp_reply", "mcp_status"])
async def test_gateway_cannot_use_mcp_operations(bridge, op):
    with pytest.raises(Rejected, match="locally only"):
        await bridge.handle(op, {"project": "a"})


async def test_connect_mcp_project_resumes_without_codex_and_protects_claims(bridge, client):
    path = str(bridge.config.projects[0].path)
    await bridge.command(bridge.current(), "/pause")
    bridge.store.state("a", "unknown")
    connected = await client.call_tool("bridge_connect", {"cwd": path})
    assert connected["connected"] and connected["state"] == "idle" and not connected["paused"]
    await bridge.handle("update", {"update": update("owned work", 10)})
    task = (await client.call_tool("bridge_receive", {"wait_seconds": 0}))["task"]
    assert (await client.call_tool("bridge_connect", {"cwd": path}))["connected"]
    with pytest.raises(Rejected, match="Another client"):
        await MCPServer("a").call_tool("bridge_connect", {"cwd": path})
    assert bridge.store.active("a")["id"] == task["id"]
    bridge.store.recover()
    with pytest.raises(Rejected, match="unfinished work"):
        await client.call_tool("bridge_connect", {"cwd": path})
    assert not bridge.rpc.calls


@pytest.mark.parametrize("args", [{"wait_seconds": -1}, {"wait_seconds": 31}, {"wait_seconds": True}, {"wait_seconds": "1"}, {"project": []}, {"unexpected": 1}])
async def test_receive_validates_untrusted_arguments(client, args):
    with pytest.raises(Rejected):
        await client.call_tool("bridge_receive", args)


async def test_protocol_discovery_help_errors_and_prompt_privacy(client):
    response = await client.request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert response["result"]["protocolVersion"] == "2025-06-18"
    assert "instructions" in response["result"]
    tools = await client.request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert {t["name"] for t in tools["result"]["tools"]} >= {"bridge_receive", "bridge_reply", "bridge_commands"}
    help = await client.request({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "bridge://commands"}})
    assert "attach PROJECT --current" in help["result"]["contents"][0]["text"]
    assert await client.request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    response = await client.request({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "bridge_reply", "arguments": {"text": "secret"}}})
    assert response["result"]["isError"]
    assert "secret" not in json.dumps(response)
    assert (await client.request([]))["error"]["code"] == -32600


async def test_wait_does_not_block_status(client):
    waiting = asyncio.create_task(client.call_tool("bridge_receive", {"wait_seconds": 1}))
    try:
        assert (await asyncio.wait_for(client.call_tool("bridge_status", {}), .5))["id"] == "a"
        assert (await waiting)["task"] is None
    finally:
        waiting.cancel()


async def test_channel_pushes_without_model_polling_and_survives_clear(bridge, client):
    channel = MCPServer("a", channel=True)
    initialized = await channel.request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert initialized["result"]["capabilities"]["experimental"] == {"claude/channel": {}, "claude/channel/permission": {}}
    events = asyncio.Queue()
    pushing = asyncio.create_task(channel.push(events.put_nowait))
    try:
        await bridge.handle("update", {"update": update("automatic task", 1)})
        event = await asyncio.wait_for(events.get(), 2)
        assert event["method"] == "notifications/claude/channel"
        assert event["params"]["content"] == "automatic task"
        task_id = event["params"]["meta"]["task_id"]
        with pytest.raises(Rejected, match="automatically"):
            await channel.call_tool("bridge_receive", {"wait_seconds": 0})
        await bridge.command(bridge.current(), "/cancel")
        event = await asyncio.wait_for(events.get(), 2)
        assert "Cancellation requested" in event["params"]["content"]
        assert event["params"]["meta"]["task_id"] == task_id
        await channel.call_tool("bridge_reply", {"task_id": task_id, "text": "stopped", "state": "cancelled"})
        await bridge.command(bridge.current(), "/clear")
        await bridge.handle("update", {"update": update("after clear", 2)})
        event = await asyncio.wait_for(events.get(), 2)
        assert event["params"]["content"] == "after clear"
        assert event["params"]["meta"]["project"] == "a"
        await asyncio.sleep(.6)
        assert events.empty()
    finally:
        pushing.cancel()
        await asyncio.gather(pushing, return_exceptions=True)
