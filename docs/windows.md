# Native Windows (experimental, no WSL)

This backend runs Windows processes directly. It reuses the bridge's queue,
session bindings, Telegram authorization, questions and approval routing.
The Linux installation instructions and bubblewrap security claims do not apply
to this backend. Native Windows still needs an actual end-to-end acceptance run;
Linux tests and mocked tests are not evidence of Windows isolation.

## Available features

- Text tasks, final text replies, project selection and session history.
- One shared Codex App Server for the bridge and the native Codex terminal.
- Approval and question responses routed to their original turn.
- Persistent queues and conservative recovery after an interrupted delivery.
- Foreground supervisor: Ctrl+C stops both workers and their child processes.

Image exports and voice processing are **unavailable** on native Windows. They
fail explicitly, rather than opening files without Linux's protections or
running media tools outside a sandbox. Automatic shell-profile editing, tmux
and systemd services are also not used. This does not connect to a separate
Codex desktop-app process; the terminal must connect to the bridge's server.

## Requirements

- 64-bit Windows 10/11 (x64 or ARM64), Python 3.12 or newer (the installer requests Python 3.13).
- [uv](https://docs.astral.sh/uv/getting-started/installation/).
- Native **Codex CLI**, signed in through ChatGPT.
- An NTFS/ReFS local project and private configuration directory; network
  shares, junctions and symlinks are not supported for private bridge files.

Install uv from PowerShell if it is missing:

```powershell
winget install --id astral-sh.uv --exact
```

Install the Windows executable from the
[Codex releases](https://github.com/openai/codex/releases),
rename the extracted native executable to `codex.exe`, and put its directory on
your PATH. The bridge requires the actual executable, not an npm `.cmd` shim.
Check it in a new PowerShell terminal:

```powershell
codex.exe --version
codex.exe login
codex.exe login status
```

The version command must succeed, and login status must report ChatGPT.
No paid API key is required. Never disable Codex sandboxing or approvals.

## Install

Use a normal, non-elevated PowerShell terminal. Clone the repository, enter its directory and run:

```powershell
.\scripts\windows.ps1 -Action install
```

The installer creates an isolated Python environment under
`%LOCALAPPDATA%\CodexTelegramBridge\data\venv`, using the frozen dependency lock.
The installer uses a user-owned, uv-managed Python so sandbox grants do not need
changes to a system-wide Python installation. It then opens the normal local setup wizard. Enter your bot token only at its
hidden prompt, pair your Telegram ID, and register an absolute Windows project
directory such as `C:\Projects\MyProject`. These values are not stored in the
source checkout. Enabling reply mirroring delivers text; image exports remain
disabled on Windows.

If PowerShell blocks local scripts, use your organization's approved policy.
On your own computer you can allow local scripts for this terminal only with
`Set-ExecutionPolicy -Scope Process RemoteSigned`; no machine-wide policy change
is required.

Setup runs an actual AppContainer file-access test. A failed test prevents setup
and startup; there is no unsandboxed fallback. The test uses fixture credentials,
not your real SSH keys or Codex authentication files.

## Start and use

Keep one PowerShell window open:

```powershell
.\scripts\windows.ps1 -Action start
```

In another PowerShell window, use the project ID you registered:

```powershell
.\scripts\windows.ps1 -Action status -Project game
.\scripts\windows.ps1 -Action terminal -Project game
```

Send a first task through Telegram or the local terminal launcher. Both clients
use the same live session. Do not run an independent `codex resume` writer for
that session. Standalone Codex processes must be stopped before starting or
migrating a Windows bridge session; this conservative check is not limited to
the selected project.

Press **Ctrl+C in the supervisor window** to stop. A worker failure stops the
other worker; it does not blindly retry uncertain tasks. Review status and saved
history before restarting. There is no automatic Windows-login startup yet.

For the installed commands without the wrapper, add the environment's `Scripts`
directory to this terminal's PATH:

```powershell
$env:PATH = "$env:LOCALAPPDATA\CodexTelegramBridge\data\venv\Scripts;$env:PATH"
codex-bridge doctor
codex-bridge add-project backend Backend C:\Projects\Backend
codex-tg game
```

Restart the supervisor after changing the project list.

## Windows security boundaries

The network-facing Gateway runs in a Windows AppContainer with only the
`internetClient` capability. Its explicit grants cover the Python runtime,
installed bridge code, read-only bot config and IPC key, and its writable state.
It does not receive an App Server token or the administrative IPC key. Windows
ACLs protect configs and runtime data; reparse points and hardlinks are rejected
for private config reads. The mandatory startup test confirms a fixture secret
outside the allowlist cannot be read or overwritten.

Gateway-to-Controller traffic uses named pipes with restricted ACLs, remote
clients rejected, mutual challenge authentication and bounded JSON frames.
Administrative IPC uses a different pipe and key, inaccessible to the Gateway.
The Controller and local processes of your Windows user are trusted, just as
on Linux. Python, Windows and third-party dependencies remain part of the trust
boundary; this is not a claim of protection against every OS vulnerability.

Codex App Server binds **127.0.0.1 only**, uses a random capability token stored
under a private ACL, and requires bearer authentication before initialization.
The bridge verifies the connected peer's PID before sending its token; the
token is not put in a command line. A terminal receives its token through an environment variable. No public
listener or Windows firewall exception is configured. The native transport is
experimental upstream too: see the
[official App Server documentation](https://learn.chatgpt.com/docs/app-server).

Job Objects terminate managed descendants if their owner exits. Codex keeps
`workspace-write`, `on-request` approvals and the user approval reviewer. This
does not make the Controller a sandbox or provide Telegram end-to-end encryption.

## Acceptance before relying on it

Run `scripts/windows.ps1 -Action doctor`, then verify one harmless task through
Telegram and the terminal, an approval decline and accept, a question reply,
Ctrl+C/restart recovery, and the absence of unauthorized-user responses.
Do not describe native support as fully tested until these checks pass on a real
Windows machine. The platform-specific automated checks are in `tests/windows`.
