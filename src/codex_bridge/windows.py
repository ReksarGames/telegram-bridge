"""Native Windows security and process primitives; imported only on Windows."""
import asyncio
import ctypes
from ctypes import wintypes as wt
import json
import msvcrt
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

import psutil
import pywintypes
import win32api
import win32con
import win32file
import win32job
import win32pipe
import win32process
import win32security

from .security import Rejected

PROFILE = "CodexTelegramBridge.Gateway"
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
userenv = ctypes.WinDLL("userenv", use_last_error=True)
advapi = ctypes.WinDLL("advapi32", use_last_error=True)


def user_sid():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()


def sid_text(sid):
    return win32security.ConvertSidToStringSid(sid)


def package_sid(create=False):
    pointer = ctypes.c_void_p()
    if create:
        call = userenv.CreateAppContainerProfile
        call.argtypes = [wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        call.restype = ctypes.c_long
        result = call(PROFILE, PROFILE, "Isolated Telegram gateway", None, 0, ctypes.byref(pointer))
        if result not in (0, -2147024713):  # HRESULT_FROM_WIN32(ERROR_ALREADY_EXISTS)
            raise Rejected("Could not create the Windows AppContainer")
    if not pointer.value:
        call = userenv.DeriveAppContainerSidFromAppContainerName
        call.argtypes = [wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        call.restype = ctypes.c_long
        if call(PROFILE, ctypes.byref(pointer)):
            raise Rejected("Could not derive the Windows AppContainer SID")
    advapi.GetLengthSid.argtypes = [ctypes.c_void_p]
    advapi.GetLengthSid.restype = wt.DWORD
    advapi.FreeSid.argtypes = [ctypes.c_void_p]
    try:
        return win32security.SID(ctypes.string_at(pointer, advapi.GetLengthSid(pointer)))
    finally:
        advapi.FreeSid(pointer)


def plain_path(path):
    path = Path(path).absolute()
    if path.drive.startswith("\\\\"):
        raise Rejected("Private bridge files must be on a local Windows drive")
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        except PermissionError:
            token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
            try:
                result, size = wt.DWORD(), wt.DWORD()
                get_info = advapi.GetTokenInformation
                get_info.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
                get_info.restype = wt.BOOL
                if not get_info(int(token), 29, ctypes.byref(result), ctypes.sizeof(result), ctypes.byref(size)):
                    raise ctypes.WinError(ctypes.get_last_error())
                if not result.value:  # TokenIsAppContainer
                    raise
            finally:
                token.Close()
            continue
        if info.st_file_attributes & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Rejected("Reparse points are not allowed for private bridge files")
    return path


def descriptor(gateway=False, low=False):
    extra = f"(A;;GA;;;{sid_text(package_sid())})" if gateway else ""
    text = f"O:{sid_text(user_sid())}D:P(A;OICI;FA;;;{sid_text(user_sid())})(A;OICI;FA;;;SY){extra}"
    if low:
        text += "S:(ML;OICI;NW;;;LW)"
    return win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(text, 1)


def attributes(sd):
    result = pywintypes.SECURITY_ATTRIBUTES()
    result.SECURITY_DESCRIPTOR = sd
    result.bInheritHandle = False
    return result


def check_acl(path, gateway=False):
    sd = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
                                           win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION)
    if sd.GetSecurityDescriptorOwner() != user_sid():
        raise Rejected("Private bridge files must belong to the current Windows user")
    acl = sd.GetSecurityDescriptorDacl()
    allowed = {sid_text(user_sid()), "S-1-5-18", "S-1-5-32-544"}
    if gateway:
        allowed.add(sid_text(package_sid()))
    if acl is None:
        raise Rejected("Private bridge files need a restricted Windows ACL")
    for i in range(acl.GetAceCount()):
        ace = acl.GetAce(i)
        if ace[0][0] not in (win32security.ACCESS_ALLOWED_ACE_TYPE, win32security.ACCESS_DENIED_ACE_TYPE):
            raise Rejected("Unsupported Windows ACL on private bridge files")
        if ace[0][0] == win32security.ACCESS_ALLOWED_ACE_TYPE and sid_text(ace[-1]) not in allowed:
            raise Rejected("Private bridge files are accessible to another Windows principal")


def private_dir(path):
    path = plain_path(path)
    created = not path.exists()
    path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise Rejected("A private bridge directory is required")
    if created:
        sd = descriptor()
        win32security.SetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
            win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION
            | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            user_sid(), None, sd.GetSecurityDescriptorDacl(), None)
    check_acl(path, gateway=path.name == "gateway")


