"""Voice credentials are single-use paired, owner scoped and revocable."""
import asyncio
import json
import time
from types import SimpleNamespace
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import voice_api as api
import chat_service
from voice_devices import VoiceDevices


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv('KYREX_DATA_DIR', str(tmp_path))
    def owner(request):
        if not request.headers.get('x-owner'):
            raise HTTPException(401)
        return request.headers['x-owner']
    monkeypatch.setattr(api, 'owner', owner)
    monkeypatch.setattr(api, 'voice_conversation', lambda user: 'voice-' + user)
    app = FastAPI(); app.include_router(api.router)
    client = TestClient(app)
    code = client.post('/api/connections/voice/connect', headers={'x-owner': 'alice'}).json()['pairing_code']
    pair = client.post('/api/voice/pair', json={'pairing_code': code})
    assert pair.status_code == 200
    token = pair.json()['device_token']
    return client, token, code


def test_pairing_is_single_use_replaced_and_revoked(setup):
    client, token, code = setup
    assert client.post('/api/voice/pair', json={'pairing_code': code}).status_code == 400
    assert client.get('/api/connections/voice').status_code == 401
    assert client.get('/api/voice/session').status_code == 401
    assert client.get('/api/connections/voice', headers={'x-owner': 'bob'}).json()['paired'] is False
    assert VoiceDevices().resolve(token) == ('alice', 'voice-alice')
    client.post('/api/connections/voice/disconnect', headers={'x-owner': 'bob'})
    assert VoiceDevices().resolve(token)[0] == 'alice'
    code2 = client.post('/api/connections/voice/connect', headers={'x-owner': 'alice'}).json()['pairing_code']
    token2 = client.post('/api/voice/pair', json={'pairing_code': code2}).json()['device_token']
    assert VoiceDevices().resolve(token)[0] == 'alice'  # Pairing a PC does not revoke the phone.
    client.post('/api/connections/voice/disconnect', headers={'x-owner': 'alice'})
    with pytest.raises(ValueError): VoiceDevices().resolve(token2)
    assert token2 not in VoiceDevices().path.read_bytes().decode('utf-8', errors='ignore')


def test_phone_text_uses_existing_chat_and_ignores_identity_injection(setup, monkeypatch):
    client, token, _ = setup
    calls = []
    monkeypatch.setattr(chat_service, 'get_conversation', lambda user, cid: {'bot_id': 'overwatcher'} if (user, cid) == ('alice', 'voice-alice') else None)
    async def stream(user, cid, text, cancel, **kwargs):
        calls.append((user, cid, text, kwargs['request_id']))
        yield {'type': 'status', 'status': 'complete', 'content': 'Your calendar has two events.'}
    monkeypatch.setattr(chat_service, 'stream_chat', stream)
    response = client.post('/api/voice/chat', headers=lease(client, token), json={
        'message': ' Show my calendar ', 'request_id': 'a' * 32, 'owner': 'bob', 'conversation_id': 'foreign', 'workspace_id': 'foreign'})
    assert response.status_code == 200 and 'text/event-stream' in response.headers['content-type']
    assert calls == [('alice', 'voice-alice', 'Show my calendar', 'a' * 32)], response.text
    assert 'Your calendar has two events.' in response.text
    assert 'done' in response.text
    assert client.post('/api/voice/chat', json={'message': 'hi', 'request_id': 'a' * 32}).status_code == 401


@pytest.mark.parametrize('message,identity', [('', 'a' * 32), ('x' * 4001, 'a' * 32), ([], 'a' * 32), ('hello', 'invalid')])
def test_bad_transcripts_fail_before_execution(setup, message, identity):
    client, token, _ = setup
    result = client.post('/api/voice/chat', headers=lease(client, token), json={'message': message, 'request_id': identity})
    assert result.status_code == 400


def test_pairing_expiry_and_code_reissue(tmp_path, monkeypatch):
    monkeypatch.setenv('KYREX_DATA_DIR', str(tmp_path))
    devices = VoiceDevices()
    old = devices.begin('alice', 'voice-alice')['pairing_code']
    code = devices.begin('alice', 'voice-alice')['pairing_code']
    with pytest.raises(ValueError): devices.redeem(old)
    with devices.db() as db: db.execute('UPDATE codes SET expires=0')
    with pytest.raises(ValueError): devices.redeem(code)


def lease(client, token):
    headers = {'Authorization': 'Bearer ' + token}
    result = client.post('/api/voice/listen', headers=headers, json={'name': 'Test phone', 'takeover': True})
    assert result.status_code == 200, result.text
    headers['X-Voice-Lease'] = result.json()['lease']
    return headers


