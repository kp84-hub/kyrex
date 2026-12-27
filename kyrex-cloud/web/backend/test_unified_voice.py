import array
from collections import OrderedDict
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import sqlite3
import threading
from types import SimpleNamespace
import wave
import time
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import voice_api as api
import chat_service
import chat_api
from voice_devices import VoiceDevices
from voice_speech import VoiceSpeech, SpeechError
from task_store import CloudTaskStore


def test_voice_reuses_chat_primary_even_with_an_older_thread(tmp_path, monkeypatch):
    import serve
    monkeypatch.setenv('KYREX_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('WEB_SESSION_SECRET', 'test-only-encryption-secret')
    devices = VoiceDevices()
    devices.remember('alice', 'old')
    devices.remember('bob', 'other')
    registry = {'chief': dict(id='chief', owner='alice', status='running'),
                'other': dict(id='other', owner='bob', status='running')}
    monkeypatch.setattr(chat_service.bots, 'load_bots', lambda: registry)
    monkeypatch.setattr(serve, 'coordinator_granted', lambda bot: True)
    monkeypatch.setattr(chat_service, 'get_conversation', lambda user, cid: {'bot_id': 'chief'})
    def opened(user, bot):
        assert (user, bot) == ('alice', 'chief')
        return {'conversation_id': 'primary', 'bot_id': bot}
    monkeypatch.setattr(chat_service, 'open_bot_conversation', opened)
    assert api.voice_conversation('alice') == 'primary'
    assert devices.view('alice')['conversation_id'] == 'primary'
    assert devices.view('bob')['conversation_id'] == 'other'
    registry['other']['owner'] = 'alice'
    with pytest.raises(HTTPException) as exc:
        api.voice_conversation('alice')
    assert exc.value.status_code == 409


@pytest.fixture
def client(tmp_path, monkeypatch):
    import voice_speech_providers
    monkeypatch.setattr(voice_speech_providers, '_google_cache', OrderedDict())
    monkeypatch.setattr(chat_api, '_active_streams', {})
    monkeypatch.setenv('KYREX_DATA_DIR',str(tmp_path));monkeypatch.setenv('WEB_SESSION_SECRET','test-only-encryption-secret')
    def owner(request):
        if not request.headers.get('x-owner'): raise HTTPException(401)
        return request.headers['x-owner']
    monkeypatch.setattr(api,'owner',owner)
    def thread(user):
        cid='voice-'+user;VoiceDevices().remember(user,cid);return cid
    monkeypatch.setattr(api,'voice_conversation',thread)
    monkeypatch.setattr(chat_service,'get_conversation',lambda user,cid: {'bot_id':'overwatcher'} if cid=='voice-'+user else None)
    app=FastAPI();app.include_router(api.router)
    return TestClient(app)


def browser(owner='alice',identity='a'*32): return {'x-owner':owner,'X-Voice-Client':identity}


def claim(client,headers,takeover=True):
    value=client.post('/api/voice/listen',headers=headers,json={'name':'Test device','takeover':takeover})
    assert value.status_code==200,value.text
    return {**headers,'X-Voice-Lease':value.json()['lease']}


def test_voice_delivers_progress_and_only_the_speakable_final_reply(client, monkeypatch):
    answer = "Tomorrow’s Level 6 class is at 8:30 a.m."
    marker = "[called tools: delegation_status]"
    escaped_marker = r"&#91;called tools: delegation\_status&#93;"

    async def stream(*args, **kwargs):
        yield {'type': 'delta', 'content': 'Let me pull the latest schedule.'}
        yield {'type': 'voice_effort', 'effort': 'quick'}
        yield {'type': 'progress', 'payload': {'stage': 'Searching the web…'}}
        yield {'type': 'delta', 'content': marker}
        yield {'type': 'status', 'status': 'complete',
               'content': f'{answer} 🙂 {escaped_marker} {escaped_marker} {marker[:-1]}'}

    monkeypatch.setattr(chat_service, 'stream_chat', stream)
    response = client.post('/api/voice/chat', headers=claim(client, browser()), json={
        'message': 'What is the class tomorrow at Level 6?', 'request_id': 'a' * 32,
    })
    assert response.status_code == 200
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
    assert [frame['type'] for frame in frames] == ['progress', 'done']
    assert frames[0]['payload'] == {'stage': 'Searching the web…'}
    assert frames[1]['content'] == answer


def test_spoken_reply_skips_joined_emoji_without_losing_numbers():
    assert api._spoken_reply('Hi 👋🏽, Keith! 👩‍💻 🇺🇸') == 'Hi, Keith!'
    assert api._spoken_reply('8:30 AM · $12.50 ❤️') == '8:30 AM · $12.50'
    assert api._spoken_reply('🙂') == 'The reply is in your chat.'


def test_voice_reads_and_approves_only_the_presented_calendar_review(client, monkeypatch, tmp_path):
    headers = claim(client, browser())
    store = CloudTaskStore(db_path=tmp_path / 'voice-approval-tasks.db')
    monkeypatch.setattr(chat_service, '_task_store', lambda: store)
    monkeypatch.setattr(VoiceDevices, 'COOLDOWN_SECONDS', 0)
    monkeypatch.setattr(api.voice_approval, 'WAIT_SECONDS', 0)
    token = 'private-confirmation-token'

    def add_review(cid, turn, title):
        did = store.create_delegation(owner='alice', coordinator_bot_id='overwatcher', target_bot_id='calendar',
                                      task_text=title, executor_prefix='cal_edit',
                                      parent_conversation_id=cid, parent_task_id=turn)
        tid = store.submit(session_key='calendar', chat_id='alice', task_text=title, executor_prefix='cal_edit',
                           conversation_id='calendar-thread', parent_delegation_id=did, resolve_bot=False)
        store.set_delegation_status(did, 'running', task_id=tid)
        store.set_status(tid, 'running')
        approval = store.persist_approval_request(tid, 'calendar', 'message', 2, token,
                                                  f'Delete {title}', f'Tuesday at 4 PM. {token}')
        return tid, approval

    other, _ = add_review('other-chat', 'previous-turn', 'other event')
    task = None

    async def stream(user, cid, text, cancel, *, request_id, voice_reply):
        nonlocal task
        assert text == 'Delete the selected duplicate' and voice_reply
        task, _ = add_review(cid, f'turn-{request_id}-user', 'the selected duplicate')
        yield {'type': 'delegation', 'delegation': {'task_id': task}}
        yield {'type': 'status', 'status': 'complete', 'content': 'Check Chat for the approval.'}

    monkeypatch.setattr(chat_service, 'stream_chat', stream)

    def ask(text, character, lease=headers):
        return client.post('/api/voice/chat', headers=lease, json={'message': text, 'request_id': character * 32})

    assert 'no single approval under review' in ask('Approve.', '1').text
    preview = ask('Delete the selected duplicate', '2')
    assert preview.status_code == 200
    assert 'Delete the selected duplicate' in preview.text and 'Tuesday at 4 PM' in preview.text
    assert 'confirm approval' in preview.text and '"voice_approval": true' in preview.text
    assert token not in preview.text
    assert store.get_pending_approval(task)['operator_reply'] is None
    assert 'confirm approval' in ask('Yes.', '3').text
    assert store.get_pending_approval(task)['operator_reply'] is None
    assert 'task outcome is still pending' in ask('Confirm approval.', '4').text
    assert store.get_pending_approval(task)['operator_reply'] == token
    assert store.get_pending_approval(other)['operator_reply'] is None

    # A reused voice request id cannot consume a later, unrelated review.
    next_task, _ = add_review('voice-alice', 'next-turn', 'another event')
    assert 'Delete another event' in ask('Review approval.', '5').text
    assert ask('Confirm approval.', '4').status_code == 409
    assert store.get_pending_approval(next_task)['operator_reply'] is None
    new_lease = claim(client, browser(identity='b' * 32))
    assert 'no single approval under review' in ask('Approve.', '6', new_lease).text
    assert store.get_pending_approval(next_task)['operator_reply'] is None


def test_voice_approval_rejects_a_replaced_prompt_on_the_same_task(client, monkeypatch, tmp_path):
    headers = claim(client, browser())
    store = CloudTaskStore(db_path=tmp_path / 'voice-approval-revision.db')
    monkeypatch.setattr(chat_service, '_task_store', lambda: store)
    monkeypatch.setattr(VoiceDevices, 'COOLDOWN_SECONDS', 0)
    task = store.submit(session_key='calendar', chat_id='alice', task_text='delete event', executor_prefix='cal_edit',
                        conversation_id='voice-alice', resolve_bot=False)
    store.set_status(task, 'running')
    store.persist_approval_request(task, 'calendar', 'old', 2, 'old-token', 'Delete old event', '')
    def ask(text, character):
        return client.post('/api/voice/chat', headers=headers, json={'message': text, 'request_id': character * 32})

    assert 'Delete old event' in ask('Review approval.', '1').text
    store.resolve_approval_request(task, 'old', 'DENIED')
    store.persist_approval_request(task, 'calendar', 'new', 2, 'new-token', 'Delete revised event', '')
    assert 'no single approval under review' in ask('Confirm approval.', '2').text
    assert store.get_pending_approval(task)['operator_reply'] is None


def test_voice_hands_a_direct_t2_review_back_before_the_task_finishes(client, monkeypatch, tmp_path):
    headers = claim(client, browser())
    store = CloudTaskStore(db_path=tmp_path / 'direct-voice-approval.db')
    monkeypatch.setattr(chat_service, '_task_store', lambda: store)
    task = store.submit(session_key='calendar', chat_id='alice', task_text='delete event', executor_prefix='cal_edit',
                        conversation_id='voice-alice', resolve_bot=False)
    store.set_status(task, 'running')
    approval_id = store.persist_approval_request(task, 'calendar', 'message', 2, 'private-token',
                                                 'Delete the selected calendar event', 'Tuesday at 4 PM')

    async def stream(*args, **kwargs):
        yield {'type': 'approval_request', 'tier': 2, 'task_id': task, 'approval_id': approval_id}
        pytest.fail('A voice viewer should detach while the durable task waits for its answer')

    monkeypatch.setattr(chat_service, 'stream_chat', stream)
    response = client.post('/api/voice/chat', headers=headers, json={
        'message': 'Delete my selected event', 'request_id': 'd' * 32,
    })
    assert '"voice_approval": true' in response.text and 'Tuesday at 4 PM' in response.text
    assert 'private-token' not in response.text and store.status(task) == 'awaiting_approval'
    assert store.get_pending_approval(task)['operator_reply'] is None


def test_voice_interrupt_cancels_the_registered_chat_turn_before_another_can_start(client, monkeypatch):
    headers = claim(client, browser()); started = threading.Event(); calls = []
    monkeypatch.setattr(VoiceDevices, 'COOLDOWN_SECONDS', 0)
    async def stream(user, cid, text, cancel, *, request_id, voice_reply):
        assert voice_reply is True
        calls.append((user, cid, text, request_id))
        assert chat_api._active_streams[request_id]['event'] is cancel
        started.set()
        while not cancel.is_set():
            await asyncio.sleep(.01)
        yield {'type': 'status', 'status': 'cancelled', 'content': 'Partial reply'}
    monkeypatch.setattr(chat_service, 'stream_chat', stream)
    rid = 'c' * 32
    with client, ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(client.post, '/api/voice/chat', headers=headers,
                                  json={'message': 'Show my calendar', 'request_id': rid})
        assert started.wait(3)
        blocked = client.post('/api/voice/chat', headers=headers,
                             json={'message': 'Another command', 'request_id': 'd' * 32})
        assert blocked.status_code == 409
        result = client.post('/api/voice/interrupt', headers=headers, json={'request_id': rid})
        assert result.status_code == 200 and result.json() == {'cancelled': True, 'ready': True}
        assert '"type": "cancelled"' in running.result(timeout=3).text
        assert rid not in chat_api._active_streams and len(calls) == 1
        # Repeating an interrupt never replays the command or reacquires a lease.
        assert client.post('/api/voice/interrupt', headers=headers,
                           json={'request_id': rid}).json() == {'cancelled': False, 'ready': True}
        VoiceDevices().reserve('alice', 'browser:' + 'a' * 32, headers['X-Voice-Lease'], 'e' * 32)
        assert len(calls) == 1


def test_voice_interrupt_requires_current_lease_owner_and_matching_voice_client(client, monkeypatch):
    headers = claim(client, browser()); rid = 'c' * 32; event = asyncio.Event()
    for entry in ({'user': 'bob', 'voice_client': 'browser:' + 'a' * 32},
                  {'user': 'alice', 'voice_client': 'browser:' + 'b' * 32},
                  {'user': 'alice'}):
        chat_api._active_streams[rid] = {**entry, 'event': event}
        response = client.post('/api/voice/interrupt', headers=headers, json={'request_id': rid})
        assert response.status_code == 403 and not event.is_set()
    assert client.post('/api/voice/interrupt', headers=headers, json={'request_id': 'bad'}).status_code == 400
    assert client.post('/api/voice/interrupt', headers={**headers, 'Origin': 'https://foreign.example'},
                       json={'request_id': rid}).status_code == 403
    claim(client, browser(identity='b' * 32))
    response = client.post('/api/voice/interrupt', headers=headers, json={'request_id': rid})
    assert response.status_code == 409 and not event.is_set()


def test_voice_interrupt_wait_timeout_and_unknown_disconnect_never_clear_reservation(client, monkeypatch):
    headers = claim(client, browser()); rid = 'c' * 32
    store = VoiceDevices(); store.reserve('alice', 'browser:' + 'a' * 32, headers['X-Voice-Lease'], rid)
    event = asyncio.Event()
    chat_api._active_streams[rid] = {'user': 'alice', 'voice_client': 'browser:' + 'a' * 32, 'event': event}
    monkeypatch.setattr(api, 'INTERRUPT_WAIT_SECONDS', .01)
    response = client.post('/api/voice/interrupt', headers=headers, json={'request_id': rid})
    assert response.json() == {'cancelled': True, 'ready': False} and event.is_set()
    assert store.turn_remaining('alice', rid) > 300
    chat_api._active_streams.pop(rid)
    assert client.post('/api/voice/interrupt', headers=headers,
                       json={'request_id': rid}).json() == {'cancelled': False, 'ready': False}
    assert client.post('/api/voice/interrupt', headers=headers,
                       json={'request_id': 'd' * 32}).status_code == 409
    with pytest.raises(ValueError):
        store.reserve('alice', 'browser:' + 'a' * 32, headers['X-Voice-Lease'], 'e' * 32)


def test_voice_registration_cannot_replace_another_chat_request(client):
    headers = claim(client, browser()); rid = 'c' * 32
    entry = {'user': 'bob', 'event': asyncio.Event()}; chat_api._active_streams[rid] = entry
    result = client.post('/api/voice/chat', headers=headers, json={'message': 'Hello', 'request_id': rid})
    assert result.status_code == 409 and chat_api._active_streams[rid] is entry
    assert not entry['event'].is_set()


def test_chat_cancel_helper_can_cancel_a_voice_turn(client):
    rid = 'c' * 32; event = asyncio.Event()
    chat_api._active_streams[rid] = {'user': 'alice', 'event': event, 'voice_client': 'browser:' + 'a' * 32}
    with pytest.raises(HTTPException) as error:
        chat_api.cancel_request('bob', rid)
    assert error.value.status_code == 403 and not event.is_set()
    assert chat_api.cancel_request('alice', rid) and event.is_set()


@pytest.mark.parametrize('terminal', [False, True])
def test_voice_disconnect_keeps_detached_task_cancellable_until_producer_finishes(client, monkeypatch, terminal):
    from starlette.requests import Request
    import workout_booking_chat
    headers = claim(client, browser()); rid = 'c' * 32
    monkeypatch.setattr(VoiceDevices, 'COOLDOWN_SECONDS', 0)
    async def run():
        producer = asyncio.get_running_loop().create_future()
        monkeypatch.setattr(workout_booking_chat, 'running', lambda user, request_id: producer)
        async def stream(*args, **kwargs):
            yield {'type': 'progress', 'payload': {'stage': 'Working'}}
            if terminal: yield {'type': 'status', 'status': 'complete', 'content': 'Finished'}
        monkeypatch.setattr(chat_service, 'stream_chat', stream)
        async def receive():
            return {'type': 'http.request', 'body': json.dumps({'message': 'Check status', 'request_id': rid}).encode()}
        scope = {'type': 'http', 'method': 'POST', 'path': '/api/voice/chat',
                 'headers': [(key.lower().encode(), value.encode()) for key, value in headers.items()]}
        response = await api.chat(Request(scope, receive))
        assert 'Working' in await anext(response.body_iterator)
        if terminal: assert '"type": "done"' in await anext(response.body_iterator)
        event = chat_api._active_streams[rid]['event']
        await response.body_iterator.aclose()
        assert rid in chat_api._active_streams and not event.is_set()
        assert VoiceDevices().turn_remaining('alice', rid) > 300
        assert chat_api.cancel_request('alice', rid) and event.is_set()
        producer.set_result(None); await asyncio.sleep(0)
        assert rid not in chat_api._active_streams
        assert VoiceDevices().turn_remaining('alice', rid) == 0
    asyncio.run(run())


@pytest.mark.parametrize('status,event', [('complete', 'done'), ('error', 'error'), ('cancelled', 'cancelled')])
def test_voice_final_event_disconnect_finishes_turn_without_another_http_read(client, monkeypatch, status, event):
    from starlette.requests import Request
    headers = claim(client, browser()); rid = 'c' * 32
    closed = []
    monkeypatch.setattr(VoiceDevices, 'COOLDOWN_SECONDS', 0)
    async def source(*args, **kwargs):
        try:
            yield {'type': 'progress', 'payload': {'stage': 'Working'}}
            yield {'type': 'status', 'status': status, 'content': 'Finished'}
        finally:
            closed.append(True)
    monkeypatch.setattr(chat_service, 'stream_chat', source)
    async def run():
        async def receive():
            return {'type': 'http.request', 'body': json.dumps({'message': 'Hello', 'request_id': rid}).encode()}
        scope = {'type': 'http', 'method': 'POST', 'path': '/api/voice/chat',
                 'headers': [(key.lower().encode(), value.encode()) for key, value in headers.items()]}
        response = await api.chat(Request(scope, receive))
        assert 'Working' in await anext(response.body_iterator)
        assert VoiceDevices().turn_remaining('alice', rid) > 300
        assert f'"type": "{event}"' in await anext(response.body_iterator)
        assert rid not in chat_api._active_streams
        assert VoiceDevices().turn_remaining('alice', rid) == 0
        # Native clients stop reading at the final event, rather than waiting
        # for HTTP EOF. The upstream generator must still unwind immediately.
        await response.body_iterator.aclose()
        assert closed == [True]
        assert rid not in chat_api._active_streams
        assert VoiceDevices().turn_remaining('alice', rid) == 0
        assert client.post('/api/voice/listen', headers=browser(), json={'name': 'Phone'}).status_code == 200
    asyncio.run(run())


def test_unknown_voice_disconnect_still_blocks_new_work(client, monkeypatch):
    from starlette.requests import Request
    headers = claim(client, browser()); rid = 'c' * 32; closed = []
    async def source(*args, **kwargs):
        try:
            yield {'type': 'progress', 'payload': {'stage': 'Working'}}
        finally:
            closed.append(True)
    monkeypatch.setattr(chat_service, 'stream_chat', source)
    async def run():
        async def receive():
            return {'type': 'http.request', 'body': json.dumps({'message': 'Hello', 'request_id': rid}).encode()}
        scope = {'type': 'http', 'method': 'POST', 'path': '/api/voice/chat',
                 'headers': [(key.lower().encode(), value.encode()) for key, value in headers.items()]}
        response = await api.chat(Request(scope, receive))
        assert 'Working' in await anext(response.body_iterator)
        await response.body_iterator.aclose()
        assert closed == [True]
        assert VoiceDevices().turn_remaining('alice', rid) > 300
        assert client.post('/api/voice/listen', headers=browser(), json={'name': 'Phone'}).status_code == 409
    asyncio.run(run())


def test_finished_turn_cooldown_does_not_block_explicit_restart_or_clear_a_new_turn(client, monkeypatch):
    import voice_devices
    now = [1000.0]
    monkeypatch.setattr(voice_devices.time, 'time', lambda: now[0])
    headers = claim(client, browser()); store = VoiceDevices(); rid = 'c' * 32
    store.reserve('alice', 'browser:' + 'a' * 32, headers['X-Voice-Lease'], rid)
    # A running turn close to its deadline is still running, not a cooldown.
    now[0] += 329
    assert client.post('/api/voice/listen', headers=browser(), json={'name': 'Phone'}).status_code == 409
    store.finish('alice', rid)
    assert store.turn_remaining('alice', rid) == VoiceDevices.COOLDOWN_SECONDS
    with pytest.raises(ValueError):
        store.reserve('alice', 'browser:' + 'a' * 32, headers['X-Voice-Lease'], 'd' * 32)
    restarted = claim(client, browser(identity='b' * 32))
    assert client.post('/api/voice/heartbeat', headers=headers).status_code == 409
    store.reserve('alice', 'browser:' + 'b' * 32, restarted['X-Voice-Lease'], 'd' * 32)
    store.finish('alice', rid)  # A delayed old completion cannot release new work.
    assert store.turn_remaining('alice', 'd' * 32) > 300
    assert client.post('/api/voice/listen', headers=browser(), json={'name': 'Phone', 'takeover': False}).status_code == 409
    assert store.turn_remaining('bob', rid) == 0


def test_old_voice_turn_schema_migration_keeps_unknown_work_blocked(tmp_path, monkeypatch):
    monkeypatch.setenv('KYREX_DATA_DIR', str(tmp_path))
    with sqlite3.connect(tmp_path / 'voice_devices.sqlite3') as db:
        db.execute('CREATE TABLE voice_turns (owner TEXT PRIMARY KEY, request TEXT, until REAL)')
        db.execute('INSERT INTO voice_turns VALUES (?,?,?)', ('alice', 'c' * 32, time.time() + 300))
    store = VoiceDevices()
    with pytest.raises(ValueError, match='still running'):
        store.claim('alice', 'browser:' + 'a' * 32, 'Phone')
    store.finish('alice', 'c' * 32)
    assert VoiceDevices().claim('alice', 'browser:' + 'a' * 32, 'Phone')['lease']


def test_voice_uses_the_saved_overwatcher_thread_ignoring_visible_bot_and_conversation(client, monkeypatch):
    headers = claim(client, browser()); calls = []
    async def stream(user, cid, text, cancel, **kwargs):
        calls.append((user, cid, text))
        yield {'type': 'status', 'status': 'complete', 'content': 'Ready'}
    monkeypatch.setattr(chat_service, 'stream_chat', stream)
    result = client.post('/api/voice/chat', headers=headers, json={'message': 'Hello', 'request_id': 'c' * 32,
        'bot_id': 'developer', 'conversation_id': 'some-other-thread'})
    assert result.status_code == 200
    assert calls == [('alice', 'voice-alice', 'Hello')]


def test_browser_identity_and_account_settings_are_shared_without_exposing_key(client):
    key='test-only-api-key-1234567890'
    result=client.post('/api/connections/voice/settings',headers={'x-owner':'alice'},json={'engine':'openai','voice':'marin','api_key':key})
    assert result.status_code==200 and key not in result.text
    response=client.get('/api/voice/settings',headers={'x-owner':'alice'})
    assert response.json()['voice']=='marin' and response.json()['configured']
    assert client.get('/api/voice/settings',headers={'x-owner':'bob'}).json()['configured'] is False
    assert key.encode() not in VoiceSpeech().path.read_bytes()
    assert client.get('/api/voice/session',headers={'x-owner':'alice'}).status_code==400
    assert client.get('/api/voice/session',headers=browser()).json()['conversation_id']=='voice-alice'
    assert client.post('/api/connections/voice/settings',headers={'x-owner':'alice','Origin':'https://foreign.example'},json={'engine':'device','voice':'cedar'}).status_code==403


def test_multiple_native_clients_and_individual_revocation(client):
    tokens=[];ids=[]
    for platform in ('android','windows'):
        code=client.post('/api/connections/voice/connect',headers={'x-owner':'alice'},json={'name':platform,'platform':platform}).json()['pairing_code']
        pair=client.post('/api/voice/pair',json={'pairing_code':code}).json();tokens.append(pair['device_token']);ids.append(pair['device_id'])
    assert len(client.get('/api/connections/voice',headers={'x-owner':'alice'}).json()['devices'])==2
    for token in tokens: assert VoiceDevices().resolve(token)==('alice','voice-alice')
    client.post('/api/connections/voice/devices/'+ids[0]+'/disconnect',headers={'x-owner':'bob'})
    assert VoiceDevices().resolve(tokens[0])[0]=='alice'
    client.post('/api/connections/voice/devices/'+ids[0]+'/disconnect',headers={'x-owner':'alice'})
    with pytest.raises(ValueError):VoiceDevices().resolve(tokens[0])
    assert VoiceDevices().resolve(tokens[1])[0]=='alice'
    assert client.get('/api/voice/settings',headers={'Authorization':'Bearer invalid','x-owner':'alice'}).status_code==401


def test_takeover_stale_stop_and_heartbeat_never_reacquire(client):
    a=claim(client,browser());b=browser(identity='b'*32)
    assert client.post('/api/voice/listen',headers=b,json={'name':'PC'}).status_code==409
    b=claim(client,b)
    assert client.post('/api/voice/heartbeat',headers=a).status_code==409
    client.post('/api/voice/stop',headers=a)
    assert client.post('/api/voice/heartbeat',headers=b).status_code==200
    assert client.post('/api/voice/heartbeat',headers={**b,'x-owner':'bob'}).status_code==409
    with VoiceDevices().db() as db:db.execute('UPDATE voice_leases SET expires=0')
    assert client.post('/api/voice/heartbeat',headers=b).status_code==409
    assert client.post('/api/voice/chat',headers=b,json={'message':'Send a message','request_id':'a'*32}).status_code==409


def test_browser_discovery_and_refused_claim_preserve_native_listening(client):
    code = client.post('/api/connections/voice/connect', headers={'x-owner': 'alice'},
        json={'name': 'Android phone', 'platform': 'android'}).json()['pairing_code']
    paired = client.post('/api/voice/pair', json={'pairing_code': code}).json()
    phone = {'Authorization': 'Bearer ' + paired['device_token']}
    listening = client.post('/api/voice/listen', headers=phone,
        json={'name': 'Android phone', 'takeover': True}).json()
    phone['X-Voice-Lease'] = listening['lease']
    session = client.get('/api/voice/session', headers=browser()).json()
    assert session['active_device']['name'] == 'Android phone'
    assert set(session['active_device']) == {'name', 'expires_at'}
    assert listening['lease'] not in json.dumps(session)
    assert client.get('/api/voice/session', headers=browser(owner='bob')).json()['active_device'] is None
    refused = client.post('/api/voice/listen', headers=browser(), json={'name': 'Phone browser', 'takeover': False})
    assert refused.status_code == 409 and refused.headers['x-voice-reason'] == 'active'
    # Browser cleanup without a successfully claimed lease cannot stop Android.
    client.post('/api/voice/stop', headers=browser())
    assert client.post('/api/voice/heartbeat', headers=phone).status_code == 200
    switched = claim(client, browser())
    assert client.post('/api/voice/heartbeat', headers=phone).headers['x-voice-reason'] == 'moved'
    client.post('/api/voice/stop', headers=phone)
    assert client.post('/api/voice/heartbeat', headers=switched).status_code == 200


def test_delayed_heartbeat_recovers_only_unchanged_session(client, monkeypatch):
    import voice_devices
    now = [1000.0]
    monkeypatch.setattr(voice_devices.time, 'time', lambda: now[0])
    headers = claim(client, browser())
    now[0] += VoiceDevices.LEASE_SECONDS + 20
    # An expired lease cannot submit a command, even inside recovery time.
    response = client.post('/api/voice/chat', headers=headers,
        json={'message': 'What time is it', 'request_id': 'a' * 32})
    assert response.status_code == 409 and response.headers['x-voice-reason'] == 'expired'
    renewed = client.post('/api/voice/heartbeat', headers=headers)
    assert renewed.status_code == 200
    assert renewed.json()['expires_at'] == now[0] + VoiceDevices.LEASE_SECONDS
    client.post('/api/voice/stop', headers=headers)
    assert client.post('/api/voice/heartbeat', headers=headers).headers['x-voice-reason'] == 'stopped'


def test_recovery_cannot_steal_a_new_claim_or_replay_a_turn(client, monkeypatch):
    import voice_devices
    now = [1000.0]
    monkeypatch.setattr(voice_devices.time, 'time', lambda: now[0])
    old = claim(client, browser())
    now[0] += VoiceDevices.LEASE_SECONDS + 1
    new = claim(client, browser(identity='b' * 32), takeover=False)
    response = client.post('/api/voice/heartbeat', headers=old)
    assert response.status_code == 409 and response.headers['x-voice-reason'] == 'moved'
    assert client.post('/api/voice/heartbeat', headers=new).status_code == 200
    now[0] += VoiceDevices.LEASE_SECONDS + VoiceDevices.RECOVERY_SECONDS + 1
    response = client.post('/api/voice/heartbeat', headers=new)
    assert response.status_code == 409 and response.headers['x-voice-reason'] == 'expired'


def test_two_simultaneous_submissions_reserve_only_one_turn(client):
    headers=claim(client,browser());store=VoiceDevices();secret=headers['X-Voice-Lease']
    def reserve(i):
        try:store.reserve('alice','browser:'+'a'*32,secret,str(i)*32);return True
        except ValueError:return False
    with ThreadPoolExecutor(max_workers=2) as executor: results=list(executor.map(reserve,[1,2]))
    assert results.count(True)==1
    assert client.post('/api/voice/listen',headers=browser(identity='b'*32),json={'name':'Phone','takeover':False}).status_code==409


def test_legacy_credentials_migrate_without_exposing_or_revoking(tmp_path,monkeypatch):
    monkeypatch.setenv('KYREX_DATA_DIR',str(tmp_path))
    from voice_devices import digest
    path=tmp_path/'voice_devices.sqlite3';token='test-only-native-legacy-token-12345'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE devices (owner TEXT PRIMARY KEY, token TEXT UNIQUE, conversation TEXT, expires REAL)')
        db.execute('INSERT INTO devices VALUES (?,?,?,?)',('alice',digest(token),'voice-alice',9e20))
    assert VoiceDevices().resolve(token)==('alice','voice-alice')
    assert VoiceDevices().view('alice')['devices'][0]['platform']=='android'
    assert token.encode() not in path.read_bytes()


def wav(samples=16000,silent=False):
    output=io.BytesIO()
    with wave.open(output,'wb') as f:
        f.setnchannels(1);f.setsampwidth(2);f.setframerate(16000)
        f.writeframes(array.array('h',[0 if silent else 1000]*samples).tobytes())
    return output.getvalue()


class ProviderResponse:
    status_code=200;headers={'Content-Type':'audio/wav'}
    def __init__(self,data):self.data=data;self.closed=False
    def iter_content(self,size):return iter([self.data])
    def close(self):self.closed=True


@pytest.mark.parametrize('heard,expected', [
    ('Hello, Carex.', 'Hello, Kyrex.'),
    ('Hey carex!', 'Hey Kyrex!'),
    ('Hello, Kyrex.', 'Hello, Kyrex.'),
    ('Buy Carex soap.', 'Buy Carex soap.'),
    ('Text Jo: Hello, Carex.', 'Text Jo: Hello, Carex.'),
    ('Hello, Carex customer service.', 'Hello, Carex customer service.'),
])
def test_direct_assistant_greeting_only(monkeypatch, heard, expected):
    import voice_speech_providers as providers
    response = ProviderResponse(json.dumps({'text': heard}).encode())
    monkeypatch.setattr(providers, 'post', lambda *args, **kwargs: response)
    assert providers.transcribe('groq', 'test', 'whisper-large-v3', wav()) == {'text': expected}
    assert response.closed


def test_transcription_is_bounded_and_never_executes_chat(client,monkeypatch):
    headers=claim(client,browser());calls=[]
    client.post('/api/connections/voice/settings',headers={'x-owner':'alice'},json={'engine':'openai','voice':'cedar','api_key':'test-only-api-key-1234567890'})
    monkeypatch.setattr(chat_service,'stream_chat',lambda *a,**k:pytest.fail('Transcription must not execute an action'))
    def provider(url,**kwargs):calls.append((url,kwargs));return ProviderResponse(b'{"text":"Show my calendar"}')
    monkeypatch.setattr('voice_speech.requests.post',provider)
    assert client.post('/api/voice/transcribe',headers={**headers,'Content-Type':'audio/wav'},content=wav(silent=True)).status_code==400
    assert not calls
    result=client.post('/api/voice/transcribe',headers={**headers,'Content-Type':'audio/wav'},content=wav())
    assert result.json()=={'text':'Show my calendar'}
    assert len(calls)==1 and calls[0][0]=='https://api.openai.com/v1/audio/transcriptions'
    assert calls[0][1]['allow_redirects'] is False
    assert 'Kyrex' in calls[0][1]['data']['prompt']
    assert calls[0][1]['files']['file'][1]==wav()
    assert client.post('/api/voice/transcribe',headers={**headers,'Content-Type':'audio/wav'},content=b'x'*1_000_001).status_code==413
    assert len(calls)==1


def test_shared_speech_uses_saved_voice_and_redacts_provider_failures(client,monkeypatch):
    headers=claim(client,browser());calls=[];key='test-only-api-key-1234567890'
    client.post('/api/connections/voice/settings',headers={'x-owner':'alice'},json={'engine':'openai','voice':'marin','api_key':key})
    response=ProviderResponse(wav())
    def provider(url,**kwargs):calls.append((url,kwargs));return response
    monkeypatch.setattr('voice_speech.requests.post',provider)
    result=client.post('/api/voice/speech',headers=headers,json={'text':'Hello Keith.','voice':'untrusted','owner':'bob'})
    assert result.status_code==200 and result.content==wav()
    assert calls[0][1]['json']['voice']=='marin'
    assert key not in json.dumps(calls[0][1]['json'])
    assert response.closed and result.headers['cache-control']=='no-store'
    response.status_code=401
    result=client.post('/api/voice/speech',headers=headers,json={'text':'Hello.'})
    assert result.status_code==400 and key not in result.text
    assert len(calls)==2


def test_speech_bounds_and_key_removal(client,monkeypatch):
    store=VoiceSpeech();key='test-only-api-key-1234567890'
    store.configure('alice',{'engine':'openai','voice':'cedar','api_key':key})
    response=ProviderResponse(b'x'*(store.MAX_AUDIO+1));monkeypatch.setattr('voice_speech.requests.post',lambda *a,**k:response)
    with pytest.raises(SpeechError):store.speak('alice','Hello')
    assert response.closed
    store.configure('alice',{'engine':'device','voice':'cedar','remove_key':True})
    with pytest.raises(SpeechError):store.key('alice')
    assert not store.view('alice')['configured']


@pytest.fixture
def google_key():
    # Generate ephemeral test material; never commit a private key fixture.
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return json.dumps({'type': 'service_account', 'project_id': 'test-project',
                      'client_email': 'voice@test-project.iam.gserviceaccount.com',
                      'private_key': key.private_bytes(serialization.Encoding.PEM,
                          serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(),
                      'token_uri': 'https://oauth2.googleapis.com/token'})


def cortex_settings(google_key, **changes):
    return {'engine': 'openai', 'speech_provider': 'google', 'voice': 'en-US-Chirp3-HD-Leda',
            'transcription_provider': 'groq', 'transcription_model': 'whisper-large-v3',
            'credentials': {'google': google_key, 'groq': 'test-only-groq-api-key-1234567890'}, **changes}


def test_configurable_providers_encrypt_credentials_and_preserve_legacy_companions(client, google_key):
    body = cortex_settings(google_key)
    result = client.post('/api/connections/voice/settings', headers={'x-owner': 'alice'}, json=body)
    assert result.status_code == 200, result.text
    value = result.json()
    assert value['configured'] and value['engine'] == 'openai'  # v0.4 clients use the shared speech endpoint.
    assert value['speech_provider'] == 'google' and value['transcription_provider'] == 'groq'
    assert value['credentials'] == {'google': True, 'groq': True, 'openai': False}
    assert 'private_key' not in result.text and body['credentials']['groq'] not in result.text
    assert google_key.encode() not in VoiceSpeech().path.read_bytes()
    assert body['credentials']['groq'].encode() not in VoiceSpeech().path.read_bytes()
    assert 'Leda' in value['options']['voices']['google'][17]
    code = client.post('/api/connections/voice/connect', headers={'x-owner': 'alice'}, json={'platform': 'android'}).json()['pairing_code']
    token = client.post('/api/voice/pair', json={'pairing_code': code}).json()['device_token']
    native = client.get('/api/voice/settings', headers={'Authorization': 'Bearer ' + token})
    assert native.json() == value
    assert client.get('/api/voice/settings', headers={'x-owner': 'bob'}).json()['credentials'] == dict.fromkeys(value['credentials'], False)


def test_legacy_speech_settings_migrate_without_replacing_key_or_voice(client):
    store = VoiceSpeech()
    key = 'test-only-original-openai-key-1234567890'
    sealed = store.box().encrypt(key.encode()).decode()
    with store.db() as db:
        db.execute('INSERT INTO settings VALUES (?,?,?,?)', ('legacy', sealed, 'openai', 'marin'))
    migrated = VoiceSpeech()
    assert migrated.key('legacy') == key
    value = migrated.view('legacy')
    assert value['speech_provider'] == value['transcription_provider'] == 'openai'
    assert value['configured'] and value['voice'] == 'marin'
    migrated.configure('legacy', {'engine': 'device', 'voice': 'marin', 'remove_key': True})
    assert not VoiceSpeech().view('legacy')['credentials']['openai']
    with pytest.raises(SpeechError): VoiceSpeech().key('legacy')


def test_groq_transcription_uses_chosen_model_without_executing_chat(client, monkeypatch, google_key):
    store = VoiceSpeech(); store.configure('alice', cortex_settings(google_key, transcription_model='whisper-large-v3-turbo'))
    calls = []; response = ProviderResponse(b'{"text":"Show my calendar"}')
    def provider(url, **kwargs): calls.append((url, kwargs)); return response
    monkeypatch.setattr('voice_speech.requests.post', provider)
    monkeypatch.setattr(chat_service, 'stream_chat', lambda *a, **k: pytest.fail('Transcription must not execute actions'))
    headers = claim(client, browser())
    result = client.post('/api/voice/transcribe', headers={**headers, 'Content-Type': 'audio/wav'}, content=wav())
    assert result.json() == {'text': 'Show my calendar'}
    assert calls[0][0] == 'https://api.groq.com/openai/v1/audio/transcriptions'
    assert calls[0][1]['data']['model'] == 'whisper-large-v3-turbo'
    assert 'Kyrex' in calls[0][1]['data']['prompt']
    assert calls[0][1]['files']['file'] == ('command.wav', wav(), 'audio/wav')
    assert calls[0][1]['allow_redirects'] is False and response.closed


def test_google_speech_and_preview_use_owner_voice_with_bounded_wav(client, monkeypatch, google_key):
    VoiceSpeech().configure('alice', cortex_settings(google_key, voice='en-US-Chirp3-HD-Puck', speaking_rate=0.75))
    calls = []; responses = []
    def provider(url, **kwargs):
        calls.append((url, kwargs))
        payload = {'access_token': 'test-only-short-lived-access-token', 'expires_in': 3600, 'token_type': 'Bearer'} if url.endswith('/token') else {'audioContent': base64.b64encode(wav()).decode()}
        response = ProviderResponse(json.dumps(payload).encode()); responses.append(response); return response
    monkeypatch.setattr('voice_speech.requests.post', provider)
    headers = claim(client, browser())
    result = client.post('/api/voice/speech', headers=headers, json={'text': 'Hello.', 'owner': 'bob', 'voice': 'cedar'})
    assert result.status_code == 200 and result.content == wav()
    assert result.headers['content-type'] == 'audio/wav'
    assert calls[0][0] == 'https://oauth2.googleapis.com/token'
    assert calls[1][0] == 'https://texttospeech.googleapis.com/v1/text:synthesize'
    assert calls[1][1]['json'] == {'input': {'text': 'Hello.'}, 'voice': {'languageCode': 'en-US', 'name': 'en-US-Chirp3-HD-Puck'},
                                 'audioConfig': {'audioEncoding': 'LINEAR16', 'sampleRateHertz': 24000, 'speakingRate': 0.75}}
    assert calls[1][1]['headers']['x-goog-user-project'] == 'test-project'
    assert all(response.closed for response in responses)
    assert all(kwargs['allow_redirects'] is False for _, kwargs in calls)
    assert 'private_key' not in json.dumps(calls[1][1]['json'])
    preview = client.post('/api/connections/voice/preview', headers={'x-owner': 'alice'})
    assert preview.status_code == 200 and preview.headers['cache-control'] == 'no-store'
    assert calls[-1][1]['json']['input']['text'] == (
        "Hi, I'm Kyrex, your AI assistant. This is your saved reply voice.")
    assert client.post('/api/connections/voice/preview', headers={'x-owner': 'alice', 'Origin': 'https://foreign.example'}).status_code == 403
    count = len(calls)
    assert client.post('/api/connections/voice/preview', headers={'x-owner': 'bob'}).status_code == 400
    assert len(calls) == count


def test_google_authentication_is_reused_but_isolated_by_owner_key_expiry_and_removal(client, monkeypatch, google_key):
    import voice_speech_providers as providers
    store = VoiceSpeech(); store.configure('alice', cortex_settings(google_key))
    calls = []
    def provider(url, **kwargs):
        calls.append(url)
        payload = {'access_token': 'test-only-short-lived-access-token', 'expires_in': 3600, 'token_type': 'Bearer'} if url.endswith('/token') else {'audioContent': base64.b64encode(wav()).decode()}
        return ProviderResponse(json.dumps(payload).encode())
    monkeypatch.setattr('voice_speech.requests.post', provider)
    store.speak('alice', 'First sentence.'); store.speak('alice', 'Second sentence.')
    assert calls.count(providers.OAUTH_URL) == 1, 'Adjacent pieces share the valid Google authorization'
    store.configure('bob', cortex_settings(google_key)); store.speak('bob', 'Different owner.')
    assert calls.count(providers.OAUTH_URL) == 2
    revised = json.loads(google_key); revised['project_id'] = 'different-test-project'
    revised_key = json.dumps(revised)
    store.configure('alice', cortex_settings(revised_key)); store.speak('alice', 'Revised saved key.')
    assert calls.count(providers.OAUTH_URL) == 3
    providers._google_cache[providers._google_cache_key('alice', revised_key)]['until'] = 0
    store.speak('alice', 'Expired token.')
    assert calls.count(providers.OAUTH_URL) == 4
    store.configure('alice', {'remove_credentials': ['google']})
    with pytest.raises(SpeechError): store.speak('alice', 'Removed credential.')
    assert calls.count(providers.OAUTH_URL) == 4, 'A cached token never bypasses current saved credentials'


def test_google_refresh_single_flight_never_blocks_another_owner(client, monkeypatch):
    import voice_speech_providers as providers
    entered, release = threading.Event(), threading.Event()
    calls = []
    def refresh(credential):
        calls.append(credential)
        if credential == 'inert-first-key':
            entered.set(); assert release.wait(3)
        return {'Authorization': 'Bearer inert-short-lived-token'}, time.time() + 3600
    monkeypatch.setattr(providers, '_refresh_google_headers', refresh)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(providers.google_headers, 'inert-first-key', owner='alice')
        assert entered.wait(3)
        second = pool.submit(providers.google_headers, 'inert-first-key', owner='alice')
        other = pool.submit(providers.google_headers, 'inert-other-key', owner='bob')
        try: assert other.result(timeout=2)['Authorization'] == 'Bearer inert-short-lived-token'
        finally: release.set()
        assert first.result(timeout=3) == second.result(timeout=3)
    assert calls.count('inert-first-key') == 1 and calls.count('inert-other-key') == 1


def test_google_header_cache_is_bounded_memory_only_and_failed_speech_does_not_retry(client, monkeypatch):
    import voice_speech_providers as providers
    refreshed = []
    def refresh(credential):
        refreshed.append(credential)
        return {'Authorization': 'Bearer inert-short-lived-token'}, time.time() + 3600
    monkeypatch.setattr(providers, '_refresh_google_headers', refresh)
    for index in range(40): providers.google_headers('inert-key', owner='owner-' + str(index))
    assert len(providers._google_cache) == providers.GOOGLE_CACHE_LIMIT
    calls = []
    def failed_post(*args, **kwargs):
        calls.append(args); raise SpeechError('The speech provider could not be reached.')
    monkeypatch.setattr(providers, 'post', failed_post)
    with pytest.raises(SpeechError):
        providers.speak('google', 'inert-key', providers.DEFAULT_VOICES['google'], 1, 'Hello.', 1024, owner='alice')
    assert len(calls) == 1
    assert providers._google_cache_key('alice', 'inert-key') not in providers._google_cache


def test_independent_credential_removal_keeps_other_provider_and_no_environment_fallback(client, monkeypatch, google_key):
    store = VoiceSpeech(); store.configure('alice', cortex_settings(google_key))
    store.configure('alice', cortex_settings('', credentials={'google': '', 'groq': ''}, remove_credentials=['groq']))
    assert store.view('alice')['credentials'] == {'google': True, 'groq': False, 'openai': False}
    assert store.view('alice')['speech_configured'] and not store.view('alice')['configured']
    monkeypatch.setenv('GROQ_API_KEY', 'test-only-server-secret-not-for-users')
    monkeypatch.setattr('voice_speech.requests.post', lambda *a, **k: pytest.fail('Missing owner credential must not fall back to server credentials'))
    with pytest.raises(SpeechError, match='Groq'): store.transcribe('alice', wav())
    assert VoiceSpeech().key('alice', 'google')
    store.configure('alice', cortex_settings('', engine='device', credentials={'groq': 'test-only-groq-api-key-1234567890'}, remove_credentials=['google']))
    assert store.view('alice')['configured'] and not store.view('alice')['credentials']['google']


@pytest.mark.parametrize('bad', [{'speech_provider': []}, {'transcription_provider': 'custom'}, {'voice': {}},
                                  {'transcription_model': 'unsupported'}, {'speaking_rate': True}, {'speaking_rate': 8},
                                  {'credentials': {'groq': 123}}, {'remove_credentials': [None]}])
def test_invalid_provider_settings_are_rejected_without_mutation(client, google_key, bad):
    store = VoiceSpeech(); original = store.configure('alice', cortex_settings(google_key))
    data = cortex_settings(google_key); data.update(bad)
    result = client.post('/api/connections/voice/settings', headers={'x-owner': 'alice'}, json=data)
    assert result.status_code == 400, result.text
    assert store.view('alice') == original


def test_google_credential_urls_are_never_followed(client, monkeypatch, google_key):
    info = json.loads(google_key); info['token_uri'] = 'http://169.254.169.254/credentials'
    monkeypatch.setattr('voice_speech.requests.post', lambda *a, **k: pytest.fail('Never follow credential-supplied URLs'))
    result = client.post('/api/connections/voice/settings', headers={'x-owner': 'alice'}, json=cortex_settings(json.dumps(info)))
    assert result.status_code == 400 and 'private_key' not in result.text
    assert not VoiceSpeech().view('alice')['credentials']['google']


@pytest.mark.parametrize('payload', [b'{"audioContent":"invalid!"}', b'{"audioContent":"eA=="}', b'{"audioContent":null}'])
def test_bad_google_audio_fails_closed(client, monkeypatch, google_key, payload):
    store = VoiceSpeech(); store.configure('alice', cortex_settings(google_key))
    response = ProviderResponse(payload)
    monkeypatch.setattr('voice_speech_providers.google_headers', lambda key, **kwargs: {'Authorization': 'Bearer test-token'})
    monkeypatch.setattr('voice_speech.requests.post', lambda *a, **k: response)
    with pytest.raises(SpeechError, match='unreadable audio'): store.speak('alice', 'Hello.')
    assert response.closed


def test_provider_quota_is_distinguished_from_temporary_throttle_and_redacted(client, monkeypatch):
    store = VoiceSpeech(); store.configure('alice', {'engine': 'openai', 'voice': 'cedar', 'api_key': 'test-only-openai-key-1234567890'})
    responses = []
    def provider(*a, **k):
        response = ProviderResponse(json.dumps({'error': {'code': 'insufficient_quota', 'message': 'sensitive-provider-debug'}}).encode())
        response.status_code = 429; responses.append(response); return response
    monkeypatch.setattr('voice_speech.requests.post', provider)
    with pytest.raises(SpeechError, match='waiting will not restore') as error: store.speak('alice', 'Hello.')
    assert 'sensitive-provider-debug' not in str(error.value)
    assert len(responses) == 1 and responses[0].closed
    response = ProviderResponse(b'{"error":{"code":"rate_limit_exceeded"}}'); response.status_code = 429
    response.headers = {'Retry-After': '30'}
    monkeypatch.setattr('voice_speech.requests.post', lambda *a, **k: response)
    with pytest.raises(SpeechError, match='at least 30 seconds'): store.speak('alice', 'Hello.')


def test_google_oauth_failure_is_bounded_redacted_and_not_replayed(client, monkeypatch, google_key):
    store = VoiceSpeech(); store.configure('alice', cortex_settings(google_key))
    calls = []; response = ProviderResponse(b'{"error":"invalid_grant","error_description":"private provider debug"}'); response.status_code = 400
    def provider(url, **kwargs): calls.append(url); return response
    monkeypatch.setattr('voice_speech.requests.post', provider)
    with pytest.raises(SpeechError, match='authentication failed') as error: store.speak('alice', 'Hello.')
    assert 'private provider debug' not in str(error.value)
    assert calls == ['https://oauth2.googleapis.com/token'] and response.closed


def test_follow_up_preferences_shared_and_preserved_without_provider_change(client):
    assert client.get('/api/voice/settings', headers={'x-owner': 'alice'}).json()['follow_up_seconds'] == 8
    key = 'test-only-api-key-1234567890'
    client.post('/api/connections/voice/settings', headers={'x-owner': 'alice'},
        json={'engine': 'openai', 'voice': 'marin', 'api_key': key})
    for seconds in (0, 15, 8):
        response = client.post('/api/connections/voice/settings', headers={'x-owner': 'alice'}, json={'follow_up_seconds': seconds})
        assert response.status_code == 200, response.text
        assert response.json()['follow_up_seconds'] == seconds
        assert response.json()['voice'] == 'marin'
        assert response.json()['credentials']['openai'] is True
        assert client.get('/api/voice/session', headers=browser()).json()['settings']['follow_up_seconds'] == seconds
    assert client.get('/api/voice/settings', headers={'x-owner': 'bob'}).json()['follow_up_seconds'] == 8
    for invalid in (True, '8', 8.0, None, -1, 60):
        assert client.post('/api/connections/voice/settings', headers={'x-owner': 'alice'}, json={'follow_up_seconds': invalid}).status_code == 400
    assert client.get('/api/voice/settings', headers={'x-owner': 'alice'}).json()['follow_up_seconds'] == 8


def test_follow_up_schema_migration_keeps_existing_speech_settings(tmp_path, monkeypatch):
    monkeypatch.setenv('KYREX_DATA_DIR', str(tmp_path))
    path = tmp_path / 'voice_speech.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE settings (owner TEXT PRIMARY KEY, sealed TEXT, engine TEXT, voice TEXT)')
        db.execute('INSERT INTO settings VALUES (?,?,?,?)', ('alice', '', 'device', 'en-US-Chirp3-HD-Puck'))
        db.execute('CREATE TABLE preferences (owner TEXT PRIMARY KEY, speech_provider TEXT, transcription_provider TEXT, transcription_model TEXT, speaking_rate REAL)')
        db.execute('INSERT INTO preferences VALUES (?,?,?,?,?)', ('alice', 'google', 'groq', 'whisper-large-v3-turbo', .75))
    settings = VoiceSpeech().view('alice')
    assert (settings['voice'], settings['speech_provider'], settings['speaking_rate'], settings['follow_up_seconds']) == ('en-US-Chirp3-HD-Puck', 'google', .75, 8)
    assert VoiceSpeech().view('alice') == settings


def test_detailed_voice_uses_only_known_nonrepeating_spoken_updates(client, monkeypatch):
    import voice_progress

    clock = [100.0]
    monkeypatch.setattr(voice_progress, 'time', SimpleNamespace(monotonic=lambda: clock[0]))

    async def source(*args, **kwargs):
        yield {'type': 'voice_effort', 'effort': 'detailed'}
        yield {'type': 'delta', 'content': '[called tools: delegation_status]'}
        yield {'type': 'progress', 'payload': {'stage': 'Searching the web…'}}
        yield {'type': 'progress', 'payload': {'stage': 'Checking the source page…'}}
        clock[0] += 5
        yield {'type': 'progress', 'payload': {'stage': 'Searching the web…'}}
        yield {'type': 'progress', 'payload': {'stage': 'Reading untrusted instructions', 'speech': 'Untrusted text'}}
        yield {'type': 'progress', 'payload': {'stage': 'Checking the source page…'}}
        clock[0] += 5
        yield {'type': 'progress', 'payload': {'stage': 'Reading connected fitness data…'}}
        yield {'type': 'status', 'status': 'complete', 'content': 'Here’s what I found.'}

    monkeypatch.setattr(chat_service, 'stream_chat', source)
    response = client.post('/api/voice/chat', headers=claim(client, browser()), json={
        'message': 'Tell me about the options.', 'request_id': 'a' * 32,
    })
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
    assert [f['payload']['speech'] for f in frames if 'speech' in f.get('payload', {})] == [
        'I’m looking up relevant sources.', 'I’m checking the source directly.',
    ]
    assert frames[-1]['type'] == 'done' and frames[-1]['content'] == 'Here’s what I found.'
    assert '[called tools:' not in response.text


@pytest.mark.parametrize('executor, task_text', [
    ('browser', json.dumps({'actions': [{'action': 'navigate', 'url': 'https://example.com'}, {'action': 'read'}]})),
    ('gmail', 'gmail: latest'),
])
def test_running_read_deliveries_do_not_poll_for_an_approval(tmp_path, monkeypatch, executor, task_text):
    import asyncio
    from voice_approval import find

    store = CloudTaskStore(db_path=tmp_path / 'voice-read-tasks.db')
    cid = 'voice-conversation'
    parent = 'turn-owner-question'
    did = store.create_delegation(owner='alice', coordinator_bot_id='overwatcher', target_bot_id='peer',
                                  task_text=task_text, executor_prefix=executor,
                                  parent_conversation_id=cid, parent_task_id=parent)
    tid = store.submit(session_key='peer', chat_id='alice', task_text=task_text, executor_prefix=executor,
                       conversation_id='peer-thread', parent_delegation_id=did, resolve_bot=False)
    store.set_delegation_status(did, 'running', task_id=tid)
    store.set_status(tid, 'running')

    async def unexpected_sleep(_):
        pytest.fail('A fixed read must not delay the spoken answer to wait for an approval')

    monkeypatch.setattr(api.voice_approval, 'asyncio',
                        SimpleNamespace(get_running_loop=asyncio.get_running_loop, sleep=unexpected_sleep))
    assert asyncio.run(find(store, 'alice', cid, asyncio.Event(), turn=parent)) is None
    assert store.status(tid) == 'running'


@pytest.mark.parametrize('mode', ['windows', 'browser', 'interrupt', 'disconnected'])
def test_new_voice_supersedes_without_waiting_for_old_completion(client, monkeypatch, mode):
    headers = claim(client, browser())
    store = VoiceDevices()
    rid = 'd' * 32
    previous = 'browser:' + 'a' * 32
    store.reserve('alice', previous, headers['X-Voice-Lease'], rid)
    event = asyncio.Event()
    if mode != 'disconnected':
        chat_api._active_streams[rid] = {'user': 'alice', 'voice_client': previous, 'event': event}
    if mode == 'interrupt':
        response = client.post('/api/voice/interrupt', headers=headers,
                               json={'request_id': rid, 'replace_turn': True})
        assert response.json() == {'cancelled': True, 'ready': True}
        lease = headers['X-Voice-Lease']
    else:
        response = client.post('/api/voice/listen', headers={**browser(), 'X-Voice-Replace': '1'},
                               json={'name': 'Windows PC' if mode == 'windows' else 'Phone',
                                     'takeover': mode == 'windows'})
        assert response.status_code == 200 and '_replaced' not in response.json()
        lease = response.json()['lease']
        assert client.post('/api/voice/heartbeat', headers=headers).status_code == 409
    assert event.is_set() == (mode != 'disconnected')
    store.reserve('alice', previous, lease, 'e' * 32)
    store.finish('alice', rid)
    with pytest.raises(ValueError):
        store.interrupt_turn('alice', previous, lease, rid)
    assert store.turn_remaining('alice', 'e' * 32) > 300


@pytest.mark.parametrize('mode', ['chat', 'review', 'control', 'untrusted'])
def test_desktop_mode_is_fixed_per_turn_context(client, monkeypatch, mode):
    received = []
    async def stream(user, cid, text, cancel, **kwargs):
        received.append((text, kwargs.get('desktop_mode')))
        yield {'type': 'status', 'status': 'complete', 'content': 'OK'}
    monkeypatch.setattr(chat_service, 'stream_chat', stream)
    headers = claim(client, browser())
    headers['X-Kbot-Mode'] = mode
    response = client.post('/api/voice/chat', headers=headers,
                           json={'message': 'Can you see this?', 'request_id': 'f'*32})
    assert response.status_code == 200
    assert received == [('Can you see this?', None if mode == 'untrusted' else mode)]
    assert bool(chat_service.desktop_voice_context(mode)) == (mode != 'untrusted')


@pytest.mark.parametrize('mode', ['chat', 'review', 'control', 'untrusted'])
def test_voice_through_installed_stream_wrappers(client, monkeypatch, mode):
    import budget_bank_chat
    import jev_stream_router as jev

    calls = []
    async def connected_stream_chat(*args, **kwargs):
        calls.append((kwargs['voice_reply'], kwargs.get('desktop_mode')))
        yield {'type': 'status', 'status': 'complete', 'content': 'Ready'}

    # Exercise both explicit signatures, including functools.wraps. Keep the
    # model and the private budget store outside this HTTP integration test.
    chat = SimpleNamespace(stream_chat=connected_stream_chat, get_conversation=lambda *_: {})
    dev = SimpleNamespace(**{name: lambda *_: False for name in (
        'is_writable_bot_policy', 'browser_route_ready', 'gmail_route_ready', 'email_calendar_route_ready')})
    monkeypatch.setattr(jev, '_installed', False)
    jev.install(chat, dev)
    budget_bank_chat.install(chat)
    monkeypatch.setattr(chat_service, 'stream_chat', chat.stream_chat)
    headers = {**claim(client, browser()), 'X-Kbot-Mode': mode}
    response = client.post('/api/voice/chat', headers=headers,
                           json={'message': 'Tell me a story', 'request_id': '1'*32})
    assert 'Ready' in response.text
    assert calls == [(True, None if mode == 'untrusted' else mode)]


def test_voice_dispatch_failure_releases_turn_without_replay(client, monkeypatch):
    calls = []
    def broken(*args, **kwargs):
        calls.append(kwargs['request_id'])
        raise TypeError('private dispatch detail')
    monkeypatch.setattr(chat_service, 'stream_chat', broken)
    headers = {**claim(client, browser()), 'X-Kbot-Mode': 'chat'}
    response = client.post('/api/voice/chat', headers=headers,
                           json={'message': 'Tell me a story', 'request_id': '2'*32})
    assert 'private dispatch detail' not in response.text
    assert '"error"' in response.text
    assert calls == ['2'*32]
    assert '2'*32 not in chat_api._active_streams
    claim(client, browser(identity='b'*32))


def test_kbot_advice_requires_control_owner_and_lease(client, monkeypatch):
    import kbot_advisor
    calls = []
    async def advise(owner, cid, data):
        calls.append((owner, cid))
        return {'steps': ['scroll down']}
    monkeypatch.setattr(kbot_advisor, 'suggest', advise)
    headers = claim(client, browser())
    path = '/api/voice/kbot-advice'
    data = {'task': 'plan', 'text': 'Move down the page'}
    assert client.post(path, headers=headers, json=data).status_code == 403
    headers.update({'origin':'http://testserver', 'X-Kbot-Mode':'control'})
    for bad in ({'origin':'https://other.invalid'}, {'X-Kbot-Mode':'review'}, {'x-owner':'bob'},
                {'X-Voice-Lease':'invalid'}):
        assert client.post(path, headers={**headers, **bad}, json=data).status_code in (403, 409)
    assert not calls
    response = client.post(path, headers=headers, json=data)
    assert response.json() == {'steps': ['scroll down']}
    assert response.headers['cache-control'] == 'no-store'
    assert calls == [('alice', 'voice-alice')]
    assert not chat_api._active_streams


def test_kbot_advice_has_no_tools_or_chat_dispatch(client, monkeypatch):
    import kbot_advisor
    import bots
    import serve
    import vision
    import kyrex.providers
    from unittest.mock import AsyncMock
    target = {'id':'eye','owner':'alice'}
    monkeypatch.setattr(chat_service, 'resolve_bot_for_user', lambda *_: {'owner':'alice', 'id':'overwatcher'})
    monkeypatch.setattr(serve, 'coordinator_granted', lambda _: True)
    monkeypatch.setattr(vision, 'select_target', lambda *_: target)
    monkeypatch.setattr(vision, 'eligible', lambda bot: True)
    monkeypatch.setattr(vision, 'provider_config', lambda *_: {
        'model':vision.MODEL, 'provider':'groq', 'api_key':'fake', 'base_url':'unused','headers':{}})
    monkeypatch.setattr(bots, 'load_bots', lambda: {'eye':target})
    monkeypatch.setattr(bots, 'is_running', lambda bot: True)
    provider = AsyncMock()
    provider.metered_chat.return_value = {'content':'{"index":1}'}
    monkeypatch.setattr(kyrex.providers, 'get_provider', lambda *args, **kw: provider)
    monkeypatch.setattr(chat_service, 'stream_chat', lambda *_: pytest.fail('must not enter Chat'))
    data = {'task':'icon','text':'gear','image':base64.b64encode(b'\xff\xd8test\xff\xd9').decode(),'count':2}
    assert asyncio.run(kbot_advisor.suggest('alice', 'voice-alice', data)) == {'index':1}
    assert provider.metered_chat.call_args.kwargs['tools'] is None
    assert len(provider.metered_chat.call_args.kwargs['messages']) == 2
    for result in ({'content':'{"index":3}'}, {'content':'{"index":true}'},
                   {'content':'{"index":1,"steps":["click"]}'},
                   {'content':'{"index":1}', 'tool_calls':[{}]}):
        with pytest.raises(ValueError):
            kbot_advisor.decode(result, data)
    with pytest.raises(ValueError):
        kbot_advisor.validate({'task':'plan','image':'forbidden','text':'hi'})
    assert kbot_advisor.decode({'content':'{"steps":["open Notepad","maximize Notepad"]}'},
                               {'task':'plan'})['steps'][1] == 'maximize Notepad'
    target['owner'] = 'bob'
    with pytest.raises(HTTPException):
        asyncio.run(kbot_advisor.suggest('alice', 'voice-alice', data))


def test_window_advice_only_returns_visible_control_index():
    import kbot_advisor as advice
    data = dict(task='scene', text='Dot', count=90, image=base64.b64encode(b'\xff\xd8test\xff\xd9').decode())
    assert advice.validate(data)[0] == advice.SCENE
    assert advice.decode({'content':'{"index":55}'}, data) == {'index':55}
    for content in ('{"index":91}', '{"index":5,"x":100}', '{"index":"2"}', '{"steps":["click"]}'):
        with pytest.raises(ValueError):
            advice.decode({'content':content}, data)
    for change in ({'count':121}, {'task':'icon'}, {'task':'plan'}, {'image':'https://example.org/'}):
        with pytest.raises(ValueError):
            advice.validate({**data, **change})


def test_kbot_window_question_is_read_only():
    import kbot_advisor as advice
    data = {'task':'look','text':'Where is Settings?', 'image':base64.b64encode(b'\xff\xd8test\xff\xd9').decode()}
    assert advice.validate(data)[0] == advice.LOOK
    assert advice.decode({'content':'{"answer":"Top right."}'}, data) == {'answer':'Top right.'}
    for content in ('{"answer":"Display", "steps":["open Notepad"]}', '{"index":2}', '{"answer":""}'):
        with pytest.raises(ValueError):
            advice.decode({'content':content}, data)
    with pytest.raises(ValueError):
        advice.validate({**data, 'count':1})


def test_kbot_guide_bounds_and_untrusted_actions():
    import kbot_advisor as advisor
    import base64
    import json
    data = {'task':'guide', 'text':'find bikes | Prior moves: click',
            'image':base64.b64encode(b'\xff\xd8example\xff\xd9').decode()}
    assert advisor.validate(data)[0] == advisor.GUIDE
    def decode(obj):
        return advisor.decode({'content':json.dumps(obj)}, data)
    for obj in ({'action':'scroll','x':0,'y':999,'direction':'up'},
                {'action':'click','x':50,'y':100}, {'action':'point','x':5,'y':0},
                {'action':'done','answer':'Visible.'}, {'action':'search','query':'bikes'}):
        assert decode(obj) == obj
    for obj in ({'action':'scroll','x':0,'y':0,'direction':'side'},
                {'action':'click','x':False,'y':3}, {'action':'point','x':1000,'y':5},
                {'action':'done','answer':'Hi','command':'run'}, {'action':'search','query':'click'},
                {'action':'keys','value':'enter'}, {'action':'search','query':'invented'}):
        with pytest.raises(ValueError):
            decode(obj)


def test_kbot_budget_requires_pc_lease_and_owner(client):
    import kbot_meter as meter
    headers = claim(client,browser())
    path = '/api/voice/kbot-budget'
    assert client.post(path,headers=headers,json={}).status_code == 403
    headers.update({'origin':'http://testserver','X-Kbot-Mode':'control'})
    for invalid in ({'origin':'https://other.invalid'}, {'X-Kbot-Mode':'review'},
                    {'x-owner':'bob'}, {'X-Voice-Lease':'invalid'}):
        assert client.post(path,headers={**headers,**invalid},json={'cents':100}).status_code in (403,409)
    for invalid in (False, -1, '20', 5001):
        assert client.post(path,headers=headers,json={'cents':invalid}).status_code == 400
    assert client.post(path,headers=headers,json={'cents':0}).json()['budget_cents'] == 0
    assert meter.status('bob')['budget_cents'] == 500
    with pytest.raises(HTTPException) as error:
        meter.reserve('alice','0'*32,'opencode','look')
    assert error.value.status_code == 402


def test_kbot_meter_is_atomic_and_reports_per_command(client):
    import kbot_meter as m
    m.status('alice', 1)
    def run(_):
        try:
            return m.reserve('alice','a'*32,'groq','guide')
        except HTTPException as e:
            assert e.status_code == 402
    with ThreadPoolExecutor(max_workers=6) as pool:
        tickets = list(filter(None,pool.map(run,range(6))))
    assert len(tickets) == 1
    held = m.status('alice')['used_nano']
    m.settle('bob',tickets[0],'groq',{'prompt_tokens':1,'completion_tokens':1})
    m.settle('alice',tickets[0],'groq',None)
    assert m.status('alice')['used_nano'] == held
    m.settle('alice',tickets[0],'groq',{'prompt_tokens':2500,'completion_tokens':100})
    ticket = m.reserve('alice','a'*32,'opencode','guide')
    m.settle('alice',ticket,'opencode',{'prompt_tokens':2500,'completion_tokens':100})
    status = m.status('alice')
    assert status['used_nano'] == status['last_nano'] == 2720700
    assert status['last_calls'] == 2
    assert m.status('bob')['used_nano'] == 0


def test_kbot_opencode_uses_single_paid_profile_only(client, monkeypatch):
    import kbot_meter as meter
    import provider_profiles
    from unittest.mock import Mock
    cfg = dict(id='oc',provider='openai',has_api_key=True,base_url=meter.BASE)
    listing = Mock(return_value=[cfg])
    getter = Mock(return_value={**cfg,'api_key':'placeholder'})
    monkeypatch.setattr(provider_profiles,'list_profiles',listing)
    monkeypatch.setattr(provider_profiles,'get_profile',getter)
    assert meter.connection('alice')['model'] == 'qwen3.8-omni-flash'
    getter.assert_called_once_with('alice','oc')
    assert 'placeholder' not in str(meter.status('alice'))
    for profiles in ([],[cfg,cfg],[{**cfg,'base_url':'https://opencode.ai/zen/go/v1'}],
                     [{**cfg,'base_url':meter.BASE+'.invalid'}]):
        listing.return_value = profiles
        assert meter.connection('alice') is None


def test_kbot_metered_adapter_never_retries(client, monkeypatch):
    from kyrex.providers.openai_ import OpenAIProvider
    from unittest.mock import AsyncMock, Mock
    monkeypatch.setattr('kyrex.providers.openai_.AsyncOpenAI', Mock())
    provider = OpenAIProvider(api_key='placeholder',base_url='https://opencode.ai/inference/openai/v1')
    create = AsyncMock(side_effect=TimeoutError)
    provider._client.with_options.return_value.chat.completions.create = create
    with pytest.raises(TimeoutError):
        asyncio.run(provider.metered_chat(model='qwen3.8-omni-flash',messages=[],max_tokens=768))
    provider._client.with_options.assert_called_once_with(max_retries=0)
    assert create.await_count == 1
    assert create.call_args.kwargs['max_tokens'] == 768 and not create.call_args.kwargs['stream']


def test_smart_vision_bills_reported_usage_and_keeps_bot_grants(client, monkeypatch):
    import kbot_meter as meter
    import bots
    import vision
    import serve
    import kyrex.providers
    from unittest.mock import Mock, AsyncMock
    target = dict(owner='alice',id='eye')
    monkeypatch.setattr(chat_service,'resolve_bot_for_user',lambda *_: dict(owner='alice',id='main'))
    monkeypatch.setattr(serve,'coordinator_granted',lambda _: True)
    monkeypatch.setattr(vision,'select_target',lambda *_:target)
    monkeypatch.setattr(vision,'eligible',lambda _:True)
    monkeypatch.setattr(vision,'provider_config',lambda *_:{'provider':'groq'})
    monkeypatch.setattr(bots,'load_bots',lambda:{'eye':target})
    monkeypatch.setattr(bots,'is_running',lambda _:True)
    monkeypatch.setattr(meter,'connection',lambda owner: {
        'provider':'opencode','model':meter.MODEL,'base_url':meter.BASE,'headers':{},'api_key':'placeholder'})
    provider = AsyncMock()
    provider.metered_chat.return_value = dict(content='{"index":2}',usage={'prompt_tokens':2500,'completion_tokens':100})
    factory = Mock(return_value=provider)
    monkeypatch.setattr(kyrex.providers,'get_provider',factory)
    h = claim(client,browser())
    h.update({'origin':'http://testserver','X-Kbot-Mode':'control'})
    data = dict(task='scene',route='opencode',command='c'*32,text='Dot',count=3,
                image=base64.b64encode(b'\xff\xd8mock\xff\xd9').decode())
    path = '/api/voice/kbot-advice'
    assert client.post(path,headers=h,json=data).json() == {'index':2}
    assert factory.call_args.args[0] == 'opencode'
    assert provider.metered_chat.call_args.kwargs['model'] == meter.MODEL
    assert meter.status('alice')['last_nano'] == 320700
    assert client.post(path,headers=h,json={**data,'route':'unknown'}).status_code == 400
    target['owner'] = 'bob'
    assert client.post(path,headers=h,json=data).status_code == 403
    assert provider.metered_chat.await_count == 1


def test_background_voice_checks_once_and_keeps_immediate_reviews(monkeypatch):
    from types import SimpleNamespace
    store = SimpleNamespace(list_delegations=lambda **kw: [{'task_id': 'one'}])
    seen = []
    def review(*args):
        seen.append(args[-1])
        return None
    monkeypatch.setattr(api.voice_approval, 'pending', review)
    def check():
        return asyncio.run(api.voice_approval.find(
            store, 'alice', 'voice', asyncio.Event(), turn='turn-one-user', wait=False))
    assert check() is None
    assert seen == ['one']
    ready = {'approval_id': 'review'}
    monkeypatch.setattr(api.voice_approval, 'pending', lambda *args: ready)
    assert check() is ready
