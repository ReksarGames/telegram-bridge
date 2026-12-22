# Telegram Bridge: Codex, Claude and MCP

The `plugin/` package supports Codex and Claude Code. Telegram messages start work
automatically while the corresponding runtime is open; you do not need to ask
the model to poll for messages. Command help is available in Telegram `/help`,
locally with `codex-bridge commands`, and through MCP `bridge_commands` or the
`bridge://commands` resource.

| Client | Automatic delivery | Controller backend |
|---|---|---|
| Codex CLI | Shared App Server and native queue | `codex` |
| Claude Code | MCP `notifications/claude/channel` events | `mcp` |
| Other local MCP clients | `bridge_receive` if the host has no inbound event support | `mcp` |

Plain MCP tool discovery does not itself wake a model. A closed Claude process
cannot receive channel events; tasks remain queued. Codex's Controller can
execute turns while the terminal is closed. The bridge uses the chosen client's
authentication and does not add a paid AI API. One controller backend is selected
per installation; switch it when changing between native Codex and Claude Channels.

## Connect from the conversation

After a local `/clear`, tell the agent **"Connect to the bridge"** or
**"Подключись к мосту"**. It calls `bridge_connect`; you do not need to enter
session IDs, choose a saved conversation, run a migration script or send `/resume`.
The tool selects the project from the current directory, verifies the current
Codex session, selects that project in Telegram and resumes its existing queue.
Previous chat history and queued task text are preserved.

For Codex, the agent reads `CODEX_THREAD_ID` and its working directory through a
shell tool in the current turn, then passes `thread_id` and `cwd`. The MCP server
does not rely on its own environment: that can outlive a `/clear`. If no thread ID
is supplied, the controller accepts only an unambiguous loaded root chat.
Reconnecting the same chat is safe during its own turn and preserves pending
approvals. Connecting another chat requires the predecessor to have no active
turn or queued native messages. Completed bridge work can be reconciled from its
recorded turn; uncertain tasks are blocked rather than repeated.

Native Codex must use the bridge's shared App Server (`codex-tg`, or `codex` with
the installed shell routing). A separate runtime cannot be attached by changing
a database UUID. `bridge_connect` reports that condition without killing the
caller or importing a history file that another runtime may still be writing.
In Claude, `bridge_connect` uses the project binding and keeps Channels enabled;
another client's unfinished task cannot be taken over.

## Update an existing installation

Finish active tasks first. From the checkout, install the updated Python package:

```bash
# Keep automatic native Codex delivery:
bash scripts/install.sh --backend codex

# Or use Claude Channels and the universal MCP queue:
bash scripts/install.sh --backend mcp

systemctl --user restart codex-telegram-controller codex-telegram-bridge
```

Repeated setup verifies the existing bot locally and preserves its token, user
ID, projects, saved Codex session IDs and history. It does not replace AI client
settings. After updating, change the backend with `codex-bridge backend codex` or
`codex-bridge backend mcp`, then restart both services.

For a fresh installation, follow the bot and dependency preparation in the
[README](../README.md), run the installer with the desired backend, and start
`systemctl --user enable --now codex-telegram-bridge`. The MCP backend does not
require Codex, ChatGPT login or an AI API key.

Native Windows: run `codex-bridge setup --backend mcp` after the existing
PowerShell installer, then restart the foreground supervisor. MCP reuses the
protected named pipes. Native Windows still requires testing on a Windows host.

## Install the plugin

Install the Python bridge first so `codex-bridge` is on the AI client's PATH.
Replace `/absolute/path/to` below with the actual checkout location.

**Codex**:

```bash
codex plugin marketplace add /absolute/path/to/codex-telegram-bridge/plugin
codex plugin add telegram-bridge@telegram-bridge-local
```

Restart Codex and open the project with `codex-tg PROJECT_ID` to resume Telegram's
chat. With shell routing, each bare `codex` opens a new independent chat in the
shared App Server; use `bridge_connect` to explicitly select it for Telegram.
The plugin provides MCP project/status/help tools and the `telegram`
skill. Automatic execution and replies continue through the shared App Server.
An independently running Codex is not silently migrated into the bridge.

Opening multiple chats in one directory leaves the binding, queue and current
Telegram work unchanged. After a local `/clear` or new root chat, ask that chat
to call `bridge_connect`; only this explicit operation can switch the binding.
It verifies session identity and preserves previous history and queued tasks.
Busy previous work, unknown results, forks and other directories still block
an explicit takeover. Remote Telegram `/clear` remains unsupported.

**Claude Code**, inside Claude:

```text
/plugin marketplace add /absolute/path/to/codex-telegram-bridge/plugin
/plugin install telegram-bridge@telegram-bridge-local
```

With the `mcp` controller backend running, launch Claude in the registered project:

```bash
claude --dangerously-load-development-channels plugin:telegram-bridge@telegram-bridge-local
```

Custom channels require this flag during Claude's research preview. It bypasses
the channel plugin allowlist after an interactive confirmation; it does **not**
disable tool permissions. Organization channel policy still applies. Check that
Claude displays the channel registration notice. Without registration, Claude
may silently discard notifications. Do not use `-p` for this mode.

