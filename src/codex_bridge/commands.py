"""Command help shared by the CLI, Telegram and MCP clients."""

TELEGRAM_HELP = """/projects — list projects
/project ID — select a project (for example /project game)
/project — show the selected project
/status — activity and queue
/queue — unfinished tasks
/pause /resume — pause or resume dispatch
/cancel — request cancellation of the active task
/sessions — session information
/new /clear — instructions for starting or clearing a chat
/help — this help

Text messages become tasks. Voice requires confirmation.
Claude: enable the Telegram Bridge channel to receive tasks automatically.
Native Codex mode: /codex_status explains local /status."""

COMMANDS = TELEGRAM_HELP + """

Local terminal:
  codex-bridge commands                     Show this reference
  codex-bridge status PROJECT               Inspect project state
  codex-bridge setup --backend mcp           Set up the universal MCP backend
  codex-bridge backend mcp                  Switch an existing installation to MCP
  codex-bridge backend codex                Switch back to native Codex
  codex-bridge mcp --project PROJECT        Start a stdio MCP server
  codex-bridge mcp --claude-channel         Push tasks automatically into Claude Code
  codex-bridge add-project ID NAME PATH     Register a project locally
  codex-bridge reconcile PROJECT            Review recovery after resolving unknown tasks

Native Codex backend only:
  codex-bridge attach PROJECT --current     Bind CODEX_THREAD_ID from the desired Codex chat
  codex-bridge attach PROJECT               Open the project's managed terminal
  codex-bridge migrate PROJECT UUID --old-process-stopped
                                            Transfer a saved chat after stopping its old process

After changing the backend, finish current tasks and restart both bridge services.
In the AI chat, say "Connect to the bridge" after /clear. The agent calls bridge_connect,
selects the project by cwd, verifies its current Codex thread and resumes the queue.
No saved-chat picker or separate /resume is needed. Uncertain work is never repeated.
Claude Channels wakes an idle open Claude Code session; keep the channel enabled.
Codex uses automatic App Server delivery. codex opens a new chat; codex-tg resumes Telegram's chat.
New chats do not change the binding; use bridge_connect explicitly, including after /clear.
Other MCP hosts can receive tasks explicitly with bridge_receive.
bridge_send_file(project, path) sends a project .md/.txt document to Telegram (Linux, UTF-8, up to 10 MiB).
Only one MCP client can own a project's active task. Never repeat an uncertain task.
"""