def open_new(path):
    path = plain_path(path)
    handle = win32file.CreateFile(str(path), win32con.GENERIC_WRITE, 0, attributes(descriptor()),
                                 win32con.CREATE_NEW, win32con.FILE_FLAG_OPEN_REPARSE_POINT, None)
    return msvcrt.open_osfhandle(handle.Detach(), os.O_WRONLY | os.O_BINARY)


def read_private(path):
    path = plain_path(path)
    gateway = path.name == "gateway.toml" or path.parent.name == "gateway"
    check_acl(path, gateway=gateway)
    handle = win32file.CreateFile(str(path), win32con.GENERIC_READ, win32con.FILE_SHARE_READ, None,
                                 win32con.OPEN_EXISTING, win32con.FILE_FLAG_OPEN_REPARSE_POINT, None)
    fd = msvcrt.open_osfhandle(handle.Detach(), os.O_RDONLY | os.O_BINARY)
    try:
        info = os.fstat(fd)
        if info.st_nlink != 1 or info.st_size > 128 * 1024 or not path.is_file():
            raise Rejected("Private config must be a regular file of at most 128 KiB without hardlinks")
        return os.read(fd, 128 * 1024 + 1)
    finally:
        os.close(fd)


def lock(path):
    path = plain_path(path)
    try:
        handle = win32file.CreateFile(str(path), win32con.GENERIC_READ | win32con.GENERIC_WRITE, 0,
            attributes(descriptor()), win32con.OPEN_ALWAYS, win32con.FILE_FLAG_OPEN_REPARSE_POINT, None)
    except pywintypes.error:
        raise Rejected("Another instance is already running or the lock is unsafe") from None
    return msvcrt.open_osfhandle(handle.Detach(), os.O_RDWR | os.O_BINARY)


def grant(path, writable=False, recursive=False):
    path = plain_path(path)
    paths = [path]
    if recursive:
        for directory, dirs, files in os.walk(path, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(directory)/d).lstat().st_file_attributes & win32con.FILE_ATTRIBUTE_REPARSE_POINT]
            paths.extend(Path(directory)/name for name in dirs + files)
    for item in paths:
        plain_path(item)
        sd = win32security.GetNamedSecurityInfo(str(item), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION)
        acl = sd.GetSecurityDescriptorDacl()
        if acl is None:
            raise Rejected("Cannot grant sandbox access to an unprotected directory")
        mask = win32con.FILE_GENERIC_READ | win32con.FILE_GENERIC_EXECUTE
        if writable:
            mask |= win32con.FILE_GENERIC_WRITE | win32con.DELETE
        sid = package_sid()
        if not any(acl.GetAce(i)[0][0] == win32security.ACCESS_ALLOWED_ACE_TYPE
                   and acl.GetAce(i)[-1] == sid and acl.GetAce(i)[1] & mask == mask for i in range(acl.GetAceCount())):
            acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, 3 if item.is_dir() else 0, mask, sid)
            win32security.SetNamedSecurityInfo(str(item), win32security.SE_FILE_OBJECT,
                                               win32security.DACL_SECURITY_INFORMATION, None, None, acl, None)
        if writable:
            label = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor("S:(ML;OICI;NW;;;LW)", 1)
            win32security.SetNamedSecurityInfo(str(item), win32security.SE_FILE_OBJECT, 0x10,
                                               None, None, None, label.GetSecurityDescriptorSacl())


def codex_executable():
    executable = shutil.which("codex.exe")
    if not executable:
        raise Rejected("Install the native Codex executable (codex.exe) and add it to PATH")
    return executable