The channel chooses the registered project containing Claude's working directory
and delivers tasks automatically, including while Claude is idle. Reply tools
report results to Telegram. Local `/clear` between tasks keeps the project binding
and channel: no UUID reassignment or receive loop is needed. Keep Claude open.
Host tool approvals open in the local terminal and are also relayed to Telegram
(see [Approve tools from Telegram](#approve-tools-from-telegram)).

For a temporary plugin test, load `claude --plugin-dir /absolute/path/to/codex-telegram-bridge/plugin`
with the corresponding development-channel flag. The persistent marketplace
installation above is the documented automatic setup.

## Approve tools from Telegram

With the channel enabled, a Claude Code approval prompt (Bash, Write, Edit and
other tools) also arrives in Telegram with **Allow once** and **Decline**. The
terminal dialog stays open; the first answer wins. Only the configured owner's
button decides: ordinary text such as "yes" is a task, never an approval, and a
decision applies to that single tool call. Nothing is approved on timeout.

The full input is shown, split into several messages when needed. Inputs over
12,000 characters arrive without buttons and must be answered in the terminal.
A warning marks parts omitted by Claude Code or hidden as possible secrets.
Buttons expire after 12 hours and stop working when the Claude session closes or
the controller restarts. Claude Code does not report answers given in the
terminal, so an already answered prompt can keep its buttons; pressing one then
has no effect. Folder trust, MCP consent and channel confirmation dialogs are
never relayed. Prompts pass through Telegram, which is not end-to-end encrypted.

## Add only the MCP server

Instead of the plugin, register a server directly. Use one installation form per
client to avoid duplicate MCP connections.

```bash
codex mcp add telegram-bridge -- codex-bridge mcp --project game
claude mcp add --transport stdio --scope user telegram-bridge -- codex-bridge mcp --claude-channel --project game
```

For the bare Claude server, launch with:

```bash
claude --dangerously-load-development-channels server:telegram-bridge
```

Use an absolute path to the installed executable if the host has a different
PATH. `--project` is optional for tools; pass a registered project ID explicitly
when omitted. The automatic Claude channel resolves it from its working directory.
With native Codex, MCP supplies management tools; the App Server provides task delivery.

| Tool | Purpose |
|---|---|
| `bridge_connect` | Connect the current project/chat and resume its verified queue after `/clear` |
| `bridge_send_file` | Send a project-relative UTF-8 `.md` or `.txt` document, up to 10 MiB, to Telegram |
| `bridge_projects` | Registered projects, paths and states |
| `bridge_status` | Project state and, in MCP mode, cancellation requests |
| `bridge_receive` | Explicit claims for other MCP hosts; wait 0–30 seconds |
| `bridge_reply` | MCP task progress or completed/failed/cancelled replies |
| `bridge_commands` | Telegram and terminal command reference |

The Claude channel owns reception and rejects manual `bridge_receive` calls so
the same task cannot arrive through two delivery paths.

## Forwardable files and button feedback

Ask the agent: **"Send README.md to Telegram as a file"**. It calls
`bridge_send_file(project="your-project-id", path="README.md")`. On Linux this
uses the same project-local, descriptor-based file checks as image publishing,
rejects hidden paths, symlinks, hardlinks and detected secrets, and exports a
bounded snapshot. The Gateway uploads that snapshot using Telegram `sendDocument`.
The filename and bytes (including CRLF line endings) are preserved. After the
Telegram receipt, the temporary export is deleted. The original file is kept.
The MCP result confirms queueing, not receipt; uncertain network delivery must
not be blindly retried. Native Windows and binary document exports are unavailable.

After a successful Accept/Reject/Edit, question answer, voice confirmation or
new-chat confirmation, the original Telegram message shows the selected action
and loses its old buttons. Photo reviews update their caption. Edit displays
that text/voice edits are still awaited; it does not claim the task is complete.
The Gateway persists pending UI updates so a restart or network failure retries
only the message edit, never the user's decision. Expired or rejected callbacks
do not produce a success marker.

## Telegram commands

```text
/projects           List registered projects
/project game       Select game directly
/project            Show the selected project
/status             Activity and queue
/queue              Unfinished tasks
/pause              Pause new task dispatch
/resume             Resume dispatch
/cancel             Request cancellation
/help               Command reference
```

Select a project and send ordinary text. Voice retains local transcription and
confirmation. Replies stay bound to the original task and project even if you
select another project before work finishes.

Manual native attachment, when needed, is available from the desired Codex chat:

```bash
codex-bridge attach game --current
```

## Recovery and limits

Only one MCP connection can own a project's active task. A second client cannot
take over claimed work. Repeated manual receive calls return `already_claimed=true`;
inspect existing work instead of repeating side effects. The channel sends each
claimed task once per connection and waits for its reply. Writing an event to
stdout is not a host acknowledgment; completion requires `bridge_reply`.
Clear conversations between tasks: clearing during active work can lose model
context, so finish or inspect that task before continuing in another chat.

If an MCP client crashes, inspect its work locally. Restart the controller once
to mark unfinished tasks `unknown`, then stop both services before recording the
reviewed outcome:

```bash
codex-bridge resolve-task TASK_ID failed --reviewed-locally
```

Choose the actual outcome: `completed`, `failed`, `cancelled` or `interrupted`.
Start both services and run `codex-bridge reconcile PROJECT`. Unknown work is never
automatically repeated. Queued tasks survive restarts; completed task text is
removed from metadata.

Claude `/cancel` is cooperative: a cancellation event and `bridge_status` tell
the agent to stop safely. They cannot interrupt an executing host tool. Approval
prompts are relayed only for Claude Channels. Native Codex image events,
review gates and shared history remain features of its backend. The MCP backend
transports text tasks, confirmed voice transcripts and text replies, split and
capped at 16,000 characters.

Protocol references:
[MCP stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports),
[Codex MCP](https://developers.openai.com/codex/mcp),
[Codex plugins](https://developers.openai.com/plugins/build/plugins),
[Claude Channels](https://code.claude.com/docs/en/channels-reference).
