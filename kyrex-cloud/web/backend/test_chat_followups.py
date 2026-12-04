import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from zoneinfo import ZoneInfo

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

import bots
import chat_followups
import chat_notifications
import chat_service
import notification_api
import provider_profiles
import serve
import task_store


SOURCE = 'https://store.example.test/limited-release'
REQUEST = 'Oh man almost forgot we need to get this calendar make sure your on it for me'
EASTERN = ZoneInfo('America/New_York')
NOW = datetime(2027, 1, 8, 12, tzinfo=EASTERN)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv('KYREX_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('WEB_SESSION_SECRET', 'chat-reminder-tests-only')
    monkeypatch.setattr(bots, 'BOTS_FILE', str(tmp_path / 'bots.json'))
    tasks = task_store.CloudTaskStore(tmp_path / 'tasks.db')
    monkeypatch.setattr(chat_service, '_task_store', lambda: tasks)
    monkeypatch.setattr(chat_service.chat_privacy, 'settings', lambda _: {'share_saved_memory': False})
    clock = [NOW]
    monkeypatch.setattr(chat_service, '_user_now', lambda _: clock[0])
    monkeypatch.setattr(task_store, '_now_iso', lambda: clock[0].astimezone(timezone.utc).isoformat())
    provider_profiles.save_profile('alice', {'id': 'test', 'name': 'Test', 'provider': 'openai',
        'api_key': 'test-provider-only', 'base_url': 'https://api.openai.com/v1', 'models': ['m']})
    rift = tmp_path / 'rift'
    rift.mkdir()
    bot = bots.add_bot('chief', 'Overwatcher', 'm', str(rift), owner='alice',
                       policy=serve.coordinator_preset_policy(), status='running',
                       provider_profile_id='test')
    conv = chat_service.create_conversation('alice', bot_id='chief')
    chat_service._append_message('alice', conv, 'user', 'Anything new?')
    chat_service._append_message('alice', conv, 'assistant',
                                 'The limited-release calendar goes on sale Friday at 2 p.m. Eastern.')
    chat_service._write('alice', conv)
    yield tasks, bot, conv, clock
    tasks.close()


def observed_source(tasks, conv):
    read = json.dumps({'actions': [{'action': 'navigate', 'url': SOURCE}, {'action': 'read'}]})
    delegation = tasks.create_delegation(owner='alice', coordinator_bot_id='chief',
        target_bot_id='browser', task_text=read, parent_conversation_id=conv['conversation_id'],
        executor_prefix='browser', task_id='browser-read', status='done')
    tasks.submit('browser', read, executor_prefix='browser', bot_id='browser', chat_id='alice',
                 task_id='browser-read', resolve_bot=False, parent_delegation_id=delegation)
    tasks.set_status('browser-read', 'done', result=json.dumps(
        {'mode': 'browser_read', 'status': 'no_changes', 'browser_sources': [SOURCE]}))
    tasks.mark_delegation_relayed(delegation)


def schedule_frame(**changes):
    return {'action': 'schedule', 'title': 'Limited-release calendar drop',
            'due_at': '2027-01-08T13:58:00-05:00', 'url': SOURCE, **changes}


def test_contextual_followup_survives_restart_and_opens_origin(setup, monkeypatch):
    tasks, _, conv, clock = setup
    cid = conv['conversation_id']
    observed_source(tasks, conv)

    class FakeEngine:
        _handle_chat_followup = chat_service.EngineSession._handle_chat_followup

        def run_turn(self, text, on_token, cancel_check):
            if text == 'Anything new?':
                ok, view = self._handle_chat_followup({'action': 'list'}, cancel_check)
                assert ok and view['reminders'][0]['due'].endswith('1:58 PM EST')
                # A source attempting to schedule during a status check is refused.
                assert not self._handle_chat_followup(schedule_frame(), cancel_check)[0]
                return 'The calendar drop is coming up this afternoon.', None
            assert text == REQUEST
            ok, receipt = self._handle_chat_followup(schedule_frame(), cancel_check)
            assert ok and receipt['state'] == 'scheduled', receipt
            return 'The store opens at 2 p.m. Eastern.', None

    engine = FakeEngine()

    def get_engine(user, conversation, workspace, config):
        assert (user, conversation) == ('alice', cid)
        engine.allowed_tools = config['allowed_tools']
        return engine

    monkeypatch.setattr(chat_service, '_get_engine_session', get_engine)

    async def send(text, identity):
        frames = [frame async for frame in chat_service.stream_chat('alice', cid, text, request_id=identity)]
        assert frames[-1]['status'] == 'complete', frames
        return frames[-1]['content']

    first = asyncio.run(send(REQUEST, 'drop-turn'))
    assert 'Reminder set for Friday, January 8 at 1:58 PM EST.' in first and SOURCE in first
    assert asyncio.run(send(REQUEST, 'drop-turn')) == first
    assert 'coming up' in asyncio.run(send('Anything new?', 'status-turn'))
    assert len(tasks.chat_followups('alice', cid, 'chief', 'scheduled', 50)) == 1
    assert tasks.claim_next('worker') is None
    assert tasks.latest_active_task_for_conversation(cid) is None

    inbox = chat_notifications.NotificationStore()
    key = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    encode = lambda data: base64.urlsafe_b64encode(data).decode().rstrip('=')
    endpoint = 'https://fcm.googleapis.com/fcm/send/reminder-test'
    def session_owner(identity):
        return 'alice' if identity == 'session' else None
    inbox.subscribe('alice', 'a' * 32, 'session', {'endpoint': endpoint,
        'keys': {'p256dh': encode(key), 'auth': encode(b'fixture-key-1234')}},
        'https://chat.example.test', session_owner)
    deliveries = []
    def sender(subscription, identity, private, subject):
        deliveries.append((subscription['endpoint'], identity))
        return 201
    service = notification_api.NotificationService(tasks, chat_service, store=inbox,
        sender=sender, sessions=session_owner)
    service.tick()
    assert inbox.list('alice')['unread'] == 0
    clock[0] = NOW.replace(hour=13, minute=58)
    reopened = task_store.CloudTaskStore(tasks.db_path)
    try:
        restarted = notification_api.NotificationService(reopened, chat_service, store=inbox,
            sender=sender, sessions=session_owner)
        restarted.tick()
        restarted.tick()
        [notice] = inbox.list('alice')['notifications']
        assert notice['kind'] == 'reminder' and notice['conversation'] == cid
        assert deliveries == [(endpoint, notice['id'])]
        assert inbox.get('bob', notice['id']) is None
        for _ in range(2):
            [message] = [message for message in chat_service.get_conversation('alice', cid)['messages']
                         if message['id'].startswith('chat-followup-')]
            assert message['content'] == 'Reminder: Limited-release calendar drop\n\n<' + SOURCE + '>'
        assert chat_service.get_conversation('bob', cid) is None
    finally:
        reopened.close()


def test_only_authorized_owner_turns_can_schedule_or_cancel(setup):
    tasks, bot, conv, clock = setup
    cid = conv['conversation_id']
    context = {'owner': 'alice', 'conversation_id': cid, 'bot': bot}
    turn = {'intent': 'schedule', 'message_id': 'schedule', 'owner_urls': {SOURCE}}
    with pytest.raises(ValueError, match='verified through Browser Bot'):
        chat_followups.handle(chat_service, context, turn,
                              schedule_frame(url='https://invented.example.test/'), lambda: False)
    with pytest.raises(ValueError, match='your own running Overwatcher'):
        chat_followups.handle(chat_service, {**context, 'owner': 'bob'}, turn, schedule_frame(), lambda: False)
    receipt = chat_followups.handle(chat_service, context, turn, schedule_frame(), lambda: False)
    cancel = {'action': 'cancel', 'reminder_id': receipt['reminder_id']}
    with pytest.raises(ValueError, match='did not ask'):
        chat_followups.handle(chat_service, context, {'intent': 'list'}, cancel, lambda: False)
    another = chat_service.create_conversation('alice', bot_id='chief')
    with pytest.raises(ValueError, match='could not be found in this chat'):
        chat_followups.handle(chat_service, {**context, 'conversation_id': another['conversation_id']},
                              {'intent': 'cancel'}, cancel, lambda: False)
    assert chat_followups.handle(chat_service, context, {'intent': 'cancel'}, cancel, lambda: False)['state'] == 'cancelled'
    clock[0] += timedelta(days=1)
    tasks.finish_due_chat_followups()
    assert tasks.chat_followups('alice', cid, 'chief', 'done', 50) == []


def test_concurrent_replays_create_one_reminder_and_one_due_event(setup):
    tasks, _, conv, clock = setup
    cid = conv['conversation_id']
    identity = 'chat-followup-' + 'f' * 32
    due = '2027-01-08T18:58:00+00:00'

    def save_then_close(title):
        store = task_store.CloudTaskStore(tasks.db_path)
        try:
            return store.save_chat_followup('alice', cid, 'chief', identity, due, {'title': title})
        finally:
            store.close()

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(save_then_close, ['First title', 'Second title'])
    assert first == second
    clock[0] += timedelta(days=1)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: tasks.finish_due_chat_followups(), range(2)))
    [event] = tasks.notification_events()
    assert (event['task_id'], event['payload']['status']) == (identity, 'done')


@pytest.mark.parametrize('text', ['Remind me what happened', 'Don’t remind me at 2 p.m.',
                                  'Set a daily reminder', 'Notify me when an email arrives every day',
                                  'Put a reminder on my calendar'])
def test_other_intents_do_not_authorize_one_time_reminders(text):
    assert chat_followups.intent(text) is None
