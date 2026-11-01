import copy
import asyncio

import pytest

from conftest import activate
from codex_bridge.rpc import RPCError


@pytest.mark.parametrize("busy", [False, True])
async def test_follows_verified_new_local_chat_and_keeps_queue(controller, monkeypatch, busy):
    c = controller
    old = c.store.project("a")
    new = copy.deepcopy(c.rpc.thread)
    new.update(id="new-thread", sessionId="new-session")
    if busy:
        new.update(status={"type": "active"}, turns=[{"id": "local-turn", "status": "inProgress"}])
    async def read(thread):
        assert thread == new["id"]
        return new
    monkeypatch.setattr(c, "read_thread", read)
    original_call = c.rpc.call
    async def call(method, params, **kwargs):
        if method == "thread/resume":
            return {"thread": new}
        return await original_call(method, params, **kwargs)
    monkeypatch.setattr(c.rpc, "call", call)
    queued = c.store.enqueue("a", "next telegram task", None)
    token = c.request(old, "new", {})
    await c.on_event({"method": "thread/started", "params": {"thread": new}})
    project = c.store.project("a")
    assert (project["thread"], project["session"]) == (new["id"], new["sessionId"])
    assert project["state"] == ("running" if busy else "idle")
    assert project["turn"] == ("local-turn" if busy else None)
    assert c.store.db.execute("SELECT state FROM requests WHERE token=?", (token,)).fetchone()[0] == "stale"
    assert c.store.db.execute("SELECT 1 FROM sessions WHERE thread=?", (old["thread"],)).fetchone()
    assert c.store.db.execute("SELECT state FROM tasks WHERE id=?", (queued,)).fetchone()[0] == "queued"
    assert c.store.project("b")["thread"] == "thread-b"
    assert not any(method in {"thread/archive", "thread/start"} for method, _ in c.rpc.calls)


async def test_new_chat_does_not_take_over_uncertain_work(controller):
    c = controller
    activate(c)
    new = {**c.rpc.thread, "id": "new-thread", "sessionId": "new-session"}
    await c.on_event({"method": "thread/started", "params": {"thread": new}})
    assert c.store.project("a")["thread"] == "thread-a"
    assert c.store.project("a")["state"] == "unknown"
    assert not c.rpc.calls


async def test_new_chat_preserves_pending_native_queue(controller):
    c = controller
    c.rpc.queue = [{"id": "native-submission"}]
    new = {**c.rpc.thread, "id": "new-thread", "sessionId": "new-session"}
    await c.on_event({"method": "thread/started", "params": {"thread": new}})
    assert c.store.project("a")["thread"] == "thread-a"
    assert c.store.project("a")["state"] == "unknown"
    assert c.rpc.queue == [{"id": "native-submission"}]


@pytest.mark.parametrize("field,value", [("sessionId", "wrong-session"), ("cwd", "/wrong/project"), ("parentThreadId", "parent"), ("forkedFromId", "parent"), ("ephemeral", True)])
async def test_follow_rechecks_new_identity(controller, monkeypatch, field, value):
    c = controller
    new = {**c.rpc.thread, "id": "new-thread", "sessionId": "new-session"}
    async def read(thread):
        return {**new, field: value}
    monkeypatch.setattr(c, "read_thread", read)
    original_call = c.rpc.call
    async def call(method, params, **kwargs):
        if method == "thread/resume":
            return {"thread": new}
        return await original_call(method, params, **kwargs)
    monkeypatch.setattr(c.rpc, "call", call)
    await c.on_event({"method": "thread/started", "params": {"thread": new}})
    assert c.store.project("a")["thread"] == "thread-a"
    assert c.store.project("a")["state"] == "unknown"


@pytest.mark.parametrize("flag", ["parentThreadId", "forkedFromId", "ephemeral"])
async def test_forks_and_ephemeral_chats_are_ignored(controller, flag):
    c = controller
    new = {**c.rpc.thread, "id": "new-thread", "sessionId": "new-session", flag: True}
    await c.on_event({"method": "thread/started", "params": {"thread": new}})
    assert c.store.project("a")["thread"] == "thread-a"
    assert c.store.project("a")["state"] == "idle"
    assert not c.rpc.calls