def check_standalone():
    for process in psutil.process_iter(["name", "cmdline"]):
        if (process.info["name"] or "").lower() != "codex.exe":
            continue
        args = process.info["cmdline"]
        if not args or not ("app-server" in args or "--remote" in args):
            raise Rejected("Stop standalone Codex processes before starting or migrating a Windows bridge session")


class SidAttributes(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]


class Capabilities(ctypes.Structure):
    _fields_ = [("AppContainerSid", ctypes.c_void_p), ("Capabilities", ctypes.POINTER(SidAttributes)),
                ("CapabilityCount", wt.DWORD), ("Reserved", wt.DWORD)]


class StartupInfo(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
                ("lpTitle", wt.LPWSTR)] + [(x, wt.DWORD) for x in
                ("dwX", "dwY", "dwXSize", "dwYSize", "dwXCountChars", "dwYCountChars", "dwFillAttribute", "dwFlags")] + [
                ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD), ("lpReserved2", ctypes.c_void_p),
                ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE)]


class StartupInfoEx(ctypes.Structure):
    _fields_ = [("StartupInfo", StartupInfo), ("lpAttributeList", ctypes.c_void_p)]


class ProcessInfo(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE), ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]


class Process:
    def __init__(self, args, env, cwd, sandbox=False):
        self.job = win32job.CreateJobObject(None, None)
        limits = win32job.QueryInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] = (win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | win32job.JOB_OBJECT_LIMIT_JOB_MEMORY | win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS)
        limits["BasicLimitInformation"]["ActiveProcessLimit"] = 16 if sandbox else 256
        limits["JobMemoryLimit"] = (2 if sandbox else 8) * 1024**3
        win32job.SetInformationJobObject(self.job, win32job.JobObjectExtendedLimitInformation, limits)
        startup, info = StartupInfoEx(), ProcessInfo()
        startup.StartupInfo.cb = ctypes.sizeof(startup)
        buffer = None
        size = ctypes.c_size_t()
        kernel.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_size_t)]
        kernel.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                                     ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
        kernel.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        kernel.CreateProcessW.argtypes = [wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL,
                                         wt.DWORD, ctypes.c_void_p, wt.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(ProcessInfo)]
        kernel.CreateProcessW.restype = wt.BOOL
        kernel.CloseHandle.argtypes = [wt.HANDLE]
        flags = 0x00080000 | 0x00000400 | 0x00000004 | 0x08000000
        try:
            if sandbox:
                kernel.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
                buffer = ctypes.create_string_buffer(size.value)
                startup.lpAttributeList = ctypes.cast(buffer, ctypes.c_void_p)
                if not kernel.InitializeProcThreadAttributeList(buffer, 1, 0, ctypes.byref(size)):
                    raise ctypes.WinError(ctypes.get_last_error())
                package = ctypes.create_string_buffer(bytes(package_sid()))
                internet = ctypes.create_string_buffer(bytes(win32security.ConvertStringSidToSid("S-1-15-3-1")))
                entries = (SidAttributes * 1)(SidAttributes(ctypes.cast(internet, ctypes.c_void_p), 4))
                capabilities = Capabilities(ctypes.cast(package, ctypes.c_void_p), entries, 1, 0)
                if not kernel.UpdateProcThreadAttribute(buffer, 0, 0x00020009, ctypes.byref(capabilities), ctypes.sizeof(capabilities), None, None):
                    raise ctypes.WinError(ctypes.get_last_error())
            environment = ctypes.create_unicode_buffer("\0".join(f"{k}={v}" for k, v in sorted(env.items(), key=lambda item: item[0].upper())) + "\0\0")
            command = ctypes.create_unicode_buffer(subprocess.list2cmdline([str(a) for a in args]))
            if not kernel.CreateProcessW(str(args[0]), command, None, None, False, flags, environment,
                                          str(cwd), ctypes.byref(startup), ctypes.byref(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            self.handle, self.pid = info.hProcess, info.dwProcessId
            try:
                win32job.AssignProcessToJobObject(self.job, self.handle)
                win32process.ResumeThread(info.hThread)
            except BaseException:
                win32process.TerminateProcess(self.handle, 1)
                kernel.CloseHandle(self.handle)
                raise
            finally:
                kernel.CloseHandle(info.hThread)
        except BaseException:
            self.job.Close()
            raise
        finally:
            if buffer is not None:
                kernel.DeleteProcThreadAttributeList(buffer)

    @property
    def returncode(self):
        code = win32process.GetExitCodeProcess(self.handle)
        return None if code == 259 else code

    async def wait(self):
        while self.returncode is None:
            await asyncio.sleep(.1)
        return self.returncode

    def terminate(self):
        win32job.TerminateJobObject(self.job, 1)

    kill = terminate

    def close(self):
        self.job.Close()
        kernel.CloseHandle(self.handle)


def prepare_gateway():
    from .config import CONFIG, STATE, DATA, runtime_dir
    package_sid(create=True)
    for path in {Path(sys.prefix), Path(sys.base_prefix), Path(__file__).parent}:
        if path == Path(path.anchor) or path == Path.home():
            raise Rejected("Python must have its own installation directory")
        grant(path, recursive=True)
    grant(CONFIG / "gateway.toml")
    grant(STATE / "gateway", writable=True, recursive=True)
    grant(runtime_dir() / "gateway", recursive=True)
    # shortcut: native media export stays disabled until Windows file and media isolation is validated.
    return [sys.executable, "-m", "codex_bridge", "gateway-worker", "--config", str(CONFIG / "gateway.toml"),
            "--socket", str(runtime_dir() / "gateway/gateway.sock"), "--outbox", str(DATA / "outbox"),
            "--state", str(STATE / "gateway")]


def check_isolation():
    """A real OS check is mandatory before enabling the experimental native backend."""
    package_sid(create=True)
    for path in {Path(sys.prefix), Path(sys.base_prefix), Path(__file__).parent}:
        if path == Path(path.anchor) or path == Path.home():
            raise Rejected("Python must have its own installation directory")
        grant(path, recursive=True)
    with tempfile.TemporaryDirectory(prefix="codex-bridge-isolation-") as tmp:
        root = Path(tmp)
        allowed, forbidden = root / "allowed", root / "forbidden"
        private_dir(allowed)
        private_dir(forbidden)
        (forbidden / "credentials.txt").write_text("FIXTURE_PRIVATE_DATA")
        grant(allowed, writable=True, recursive=True)
        code = ("from pathlib import Path\n"
                f"forbidden=Path({str(forbidden / 'credentials.txt')!r})\n"
                "try:\n forbidden.read_bytes()\n"
                "except OSError:\n pass\n"
                "else:\n raise SystemExit(10)\n"
                "try:\n forbidden.write_bytes(b'bad')\n"
                "except OSError:\n pass\n"
                "else:\n raise SystemExit(11)\n"
                f"Path({str(allowed / 'passed')!r}).write_text('ISOLATION_OK')\n")
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(TEMP=str(allowed), TMP=str(allowed), PYTHONDONTWRITEBYTECODE="1")
        process = Process([sys.executable, "-I", "-c", code], env, allowed, sandbox=True)
        try:
            deadline = time.monotonic() + 20
            while process.returncode is None and time.monotonic() < deadline:
                time.sleep(.1)
            if process.returncode != 0 or not (allowed / "passed").is_file():
                raise Rejected("Windows AppContainer isolation check failed; the bridge will not start")
        finally:
            if process.returncode is None:
                process.terminate()
            process.close()


async def run_bridge():
    from .config import CONFIG, runtime_dir
    from .setup import doctor
    from .windows_ipc import address
    if not doctor():
        raise Rejected("Native Windows dependency or isolation check failed")
    read_private(CONFIG / "controller.toml")
    read_private(CONFIG / "gateway.toml")
    processes = []
    try:
        controller = Process([sys.executable, "-m", "codex_bridge", "controller"], dict(os.environ), CONFIG)
        processes.append(controller)
        for _ in range(100):
            if controller.returncode is not None:
                raise Rejected("Windows controller stopped during startup; run doctor and controller locally")
            try:
                win32pipe.WaitNamedPipe(address(runtime_dir() / "gateway/gateway.sock"), 100)
                break
            except pywintypes.error:
                await asyncio.sleep(.1)
        else:
            raise Rejected("Windows controller did not become ready")
        gateway = Process([sys.executable, "-m", "codex_bridge", "gateway"], dict(os.environ), CONFIG)
        processes.append(gateway)
        print("Native Windows bridge running. Press Ctrl+C to stop both workers.", flush=True)
        while True:
            if any(p.returncode is not None for p in processes):
                raise Rejected("A Windows bridge worker stopped. Check doctor before restarting; uncertain tasks are not retried")
            await asyncio.sleep(.5)
    finally:
        for process in reversed(processes):
            if process.returncode is None:
                process.terminate()
            await process.wait()
            process.close()


def gateway_process():
    from .config import STATE
    check_isolation()
    args = prepare_gateway()
    state = STATE / "gateway"
    environment = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "LOCALAPPDATA", "USERPROFILE") if k in os.environ}
    environment.update(PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(Path(__file__).parent.parent),
                       TEMP=str(state), TMP=str(state), PATH=str(Path(sys.executable).parent))
    return Process(args, environment, state, sandbox=True)


