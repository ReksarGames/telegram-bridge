import copy

import pytest

from conftest import activate


@pytest.mark.parametrize("state", ["idle", "running", "unknown"])
@pytest.mark.parametrize("count", [1, 3])
async def test_new_chats_in_same_folder_never_steal_or_block_telegram(controller, state, count):
    c = controller
    if state == "running":
        activate(c)
    else:
        c.store.state("a", state)
    queued = c.store.enqueue("a", "next Telegram task", None)
    old = c.store.project("a")
    for n in range(count):
        chat = {**copy.deepcopy(c.rpc.thread), "id": f"new-{n}", "sessionId": f"session-{n}"}
        await c.on_event({"method": "thread/started", "params": {"thread": chat}})
        await c.on_event({"method": "turn/started", "params": {"threadId": chat["id"], "turn": {"id": f"local-{n}"}}})
    assert c.store.project("a") == old
    assert c.store.db.execute("SELECT state FROM tasks WHERE id=?", (queued,)).fetchone()[0] == "queued"
    assert not c.rpc.calls
    assert not await c.handle("events", {})
