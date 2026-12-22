"""Project queues consumed by any local MCP client, without an AI runtime."""
import asyncio
import json
import re
import uuid
import time

from .controller import Controller, LABELS
from .commands import TELEGRAM_HELP
from .ipc import serve
from .security import Rejected, private_dir, safe_text

PERMISSION_TTL = 12 * 3600
CLIENT_TIMEOUT = 20


class MCPController(Controller):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.clients = {}

    def permission_rows(self, pid, owner, states):
        marks = ",".join("?" * len(states))
        rows = self.store.db.execute(f"SELECT token,state,payload FROM requests WHERE project=? AND kind='mcp_approval' AND epoch=? AND expires>? AND state IN ({marks})", (pid, self.epoch, time.time(), *states)).fetchall()
        rows = [(r["token"], r["state"], json.loads(r["payload"])) for r in rows]
        return [r for r in rows if r[2]["owner"] == owner]

    def permission_request(self, p, data):
        values = [data.get(k) for k in ("request_id", "tool_name", "description", "input_preview")]
        if not all(isinstance(v, str) for v in values) or not re.fullmatch(r"[a-km-z]{5}", values[0]):
            raise Rejected("Invalid approval request")
        rid, tool, description, preview = values
        rows = self.permission_rows(p["id"], data["owner"], ("pending", "sending"))
        if any(r[2]["request_id"] == rid for r in rows):
            return {"relayed": True}
        if len(rows) >= 20:
            raise Rejected("Too many pending approvals")
        shown = safe_text(preview, len(preview))
        heading = f"⚠️ Claude requests approval\nTool: {safe_text(tool, 100)}\n{safe_text(description, 500)}"
        if data.get("truncated"):
            self.notify(p["id"], heading + "\n\nThe request is too long to review here. Answer it in the terminal; nothing was approved automatically.", final=True)
            return {"relayed": False}
        warnings = ""
        if "code points elided" in preview:
            warnings += "\n⚠️ Part of the input was left out by Claude Code. Check the terminal if unsure."
        if shown != preview:
            warnings += "\n⚠️ Possible secrets or control characters were hidden. Check the terminal if unsure."
        # Show everything that was received before the buttons, never a silently cut command.
        chunks = [shown[i:i+2800] for i in range(0, len(shown), 2800)] or [""]
        for index, chunk in enumerate(chunks[:-1]):
            self.notify(p["id"], (heading if index == 0 else "⚠️ Approval request — continued") + f"\nPart {index+1}/{len(chunks)}\nInput:\n{chunk}", final=True)
        token = self.request(p, "mcp_approval", {"owner": data["owner"], "request_id": rid}, ttl=PERMISSION_TTL)
        part = f"\nPart {len(chunks)}/{len(chunks)}" if len(chunks) > 1 else ""
        self.notify(p["id"], f"{heading}{part}\nInput:\n{chunks[-1]}\n{warnings}", [[("✅ Allow once", f"a:{token}:yes"), ("❌ Decline", f"a:{token}:no")]])
        return {"relayed": True}

    async def callback(self, data):
        parts = data.split(":") if isinstance(data, str) and len(data) <= 64 else []
        if len(parts) != 3 or parts[0] != "a":
            return await super().callback(data)
        token, action = parts[1:]
        r = self.get_request(token, {"mcp_approval"})
        if action not in {"yes", "no"}:
            raise Rejected("Invalid approval")
        payload = json.loads(r["payload"])
        if time.monotonic() - self.clients.get(payload["owner"], float("-inf")) > CLIENT_TIMEOUT:
            raise Rejected("This Claude session is not connected; nothing was approved. Answer in the terminal")
        payload["behavior"] = "allow" if action == "yes" else "deny"
        self.store.db.execute("UPDATE requests SET state='sending',payload=? WHERE token=? AND state='pending'", (json.dumps(payload), token))
        return {}

    def project(self, data):
        pid = data.get("project")
        if not isinstance(pid, str) or pid not in {p.id for p in self.config.projects}:
            raise Rejected("Choose a registered project with bridge_projects")
        return self.store.project(pid)

    def snapshot(self, p):
        task = self.store.active(p["id"])
        return {"id": p["id"], "name": p["name"], "path": p["path"], "backend": "mcp",
                "state": p["state"], "paused": bool(p["paused"]),
                "queued": self.store.db.execute("SELECT COUNT(*) FROM tasks WHERE project=? AND state='queued'", (p["id"],)).fetchone()[0],
                "active_task": task["id"] if task else None,
                "cancel_requested": bool(task and self.store.setting("cancel:" + task["id"]))}

    async def handle(self, op, data, local=False):
        if op.startswith("mcp_"):
            if not local:
                raise Rejected("MCP operations are available locally only")
            async with self.mutex:
                if op == "mcp_projects":
                    return [self.snapshot(self.store.project(p.id)) for p in self.config.projects]
                p = self.project(data)
                if op == "mcp_status":
                    return self.snapshot(p)
                if op == 'mcp_send_file':
                    return await self.send_file(data)
                if op not in {"mcp_connect", "mcp_receive", "mcp_reply", "mcp_permission_request", "mcp_permission_poll"}:
                    raise Rejected("Unknown MCP operation")
                owner = data.get("owner")
                if not isinstance(owner, str) or len(owner) != 32:
                    raise Rejected("Invalid MCP client ID")
                try:
                    uuid.UUID(hex=owner)
                except ValueError:
                    raise Rejected("Invalid MCP client ID") from None
                if op.startswith("mcp_permission_"):
                    self.clients[owner] = time.monotonic()
                if op == "mcp_permission_request":
                    return self.permission_request(p, data)
                if op == "mcp_permission_poll":
                    delivered = data.get("delivered", [])
                    if not isinstance(delivered, list) or not all(isinstance(t, str) for t in delivered):
                        raise Rejected("Invalid approval receipt")
                    decided = []
                    for token, _, payload in self.permission_rows(p["id"], owner, ("sending",)):
                        if token in delivered:
                            self.store.db.execute("UPDATE requests SET state='resolved',payload='{}' WHERE token=?", (token,))
                        else:
                            decided.append({"token": token, "request_id": payload["request_id"], "behavior": payload["behavior"]})
                    return decided
                if op == "mcp_connect":
                    task = self.store.active(p["id"])
                    if task and (task["thread"] != owner or task["state"] != "running"):
                        raise Rejected("Another client owns unfinished work; inspect bridge_status before connecting")
                    self.store.transaction()
                    try:
                        if not task:
                            self.store.state(p["id"], "idle")
                        self.store.db.execute("UPDATE projects SET paused=0 WHERE id=?", (p["id"],))
                        self.store.setting("selected", p["id"])
                        self.store.commit()
                    except BaseException:
                        self.store.rollback()
                        raise
                    return {"connected": True, **self.snapshot(self.store.project(p["id"]))}
                if op == "mcp_receive":
                    self.store.transaction()
                    try:
                        task = self.store.active(p["id"])
                        existing = bool(task)
                        if not task:
                            task = self.store.claim(p["id"])
                            if task:
                                self.store.db.execute("UPDATE tasks SET thread=? WHERE id=?", (owner, task["id"]))
                                self.store.task_state(task["id"], "running", task["id"])
                                self.store.state(p["id"], "running", task["id"])
                                task = self.store.active(p["id"])
                        if task and (task["thread"] != owner or task["state"] != "running"):
                            result = {"task": None, "blocked": True, **self.snapshot(self.store.project(p["id"]))}
                        elif task:
                            result = {"task": {"id": task["id"], "text": task["text"], "project": p["id"], "path": p["path"]},
                                      "already_claimed": existing, "cancel_requested": bool(self.store.setting("cancel:" + task["id"]))}
                        else:
                            result = {"task": None, "blocked": bool(p["paused"] or p["state"] == "unknown")}
                        self.store.commit()
                        return result
                    except BaseException:
                        self.store.rollback()
                        raise
                task_id, state = data.get("task_id"), data.get("state", "completed")
                if not isinstance(task_id, str) or not isinstance(state, str) or state not in {"progress", "completed", "failed", "cancelled"}:
                    raise Rejected("Invalid task ID or reply state")
                text = self.valid_text(data.get("text"))
                task = self.store.active(p["id"])
                if not task or task["id"] != task_id or task["thread"] != owner or task["state"] != "running":
                    raise Rejected("Task is not owned by this MCP client; check status, do not repeat it")
                self.store.transaction()
                try:
                    self.result(p["id"], f"Task {task_id[:8]} — {state}", text)
                    if state != "progress":
                        self.store.task_state(task_id, state)
                        self.store.state(p["id"], "idle")
                        self.store.db.execute("DELETE FROM settings WHERE key=?", ("cancel:" + task_id,))
                    self.store.commit()
                except BaseException:
                    self.store.rollback()
                    raise
                return {"task_id": task_id, "state": state, "cancel_requested": bool(self.store.setting("cancel:" + task_id))}
        if op in {"local_info", "reconcile", "migrate", "reference_begin", "reference_poll", "reference_decide"}:
            if not local:
                raise Rejected("This operation is available locally only")
            async with self.mutex:
                p = self.project(data)
                if op == "reconcile":
                    if self.store.active(p["id"]):
                        raise Rejected("Review the active task locally; uncertain work must be resolved with resolve-task")
                    self.store.state(p["id"], "idle")
                    return self.snapshot(self.store.project(p["id"]))
                if op == "local_info":
                    return self.snapshot(p)
                raise Rejected("This operation requires the native Codex backend; MCP uses project bindings")
        return await super().handle(op, data, local)

    async def command(self, p, text):
        command = text.split()[0].split("@")[0]
        if command in {"/start", "/help"}:
            self.notify(p["id"], TELEGRAM_HELP)
            return {}
        if command in {"/new", "/clear", "/sessions", "/codex_status"}:
            self.notify(p["id"], "MCP is bound to this project. Use /clear or start a new chat locally. Keep the Claude channel enabled for automatic delivery; no session ID or reassignment is needed. Active tasks must be finished or reviewed before another client can receive work.")
            return {}
        if command == "/cancel":
            task = self.store.active(p["id"])
            if not task:
                raise Rejected("No active MCP task")
            self.store.setting("cancel:" + task["id"], "requested")
            self.notify(p["id"], "Cancellation requested. The MCP agent must check bridge_status and stop safely; the bridge cannot interrupt its host process.")
            return {}
        return await super().command(p, text)

    async def status(self, p):
        state = self.snapshot(p)
        self.notify(p["id"], f"MCP agent: {LABELS[p['state']]}\nQueue: {state['queued']}. Paused: {'yes' if p['paused'] else 'no'}.\nCancellation requested: {'yes' if state['cancel_requested'] else 'no'}.\nAutomatic delivery requires an open Claude Code session with the Telegram Bridge channel enabled.", final=True)

    async def run(self):
        for p in self.config.projects:
            self.store.add_project(p)
        self.store.recover()
        for p in self.config.projects:
            self.store.state(p.id, "unknown" if self.store.active(p.id) else "idle")
        private_dir(self.config.runtime / "gateway")
        servers = []
        try:
            servers.append(await serve(self.config.runtime / "gateway/gateway.sock", self.handle))
            servers.append(await serve(self.config.runtime / "local.sock", lambda op, data: self.handle(op, data, local=True)))
            while not self.stop.is_set():
                self.store.db.execute("UPDATE requests SET state='stale',payload='{}' WHERE expires<? AND state IN ('pending','sending','editing')", (time.time(),))
                if any(getattr(server, "stopping", False) for server in servers):
                    raise Rejected("IPC listener stopped; task dispatch disabled")
                try:
                    await asyncio.wait_for(self.stop.wait(), 1)
                except TimeoutError:
                    pass
        finally:
            for server in servers:
                server.close()
                await server.wait_closed()
            self.store.db.close()
