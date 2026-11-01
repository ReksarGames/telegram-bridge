import copy
import uuid

import pytest

from codex_bridge import ipc
from codex_bridge.mcp import MCPServer
from codex_bridge.rpc import RPCError
from codex_bridge.security import Rejected
from conftest import activate


@pytest.fixture
def connection(controller, monkeypatch):
    c = controller
    original = copy.deepcopy(c.rpc.thread)
    target = {**copy.deepcopy(original), "id": str(uuid.uuid4()), "sessionId": str(uuid.uuid4()),
              "status": {"type": "active"}, "turns": [{"id": "connecting-turn", "status": "inProgress", "items": []}]}
    state = {"old": original, "target": target, "loaded": [original["id"], target["id"]], "missing_old": False}

    async def call(method, params, **kwargs):
        c.rpc.calls.append((method, params))
        if method == "thread/loaded/list":
            return {"data": list(state["loaded"])}
        if method == "thread/queue/list":
            return {"data": c.rpc.queue}
        thread = original if params["threadId"] == original["id"] else target
        if thread is original and state["missing_old"]:
            raise RPCError("missing", {"code": -32600, "message": "thread is not loaded"})
        if method in {"thread/read", "thread/resume"}:
            result = copy.deepcopy(thread)
            result["turns"] = []
            return {"thread": result}
        if method == "thread/turns/list":
            return {"data": copy.deepcopy(thread["turns"]), "nextCursor": None}
        pytest.fail("Unexpected RPC: " + method)

    monkeypatch.setattr(c.rpc, "call", call)

    async def local_call(path, op, data=None, **kwargs):
        ipc.validate({"op": op, "data": data or {}})
        return await c.handle(op, data or {}, local=True)

    monkeypatch.setattr(ipc, "call", local_call)
    state["client"] = MCPServer()
    state["args"] = {"cwd": original["cwd"], "thread_id": target["id"]}
    return state


async def test_connect_after_clear_recovers_idle_binding_resumes_queue_and_keeps_history(controller, connection):
    c, s = controller, connection
    before_b = c.store.project("b")
    c.store.state("a", "unknown")
    c.store.db.execute("UPDATE projects SET paused=1 WHERE id='a'")
    queued = c.store.enqueue("a", "waiting telegram task", None)
    stale = c.request(c.store.project("a"), "new", {})
    result = await s["client"].call_tool("bridge_connect", s["args"])
    assert result["connected"] and result["thread"] == s["target"]["id"]
    assert result["state"] == "running" and result["turn"] == "connecting-turn" and not result["paused"]
    assert s["client"].project == c.store.setting("selected") == "a"
    assert c.store.project("b") == before_b
    assert c.store.db.execute("SELECT state FROM tasks WHERE id=?", (queued,)).fetchone()[0] == "queued"
    assert c.store.db.execute("SELECT COUNT(*) FROM sessions WHERE project='a'").fetchone()[0] == 2
    assert c.store.db.execute("SELECT state FROM requests WHERE token=?", (stale,)).fetchone()[0] == "stale"
    assert not any(method in {"turn/interrupt", "thread/archive", "thread/start", "thread/queue/delete"} for method, _ in c.rpc.calls)
    await c.on_event({"method": "turn/completed", "params": {"threadId": result["thread"], "turn": {"id": "connecting-turn", "status": "completed", "items": []}}})
    assert c.store.project("a")["state"] == "idle"
    assert c.store.claim("a")["id"] == queued


async def test_connect_replaces_missing_inactive_old_chat(controller, connection):
    s = connection
    s["missing_old"] = True
    s["loaded"].remove(s["old"]["id"])
    controller.store.state("a", "unknown")
    assert (await s["client"].call_tool("bridge_connect", s["args"]))["connected"]


async def test_repeated_connect_keeps_active_task_and_pending_approvals(controller, connection):
    c, s = controller, connection
    c.store.bind("a", s["target"])
    task = activate(c)
    s["target"]["turns"][0]["id"] = "turn-1"
    c.store.state("a", "waiting_approval", "turn-1")
    token = c.request(c.store.project("a"), "approval", {}, 11)
    for _ in range(2):
        assert (await s["client"].call_tool("bridge_connect", s["args"]))["connected"]
    assert c.store.active("a")["id"] == task
    assert c.store.project("a")["state"] == "waiting_approval"
    assert c.store.db.execute("SELECT state FROM requests WHERE token=?", (token,)).fetchone()[0] == "pending"


@pytest.mark.parametrize("problem", ["old_busy", "old_queue", "unknown_task", "foreign_runtime", "wrong_cwd", "fork", "other_project", "bad_uuid", "bad_live_session"])
async def test_connect_never_discards_uncertain_work_or_changes_wrong_binding(controller, connection, problem):
    c, s = controller, connection
    if problem == "old_busy": s["old"]["status"] = {"type": "active"}
    if problem == "old_queue": c.rpc.queue = [{"id": "keep-native-message"}]
    if problem == "unknown_task":
        task = c.store.enqueue("a", "possibly delivered", None)
        c.store.task_state(task, "unknown")
        c.store.state("a", "unknown")
    if problem == "foreign_runtime": s["loaded"].remove(s["target"]["id"])
    if problem == "wrong_cwd": s["target"]["cwd"] = str(c.config.projects[1].path)
    if problem == "fork": s["target"]["forkedFromId"] = "parent"
    if problem == "other_project": c.store.bind("b", s["target"])
    if problem == "bad_uuid": s["args"]["thread_id"] = "not-a-session"
    if problem == "bad_live_session":
        original_call = c.rpc.call
        async def changed(method, params, **kwargs):
            result = await original_call(method, params, **kwargs)
            if method == "thread/resume": result["thread"]["sessionId"] = "unexpected-session"
            return result
        c.rpc.call = changed
    previous = c.store.project("a")
    with pytest.raises(Rejected):
        await s["client"].call_tool("bridge_connect", s["args"])
    assert c.store.project("a")["thread"] == previous["thread"]
    assert c.store.project("a")["paused"] == previous["paused"]
    assert not any(method in {"turn/interrupt", "thread/archive", "thread/start", "thread/queue/delete"} for method, _ in c.rpc.calls)


async def test_connect_finds_current_active_chat_without_cached_environment(controller, connection, monkeypatch):
    s = connection
    monkeypatch.setenv("CODEX_THREAD_ID", s["old"]["id"])
    result = await s["client"].call_tool("bridge_connect", {"cwd": s["args"]["cwd"]})
    assert result["thread"] == s["target"]["id"]


async def test_connect_rejects_ambiguous_live_chats(controller, connection):
    s = connection
    s["old"]["status"] = {"type": "active"}
    with pytest.raises(Rejected, match="this turn's CODEX_THREAD_ID"):
        await s["client"].call_tool("bridge_connect", {"cwd": s["args"]["cwd"]})


async def test_connect_matches_subdirectory_and_rejects_wrong_project(controller, connection):
    s = connection
    subdirectory = controller.config.projects[0].path / "src"
    subdirectory.mkdir()
    with pytest.raises(Rejected, match="registered project"):
        await s["client"].call_tool("bridge_connect", {**s["args"], "project": "b"})
    assert (await s["client"].call_tool("bridge_connect", {**s["args"], "cwd": str(subdirectory)}))["connected"]


async def test_gateway_cannot_connect(controller, connection):
    with pytest.raises(Rejected, match="locally only"):
        await controller.handle("mcp_connect", {"project": "a", "thread": connection["target"]["id"]})
    assert not controller.rpc.calls
