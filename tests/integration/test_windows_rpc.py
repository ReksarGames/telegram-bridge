"""Exercise the native WebSocket branch on Linux without Windows API mocks."""
import sys
from types import SimpleNamespace

from aiohttp import web
import aiohttp

from codex_bridge import rpc


async def test_native_transport_authenticates_before_initialize(tmp_path, monkeypatch):
    seen = []
    token = 'fixture-capability-token-not-a-real-secret'
    async def handler(request):
        assert request.headers.get('Authorization') == 'Bearer '+token
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            data = message.json()
            seen.append(data['method'])
            if 'id' in data:
                await ws.send_json({'id': data['id'], 'result': {}})
        return ws
    app = web.Application()
    app.router.add_get('/', handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    records = []
    def record(path):
        records.append(path)
        return {'url': f'ws://127.0.0.1:{port}', 'token': token, 'pid': 1}
    monkeypatch.setattr(rpc, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setitem(sys.modules, 'codex_bridge.windows', SimpleNamespace(
        remote_record=record, websocket_connector=lambda pid: aiohttp.TCPConnector()))
    async def event(data):
        pass
    client = rpc.CodexRPC(tmp_path/'codex.sock', event)
    try:
        await client.connect()
        await client.call('thread/list', {})
        assert records == [tmp_path/'codex.sock']
        assert seen == ['initialize', 'initialized', 'thread/list']
    finally:
        await client.close()
        await runner.cleanup()
