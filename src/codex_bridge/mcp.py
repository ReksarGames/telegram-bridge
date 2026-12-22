"""Bounded JSON-RPC stdio transport for the bridge's small MCP surface."""
import asyncio
import json
import sys
import uuid
from pathlib import Path

from . import ipc
from .commands import COMMANDS
from .config import runtime_dir
from .security import Rejected

INSTRUCTIONS = """When asked to connect or reconnect to the bridge, call bridge_connect. In Codex, obtain the current CODEX_THREAD_ID and working directory from a shell tool in this turn and pass thread_id and cwd; never ask the user to copy a UUID, migrate history or run /resume. Do not reuse a thread ID from before /clear. Telegram tasks may arrive automatically as channel events with project and task_id attributes. Execute each new task once in its registered workspace and finish with bridge_reply(project, task_id, text). Check bridge_status for cancellation between steps. Keep host approvals enabled and never send secrets. Native Codex uses its existing App Server delivery. Other MCP clients can pull tasks with bridge_receive; already_claimed means review recovery, never repeat side effects."""
PREVIEW_LIMIT = 12000
PROJECT = {"type": "string", "description": "Registered project ID; may be omitted when the server has --project"}


def tool(name, description, properties=None, required=()):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties or {},
                            "required": list(required), "additionalProperties": False}}