def test_voice_location_is_validated_and_bound_to_authenticated_voice_chat(setup, monkeypatch):
    client, token, _ = setup
    monkeypatch.setattr(chat_service, 'get_conversation', lambda user, cid: {'bot_id': 'overwatcher'})
    calls = []
    async def stream(user, cid, text, cancel, **kwargs):
        calls.append((user, cid, kwargs))
        yield {'type': 'status', 'status': 'complete', 'content': 'Open Google Maps.'}
    monkeypatch.setattr(chat_service, 'stream_chat', stream)
    location = {'status': 'available', 'latitude': 10, 'longitude': 20,
                'accuracy_meters': 12, 'captured_at': time.time() * 1000}
    headers = lease(client, token)
    invalid = client.post('/api/voice/chat', headers=headers, json={'message': 'Directions to Example store',
        'request_id': 'c' * 32, 'device_location': {**location, 'latitude': 999}})
    assert invalid.status_code == 400 and not calls
    response = client.post('/api/voice/chat', headers=headers, json={'message': 'Directions to Example store',
        'request_id': 'c' * 32, 'device_location': location, 'owner': 'bob', 'conversation_id': 'foreign'})
    assert response.status_code == 200 and 'Open Google Maps' in response.text
    assert calls[0][0:2] == ('alice', 'voice-alice')
    assert calls[0][2]['device_location'] == location


@pytest.mark.parametrize('desktop', [False, True])
def test_screen_uses_lease_and_only_read_only_vision(setup, monkeypatch, desktop):
    import chat_images
    import serve
    import vision
    client, token, _ = setup
    if desktop:
        headers = {'Origin': 'http://testserver', 'X-Voice-Client': 'd' * 32, 'x-owner': 'alice'}
        response = client.post('/api/voice/listen', headers=headers, json={'name': 'Kbot'})
        headers['X-Voice-Lease'] = response.json()['lease']
        assert client.post('/api/voice/screen', headers={**headers, 'Origin': 'https://foreign.invalid'},
                           content=b'bad').status_code == 403
    else:
        headers = lease(client, token)
    headers.update({'Content-Type': 'image/jpeg', 'X-Voice-Request': 'c' * 32})
    raw = b'\xff\xd8synthetic'
    assert client.post('/api/voice/screen', headers=headers, content=b'bad').status_code == 400
    assert client.post('/api/voice/screen', headers={**headers, 'X-Voice-Lease': 'wrong'},
                       content=raw).status_code == 409
    conv = {'bot_id': 'coordinator', 'conversation_id': 'voice-alice'}
    monkeypatch.setattr(chat_service, 'get_conversation', lambda user, cid: conv)
    bot = {'id': 'coordinator', 'owner': 'bob'}
    monkeypatch.setattr(chat_service, 'resolve_bot_for_user', lambda user, bid: bot)
    monkeypatch.setattr(vision, 'eligible', lambda b: False)
    monkeypatch.setattr(serve, 'coordinator_granted', lambda b: True)
    monkeypatch.setattr(vision, 'select_target', lambda user, bid: {'id': 'vision'})
    calls = []
    def save(user, cid, data):
        calls.append((user, cid, data))
        return {'id': 'reviewed'}
    monkeypatch.setattr(chat_images, 'save', save)
    assert client.post('/api/voice/screen', headers=headers, content=raw).status_code == 403
    assert not calls
    bot['owner'] = 'alice'
    async def stream(user, current, question, ids, rid, cancel, workspace):
        assert user == 'alice' and current == conv and ids == ['reviewed']
        yield {'type': 'delegation', 'delegation': {'delegation_id': 'image-task'}}
        yield {'type': 'status', 'status': 'complete', 'content': 'Waiting for analysis'}
    monkeypatch.setattr(vision, 'stream', stream)
    rec = {'owner': 'alice', 'parent_conversation_id': 'voice-alice',
           'parent_task_id': 'vision-request-' + 'c' * 32, 'executor_prefix': 'vision',
           'status': 'done', 'result_summary': 'A document is open.'}
    monkeypatch.setattr(chat_service, '_task_store', lambda: SimpleNamespace(get_delegation=lambda did: rec))
    monkeypatch.setattr(chat_service, '_reconcile_delegation', lambda store, row: row)
    response = client.post('/api/voice/screen', headers=headers, content=raw)
    assert calls == [('alice', 'voice-alice', raw)]
    assert 'A document is open.' in response.text and 'Waiting for analysis' not in response.text
