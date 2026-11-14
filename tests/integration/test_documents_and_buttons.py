import asyncio
import json
import os
from dataclasses import replace

import pytest

from codex_bridge import ipc
from codex_bridge.documents import publish_document, read_document
from codex_bridge.mcp import MCPServer
from codex_bridge.mcp_controller import MCPController
from codex_bridge.security import Rejected
from codex_bridge.telegram import BotAPI, Gateway, TelegramError
from conftest import update
from test_telegram import mock_server


@pytest.mark.parametrize('backend', ['codex', 'mcp'])
async def test_mcp_document_gateway_delivery_preserves_bytes_name_and_cleans_export(controller, monkeypatch, tmp_path, backend):
    c = controller if backend == 'codex' else MCPController(replace(controller.config, backend='mcp'), controller.user_id, controller.store)
    c.rpc = controller.rpc
    raw = '# Отчёт\r\n\r\n**Готово.**\r\n'.encode()
    (c.config.projects[0].path / 'report.md').write_bytes(raw)
    async def local_call(path, op, data=None, **kwargs):
        return await c.handle(op, data or {}, local=True)
    monkeypatch.setattr(ipc, 'call', local_call)
    client = MCPServer('a')
    response = await client.request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
        'name': 'bridge_send_file', 'arguments': {'path': 'report.md'}}})
    queued = json.loads(response['result']['content'][0]['text'])
    assert queued['queued'] and queued['filename'] == 'report.md'
    bodies = await c.handle('events', {})
    exported = bodies[0]['document']
    assert read_document(c.config.outbox, exported) == raw
    sent = []
    class API:
        async def send(self, uid, body, *, document):
            assert uid == controller.user_id
            assert document == ('report.md', raw)
            sent.append(body)
            gateway.stop.set()
            return {'message_id': 81}
    state = tmp_path / 'gateway'
    state.mkdir()
    gateway = Gateway({'user_id': controller.user_id}, tmp_path/'socket', c.config.outbox, state, API())
    try:
        await asyncio.wait_for(gateway.delivery(), 3)
        assert len(sent) == 1
        assert not (c.config.outbox / exported).exists()
        assert not await c.handle('events', {})
        assert not c.rpc.calls
    finally:
        gateway.state.close()


@pytest.mark.parametrize('problem', ['outside', 'hidden', 'symlink', 'hardlink', 'secret', 'binary', 'suffix', 'large'])
def test_document_export_rejects_unsafe_or_secret_sources(controller, problem):
    root, outbox = controller.config.projects[0].path, controller.config.outbox
    path = 'report.md'
    (root/path).write_text('# Public report\n')
    if problem == 'outside': path = '../report.md'
    if problem == 'hidden': path = '.env.md'; (root/path).write_text('private')
    if problem == 'symlink': (root/'link.md').symlink_to(root/path); path = 'link.md'
    if problem == 'hardlink': os.link(root/path, root/'link.md')
    if problem == 'secret': (root/path).write_text('token=private-bot-value')
    if problem == 'binary': (root/path).write_bytes(b'\xff\x00')
    if problem == 'suffix': path = 'config.toml'; (root/path).write_text('private')
    if problem == 'large':
        with (root/path).open('wb') as stream: stream.truncate(10*1024**2 + 1)
    with pytest.raises(Rejected):
        publish_document(root, outbox, 'a', 'nonce', path)
    assert not list(outbox.rglob('*.md'))


async def test_document_send_is_local_only(controller):
    with pytest.raises(Rejected, match='locally only'):
        await controller.handle('mcp_send_file', {'project': 'a', 'path': 'report.md'})


async def test_telegram_document_multipart_is_a_file_not_a_text_message():
    received = []
    async def handler(request):
        from aiohttp import web
        parts = await request.multipart()
        fields = {}
        async for part in parts:
            fields[part.name] = (part.filename, bytes(await part.read()))
        received.append((request.path, fields))
        return web.json_response({'ok': True, 'result': {'message_id': 91}})
    runner, base = await mock_server(handler)
    api = BotAPI('fake')
    api.base = base
    try:
        await api.send(123456, {'text': 'Ready'}, document=('Отчёт.md', b'# Report\n'))
        assert received[0][0].endswith('sendDocument')
        assert received[0][1]['document'] == ('Отчёт.md', b'# Report\n')
        assert received[0][1]['caption'][1] == b'Ready'
    finally:
        await api.session.close()
        await runner.cleanup()


