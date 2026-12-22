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
    return MCPController(replace(controller.config, backend="mcp"), controller.user_id, controller.store)


@pytest.fixture
def client(bridge, monkeypatch):
    async def call(path, op, data=None, **kwargs):
        ipc.validate({"op": op, "data": data or {}})
        return await bridge.handle(op, data or {}, local=True)
    monkeypatch.setattr(ipc, "call", call)
    return MCPServer("a", channel=True)


def prompt(rid="abcde", preview='{"command":"git push origin main"}'):
    return {"request_id": rid, "tool_name": "Bash", "description": "Push the branch", "input_preview": preview}


async def ask(bridge, client, **kwargs):
    client.permission_request(prompt(**kwargs))
    await client.relay_permissions(lambda message: None)
    return await bridge.handle("events", {})


def button(events, index):
    return next(e for e in events if e.get("buttons"))["buttons"][0][index][1]


@pytest.mark.parametrize("index,behavior", [(0, "allow"), (1, "deny")])
async def test_decision_is_delivered_once(bridge, client, index, behavior):
    events = await ask(bridge, client)
    assert "git push origin main" in events[0]["text"] and "Push the branch" in events[0]["text"]
    data = button(events, index)
    await bridge.handle("update", {"update": update(number=1, callback=data)})
    with pytest.raises(Rejected):
        await bridge.handle("update", {"update": update(number=2, callback=data)})
    written = []
    for _ in range(3):
        await client.relay_permissions(written.append)
    assert [w["params"] for w in written] == [{"request_id": "abcde", "behavior": behavior}]
    assert written[0]["method"] == "notifications/claude/channel/permission"
    assert bridge.store.db.execute("SELECT state,payload FROM requests").fetchone()[:] == ("resolved", "{}")


async def test_only_owner_button_decides(bridge, client):
    data = button(await ask(bridge, client), 0)
    with pytest.raises(Rejected):
        await bridge.handle("update", {"update": update(number=1, uid=999, callback=data)})
    with pytest.raises(Rejected):
        await bridge.handle("update", {"update": update(number=2, callback=data[:-3] + "always")})
    # Ordinary text is a task, never an approval.
    await bridge.handle("update", {"update": update("yes abcde", 3)})
    written = []
    await client.relay_permissions(written.append)
    assert not written


async def test_other_client_and_remote_side_are_isolated(bridge, client):
    await bridge.handle("update", {"update": update(number=1, callback=button(await ask(bridge, client), 0))})
    other, written = MCPServer("a", channel=True), []
    await other.relay_permissions(written.append)
    assert not written
    for op in ("mcp_permission_request", "mcp_permission_poll"):
        with pytest.raises(Rejected):
            await bridge.handle(op, {"project": "a", "owner": client.owner}, local=False)


async def test_closed_session_and_restart_reject_button(bridge, client):
    data = button(await ask(bridge, client), 0)
    bridge.clients[client.owner] -= 60
    with pytest.raises(Rejected, match="not connected"):
        await bridge.handle("update", {"update": update(number=1, callback=data)})
    await client.relay_permissions(lambda message: None)
    bridge.epoch = "restarted"
    with pytest.raises(Rejected):
        await bridge.handle("update", {"update": update(number=2, callback=data)})


async def test_long_input_is_shown_whole_or_not_approvable(bridge, client):
    command = " ".join(f"step{i}" for i in range(900))
    events = await ask(bridge, client, preview=command)
    assert len(events) > 1 and [bool(e.get("buttons")) for e in events] == [False] * (len(events) - 1) + [True]
    assert "".join(e["text"].split("Input:\n", 1)[1] for e in events).rstrip() == command
    for e in events:
        await bridge.handle("ack", {"id": e["id"]})
    events = await ask(bridge, client, rid="bcdef", preview="x" * 12001)
    assert len(events) == 1 and not events[0].get("buttons") and "terminal" in events[0]["text"]


async def test_hidden_parts_are_announced(bridge, client):
    events = await ask(bridge, client, preview="password=hunter2 \u22ef 90 code points elided \u22ef")
    assert "hunter2" not in json.dumps(events)
    assert "secrets" in events[0]["text"] and "left out" in events[0]["text"]


async def test_duplicates_and_malformed_prompts(bridge, client):
    await ask(bridge, client)
    assert len(await ask(bridge, client)) == 1
    client.permission_request({"request_id": "abcde"})
    client.permission_request(None)
    assert not client.permissions
    assert len(await ask(bridge, client, rid="not valid")) == 1


async def test_outage_keeps_prompt_for_retry(bridge, client, monkeypatch):
    working = ipc.call
    async def broken(*args, **kwargs):
        raise OSError("controller restarting")
    monkeypatch.setattr(ipc, "call", broken)
    client.permission_request(prompt())
    with pytest.raises(OSError):
        await client.relay_permissions(lambda message: None)
    monkeypatch.setattr(ipc, "call", working)
    await client.relay_permissions(lambda message: None)
    assert button(await bridge.handle("events", {}), 0)
