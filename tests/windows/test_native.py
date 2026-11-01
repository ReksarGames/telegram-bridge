"""Real Windows ACL, named-pipe and AppContainer checks; no AI or Telegram calls."""
import asyncio
from multiprocessing import connection
import os
from pathlib import Path
import subprocess
import sys

import pytest

pytest.importorskip('win32api')

import win32con
import win32security

from codex_bridge import ipc, windows
from codex_bridge.security import Rejected
from codex_bridge.setup import write_new
from codex_bridge.windows_ipc import address, key_path


def test_private_config_acl_and_exclusive_lock(tmp_path):
    root = tmp_path/'private'
    windows.private_dir(root)
    config = root/'controller.toml'
    write_new(config, 'user_id = 123456\n')
    assert windows.read_private(config) == b'user_id = 123456\n'
    fd = windows.lock(root/'controller.lock')
    try:
        with pytest.raises(Rejected):
            windows.lock(root/'controller.lock')
    finally:
        os.close(fd)
    sd = win32security.GetNamedSecurityInfo(str(config), win32security.SE_FILE_OBJECT,
                                           win32security.DACL_SECURITY_INFORMATION)
    acl = sd.GetSecurityDescriptorDacl()
    acl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_READ,
                           win32security.ConvertStringSidToSid('S-1-1-0'))
    win32security.SetNamedSecurityInfo(str(config), win32security.SE_FILE_OBJECT,
                                      win32security.DACL_SECURITY_INFORMATION, None, None, acl, None)
    with pytest.raises(Rejected):
        windows.read_private(config)


def test_hardlinked_config_is_rejected(tmp_path):
    root = tmp_path/'private'
    windows.private_dir(root)
    path = root/'controller.toml'
    write_new(path, 'fixture')
    os.link(path, root/'second.toml')
    with pytest.raises(Rejected):
        windows.read_private(path)


def test_junction_is_rejected(tmp_path):
    target, link = tmp_path/'target', tmp_path/'junction'
    target.mkdir()
    subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(link), str(target)],
                   check=True, capture_output=True)
    try:
        with pytest.raises(Rejected):
            windows.plain_path(link/'secret.toml')
    finally:
        link.rmdir()


async def test_named_pipe_bounded_authenticated_request(tmp_path):
    root = tmp_path/'private'
    windows.private_dir(root)
    path = root/'local.sock'
    seen = []
    async def handler(op, data):
        seen.append((op, data))
        return {'value': data.get('value')}
    server = await ipc.serve(path, handler)
    try:
        assert await ipc.call(path, 'context', {'value': 'Unicode 😀'}) == {'value': 'Unicode 😀'}
        with pytest.raises(Rejected):
            await ipc.call(path, 'context', {'value': 'x'*200000})
        def wrong_key():
            with pytest.raises(connection.AuthenticationError):
                connection.Client(address(path), family='AF_PIPE', authkey=b'wrong-key')
        await asyncio.wait_for(asyncio.to_thread(wrong_key), 10)
        assert seen == [('context', {'value': 'Unicode 😀'})]
        windows.check_acl(key_path(path))
    finally:
        server.close()
        await server.wait_closed()


async def test_websocket_token_is_not_sent_to_a_wrong_process():
    import aiohttp
    from aiohttp import web
    seen = []
    async def handler(request):
        seen.append(request.headers.get('Authorization'))
        return web.Response(text='ok')
    app = web.Application()
    app.router.add_get('/', handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with aiohttp.ClientSession(connector=windows.websocket_connector(-1)) as client:
            with pytest.raises(Rejected):
                await client.get(f'http://127.0.0.1:{port}', headers={'Authorization': 'Bearer fixture'})
        assert seen == []
        async with aiohttp.ClientSession(connector=windows.websocket_connector(os.getpid())) as client:
            async with client.get(f'http://127.0.0.1:{port}', headers={'Authorization': 'Bearer fixture'}) as response:
                assert response.status == 200
        assert seen == ['Bearer fixture']
    finally:
        await runner.cleanup()


def test_real_appcontainer_file_isolation():
    windows.check_isolation()


async def test_appcontainer_can_use_only_the_gateway_pipe(tmp_path):
    import json
    windows.check_isolation()
    root = tmp_path/'private'
    windows.private_dir(root)
    gateway, state = root/'gateway', root/'worker'
    windows.private_dir(gateway)
    windows.private_dir(state)
    windows.grant(state, writable=True)
    async def handler(op, data):
        return {'value': 'gateway-ok'}
    gateway_path, local_path = gateway/'gateway.sock', root/'local.sock'
    servers = [await ipc.serve(gateway_path, handler), await ipc.serve(local_path, handler)]
    output = state/'result.json'
    code = ('import asyncio,json\nfrom pathlib import Path\n'
            'from codex_bridge import ipc,windows\n'
            f'local=Path({str(key_path(local_path))!r})\n'
            'try:\n windows.read_private(local)\n'
            'except Exception:\n pass\n'
            'else:\n raise SystemExit(12)\n'
            f'result=asyncio.run(ipc.call(Path({str(gateway_path)!r}),"context"))\n'
            f'Path({str(output)!r}).write_text(json.dumps(result))\n')
    environment = {k: os.environ[k] for k in ['SystemRoot', 'WINDIR', 'LOCALAPPDATA', 'USERPROFILE'] if k in os.environ}
    environment.update(TEMP=str(state), TMP=str(state), PYTHONDONTWRITEBYTECODE='1',
                       PYTHONPATH=str(Path(windows.__file__).parent.parent))
    process = None
    try:
        process = windows.Process([sys.executable, '-c', code], environment, state, sandbox=True)
        assert await asyncio.wait_for(process.wait(), 30) == 0
        assert json.loads(output.read_text()) == {'value': 'gateway-ok'}
    finally:
        if process is not None:
            if process.returncode is None:
                process.terminate()
            process.close()
        for server in servers:
            server.close()
            await server.wait_closed()


async def test_job_object_terminates_managed_process(tmp_path):
    root = tmp_path/'private'
    windows.private_dir(root)
    process = windows.Process([sys.executable, '-c', 'import time; time.sleep(60)'], dict(os.environ), root)
    assert process.returncode is None
    process.terminate()
    assert await asyncio.wait_for(process.wait(), 10) != 0
    process.close()


def test_remote_record_rejects_non_loopback_and_wrong_pid(tmp_path):
    import json
    root = tmp_path/'private'
    windows.private_dir(root)
    path = root/'codex.sock'
    for url in ['ws://0.0.0.0:9000', 'ws://127.0.0.1:9000']:
        write_new(path, json.dumps({'url': url, 'token': 'x'*48, 'pid': -1}))
        with pytest.raises(Rejected):
            windows.remote_record(path)
        path.unlink()


async def test_existing_app_server_identity_blocks_a_competing_writer(tmp_path):
    import json
    root = tmp_path/'private'
    windows.private_dir(root)
    write_new(root/'codex.sock', json.dumps({'pid': os.getpid()}))
    with pytest.raises(Rejected, match='competing writer'):
        await windows.start_codex(root, dict(os.environ))