@pytest.mark.parametrize("count", [1, 2])
async def test_discovers_other_clients_chats_and_blocks_ambiguity(controller, monkeypatch, count):
    c = controller
    c.known_threads = {"thread-a", "thread-b"}
    threads = {f"new-{i}": {**c.rpc.thread, "id": f"new-{i}", "sessionId": f"new-session-{i}"} for i in range(count)}
    original_call = c.rpc.call
    subscriptions = []
    async def call(method, params, **kwargs):
        if method == "thread/loaded/list":
            return {"data": [*c.known_threads, *threads]}
        if method in {"thread/read", "thread/resume"} and params["threadId"] in threads:
            if method == "thread/resume":
                subscriptions.append(params["threadId"])
            return {"thread": threads[params["threadId"]]}
        return await original_call(method, params, **kwargs)
    monkeypatch.setattr(c.rpc, "call", call)
    await c.discover_local_threads()
    if count == 1:
        assert c.store.project("a")["thread"] == "new-0"
        assert subscriptions == ["new-0"]
    else:
        assert c.store.project("a")["thread"] == "thread-a"
        assert c.store.project("a")["state"] == "unknown"
        assert not subscriptions
    assert set(threads) <= c.known_threads


async def test_failed_discovery_does_not_forget_new_chats(controller, monkeypatch):
    c = controller
    c.known_threads = {"thread-a"}
    async def call(method, params, **kwargs):
        if method == "thread/loaded/list":
            return {"data": ["thread-a", "new-thread"]}
        raise OSError("unavailable")
    monkeypatch.setattr(c.rpc, "call", call)
    with pytest.raises(OSError):
        await c.discover_local_threads()
    assert c.known_threads == {"thread-a"}


async def test_empty_chat_follows_then_recovers_first_completion(controller, monkeypatch):
    c = controller
    new = {**c.rpc.thread, "id": "new-thread", "sessionId": "new-session"}
    materialized = False
    async def read(thread, items_view="notLoaded"):
        if not materialized:
            assert items_view != "full", "Empty chats have no full history yet"
            raise RPCError("not ready", {"code": -32600, "message": "thread is not materialized yet"})
        return new
    original_call = c.rpc.call
    async def call(method, params, **kwargs):
        if method in {"thread/read", "thread/resume"} and params["threadId"] == new["id"]:
            return {"thread": new}
        return await original_call(method, params, **kwargs)
    monkeypatch.setattr(c, "read_thread", read)
    monkeypatch.setattr(c.rpc, "call", call)
    c.rpc.events = asyncio.Queue()
    await c.follow_local_thread(new)
    assert c.store.project("a")["thread"] == "new-thread"
    assert c.pending_subscriptions == {"a"}
    await c.subscribe_pending()
    assert c.pending_subscriptions == {"a"}
    tid = c.store.enqueue("a", "first task after clear", None)
    c.store.claim("a")
    c.store.state("a", "dispatching")
    materialized = True
    new["preview"] = "first task after clear"
    new["turns"] = [{"id": "new-turn", "status": "completed", "items": [{"type": "userMessage", "clientId": tid}, {"type": "agentMessage", "text": "done"}]}]
    await c.subscribe_pending()
    assert not c.pending_subscriptions
    await c.on_event(await c.rpc.events.get())
    assert c.store.project("a")["state"] == "idle"
    assert c.store.db.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "completed"


async def test_discovery_rejects_another_returned_id(controller, monkeypatch):
    from codex_bridge.security import Rejected
    c = controller
    c.known_threads = {"thread-a"}
    async def call(method, params, **kwargs):
        if method == "thread/loaded/list":
            return {"data": ["thread-a", "new-thread"]}
        return {"thread": {**c.rpc.thread, "id": "different-thread"}}
    monkeypatch.setattr(c.rpc, "call", call)
    with pytest.raises(Rejected, match="identity"):
        await c.discover_local_threads()
    assert c.known_threads == {"thread-a"}
    assert c.store.project("a")["thread"] == "thread-a"