@pytest.mark.parametrize('caption', [False, True])
@pytest.mark.parametrize('action', ['accept', 'redo', 'edit'])
async def test_callback_updates_original_message_and_survives_gateway_restart(tmp_path, monkeypatch, caption, action):
    calls = []
    class API:
        async def call(self, method, params):
            calls.append((method, params))
            return True
    async def processed(*args, **kwargs): return {}
    monkeypatch.setattr(ipc, 'call', processed)
    data = f'r:nonce:{action}'
    callback = update(number=31, callback=data)
    message = callback['callback_query']['message']
    message.update(message_id=77, reply_markup={'inline_keyboard': [[{'text': action, 'callback_data': data}]]})
    message['caption' if caption else 'text'] = 'Original review'
    gateway = Gateway({'user_id': 123456}, tmp_path/'socket', tmp_path, tmp_path, API())
    await gateway.process_update(callback)
    gateway.state.close()
    gateway = Gateway({'user_id': 123456}, tmp_path/'socket', tmp_path, tmp_path, API())
    try:
        await gateway.callback_edits()
        method, params = calls[-1]
        assert method == ('editMessageCaption' if caption else 'editMessageText')
        assert params['message_id'] == 77 and params['reply_markup'] == {'inline_keyboard': []}
        text = params['caption' if caption else 'text']
        assert 'Original review' in text
        assert ('Waiting for your edits' if action == 'edit' else f'Selected: {action}') in text
        assert not gateway.setting('callback-edit:77')
    finally:
        gateway.state.close()


async def test_rejected_callback_never_shows_success_or_removes_buttons(tmp_path, monkeypatch):
    calls = []
    class API:
        async def call(self, method, params): calls.append((method, params))
        async def send(self, *args, **kwargs): pass
    async def rejected(*args, **kwargs): raise Rejected('Button expired or already used')
    monkeypatch.setattr(ipc, 'call', rejected)
    gateway = Gateway({'user_id': 123456}, tmp_path/'socket', tmp_path, tmp_path, API())
    callback = update(number=32, callback='a:nonce:yes')
    callback['callback_query']['message']['message_id'] = 78
    try:
        await gateway.process_update(callback)
        await gateway.callback_edits()
        assert all(not method.startswith('editMessage') for method, _ in calls)
        assert 'expired' in calls[-1][1]['text']
    finally:
        gateway.state.close()


async def test_callback_edit_network_failure_is_retried_without_reapplying_decision(tmp_path):
    class API:
        attempts = 0
        async def call(self, method, params):
            self.attempts += 1
            if self.attempts == 1: raise TelegramError('retry')
    api = API()
    gateway = Gateway({'user_id': 123456}, tmp_path/'socket', tmp_path, tmp_path, api)
    gateway.queue_callback_edit({'data': 'a:nonce:yes', 'message': {'message_id': 79, 'text': 'Approval'}})
    try:
        with pytest.raises(TelegramError): await gateway.callback_edits()
        assert gateway.setting('callback-edit:79')
        await gateway.callback_edits()
        assert api.attempts == 2 and not gateway.setting('callback-edit:79')
    finally:
        gateway.state.close()


def test_callback_caption_with_emoji_preserves_decision_within_telegram_limit(tmp_path):
    gateway = Gateway({'user_id': 123456}, tmp_path/'socket', tmp_path, tmp_path, object())
    try:
        gateway.queue_callback_edit({'data': 'r:nonce:redo', 'message': {'message_id': 80, 'caption': '🎨' * 510}})
        params = json.loads(gateway.setting('callback-edit:80'))['params']
        assert len(params['caption'].encode('utf-16-le')) // 2 <= 1024
        assert params['caption'].endswith('⛔ Selected: redo')
    finally:
        gateway.state.close()