TOOLS = [
    tool("bridge_connect", "Connect this chat to Telegram after /clear. Selects the project by cwd and resumes its queue after verification. In Codex pass this turn's CODEX_THREAD_ID as thread_id (read it using a shell tool). Preserves history and queued tasks; never interrupts or repeats uncertain work.",
         {"project": PROJECT, "cwd": {"type": "string", "description": "Current workspace directory; defaults to the MCP process directory"},
          "thread_id": {"type": "string", "description": "Current Codex CODEX_THREAD_ID from a shell tool in this turn; omit for Claude"}}),
    tool("bridge_projects", "List registered projects, directories, queue states and active task IDs."),
    tool("bridge_send_file", "Send a project-local UTF-8 .md or .txt file (up to 10 MiB) to the owner's Telegram as a downloadable, forwardable document. Never send secrets. Success means queued for delivery, not yet received by Telegram.",
         {"project": PROJECT, "path": {"type": "string", "description": "File path relative to the registered project directory"}}, ('path',)),
    tool("bridge_status", "Check project state and cooperative cancellation between work steps.", {"project": PROJECT}),
    tool("bridge_receive", "Wait for and claim one task. Execute only a newly claimed task; already_claimed means inspect recovery first.",
         {"project": PROJECT, "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 30, "default": 25}}),
    tool("bridge_reply", "Send a task reply to Telegram. Final states finish the task; progress leaves it active. Do not include secrets.",
         {"project": PROJECT, "task_id": {"type": "string"}, "text": {"type": "string", "minLength": 1},
          "state": {"type": "string", "enum": ["progress", "completed", "failed", "cancelled"], "default": "completed"}}, ("task_id", "text")),
    tool("bridge_commands", "Show Telegram commands, local chat attachment commands and MCP setup instructions."),
]


class MCPServer:
    def __init__(self, project=None, socket=None, channel=False):
        self.project = project
        self.socket = socket or runtime_dir() / "local.sock"
        self.owner = uuid.uuid4().hex
        self.channel = channel
        self.permissions = []
        self.verdicts = set()

    async def call_tool(self, name, arguments):
        definition = next((t for t in TOOLS if t["name"] == name), None)
        if not definition or not isinstance(arguments, dict):
            raise Rejected("Unknown tool or invalid arguments")
        schema = definition["inputSchema"]
        if set(arguments) - schema["properties"].keys() or set(schema["required"]) - arguments.keys():
            raise Rejected("Missing or unknown tool arguments")
        for key, value in arguments.items():
            prop = schema["properties"][key]
            if prop["type"] == "string" and (not isinstance(value, str) or not value.strip()):
                raise Rejected(f"{key} must be a nonempty string")
            if prop["type"] == "integer" and (type(value) is not int or not prop["minimum"] <= value <= prop["maximum"]):
                raise Rejected(f"{key} is outside its allowed range")
            if "enum" in prop and value not in prop["enum"]:
                raise Rejected(f"Invalid {key}")
        if name == "bridge_commands":
            return COMMANDS
        if name == "bridge_projects":
            return await ipc.call(self.socket, "mcp_projects")
        if name == "bridge_connect":
            cwd = Path(arguments.get("cwd", Path.cwd())).resolve(strict=True)
            if not cwd.is_dir():
                raise Rejected("cwd must be a project directory")
            projects = await ipc.call(self.socket, "mcp_projects")
            project = arguments.get("project", self.project)
            matches = [p for p in projects if (project is None or p["id"] == project)
                       and (cwd == Path(p["path"]) or Path(p["path"]) in cwd.parents)]
            if len(matches) != 1:
                raise Rejected("Pass cwd from the current workspace; it must belong to one registered project")
            data = {"project": matches[0]["id"], "owner": self.owner}
            if "thread_id" in arguments:
                data["thread"] = arguments["thread_id"]
            result = await ipc.call(self.socket, "mcp_connect", data, timeout=120)
            self.project = matches[0]["id"]
            return result
        project = arguments.get("project", self.project)
        if not project:
            raise Rejected("Choose a project from bridge_projects, or configure --project PROJECT")
        data = {"project": project}
        if name == "bridge_status":
            return await ipc.call(self.socket, "mcp_status", data)
        data["owner"] = self.owner
        if name == "bridge_send_file":
            return await ipc.call(self.socket, "mcp_send_file", {**data, 'path': arguments['path']})
        if name == "bridge_reply":
            return await ipc.call(self.socket, "mcp_reply", {**data, **{k: v for k, v in arguments.items() if k != "project"}})
        if self.channel:
            raise Rejected("This channel receives tasks automatically; use bridge_status and reply to the incoming task_id")
        deadline = asyncio.get_running_loop().time() + arguments.get("wait_seconds", 25)
        while True:
            result = await ipc.call(self.socket, "mcp_receive", data)
            if result.get("task") or result.get("blocked") or asyncio.get_running_loop().time() >= deadline:
                return result
            await asyncio.sleep(min(.5, max(0, deadline - asyncio.get_running_loop().time())))

    async def request(self, request):
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)
                or ("id" in request and type(request["id"]) not in {str, int})):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
        if "id" not in request:
            return None
        response = {"jsonrpc": "2.0", "id": request["id"]}
        method, params = request["method"], request.get("params", {})
        if not isinstance(params, dict):
            return {**response, "error": {"code": -32602, "message": "Invalid params"}}
        if method == "initialize":
            versions = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
            version = params.get("protocolVersion")
            result = {"protocolVersion": version if isinstance(version, str) and version in versions else "2025-11-25",
                      "capabilities": {"tools": {}, "resources": {}},
                      "serverInfo": {"name": "telegram-bridge", "version": "0.1.3"}, "instructions": INSTRUCTIONS}
            if self.channel:
                result["capabilities"]["experimental"] = {"claude/channel": {}, "claude/channel/permission": {}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "resources/list":
            result = {"resources": [{"uri": "bridge://commands", "name": "Bridge commands", "mimeType": "text/plain", "description": "Telegram and terminal command reference"}]}
        elif method == "resources/read" and params.get("uri") == "bridge://commands":
            result = {"contents": [{"uri": "bridge://commands", "mimeType": "text/plain", "text": COMMANDS}]}
        elif method == "tools/call":
            try:
                value = await self.call_tool(params.get("name"), params.get("arguments", {}))
                result = {"content": [{"type": "text", "text": value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}]}
            except Rejected as error:
                result = {"isError": True, "content": [{"type": "text", "text": str(error)}]}
            except (OSError, TimeoutError, ValueError, KeyError):
                result = {"isError": True, "content": [{"type": "text", "text": "Bridge unavailable or reply unconfirmed. Start the controller with backend=mcp and check bridge_status before retrying work."}]}
        else:
            return {**response, "error": {"code": -32601, "message": "Method or resource not found"}}
        return {**response, "result": result}

    def permission_request(self, params):
        """Queue a host approval prompt; the terminal dialog stays open whatever happens here."""
        fields = ("request_id", "tool_name", "description", "input_preview")
        if not isinstance(params, dict) or not all(isinstance(params.get(k), str) for k in fields) or len(self.permissions) >= 20:
            return
        request = {k: params[k] for k in fields}
        # The controller refuses remote buttons for a preview it cannot show in full.
        request["truncated"] = len(request["input_preview"]) > PREVIEW_LIMIT
        request["input_preview"] = request["input_preview"][:PREVIEW_LIMIT]
        request["description"] = request["description"][:1000]
        self.permissions.append(request)

    async def relay_permissions(self, write):
        base = {"project": self.project, "owner": self.owner}
        while self.permissions:
            try:
                await ipc.call(self.socket, "mcp_permission_request", {**base, **self.permissions[0]})
            except Rejected:
                print("Telegram channel: an approval prompt was not relayed; answer it in the terminal.", file=sys.stderr)
            self.permissions.pop(0)
        # The poll doubles as the liveness signal that keeps remote buttons usable.
        decided = await ipc.call(self.socket, "mcp_permission_poll", {**base, "delivered": sorted(self.verdicts)})
        current = {v["token"] for v in decided}
        for verdict in decided:
            if verdict["token"] not in self.verdicts:
                write({"jsonrpc": "2.0", "method": "notifications/claude/channel/permission",
                       "params": {"request_id": verdict["request_id"], "behavior": verdict["behavior"]}})
        self.verdicts = current

    async def push(self, write):
        delivered = cancelled = None
        while True:
            try:
                projects = await ipc.call(self.socket, "mcp_projects")
                if self.project is None:
                    cwd = Path.cwd().resolve()
                    matches = [p for p in projects if cwd == Path(p["path"]) or Path(p["path"]) in cwd.parents]
                    if len(matches) != 1:
                        print("Telegram channel: open a registered project or configure --project PROJECT. No task was claimed.", file=sys.stderr)
                        return
                    self.project = matches[0]["id"]
                project = next((p for p in projects if p["id"] == self.project), None)
                if not project or project.get("backend") != "mcp":
                    print("Telegram channel requires backend=mcp. Native Codex delivers through its App Server.", file=sys.stderr)
                    return
                try:
                    await self.relay_permissions(write)
                except (Rejected, OSError, TimeoutError, ValueError, KeyError):
                    pass  # Retried on the next pass; task delivery must not depend on it.
                result = await ipc.call(self.socket, "mcp_receive", {"project": self.project, "owner": self.owner})
                task = result.get("task")
                if task and task["id"] != delivered:
                    delivered = task["id"]
                    write({"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {
                        "content": task["text"], "meta": {"project": task["project"], "task_id": task["id"], "path": task["path"]}}})
                if task and result.get("cancel_requested") and cancelled != task["id"]:
                    cancelled = task["id"]
                    write({"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {
                        "content": "Cancellation requested. Stop this task safely and use bridge_reply with state=cancelled.",
                        "meta": {"project": task["project"], "task_id": task["id"]}}})
            except (Rejected, OSError, TimeoutError, ValueError, KeyError):
                # A lost IPC receipt can only recover this connection's own claim; never another client's work.
                pass
            await asyncio.sleep(.5)

    async def run(self):
        pending = {}
        push_task = None

        def write(response):
            if response is not None:
                sys.stdout.buffer.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
                sys.stdout.buffer.flush()

        async def respond(request):
            try:
                write(await self.request(request))
            except Exception:
                write({"jsonrpc": "2.0", "id": request.get("id"), "error": {"code": -32603, "message": "Bridge request failed; check local status"}})

        try:
            while raw := await asyncio.to_thread(sys.stdin.buffer.readline, ipc.MAX_FRAME + 1):
                if len(raw) > ipc.MAX_FRAME or not raw.endswith(b"\n"):
                    raise Rejected("MCP frame exceeds size limit or is incomplete")
                try:
                    request = json.loads(raw)
                except (ValueError, UnicodeError):
                    write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                    continue
                if isinstance(request, dict) and request.get("method") == "notifications/cancelled":
                    params = request.get("params", {})
                    rid = params.get("requestId") if isinstance(params, dict) else None
                    if type(rid) in {str, int} and rid in pending:
                        pending[rid].cancel()
                    continue
                if (self.channel and push_task is None and isinstance(request, dict)
                        and request.get("jsonrpc") == "2.0" and request.get("method") == "notifications/initialized"):
                    push_task = asyncio.create_task(self.push(write))
                if (self.channel and isinstance(request, dict) and "id" not in request
                        and request.get("method") == "notifications/claude/channel/permission_request"):
                    self.permission_request(request.get("params"))
                    continue
                rid = request.get("id") if isinstance(request, dict) else None
                if type(rid) not in {str, int}:
                    write(await self.request(request))
                    continue
                if rid in pending or len(pending) >= 32:
                    write({"jsonrpc": "2.0", "id": rid, "error": {"code": -32600, "message": "Duplicate ID or too many pending requests"}})
                    continue
                task = asyncio.create_task(respond(request))
                pending[rid] = task
                task.add_done_callback(lambda completed, rid=rid: pending.pop(rid, None))
        finally:
            if push_task:
                push_task.cancel()
                await asyncio.gather(push_task, return_exceptions=True)
            for task in pending.values():
                task.cancel()
            await asyncio.gather(*list(pending.values()), return_exceptions=True)
