---
name: telegram
description: Connect or reconnect this chat to Telegram Bridge after /clear, work on Telegram tasks, inspect state and show command help. Supports Claude Channels and native Codex.
---

When the user says "connect to the bridge", "подключись к мосту", or asks to
reconnect after /clear, call bridge_connect. In Codex first use a local shell tool
to read the current working directory and CODEX_THREAD_ID in this turn, then pass
them as cwd and thread_id. The MCP process environment may belong to an older
chat. Never reuse a cached UUID or ask the user to copy IDs, run a migration
script, pick saved history or send /resume. bridge_connect selects the registered
project and resumes its queue only after verifying the current session. It does
not create a different conversation, interrupt work or change tool permissions.
If it reports uncertain work or a separate runtime, report that specific blocker;
do not claim to be connected, force a migration or repeat tasks.

Use bridge_projects to inspect registered workspaces. Never execute a task in
another project's directory. Use bridge_commands for setup and Telegram controls.

When asked to send a Markdown/text file to Telegram, use bridge_send_file with
the registered project ID and project-relative path. This works in native Codex
and MCP mode. UTF-8 .md/.txt documents up to 10 MiB are sent as files with their
original bytes and filename, ready to download or forward. Hidden paths, links,
files outside the project and detected secrets are rejected. Binary documents
and native Windows document export are not supported yet. A queued receipt is
not a Telegram delivery confirmation; never blindly retry a lost receipt.

With the native Codex backend, the App Server receives tasks and mirrors replies
automatically. Do not call bridge_receive or bridge_reply for native turns. A
new local chat never changes Telegram's binding automatically. A bare codex
opens a fresh chat; codex-tg resumes the Telegram chat. After /clear, call
bridge_connect only when the user asks to connect. Other runtimes, forks and
uncertain work require the existing local handoff checks.

With Claude Channels enabled, tasks arrive automatically as channel events with
project, task_id and path attributes. Do not poll bridge_receive. Execute each
task once, following the host's permissions and project instructions. Check
bridge_status between work steps. Reply with bridge_reply using the original
project and task_id. Send progress with state=progress and finish with
state=completed, failed or cancelled. When cancellation is requested, stop safely
before replying with state=cancelled. Host tool approvals open in the terminal and are relayed
to the owner in Telegram by the host itself; never ask for approval as text.

Do not send secrets, credentials or private command output. Replies over 16,000
characters are shortened; send a concise result. A timeout, /clear or interrupted
turn is never permission to repeat side effects. Inspect uncertain work locally.
Local /clear between tasks preserves the channel's project binding. Keep Claude
open with the channel enabled; plain MCP cannot wake a closed host.

For other MCP hosts, only when the user asks to receive tasks explicitly, use
bridge_receive with wait_seconds=25. A null task means no work; blocked=true means
resolve the queue state first. already_claimed=true requires inspecting recovery
before doing anything again. Finish through bridge_reply with the original IDs.
