"""Bounded, mutually authenticated named pipes; no local HTTP control API."""
import asyncio
import hashlib
import json
from multiprocessing import connection
import os
import secrets

import pywintypes
import win32con
import win32event
import win32file
import win32pipe

from .security import Rejected
from .windows import attributes, descriptor, grant, open_new, read_private, sid_text, user_sid


def address(path):
    digest = hashlib.sha256((sid_text(user_sid()) + str(path.absolute()).casefold()).encode()).hexdigest()
    return "\\\\.\\pipe\\LOCAL\\codex-bridge-" + digest


def key_path(path):
    return path.with_name(path.name + ".key")


def pipe_handle(path, first=False):
    return win32pipe.CreateNamedPipe(address(path), win32pipe.PIPE_ACCESS_DUPLEX | win32con.FILE_FLAG_OVERLAPPED
        | (0x00080000 if first else 0),
        win32pipe.PIPE_TYPE_MESSAGE | win32pipe.PIPE_READMODE_MESSAGE | win32pipe.PIPE_WAIT | 8,
        16, 128 * 1024, 128 * 1024, 5000, attributes(descriptor(gateway=path.parent.name == "gateway", low=True)))


def connect(handle):
    overlapped = pywintypes.OVERLAPPED()
    overlapped.hEvent = win32event.CreateEvent(None, True, False, None)
    try:
        try:
            win32pipe.ConnectNamedPipe(handle, overlapped)
        except pywintypes.error as error:
            if error.winerror == 535:  # Client connected before ConnectNamedPipe.
                return
            if error.winerror != 997:
                raise
        win32event.WaitForSingleObject(overlapped.hEvent, win32event.INFINITE)
        win32file.GetOverlappedResult(handle, overlapped, True)
    finally:
        overlapped.hEvent.Close()


class PipeServer:
    def __init__(self, path, handler, key):
        self.path, self.handler, self.key = path, handler, key
        self.handle = pipe_handle(path, first=True)
        self.clients = set()
        self.stopping = False
        self.acceptor = asyncio.create_task(self.accept())

    async def accept(self):
        try:
            while not self.stopping:
                handle = self.handle
                await asyncio.to_thread(connect, handle)
                client = connection.PipeConnection(handle.Detach())
                self.handle = None
                try:
                    self.handle = pipe_handle(self.path)
                    if len(self.clients) >= 8:
                        client.close()
                        continue
                    task = asyncio.create_task(self.request(client))
                    self.clients.add(task)
                    task.add_done_callback(self.clients.discard)
                except BaseException:
                    client.close()
                    raise
        except asyncio.CancelledError:
            pass
        except Exception:
            # A failed listener cannot leave the controller accepting or dispatching work.
            self.stopping = True

    async def request(self, client):
        from .ipc import MAX_FRAME, validate
        def receive():
            connection.deliver_challenge(client, self.key)
            connection.answer_challenge(client, self.key)
            return client.recv_bytes(MAX_FRAME)
        try:
            raw = await asyncio.wait_for(asyncio.to_thread(receive), 5)
            request = json.loads(raw)
            validate(request)
            try:
                result = await self.handler(request["op"], request.get("data", {}))
                response = {"ok": True, "result": result}
            except Rejected as error:
                response = {"ok": False, "error": str(error)}
            except Exception:
                response = {"ok": False, "error": "Operation did not complete; check status locally"}
            encoded = json.dumps(response, ensure_ascii=False).encode()
            if len(encoded) > MAX_FRAME:
                encoded = b'{"ok":false,"error":"IPC response exceeds size limit"}'
            await asyncio.wait_for(asyncio.to_thread(client.send_bytes, encoded), 5)
        except (OSError, EOFError, ValueError, TimeoutError, connection.AuthenticationError):
            pass
        finally:
            client.close()

    def close(self):
        self.stopping = True
        self.acceptor.cancel()
        if self.handle is not None:
            try:
                win32file.CancelIoEx(self.handle, None)
            except pywintypes.error:
                pass
            finally:
                self.handle.Close()
                self.handle = None
        for task in tuple(self.clients):
            task.cancel()

    async def wait_closed(self):
        await asyncio.gather(self.acceptor, *tuple(self.clients), return_exceptions=True)


async def serve(path, handler):
    secret = key_path(path)
    if not secret.exists():
        with os.fdopen(open_new(secret), "wb") as stream:
            stream.write(secrets.token_bytes(32))
    key = read_private(secret)
    if len(key) != 32:
        raise Rejected("Invalid named-pipe authentication key")
    if path.parent.name == "gateway":
        grant(secret)
    return PipeServer(path, handler, key)


async def call(path, op, data, timeout):
    from .ipc import MAX_FRAME
    key = read_private(key_path(path))
    raw = json.dumps({"op": op, "data": data or {}}, ensure_ascii=False).encode()
    if len(raw) > MAX_FRAME:
        raise Rejected("IPC: message exceeds size limit")
    def exchange():
        with connection.Client(address(path), family="AF_PIPE", authkey=key) as client:
            client.send_bytes(raw)
            if not client.poll(timeout):
                raise TimeoutError("Named-pipe response timed out")
            response = json.loads(client.recv_bytes(MAX_FRAME))
            if not response.get("ok"):
                raise Rejected(response.get("error", "IPC request failed"))
            return response["result"]
    return await asyncio.wait_for(asyncio.to_thread(exchange), timeout + 20)