def listener_owned(port, pid):
    return any(c.pid == pid and c.status == psutil.CONN_LISTEN and c.laddr.ip == "127.0.0.1"
               and c.laddr.port == port for c in psutil.net_connections(kind="tcp"))


async def start_codex(runtime, env):
    import socket
    token_path, record = runtime / "codex-token", runtime / "codex.sock"
    if record.exists():
        previous = json.loads(read_private(record))
        pid = previous.get("pid")
        if type(pid) is not int or pid <= 0:
            raise Rejected("Invalid saved Windows App Server identity")
        if psutil.pid_exists(pid):
            raise Rejected("The previous App Server process still exists; a competing writer will not be started")
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    endpoint = f"ws://127.0.0.1:{port}"
    token = secrets.token_urlsafe(48)
    if token_path.exists():
        read_private(token_path)
        token_path.unlink()
    with os.fdopen(open_new(token_path), "w") as stream:
        stream.write(token)
    process = Process([codex_executable(), "app-server", "--listen", endpoint, "--ws-auth", "capability-token",
                       "--ws-token-file", str(token_path), "-c", 'sandbox_mode="workspace-write"',
                       "-c", 'approval_policy="on-request"', "-c", 'approvals_reviewer="user"'], env, runtime)
    try:
        for _ in range(100):
            if process.returncode is not None:
                raise Rejected("Native Codex App Server stopped during startup")
            if await asyncio.to_thread(listener_owned, port, process.pid):
                if record.exists():
                    read_private(record)
                    record.unlink()
                with os.fdopen(open_new(record), "w") as stream:
                    json.dump({"url": endpoint, "token": token, "pid": process.pid}, stream)
                return process
            await asyncio.sleep(.1)
        raise Rejected("Native Codex App Server did not start")
    except BaseException:
        process.terminate()
        await process.wait()
        process.close()
        raise


def remote_record(path):
    from urllib.parse import urlsplit
    record = json.loads(read_private(path))
    parsed = urlsplit(record["url"])
    if parsed.scheme != "ws" or parsed.hostname != "127.0.0.1" or not parsed.port or parsed.path:
        raise Rejected("Only the authenticated local Windows App Server is allowed")
    if not isinstance(record.get("token"), str) or len(record["token"]) < 32 or not listener_owned(parsed.port, record["pid"]):
        raise Rejected("Native Codex App Server identity could not be verified")
    return record


def websocket_connector(pid):
    import aiohttp
    class VerifiedConnector(aiohttp.TCPConnector):
        async def _create_connection(self, req, traces, timeout):
            protocol = await super()._create_connection(req, traces, timeout)
            transport = protocol.transport
            local, remote = transport.get_extra_info("sockname"), transport.get_extra_info("peername")
            peers = await asyncio.to_thread(psutil.net_connections, kind="tcp")
            if not any(c.pid == pid and c.status == psutil.CONN_ESTABLISHED and c.laddr == remote
                       and c.raddr == local for c in peers):
                transport.close()
                raise Rejected("App Server peer identity changed; bearer token was not sent")
            return protocol
    return VerifiedConnector()
