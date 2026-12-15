"""Actual native Chat stream: one owner review, exact class, no live bookings."""
import asyncio
import json
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import booking_schema as common
import booking_store
import bots
import browser_host_bridge
import browser_hosts
import chat_service as chat
import workout_class_reader
import serve
import workout_booking_chat as flow
import workout_action_choice as choice

_REAL_CLASSIFY = choice.classify
import workout_booking_schema as schema
from task_store import CloudTaskStore

DAY = (datetime.now(ZoneInfo('America/New_York')) + timedelta(days=1)).date().isoformat()
DETAILS = {'date': DAY, 'time': '08:30', 'event_id': 'c' * 24,
           'class_name': 'Group Fitness Class', 'trainer_name': 'Donna Albertone',
           'start': int(datetime.fromisoformat(DAY + 'T08:30').replace(tzinfo=ZoneInfo('America/New_York')).timestamp())}
PORTAL = 'https://app.glofox.com/portal/#/branch/' + schema.BRANCH + '/classes-list-view'
API = 'https://api.glofox.com/2.3/branches/' + schema.BRANCH + '/bookings'


def control():
    c = {'ref': 'c0', 'selector': 'css=#book', 'frame': PORTAL, 'label': 'Book',
         'tag': 'button', 'type': 'button', 'value': '', 'href': '', 'required': False,
         'disabled': False, 'form_action': '', 'form_method': '', 'options': []}
    c['fingerprint'] = common.fingerprint(c)
    return c


def day_control(day, *, padded=False):
    wanted = datetime.fromisoformat(day)
    weekday = ('MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN')[wanted.weekday()]
    c = control()
    number = f'{wanted.day:02d}' if padded else str(wanted.day)
    c.update(ref='c-day', selector='css=#requested-day', tag='li', label=f'{weekday}\n{number}')
    c['fingerprint'] = common.fingerprint(c)
    return c


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv('KYREX_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('WEB_SESSION_SECRET', 'workout-test-only')
    monkeypatch.setenv('KYREX_PROVIDER', 'openai')
    monkeypatch.setenv('KYREX_API_KEY', 'test-key')
    monkeypatch.setenv('KYREX_MODEL', 'test-model')
    monkeypatch.setattr(chat, '_data_dir', lambda: tmp_path)
    monkeypatch.setattr(bots, 'BOTS_FILE', str(tmp_path / 'bots.json'))
    rift = tmp_path / 'rift'; rift.mkdir()
    bots.add_bot('browser-bot', 'Browser Bot', 'openai:test-model', str(rift), owner='alice',
                 status='running', policy=serve.browser_preset_policy(), browser_allowlist=['*'])
    host = SimpleNamespace(host_id='test-host', is_available=lambda: True)
    monkeypatch.setattr(browser_hosts, 'host_for', lambda owner, bot: host if owner == 'alice' and bot == 'browser-bot' else None)
    state = {'calls': [], 'posts': 0, 'outcome': 'confirmed', 'changed_class': False, 'model': 0}
    # These legacy tests isolate native booking preparation/execution. Mode
    # ambiguity is covered below through the same Chat entry point.
    async def booking_intent(user, conv, text, cancel):
        return {'action': 'booking', 'evidence': text}
    monkeypatch.setattr(choice, 'classify', booking_intent)

    task = CloudTaskStore(db_path=tmp_path / 'tasks.db'); monkeypatch.setattr(chat, '_task_store', lambda: task)
    def class_at(day, clock):
        d = dict(DETAILS); d.update(date=day, time=clock)
        d['start'] = int(datetime.fromisoformat(day + 'T' + clock).replace(tzinfo=ZoneInfo('America/New_York')).timestamp())
        if state['changed_class']: d['trainer_name'] = 'Different Trainer'
        return d
    monkeypatch.setattr(workout_class_reader, 'class_at', class_at)
    async def provider(**kw):
        state['model'] += 1
        data = json.loads(kw['messages'][1]['content'])
        if kw['messages'][0]['content'].startswith('Extract'):
            messages = '\n'.join(data['owner_messages'])
            values = dict(data['current_details']); evidence = {}
            if 'tomorrow' in messages: values['date'] = DAY; evidence['date'] = 'tomorrow'
            if '8:30 AM' in messages: values['time'] = '08:30'; evidence['time'] = '8:30 AM'
            if '9:30 AM' in messages: values['time'] = '09:30'; evidence['time'] = '9:30 AM'
            return {'content': json.dumps({'details': values, 'evidence': evidence})}
        if state.get('past_default') and 'Event passed' in data.get('snapshot', {}).get('text', ''):
            state['past_model_views'] = state.get('past_model_views', 0) + 1
            return {'content': json.dumps({'action': 'blocked', 'evidence': data['snapshot']['text']})}
        return {'content': json.dumps({'action': 'click', 'ref': 'c0'})}
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=provider))
    def browser(**kw):
        spec = json.loads(kw['task_text'])[schema.ACTION]
        store = booking_store.BookingStore(); store.authorize(kw['owner'], kw['bot_id'], kw['host_id'], kw['task_text'])
        assert store.active(kw['owner'], kw['bot_id'], kw['host_id'], kw['task_text'])
        state['calls'].append(spec)
        if spec['stage'] == 'verify':
            assert not spec['steps'] and 'submit' not in spec and 'expected' not in spec
            if state.get('verify_error'): return None, 'HostUnavailable: read failed'
            return {'mode': schema.ACTION, 'outcome': state.get('verified_outcome', 'unknown'),
                    'reference': 'd' * 24, 'url': PORTAL,
                    'verification': state.get('verification')}, None
        if state.get('login_required'):
            return {'mode': schema.ACTION, 'final_response': 'Sign in to your Glofox member account in the Browser Host manual viewer first.'}, None
        c = control()
        class_text = 'Group Fitness Class ' + state.get('terms', 'Included in your membership')
        snap = {'url': PORTAL, 'title': 'Level 6', 'text': 'My bookings ' + class_text,
                'controls': [c], 'blocked': False, 'contexts': {'c0': class_text}, 'signed_in': True}
        selected = any(s['control']['selector'] == 'css=#requested-day' for s in spec['steps'])
        if state.get('past_default') and (not selected or state.get('still_past')):
            day = day_control(spec['details']['date'], padded=state.get('padded_day', False))
            snap.update(text='Group Fitness Class 8:30 am - 45 Minutes Event passed 5/18 Joined Austin Ordonez',
                        controls=[] if state.get('hide_day') or selected else [day])
            return {'mode': schema.ACTION, 'snapshot': snap}, None
        if spec['stage'] == 'submit':
            expected = schema.review_hash(snap, c, spec['request'], spec['details']) if state.get('scoped_review') else common.review_hash(snap)
            assert spec['expected'] == expected
            if state['outcome'] == 'changed':
                return {'mode': schema.ACTION, 'outcome': 'changed', 'change_reason': 'page_changed'}, None
            state['posts'] += 1
            return {'mode': schema.ACTION, 'outcome': state['outcome'], 'reference': 'd' * 24,
                    'url': PORTAL, 'verification': state.get('verification')}, None
        if any(s['control']['selector'] == 'css=#book' for s in spec['steps']):
            template = schema.request_template(API, 'POST', {'model': 'event', 'model_id': 'c' * 24,
                'user_id': 'e' * 24, 'join_waiting_list': False}, state.get('member', 'f' * 64))
            if state.get('legacy_member'):
                template = schema.request_template('https://api.glofox.com/2.0/bookings', 'POST',
                    {'model': 'event', 'model_id': 'c' * 24, 'guest_bookings': 0, 'pay_gym': False}, 'f' * 64)
                if state.get('alter_adapter'): template['body']['guest_bookings'] = 1
            review = {'submit': c, 'request': template,
                'steps': [s for s in spec['steps'] if s['control']['selector'] != 'css=#book'],
                'terms': state.get('terms', 'Group Fitness Class Included in your membership')}
            if state.get('scoped_review'):
                review['expected'] = schema.review_hash(snap, c, template, spec['details'])
                if state.get('tamper_review'): review['expected'] = 'a' * 64
            return {'mode': schema.ACTION, 'snapshot': snap, 'review': review}, None
        return {'mode': schema.ACTION, 'snapshot': snap}, None
    monkeypatch.setattr(browser_host_bridge, 'request_browser_dispatch', browser)
    cid = chat.create_conversation('alice')['conversation_id']
    yield cid, state, tmp_path
    chat.close_all_engine_sessions()


def turn(rig, text, request_id=None, owner='alice', cancel=None):
    async def run():
        return [f async for f in chat.stream_chat(owner, rig[0], text, request_id=request_id, cancel_event=cancel)]
    return asyncio.run(run())


def test_yes_to_an_ordinary_level6_offer_prepares_then_waits_for_exact_approval(rig, monkeypatch):
    def no_delegation(*args, **kwargs):
        pytest.fail('A supported Level 6 signup must not delegate to Calendar.')
    monkeypatch.setattr(chat.delegation, 'submit_delegation', no_delegation)
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', 'What is the Level 6 class tomorrow?')
    chat._append_message('alice', conv, 'assistant',
        "Level 6 lists an 8:30 AM class tomorrow. Do you want me to book it?")
    chat._write('alice', conv)

    preview = turn(rig, 'Yes.', 'accept-offer')[-1]
    assert preview['status'] == 'complete' and 'Reply **yes**' in preview['content'], preview
    assert DETAILS['trainer_name'] in preview['content']
    assert not rig[1]['posts']
    assert {spec['stage'] for spec in rig[1]['calls']} == {'prepare'}
    assert all(spec['details']['date'] == DAY and spec['details']['time'] == '08:30'
               for spec in rig[1]['calls'])
    assert turn(rig, 'Yes.', 'accept-offer')[-1]['content'] == preview['content']
    assert not rig[1]['posts']

    confirmed = turn(rig, 'yes', 'approve-exact-class')[-1]
    assert 'Glofox confirmed' in confirmed['content'] and rig[1]['posts'] == 1
    assert not chat._task_store().list_delegations(owner='alice')


@pytest.mark.parametrize('message,offered', [
    ('Could you fit me into the 8:30 AM at Level Six tomorrow?', False),
    ('Count me in.', True),
    ('I’m in if there’s room.', True),
])
def test_conversational_signup_uses_semantic_routing_and_exact_review(rig, monkeypatch, message, offered):
    import booking_chat
    conv = chat.get_conversation('alice', rig[0])
    if offered:
        chat._append_message('alice', conv, 'assistant',
            'Level 6 has an 8:30 AM class tomorrow. Want me to book it?')
        chat._write('alice', conv)
    monkeypatch.setattr(choice, 'classify', _REAL_CLASSIFY)
    classified = []
    parse_json = booking_chat.model_json

    async def model_json(provider, model, prompt, payload, cancel):
        if 'current_reply' not in payload:
            return await parse_json(provider, model, prompt, payload, cancel)
        assert 'availability or current-booking question alone is a read' in prompt
        assert payload['current_reply'] == message
        assert payload['recent_studio_offer'] == ({'date': DAY, 'time': '08:30'} if offered else None)
        classified.append(message)
        return {'action': 'booking', 'evidence': message, 'reference_id': None}

    monkeypatch.setattr(booking_chat, 'model_json', model_json)
    answer = turn(rig, message, 'semantic-signup')[-1]['content']
    assert 'Reply **yes**' in answer and DETAILS['trainer_name'] in answer
    assert classified == [message] and rig[1]['calls'] and not rig[1]['posts']
    assert all(c['details']['date'] == DAY and c['details']['time'] == '08:30' for c in rig[1]['calls'])


def test_semantic_class_availability_question_does_not_start_preparation(rig, monkeypatch):
    conv = chat.get_conversation('alice', rig[0])
    question = 'Is there room at Level Six tomorrow at 8:30 AM?'
    assert choice.candidate(question, conv)

    async def availability(*args):
        return {'action': 'none', 'evidence': question}

    monkeypatch.setattr(choice, 'classify', availability)
    decision = asyncio.run(choice.resolve('alice', conv, question, None, chat._WORKSPACE_UNSET))
    assert decision['action'] == 'none'
    assert not rig[1]['posts'] and not rig[1]['calls']


@pytest.mark.parametrize('offer', [
    'Level 6 is at 8:30 AM tomorrow. Want me to add it to your calendar?',
    'Do you want me to book Level 6 or put the 8:30 AM class on your calendar?',
    'Level 6 is at 8:30 AM tomorrow. Do you want me to book dinner?',
    'Glofox confirmed your Level 6 booking for tomorrow at 8:30 AM.',
])
def test_plain_yes_requires_one_specific_studio_signup_offer(offer):
    from workout_action_choice import accepted_studio_offer
    now = datetime.now(ZoneInfo('America/New_York'))
    conv = {'messages': [{'role': 'assistant', 'content': offer, 'created_at': now.isoformat()}]}
    assert accepted_studio_offer('Yes.', conv, now=now) is None


@pytest.mark.parametrize('clock, expected', [('8:30', '08:30'), ('9:30', None)])
def test_studio_offer_matches_a_shorthand_time_to_the_saved_routine(monkeypatch, clock, expected):
    import workout_morning_chat as morning
    now = datetime.now(ZoneInfo('America/New_York'))
    monkeypatch.setattr(morning, 'saved_time', lambda owner, day: '08:30')
    conv = {'messages': [{
        'role': 'assistant', 'created_at': now.isoformat(),
        'content': f'Do you want me to book your usual {clock} class at Level 6 today?',
    }]}
    offer = choice.accepted_studio_offer('Yes.', conv, owner='alice', now=now)
    assert offer == {'date': now.date().isoformat(), **({'time': expected} if expected else {})}


def test_trainer_followup_uses_booking_class_source_without_models_or_new_chats(rig, monkeypatch):
    review(rig)
    turn(rig, 'yes', 'confirm')
    before = (rig[1]['posts'], rig[1]['model'], len(rig[1]['calls']))
    reads = []
    def read(day, clock, *, for_booking):
        reads.append((day, clock, for_booking))
        return dict(DETAILS, date=day, time=clock, trainer_name='Updated Coach')
    monkeypatch.setattr(workout_class_reader, 'class_at', read)
    question = 'Check who is running the Level 6 · Group Fitness Class tomorrow at 8:30am'
    answer = turn(rig, question, 'trainer-read')[-1]['content']
    assert 'Glofox lists **Updated Coach**' in answer and DAY in reads[0]
    assert reads == [(DAY, '08:30', False)]
    assert 'Level 6 class schedule' in answer
    assert (rig[1]['posts'], rig[1]['model'], len(rig[1]['calls'])) == before
    assert turn(rig, question, 'trainer-read')[-1]['content'] == answer
    assert len(reads) == 1
    assert len(chat.list_conversations('alice')) == 1
    assert not chat._task_store().list_delegations(owner='alice')


@pytest.mark.parametrize('text', [
    'Who is teaching the Level 6 class tomorrow?',
    'Who is running the Level 6 class tomorrow at 25:30am?',
    'Who is running the Level 6 class 2026-99-99 at 8:30am?',
])
def test_trainer_read_missing_or_invalid_details_never_guesses_or_calls_source(rig, monkeypatch, text):
    monkeypatch.setattr(workout_class_reader, 'class_at', lambda *a, **k: pytest.fail('Missing details must not read.'))
    answer = turn(rig, text)[-1]['content']
    assert 'date' in answer.lower() or 'valid class time' in answer.lower() or 'What time' in answer
    assert not rig[1]['posts'] and not rig[1]['model'] and not rig[1]['calls']


def test_trainer_source_failure_is_terminal_without_calendar_mail_or_browser_fallback(rig, monkeypatch):
    import glofox_api
    def failed(*a, **k): raise glofox_api.GlofoxDataError('PRIVATE remote diagnostic')
    monkeypatch.setattr(workout_class_reader, 'class_at', failed)
    answer = turn(rig, 'Who is running the Level 6 class tomorrow at 8:30am?')[-1]['content']
    assert 'could not verify' in answer and 'PRIVATE' not in answer
    assert not rig[1]['model'] and not rig[1]['calls']
    assert not chat._task_store().list_tasks()


def test_trainer_read_obeys_selected_bot_restrictions(rig, monkeypatch):
    monkeypatch.setattr(workout_class_reader, 'class_at', lambda *a, **k: pytest.fail('Denied reads must not reach Glofox.'))
    bot = bots.get_bot('browser-bot')
    bots.update_bot(bot['id'], policy={**bot['policy'], 'glofox:read': 'deny'})
    conv = chat.get_conversation('alice', rig[0]); conv['bot_id'] = bot['id']; chat._write('alice', conv)
    with pytest.raises(chat.ChatUnavailable, match='restricts'):
        turn(rig, 'Who is running the Level 6 class tomorrow at 8:30am?')
    assert not rig[1]['model'] and not rig[1]['calls']


@pytest.mark.parametrize('text', [
    'Check who is running the Level 6 Group Fitness Class tomorrow at 8:30am',
    'Look up who is the trainer for tomorrow L6 class at 8:30am',
])
def test_trainer_read_on_owned_overwatcher_uses_native_source(rig, monkeypatch, text):
    browser = bots.get_bot('browser-bot')
    bots.add_bot('chief', 'The Overwatcher', 'openai:test-model', browser['rift'],
                 owner='alice', status='running', policy=serve.coordinator_preset_policy())
    conv = chat.get_conversation('alice', rig[0]); conv['bot_id'] = 'chief'; chat._write('alice', conv)
    reads = []
    def read(day, clock, *, for_booking):
        reads.append((day, clock, for_booking)); return dict(DETAILS, date=day, time=clock)
    monkeypatch.setattr(workout_class_reader, 'class_at', read)
    answer = turn(rig, text)[-1]['content']
    assert 'Donna Albertone' in answer and reads == [(DAY, '08:30', False)]
    assert not rig[1]['model'] and not rig[1]['calls'] and not chat._task_store().list_tasks()


def test_trainer_read_stop_discards_result_and_never_prepares_booking(rig, monkeypatch):
    cancel = asyncio.Event()
    def read(day, clock, **kw):
        cancel.set()
        return dict(DETAILS, trainer_name='Not returned after Stop')
    monkeypatch.setattr(workout_class_reader, 'class_at', read)
    frames = turn(rig, 'Who is running the Level 6 class tomorrow at 8:30am?', cancel=cancel)
    assert frames[-1]['status'] == 'cancelled'
    assert 'Not returned after Stop' not in json.dumps(chat.get_conversation('alice', rig[0]))
    assert not rig[1]['posts'] and not rig[1]['model']


@pytest.mark.parametrize('text', [
    'Book Level 6 tomorrow at 8:30am with the trainer',
    'Add the Level 6 trainer to my calendar',
    'Read my email about who is running the Level 6 class',
    'Fix the code for checking the Level 6 trainer',
    'Who is running the Level 6 server?',
    'Who is teaching the class at another studio tomorrow at 8:30am?',
    "Don't check who is running the Level 6 class tomorrow",
])
def test_trainer_read_does_not_capture_other_actions(text):
    import workout_schedule_chat
    assert not workout_schedule_chat.candidate(text)


@pytest.fixture
def trainer_reads(rig, monkeypatch):
    reads = []
    def read(day, clock, *, for_booking):
        reads.append((day, clock, for_booking))
        return dict(DETAILS, date=day, time=clock)
    monkeypatch.setattr(workout_class_reader, 'class_at', read)
    return reads


@pytest.mark.parametrize('text', [
    'Look up who is the trainer for tomorrow L6 class at 8:30am',
    'Please look up the instructor for Level6 training tomorrow at 8:30am',
    'Can you find out who the trainer is for tomorrow L6 class at 8:30am?',
    'I just want to know who the L6 trainer is tomorrow at 8:30am',
    'Trainer for tomorrow L6 class at 8:30am?',
])
def test_natural_trainer_questions_do_not_need_a_specific_verb_prefix(rig, trainer_reads, text):
    answer = turn(rig, text)[-1]['content']
    assert 'Glofox lists **Donna Albertone**' in answer
    assert trainer_reads == [(DAY, '08:30', False)]
    assert not rig[1]['model'] and not rig[1]['calls'] and not rig[1]['posts']


def test_exact_reported_exchange_recovers_old_wrong_choice_and_keeps_class(rig, trainer_reads):
    original = 'Look up who is the trainer for tomorrow L6 class at 8:30am'
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', original)
    answer = chat._append_message('alice', conv, 'assistant', choice.QUESTION)
    answer['class_action_question'] = True
    conv[choice.KEY] = {'request': original, 'bot_id': None, 'created_at': __import__('time').time()}
    chat._write('alice', conv)
    reply = turn(rig, 'nope i just want to know who the trainer is for that class tomorrow')[-1]['content']
    assert 'Donna Albertone' in reply
    assert choice.KEY not in chat.get_conversation('alice', rig[0])
    # Recover the final detail-only reply even beside an older model's wrong
    # clarification. Assistant-authored email/Calendar guesses are not facts.
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'assistant', 'Which class? Send the email or calendar entry.')
    chat._write('alice', conv)
    reply = turn(rig, 'Level6 training 8:30am tomorrow')[-1]['content']
    assert 'Donna Albertone' in reply and trainer_reads == [(DAY, '08:30', False)] * 2
    assert not rig[1]['model'] and not rig[1]['calls'] and not rig[1]['posts']
    assert len(chat.list_conversations('alice')) == 1


@pytest.mark.parametrize('first,detail,missing', [
    ('Look up who is the trainer for tomorrow L6 class', '8:30am', 'time'),
    ('Look up who is the trainer for the L6 class at 8:30am', 'tomorrow', 'date'),
])
def test_trainer_clarification_asks_only_missing_detail_then_merges_reply(rig, trainer_reads, first, detail, missing):
    question = turn(rig, first)[-1]['content']
    assert question.startswith('What ' + missing + ' should I check')
    assert not trainer_reads
    answer = turn(rig, detail)[-1]['content']
    assert 'Donna Albertone' in answer and trainer_reads == [(DAY, '08:30', False)]


def test_trainer_correction_preserves_time_but_overrides_date(rig, trainer_reads):
    turn(rig, 'Look up who is the trainer for tomorrow L6 class at 8:30am')
    turn(rig, 'Who is the trainer for that class the day after tomorrow?')
    after = (datetime.fromisoformat(DAY) + timedelta(days=1)).date().isoformat()
    assert trainer_reads == [(DAY, '08:30', False), (after, '08:30', False)]


def test_trainer_invalid_time_can_be_corrected_without_repeating_request(rig, trainer_reads):
    turn(rig, 'Look up who is the trainer for tomorrow L6 class at 25:30am')
    answer = turn(rig, '8:30am')[-1]['content']
    assert 'Donna Albertone' in answer and trainer_reads == [(DAY, '08:30', False)]


@pytest.mark.parametrize('intervening', [
    'Show my calendar tomorrow',
    'Tell me a joke',
    'Book the Level6 class tomorrow at 8:30am',
])
def test_unrelated_owner_request_ends_trainer_context(rig, intervening):
    import workout_schedule_chat as schedule
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', 'Who is the L6 trainer tomorrow at 8:30am?')
    chat._append_message('alice', conv, 'user', intervening)
    assert not schedule.candidate('Level6 training 8:30am tomorrow', conv)


def test_trainer_context_ignores_assistant_details_and_expired_owner_history(rig):
    import workout_schedule_chat as schedule
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'assistant', 'The owner meant the L6 trainer tomorrow at 8:30am.')
    assert not schedule.candidate('Who is the trainer for that class?', conv)
    owner = chat._append_message('alice', conv, 'user', 'Who is the L6 trainer tomorrow at 8:30am?')
    owner['created_at'] = (datetime.now(ZoneInfo('America/New_York')) - timedelta(hours=1)).isoformat()
    assert not schedule.candidate('Who is the trainer for that class?', conv)


def test_trainer_context_does_not_supply_a_studio_to_a_different_target(rig):
    import workout_schedule_chat as schedule
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', 'Who is the L6 trainer tomorrow at 8:30am?')
    for text in ('Who is the trainer at another studio tomorrow?', 'Who is running the Level 5 class tomorrow?'):
        assert not schedule.candidate(text, conv)


def test_relative_trainer_date_uses_original_owner_message_day(rig, trainer_reads, monkeypatch):
    import workout_schedule_chat as schedule
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 29, 0, 1, tzinfo=ZoneInfo('America/New_York')).astimezone(tz)
    monkeypatch.setattr(schedule, 'datetime', Clock)
    conv = chat.get_conversation('alice', rig[0])
    owner = chat._append_message('alice', conv, 'user', 'Look up the L6 trainer tomorrow')
    owner['created_at'] = '2026-10-28T23:59:00-04:00'
    chat._write('alice', conv)
    answer = turn(rig, '8:30am')[-1]['content']
    assert 'Donna Albertone' in answer and trainer_reads == [('2026-10-29', '08:30', False)]


def review(rig):
    result = turn(rig, 'Book my workout tomorrow at 8:30 AM', 'prepare')[-1]
    assert 'Reply **yes**' in result['content'] and 'Donna Albertone' in result['content']
    assert 'Level 6' in result['content'] and not rig[1]['posts']
    return result


@pytest.fixture
def morning_review(rig, monkeypatch):
    from test_chat_bot_policy import _bot
    import workout_morning_chat as morning
    chief = _bot('chief', owner='alice', policy=serve.coordinator_preset_policy())
    conv = chat.get_conversation('alice', rig[0])
    conv['bot_id'] = chief['id']
    chat._write('alice', conv)
    rig[1]['terms'] = 'Class Free'
    rig[1]['scoped_review'] = True
    monkeypatch.setattr(morning, 'booking_offer', lambda *args: {'date': DAY, 'time': '08:30'}
                        if not flow.restaurant.latest(args[-1]).get('workout_booking') else None)
    return lambda request='morning': turn(rig, 'Yes', request)[-1]['content']


def make_auto_due():
    store = booking_store.BookingStore()
    assert not store.due_workout_reviews()
    with store.db() as db:
        assert db.execute('UPDATE bookings SET auto_due=0 WHERE auto_due IS NOT NULL').rowcount == 1
    return store


def test_free_morning_auto_yes_survives_reopen_and_submits_once(rig, morning_review):
    assert 'Enable Level 6 auto-yes' in morning_review()
    assert not rig[1]['posts']
    store = booking_store.BookingStore()
    with store.db() as db:
        original = db.execute("SELECT id,updated FROM bookings WHERE state='proposed'").fetchone()
    assert 'Auto-yes will try to book' in turn(rig, 'Enable level six auto yes', 'enable')[-1]['content']
    saved = store.get('alice', original['id'])
    assert saved['updated'] == original['updated']
    assert saved['auto_due'] == min(original['updated'] + booking_store.REVIEW_SECONDS, DETAILS['start']) - 120
    store = make_auto_due()
    reopened = booking_store.BookingStore()
    [due] = reopened.due_workout_reviews()
    asyncio.run(flow.confirm_due_review(reopened, due))
    asyncio.run(flow.confirm_due_review(store, due))
    assert rig[1]['posts'] == 1
    assert not store.due_workout_reviews()
    messages = chat.get_conversation('alice', rig[0])['messages']
    assert messages[-1]['content'].startswith('Booked with auto-yes. Glofox confirmed')
    assert [row['content'] for row in messages if row['role'] == 'user'] == ['Yes', 'Enable level six auto yes']


@pytest.mark.parametrize('change', ['decline', 'disable', 'manual yes', 'trainer', 'expired', 'new message'])
def test_auto_yes_honors_the_live_review_and_existing_confirmation(rig, morning_review, change):
    morning_review()
    turn(rig, 'Enable Level 6 auto-yes', 'enable')
    store = make_auto_due()
    [due] = store.due_workout_reviews()
    if change == 'decline':
        turn(rig, 'No', 'decline')
    elif change == 'disable':
        turn(rig, 'Disable Level 6 auto-yes', 'disable')
    elif change == 'manual yes':
        turn(rig, 'Yes', 'confirm-now')
    elif change == 'trainer':
        rig[1]['changed_class'] = True
    elif change == 'expired':
        with store.db() as db:
            db.execute('UPDATE bookings SET updated=0')
    else:
        conv = chat.get_conversation('alice', rig[0])
        chat._append_message('alice', conv, 'user', 'Change the time')
        chat._write('alice', conv)
    asyncio.run(flow.confirm_due_review(store, due))
    assert rig[1]['posts'] == (1 if change == 'manual yes' else 0)
    assert not store.due_workout_reviews()


def test_auto_yes_requires_free_terms_and_the_same_glofox_member(rig, morning_review):
    rig[1]['terms'] = '1 credit'
    assert 'Enable Level 6 auto-yes' not in morning_review()
    assert 'Use the current free Level 6 morning booking review' in turn(
        rig, 'Enable Level 6 auto-yes', 'enable-credit')[-1]['content']
    # A grant bound to a different member never arms on the current review.
    store = booking_store.BookingStore()
    with store.db() as db:
        ident = db.execute('SELECT id FROM bookings WHERE state=?', ('proposed',)).fetchone()['id']
    row = store.get('alice', ident)
    data = row['data']
    data['terms'] = 'Class Free'
    data['snapshot']['contexts'][data['submit']['ref']] = 'Group Fitness Class Class Free'
    data['expected'] = schema.review_hash(data['snapshot'], data['submit'], data['request'], data['details'])
    row = store.update(row, data, 'proposed')
    store.set_workout_auto(row)
    data['request']['identity'] = 'a' * 64
    data['expected'] = schema.review_hash(data['snapshot'], data['submit'], data['request'], data['details'])
    changed = store.update(row, data, 'proposed')
    assert store.arm_workout_auto(changed) is None
    assert not rig[1]['posts']


def test_next_morning_review_uses_preference_without_another_opt_in(rig, morning_review):
    morning_review()
    turn(rig, 'Enable Level 6 auto-yes', 'enable')
    turn(rig, 'No', 'skip-first')
    # A verified morning offer is a new native result in the conversation.
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'assistant', 'Want me to prepare the booking?')
    chat._write('alice', conv)
    assert 'Auto-yes will try to book' in morning_review('next-morning')
    store = make_auto_due()
    [due] = store.due_workout_reviews()
    asyncio.run(flow.confirm_due_review(store, due))
    assert rig[1]['posts'] == 1


def test_disabling_auto_yes_during_its_preflight_blocks_submission(rig, morning_review, monkeypatch):
    morning_review()
    turn(rig, 'Enable Level 6 auto-yes', 'enable')
    store = make_auto_due()
    [due] = store.due_workout_reviews()
    original = workout_class_reader.class_at

    async def run():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def read(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(workout_class_reader, 'class_at', read)
        automatic = asyncio.create_task(flow.confirm_due_review(store, due))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            frames = [frame async for frame in chat.stream_chat(
                'alice', rig[0], 'Disable Level 6 auto-yes', request_id='disable')]
            assert 'Level 6 auto-yes is off' in frames[-1]['content']
        finally:
            release.set()
            await asyncio.wait_for(automatic, timeout=5)

    asyncio.run(run())
    assert not rig[1]['posts']
    assert not store.due_workout_reviews()


@pytest.fixture
def inline_class_lookup(rig, monkeypatch):
    """Keep pure schedule/browser fixtures inline in later-stage deadline tests.

    These tests deliberately pause dispatch/the model. Thread-pool scheduling
    must not consume their short deadline before that tested stage is reached.
    The separate class-lookup deadline tests retain the real asynchronous path.
    """
    to_thread = asyncio.to_thread
    calls = []
    async def lookup(fn, *args, **kwargs):
        if fn is workout_class_reader.class_at:
            calls.append(True)
            return fn(*args, **kwargs)
        if fn is browser_host_bridge.request_browser_dispatch:
            return fn(*args, **kwargs)
        return await to_thread(fn, *args, **kwargs)
    monkeypatch.setattr(asyncio, 'to_thread', lookup)
    return calls


def test_requested_date_is_selected_before_past_default_card_can_block_the_model(rig):
    rig[1]['past_default'] = True
    result = turn(rig, 'Book my Level 6 workout on the website for October 19, 2026 at 8:30 AM', 'dated-prepare')[-1]
    assert 'Reply **yes**' in result['content'] and 'October 19, 2026' in result['content']
    assert not rig[1]['posts'] and not rig[1].get('past_model_views')
    calls = rig[1]['calls']
    assert len(calls) == 3
    assert calls[0]['steps'] == []
    assert [s['control']['label'] for s in calls[1]['steps']] == ['MON\n19']
    assert [s['control']['label'] for s in calls[2]['steps']] == ['MON\n19', 'Book']
    assert all(c['details']['date'] == '2026-10-19' for c in calls)
    answer = turn(rig, 'yes', 'dated-submit')[-1]
    assert 'Glofox confirmed' in answer['content'] and rig[1]['posts'] == 1
    turn(rig, 'yes', 'dated-duplicate')
    assert rig[1]['posts'] == 1


@pytest.mark.parametrize('hide_day', [False, True])
def test_past_card_does_not_establish_that_requested_future_class_is_unavailable(rig, hide_day):
    rig[1].update(past_default=True, still_past=True, hide_day=hide_day)
    result = turn(rig, 'Book my workout tomorrow at 8:30 AM', 'unverified-date')[-1]
    assert 'could not verify your requested future class' in result['content']
    assert 'Nothing was booked' in result['content'] and not rig[1]['posts']
    assert 'The page says' not in result['content'] and '5/18 Joined' not in result['content']
    assert len(rig[1]['calls']) == (1 if hide_day else 2)


def test_requested_day_selection_requires_one_enabled_matching_portal_control():
    wanted = {'date': '2026-10-19'}
    c = day_control(wanted['date'])
    assert schema.requested_day_control({'controls': [c]}, wanted, []) == c
    assert schema.requested_day_control({'controls': [c]}, wanted, [{'op': 'click', 'control': c}]) is None
    for change in ({'disabled': True}, {'label': 'TUE\n19'}, {'label': 'MON\n26'},
                   {'frame': 'https://example.com'}, {'frame': PORTAL.replace(schema.BRANCH, 'a' * 24)}):
        assert schema.requested_day_control({'controls': [{**c, **change}]}, wanted, []) is None
    assert schema.requested_day_control({'controls': [c, {**c, 'ref': 'c-other'}]}, wanted, []) is None


@pytest.mark.parametrize('day', range(1, 10))
def test_requested_day_selection_accepts_padded_single_digit_days(day):
    wanted = {'date': f'2026-11-{day:02d}'}
    c = day_control(wanted['date'], padded=True)
    assert schema.requested_day_control({'controls': [c]}, wanted, []) == c
    assert schema.requested_day_control({'controls': [c]}, wanted, [{'op': 'click', 'control': c}]) is None
    for label in ('MON 00', 'MON 002', 'MON 32', 'MON 02 cancel', 'MON 02 book'):
        assert schema.requested_day_control({'controls': [{**c, 'label': label}]}, wanted, []) is None


def test_november_second_padded_day_is_selected_before_planning_and_requires_review(rig):
    rig[1].update(past_default=True, padded_day=True)
    result = turn(rig, 'Book my Level 6 workout on the website for November 2, 2026 at 8:30 AM', 'padded-prepare')[-1]
    assert 'Reply **yes**' in result['content'] and 'November 02, 2026' in result['content']
    assert not rig[1]['posts'] and not rig[1].get('past_model_views')
    calls = rig[1]['calls']
    assert [s['control']['label'] for s in calls[1]['steps']] == ['MON\n02']
    assert all(c['details']['date'] == '2026-11-02' for c in calls)
    assert 'Glofox confirmed' in turn(rig, 'yes', 'padded-submit')[-1]['content']
    assert rig[1]['posts'] == 1
    turn(rig, 'yes', 'padded-duplicate')
    assert rig[1]['posts'] == 1


def test_workout_native_flow_persists_review_and_submits_only_after_yes_once(rig):
    review(rig)
    model_calls = rig[1]['model']
    result = turn(rig, 'yes', 'confirm')[-1]
    assert 'Glofox confirmed' in result['content'] and rig[1]['posts'] == 1
    assert rig[1]['model'] == model_calls, 'Approval must never be model-generated.'
    assert turn(rig, 'yes', 'confirm')[-1] == result
    turn(rig, 'yes', 'duplicate')
    assert rig[1]['posts'] == 1
    raw = (rig[2] / 'bookings.sqlite3').read_bytes()
    assert b'Donna Albertone' not in raw and ('e' * 24).encode() not in raw


@pytest.mark.parametrize('recover', [True, False])
def test_unreadable_planner_reply_recovers_without_replaying_browser_or_approving(rig, monkeypatch, recover):
    original = chat.get_provider()
    observations = []
    async def provider(**kwargs):
        observations.append((len(rig[1]['calls']), kwargs))
        if len(observations) == 1 or not recover:
            return {'content': 'private-invalid-model-response'}
        return await original.chat(**kwargs)
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=provider))
    result = turn(rig, 'Book Level 6 for November 2 at 8:30 AM', 'json-recovery')[-1]
    assert len(observations) == 2
    assert [seen for seen, _ in observations] == [1, 1]
    assert observations[0][1]['messages'][1] == observations[1][1]['messages'][1]
    assert not rig[1]['posts'] and 'private-invalid-model-response' not in result['content']
    if recover:
        assert 'Reply **yes**' in result['content']
        assert 'November 02' in result['content']
        assert len(rig[1]['calls']) == 2
        assert 'Glofox confirmed' in turn(rig, 'yes', 'json-approve')[-1]['content']
        turn(rig, 'yes', 'json-repeat')
        assert rig[1]['posts'] == 1 and len(observations) == 2
    else:
        assert 'unreadable planning response twice' in result['content']
        turn(rig, 'yes', 'json-unapproved')
        assert not rig[1]['posts'] and len(rig[1]['calls']) == 1


def test_planner_format_retry_keeps_the_existing_model_deadline(rig, monkeypatch):
    monkeypatch.setattr(flow, 'MODEL_SECONDS', .05)
    calls = []
    async def provider(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {'content': 'not JSON'}
        await asyncio.Event().wait()
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=provider))
    result = turn(rig, 'Book Level 6 for November 2 at 8:30 AM', 'json-deadline')[-1]
    assert 'chat model exceeded its preparation step time limit' in result['content']
    assert 'chat model to choose a portal control' in result['content']
    assert len(calls) == 2 and len(rig[1]['calls']) == 1 and not rig[1]['posts']


def test_fresh_options_reuses_absolute_class_and_never_enters_research_or_reuses_approval(rig, monkeypatch):
    rig[1]['scoped_review'] = True
    # This checks preservation of an absolute date, not yearless date rollover.
    first = turn(rig, 'Book Level 6 for November 2, 2026 at 8:30 AM', 'first-review')[-1]
    assert 'November 02' in first['content']
    original_id = flow.restaurant.latest(chat.get_conversation('alice', rig[0]))['workout_booking']['id']
    rig[1]['outcome'] = 'changed'
    assert 'Check fresh options' in turn(rig, 'yes', 'first-approval')[-1]['content']
    assert not rig[1]['posts']
    # Preserve recovery even after the generic research reply shown in the
    # screenshot. Its assistant guesses are not date or account authority.
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', 'Check fresh options')
    chat._append_message('alice', conv, 'assistant', 'I will search your email for tomorrow.')
    chat._write('alice', conv)
    async def forbidden(*a, **k): pytest.fail('Fresh options reached generic intent/research')
    monkeypatch.setattr(choice, 'classify', forbidden)
    rig[1]['outcome'] = 'confirmed'
    answer = turn(rig, 'Check fresh options', 'fresh-review')[-1]
    assert 'Reply **yes**' in answer['content'] and 'November 02' in answer['content']
    current = flow.restaurant.latest(chat.get_conversation('alice', rig[0]))['workout_booking']
    assert current['id'] != original_id and current['state'] == 'proposed'
    assert all(c['details']['date'] == '2026-11-02' and c['details']['time'] == '08:30' for c in rig[1]['calls'])
    assert not rig[1]['posts']
    calls = len(rig[1]['calls'])
    assert turn(rig, 'Check fresh options', 'fresh-review')[-1] == answer
    assert len(rig[1]['calls']) == calls
    assert 'Glofox confirmed' in turn(rig, 'yes', 'fresh-approval')[-1]['content']
    turn(rig, 'yes', 'fresh-approval-again')
    assert rig[1]['posts'] == 1
    assert booking_store.BookingStore().get('alice', original_id)['state'] == 'changed'
    assert len(chat.list_conversations('alice')) == 1


VOICE_BOOKING_RETRY = "Let's try to book that glass again, shall we?"


@pytest.mark.parametrize('retry', ['Check fresh options', 'Try again', 'Lets try again', VOICE_BOOKING_RETRY])
def test_refresh_cannot_retry_an_unknown_outcome_or_unrelated_context(rig, retry):
    review(rig)
    rig[1]['outcome'] = 'unknown'
    turn(rig, 'yes', 'unknown-approval')
    before = len(rig[1]['calls']), rig[1]['posts'], rig[1]['model']
    result = turn(rig, retry, 'unknown-fresh')[-1]
    assert 'outcome is unknown' in result['content']
    assert (len(rig[1]['calls']), rig[1]['posts'], rig[1]['model']) == before
    conv = chat.get_conversation('alice', rig[0])
    assert flow.refresh_requested(retry, conv)
    chat._append_message('alice', conv, 'user', 'Show my email')
    assert not flow.refresh_requested(retry, conv)
    assert not flow.refresh_requested(retry, {'messages': []})


DIAGNOSTIC_RETRY = ("I just ran a test and it passed, so I'm not sure why you are failing. "
                    "Please try again to book a class.")


@pytest.mark.parametrize('text', [
    "Don't try again to book a class.", "I ran a test and it passed.",
    "Do not book. Please try again to book a class.", "Try again to book a class tomorrow.",
    "Please try again to book a class and add it to my calendar.",
])
def test_diagnostic_alone_or_modified_retry_cannot_reuse_class(text):
    assert not flow.retry_command(text)


@pytest.mark.parametrize('retry', [VOICE_BOOKING_RETRY, DIAGNOSTIC_RETRY])
@pytest.mark.parametrize('previous', ['offer', 'direct'])
def test_spoken_retry_recovers_the_class_after_a_generic_booking_failure(rig, monkeypatch, previous, retry):
    def forbidden(*args, **kwargs):
        pytest.fail('Retry reached Calendar or the generic Chat engine')
    monkeypatch.setattr(chat.delegation, 'submit_delegation', forbidden)
    monkeypatch.setattr(chat, '_get_engine_session', forbidden)
    conv = chat.get_conversation('alice', rig[0])
    if previous == 'offer':
        chat._append_message('alice', conv, 'assistant',
            'Your Level 6 8:30 AM class is tomorrow. Want me to book it?')
        chat._append_message('alice', conv, 'user', 'Yes.')
    else:
        chat._append_message('alice', conv, 'user', 'Book my Level 6 workout tomorrow at 8:30 AM.')
    chat._append_message('alice', conv, 'assistant',
        'The delegated booking failed. Try the portal yourself.')
    chat._write('alice', conv)

    preview = turn(rig, retry, 'voice-retry')[-1]
    assert 'Reply **yes**' in preview['content']
    assert rig[1]['calls'] and not rig[1]['posts']
    assert all(spec['stage'] == 'prepare' and spec['details']['date'] == DAY
               and spec['details']['time'] == '08:30' for spec in rig[1]['calls'])
    saved = chat.get_conversation('alice', rig[0])
    assert saved['messages'][-2]['content'] == retry
    assert 'Glofox confirmed' in turn(rig, 'yes', 'approve-voice-retry')[-1]['content']
    assert rig[1]['posts'] == 1


def test_spoken_retry_without_recent_class_context_asks_a_question_without_opening_the_portal(rig):
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', 'Book my Level 6 workout tomorrow at 8:30 AM.')
    chat._append_message('alice', conv, 'user', 'Show my email.')
    chat._write('alice', conv)
    response = turn(rig, VOICE_BOOKING_RETRY, 'missing-context')[-1]
    assert response['content'] == choice.CLASS_DETAILS_QUESTION
    assert not rig[1]['calls'] and not rig[1]['posts']


@pytest.mark.parametrize('owner,conversation', [('bob', 'foreign'), ('alice', 'other-thread')])
def test_fresh_options_cannot_use_another_owner_or_conversation_review(rig, owner, conversation):
    store = booking_store.BookingStore()
    row = store.create(owner, conversation, 'foreign-review')
    row = store.update(row, {'kind': 'workout', 'requested': {'date': DAY, 'time': '08:30'}}, 'collecting')
    conv = chat.get_conversation('alice', rig[0])
    msg = chat._append_message('alice', conv, 'assistant', 'Previous review')
    msg['workout_booking'] = {'id': row['id'], 'state': row['state']}
    chat._write('alice', conv)
    turn(rig, 'Check fresh options', 'foreign-fresh')
    assert store.get(owner, row['id']) == row
    assert not rig[1]['calls'] and not rig[1]['posts'] and not rig[1]['model']
    saved = chat.get_conversation('alice', rig[0])
    assert 'workout_booking' not in saved['messages'][-1]


def test_cloud_recomputes_scoped_host_review_before_proposing(rig):
    rig[1].update(scoped_review=True, tamper_review=True)
    result = turn(rig, 'Book Level 6 tomorrow at 8:30 AM', 'tampered-review')[-1]
    assert 'review binding could not be verified' in result['content']
    turn(rig, 'yes', 'tampered-approval')
    assert not rig[1]['posts']


def test_selected_class_review_ignores_refs_and_attendance_but_binds_terms_and_request():
    c = control()
    template = schema.request_template(API, 'POST', dict(model='event', model_id='c' * 24,
        user_id='e' * 24, join_waiting_list=False), 'f' * 64)
    snap = {'url': PORTAL, 'text': 'Unrelated page copy', 'controls': [c], 'signed_in': True,
            'blocked': False, 'contexts': {c['ref']: 'Group Fitness Class 8:30 AM Class Free 5/18 Joined'}}
    expected = schema.review_hash(snap, c, template, DETAILS)
    moved = {**c, 'ref': 'c99'}
    updated = {**snap, 'text': 'Other classes changed', 'controls': [moved],
               'contexts': {'c99': 'Group Fitness Class 8:30 AM Class Free 6/18 Joined'}}
    assert schema.review_hash(updated, moved, template, DETAILS) == expected
    for text in ('Group Fitness Class 9:30 AM Class Free 6/18 Joined',
                 'Group Fitness Class 8:30 AM $15 6/18 Joined',
                 'Group Fitness Class 8:30 AM Class Free 6/20 Joined'):
        changed = {**updated, 'contexts': {'c99': text}}
        assert schema.review_hash(changed, moved, template, DETAILS) != expected
    other = {**template, 'identity': 'a' * 64}
    assert schema.review_hash(updated, moved, other, DETAILS) != expected


@pytest.mark.parametrize('transport_lost', [False, True])
def test_uncertain_submission_uses_fresh_read_only_dispatch_and_saves_confirmation(rig, monkeypatch, transport_lost):
    review(rig)
    rig[1].update(outcome='unknown', verified_outcome='confirmed')
    original = browser_host_bridge.request_browser_dispatch
    def dispatch(**kw):
        result = original(**kw)
        if transport_lost and json.loads(kw['task_text'])[schema.ACTION]['stage'] == 'submit':
            return None, 'HostUnavailable: response lost after submission'
        return result
    monkeypatch.setattr(browser_host_bridge, 'request_browser_dispatch', dispatch)
    answer = turn(rig, 'yes', 'uncertain-submit')[-1]['content']
    assert answer.startswith('Glofox confirmed') and 'unknown' not in answer
    calls = rig[1]['calls']
    assert [c['stage'] for c in calls[-2:]] == ['submit', 'verify']
    assert calls[-1]['id'] == calls[-2]['id']
    assert calls[-1]['request'] == calls[-2]['request']
    assert calls[-1]['details'] == calls[-2]['details']
    saved = chat.get_conversation('alice', rig[0])
    row = booking_store.BookingStore().get('alice', saved['messages'][-1]['workout_booking']['id'])
    assert row['state'] == 'confirmed' and row['data']['receipt']['reference'] == 'd' * 24
    turn(rig, 'yes', 'uncertain-submit')
    turn(rig, 'yes', 'repeat-after-verification')
    assert rig[1]['posts'] == 1


def test_failed_fresh_verification_does_not_resubmit(rig):
    review(rig)
    rig[1].update(outcome='unknown', verify_error=True)
    answer = turn(rig, 'yes', 'failed-read')[-1]['content']
    assert 'outcome is unknown' in answer
    assert [c['stage'] for c in rig[1]['calls'][-2:]] == ['submit', 'verify']
    turn(rig, 'yes', 'repeat-failed-read')
    assert rig[1]['posts'] == 1


@pytest.mark.parametrize('detail,expected', [
    ({'code': 'no_match'}, 'did not yet show one exact'),
    ({'code': 'read_failed', 'reader': 'missing_read'}, 'did not expose a supported My bookings read'),
    ({'code': 'read_failed', 'reader': ['private-fixture']}, 'could not be verified'),
    ({'code': 'private-fixture', 'url': 'https://example.com/private'}, None),
])
def test_unknown_verification_reason_is_saved_redacted_and_never_replays_submission(rig, detail, expected):
    review(rig)
    rig[1].update(outcome='unknown', verification={**detail, 'extra': 'private-fixture'})
    result = turn(rig, 'yes', 'unknown-receipt')[-1]
    assert 'outcome is unknown' in result['content'] and 'No automatic retry' in result['content']
    assert 'private-fixture' not in result['content'] and 'example.com' not in result['content']
    if expected: assert expected in result['content']
    saved = chat.get_conversation('alice', rig[0])
    row = booking_store.BookingStore().get('alice', saved['messages'][-1]['workout_booking']['id'])
    assert row['state'] == 'unknown'
    assert row['data']['receipt'].get('verification') == schema.verification_detail(detail)
    turn(rig, 'yes', 'repeat-unknown-receipt')
    assert rig[1]['posts'] == 1


def test_legacy_member_adapter_survives_encrypted_review_and_one_owner_confirmation(rig):
    rig[1]['legacy_member'] = True
    review(rig)
    assert not rig[1]['posts']
    assert 'Glofox confirmed' in turn(rig, 'yes', 'confirm')[-1]['content']
    submit = rig[1]['calls'][-1]
    assert submit['stage'] == 'submit'
    assert schema.task(submit) == submit
    assert submit['request']['url'] == API
    assert submit['request']['body']['join_waiting_list'] is False
    assert submit['request']['native']['body']['pay_gym'] is False
    turn(rig, 'yes', 'duplicate')
    assert rig[1]['posts'] == 1
    raw = (rig[2] / 'bookings.sqlite3').read_bytes()
    assert b'pay_gym' not in raw and b'join_waiting_list' not in raw


def test_changed_version_adapter_cannot_be_saved_as_an_approvable_review(rig):
    rig[1].update(legacy_member=True, alter_adapter=True)
    result = turn(rig, 'Book my workout tomorrow at 8:30 AM', 'prepare')[-1]
    assert 'Reply **yes**' not in result['content']
    turn(rig, 'yes', 'confirm')
    assert not rig[1]['posts']


def test_missing_workout_date_and_time_are_collected_across_turns(rig):
    result = turn(rig, 'Book my workout', 'start')[-1]
    assert 'date and time' in result['content'] and not rig[1]['calls']
    assert 'Reply **yes**' in turn(rig, 'tomorrow at 8:30 AM', 'details')[-1]['content']


@pytest.mark.parametrize('prompt', [
    'Could you please book my workout tomorrow at 8:30 AM for Level 6?',
    "I'm looking to book my workout tomorrow at 8:30 AM.",
    'I want you to book my Level 6 class tomorrow at 8:30 AM.',
    'Can you help me book a Level 6 workout tomorrow at 8:30 AM?',
    'Go to the Level 6 website and book my workout tomorrow at 8:30 AM.',
    'Book my workout tomorrow at 8:30 AM for Level 6 on the website',
    'I need my Level 6 workout booked tomorrow at 8:30 AM.',
])
def test_natural_requests_prepare_native_class_instead_of_calendar(rig, prompt):
    result = turn(rig, prompt, 'natural')[-1]
    assert 'Reply **yes**' in result['content'] and not rig[1]['posts']
    assert rig[1]['calls'][-1]['url'] == schema.URL
    assert rig[1]['calls'][-1]['details']['date'] == DAY
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'


@pytest.mark.parametrize('opening,closing', [('“', ''), ('“', '”'), ('"', ''), ('"', '"')])
def test_pasted_quote_books_requested_class_instead_of_calendar(rig, monkeypatch, opening, closing):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 20, 12, tzinfo=tz)
    monkeypatch.setattr(flow, 'datetime', FixedDateTime)
    def no_calendar(*args, **kwargs):
        pytest.fail('A class booking must not become a Calendar task')
    monkeypatch.setattr(chat, '_stream_writable_bot_task', no_calendar)
    result = turn(rig, opening + 'Book me a Level 6 class for Oct. 22 at 8:30am' + closing,
                  'pasted-quote')[-1]
    assert 'Reply **yes**' in result['content'] and rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['date'] == '2026-10-22'
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert 'Glofox confirmed' in turn(rig, 'yes', 'confirm-pasted-quote')[-1]['content']
    turn(rig, 'yes', 'duplicate-pasted-quote')
    assert rig[1]['posts'] == 1


@pytest.mark.parametrize('reply', [
    'Im asking you to go to the website and book the class',
    "I'm asking you to go to the website and book the class",
    "I mean book the class on the website, not on my calendar.",
    'Book the class on the website',
])
@pytest.mark.parametrize('owner_prompt', [
    'Could you please book my workout tomorrow at 8:30 AM for Level 6?',
    '“Book me a Level 6 class tomorrow at 8:30am',
])
def test_owner_correction_recovers_details_from_misrouted_calendar_conversation(rig, reply, owner_prompt):
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', owner_prompt)
    chat._append_message('alice', conv, 'assistant', 'How long should the Level 6 Calendar event last?')
    conv['calendar_create_draft'] = {'title': 'Level 6 workout', 'date': DAY, 'time': '08:30', 'missing': 'duration'}
    chat._write('alice', conv)
    result = turn(rig, reply, 'correct-route')[-1]
    assert 'Reply **yes**' in result['content'] and 'Donna Albertone' in result['content']
    assert 'duration' not in result['content'] and 'studio name' not in result['content']
    assert not rig[1]['posts']
    assert 'calendar_create_draft' not in chat.get_conversation('alice', rig[0])
    # A correction prepares a review, never approves an earlier Calendar task.
    assert turn(rig, 'yes', 'confirmed-after-correction')[-1]['content'].startswith('Glofox confirmed')
    assert rig[1]['posts'] == 1


def test_recovery_uses_owner_details_without_assistant_guesses(rig):
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', 'Could you please book my workout for Level 6?')
    chat._append_message('alice', conv, 'assistant', 'I guessed October 15, 2026 at 8:30 AM.')
    chat._write('alice', conv)
    result = turn(rig, 'Im asking you to go to the website and book the class', 'no-guess')[-1]
    assert 'date and time' in result['content'] and not rig[1]['calls']


def test_month_day_reply_uses_local_year_without_duration_question(rig):
    turn(rig, 'Book my Level 6 workout at 8:30 AM', 'time')
    result = turn(rig, datetime.fromisoformat(DAY).strftime('%B %-d'), 'date')[-1]
    assert 'Reply **yes**' in result['content'] and DAY in rig[1]['calls'][-1]['details']['date']


@pytest.mark.parametrize('text', [
    "Don't book my workout on the website.",
    '“Do not book my Level 6 workout tomorrow at 8:30am',
    '"Explain how to book my workout."',
    '“Book my Level 6 workout tomorrow at 8:30am” is just an example.',
    '“Book my workout on my calendar tomorrow at 8:30am”',
    "I want to avoid booking a workout on the website.",
    "I want to know how to book my workout on the website.",
    'Explain how to book my workout.',
    'Put my Level 6 workout on my calendar tomorrow at 8:30 AM.',
    'Book my workout on my calendar tomorrow at 8:30 AM.',
    'Show my calendar today.',
])
def test_research_negation_and_explicit_calendar_requests_do_not_start_class_booking(text):
    assert flow.action(text, {}) is None


@pytest.mark.parametrize('interruption', ['Show my calendar', '“Show my calendar”'])
def test_unrelated_owner_request_breaks_implicit_class_context(interruption):
    conv = {'messages': [{'role': 'user', 'content': 'Book my Level 6 workout tomorrow at 8:30 AM'},
                         {'role': 'user', 'content': interruption},
                         {'role': 'assistant', 'content': 'Your calendar is empty'}]}
    assert flow.action('Book the class on the website', conv) is None
    assert flow.action('2026', conv) is None


def test_ambiguous_time_requires_a_choice_without_browser_preparation(rig):
    result = turn(rig, 'Book my workout tomorrow at 8:30 AM or 9:30 AM', 'ambiguous')[-1]
    assert 'Which one date and time' in result['content'] and not rig[1]['calls']


@pytest.mark.parametrize('studio', ['L6', 'l6', 'Level Six', 'level-six', 'Level6'])
def test_class_alias_enters_existing_glofox_review_not_restaurant(rig, studio):
    prompt = f'Can you book a class at {studio} tomorrow at 8:30 AM?'
    assert flow.restaurant.action(prompt, {}) is None
    result = turn(rig, prompt, 'class-alias')[-1]
    assert 'Reply **yes**' in result['content'] and 'Level 6' in result['content']
    assert 'party size' not in result['content'] and rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['date'] == DAY
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert turn(rig, 'yes', 'approve-alias')[-1]['content'].startswith('Glofox confirmed')
    turn(rig, 'yes', 'repeat-alias-approval')
    assert rig[1]['posts'] == 1


def test_explicit_rejection_of_restaurant_recovers_prior_owner_class_details(rig):
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', 'Can you book a class at L6 tomorrow at 8:30 AM?')
    chat._append_message('alice', conv, 'assistant', 'I need your party size, city or restaurant location.')
    chat._write('alice', conv)
    correction = "I don't want a reservation. I want to book a class for level six."
    assert flow.action(correction, conv) == 'start'
    result = turn(rig, correction, 'correct-class-domain')[-1]
    assert 'Reply **yes**' in result['content']
    assert 'party size' not in result['content'] and rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['date'] == DAY
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'


def test_weekday_date_conflict_stays_collecting_then_explicit_reply_prepares_review(rig):
    prompt = 'Can you book a class at L6 for Wednesday, October 20, 2026 at 8:30 AM?'
    result = turn(rig, prompt, 'weekday-conflict')[-1]
    assert 'is Tuesday' in result['content'] and 'you said Wednesday' in result['content']
    assert 'Which date' in result['content']
    assert not rig[1]['calls'] and rig[1]['model'] == 0
    conv = chat.get_conversation('alice', rig[0])
    entry = flow.restaurant.latest(conv)['workout_booking']
    row = booking_store.BookingStore().get('alice', entry['id'])
    assert row['state'] == 'collecting' and row['data']['kind'] == 'workout'
    assert row['data']['requested'] == {'time': '08:30'}
    result = turn(rig, 'Tuesday, October 20, 2026', 'resolve-weekday')[-1]
    assert 'Reply **yes**' in result['content'] and rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['date'] == '2026-10-20'
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'


def test_original_l6_request_with_bare_time_asks_about_conflicting_day(rig, monkeypatch):
    class ReportedDay(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 19, 12, tzinfo=tz)
    monkeypatch.setattr(flow, 'datetime', ReportedDay)
    result = turn(rig, 'Can you book a class at L6 for Wednesday, October 20th at 8.30?', 'original-l6')[-1]
    assert 'is Tuesday' in result['content'] and 'Which date' in result['content']
    assert not rig[1]['calls'] and rig[1]['model'] == 0 and rig[1]['posts'] == 0
    result = turn(rig, 'Tuesday, October 20, 2026 at 8:30 AM', 'explicit-date-time')[-1]
    assert 'Reply **yes**' in result['content'] and rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['date'] == '2026-10-20'
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'


def test_matching_weekday_and_numeric_date_are_one_date(rig):
    result = turn(rig, 'Book a class at L6 Tuesday, October 20, 2026 at 8:30 AM', 'redundant-date')[-1]
    assert 'Reply **yes**' in result['content'] and rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['date'] == '2026-10-20'


def test_dictated_studio_correction_accepts_dot_time_and_prepares_exact_class(rig):
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', 'Put me an appointment today at level six gym at 830 a.m.')
    chat._append_message('alice', conv, 'assistant', 'What event, date, and start time should I use?')
    chat._write('alice', conv)
    result = turn(rig, 'I meant to say book me a class at Level 6 gym today at 8.30 a.m.',
                  'dictated-booking-correction')[-1]
    assert 'Reply **yes**' in result['content'] and rig[1]['posts'] == 0
    details = rig[1]['calls'][-1]['details']
    assert details['date'] == datetime.now(ZoneInfo('America/New_York')).date().isoformat()
    assert details['time'] == '08:30'


@pytest.mark.parametrize('clock', ['8 30 a.m', '8   30 AM', '8 : 30 a m', '8.30 a.m.', '830 AM'])
def test_dictated_booking_times_prepare_the_exact_class(rig, clock):
    result = turn(rig, f'Book me a class at level six fitness tomorrow at {clock}', 'dictated-clock')[-1]
    assert 'Reply **yes**' in result['content'] and rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['date'] == DAY
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'


@pytest.mark.parametrize('clock,expected', [('08 AM', '08:00'), ('0830 AM', '08:30'), ('8 30 a.m.', '08:30')])
def test_date_day_is_not_read_as_part_of_the_clock(clock, expected):
    now = datetime(2026, 11, 11, tzinfo=ZoneInfo('America/New_York'))
    assert flow.explicit_details(f'November 12 {clock}', now=now) == {'date': '2026-11-12', 'time': expected}


@pytest.mark.parametrize('text', [
    'Book me a class today at 8.30 at level 6 a.m.',
    'Book a class today at 8 30 at Level Six Training AM',
    'Book a class at Level 6 today at 830 AM',
])
def test_dictated_studio_name_cannot_supply_the_hour(rig, monkeypatch, text):
    class Thursday(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 12, 7, 53, tzinfo=tz)

    monkeypatch.setattr(flow, 'datetime', Thursday)
    result = turn(rig, text, 'thursday-voice-booking')[-1]
    assert 'Thursday, November 12, 2026 at 8:30 AM' in result['content']
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert rig[1]['posts'] == 0
    assert flow.explicit_details('today at Level 6 a.m.') == {'date': '2026-11-12'}


def test_owner_correction_after_blocked_booking_stays_in_native_review(rig, monkeypatch):
    first = 'Book me a Level 6 class today at 6 AM'
    rig[1]['login_required'] = True
    assert 'Sign in' in turn(rig, first, 'blocked-booking')[-1]['content']
    conv = chat.get_conversation('alice', rig[0])
    prior = flow.restaurant.latest(conv)['workout_booking']
    assert prior['state'] == 'blocked'
    for text in ('What are you talking about?', 'I want you to book it at another studio today',
                 'I do not want you to book it today at 8.30 a.m.'):
        assert not flow.revises_booking(text, prior)
    correction = 'What are you talking about? I want you to book it today at 8.30 a.m.'
    assert not flow.revises_booking(correction, {**prior, 'state': 'unknown'})
    rig[1]['login_required'] = False
    monkeypatch.setattr(choice, 'classify', lambda *args: pytest.fail('Native correction reached model routing'))
    result = turn(rig, correction, 'corrected-booking')[-1]
    assert 'Reply **yes**' in result['content'] and rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert booking_store.BookingStore().get('alice', prior['id'])['state'] == 'blocked'


@pytest.mark.parametrize('clock', ['8.75 a.m.', '8 75 a.m.'])
def test_invalid_dictated_time_keeps_date_for_compact_time_reply(rig, clock):
    result = turn(rig, f'Book me a Level 6 class tomorrow at {clock}', 'invalid-clock')[-1]
    assert 'valid class time' in result['content'] and not rig[1]['calls']
    conv = chat.get_conversation('alice', rig[0])
    entry = flow.restaurant.latest(conv)['workout_booking']
    row = booking_store.BookingStore().get('alice', entry['id'])
    assert row['data']['requested'] == {'date': DAY}

    turn(rig, 'AM.', 'meridiem-only')
    assert not rig[1]['calls']
    result = turn(rig, '830 AM.', 'correct-clock')[-1]
    assert 'Reply **yes**' in result['content'] and rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['date'] == DAY
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'


def test_matching_tomorrow_and_month_day_are_one_date(rig):
    day = datetime.fromisoformat(DAY)
    prompt = 'Book a class at L6 tomorrow, ' + day.strftime('%B %d, %Y') + ' at 8:30 AM'
    result = turn(rig, prompt, 'relative-and-absolute')[-1]
    assert 'Reply **yes**' in result['content']
    assert rig[1]['calls'][-1]['details']['date'] == DAY and rig[1]['posts'] == 0


def test_conflicting_change_invalidates_review_and_yes_cannot_submit(rig):
    review(rig)
    result = turn(rig, 'Wednesday, October 20, 2026 at 8:30 AM', 'change-with-conflict')[-1]
    assert 'Which date' in result['content'] and rig[1]['posts'] == 0
    result = turn(rig, 'yes', 'not-an-approval')[-1]
    assert 'no current workout proposal' in result['content']
    assert rig[1]['posts'] == 0


@pytest.mark.parametrize('text', [
    "Don't book a class at L6 tomorrow at 8:30 AM.",
    'How do I book a class at L6?',
    'Add my L6 class to my calendar tomorrow at 8:30 AM.',
    'Book a table for dinner tomorrow at 8:30 PM.',
    'Book a class at Studio Elsewhere tomorrow at 8:30 AM.',
    'Book a table at L60 tomorrow at 8:30 PM.',
])
def test_class_alias_does_not_expand_booking_scope(text):
    assert flow.action(text, {}) is None


def test_active_review_does_not_capture_restaurant_or_research_requests(rig):
    review(rig)
    conv = chat.get_conversation('alice', rig[0])
    assert flow.action('Book a table tomorrow at 8:30 PM', conv) is None
    assert flow.action('Review my workout today', conv) is None
    assert flow.action('I want to know how to book on the website', conv) is None
    result = turn(rig, "Don't book the class", 'decline')[-1]
    assert 'Cancelled the workout proposal' in result['content'] and not rig[1]['posts']


def test_calendar_details_are_reused_only_after_explicit_website_correction(rig):
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'user', 'Put my Level 6 workout on my calendar tomorrow at 8:30 AM.')
    chat._append_message('alice', conv, 'assistant', 'How long should the event last?')
    chat._write('alice', conv)
    assert flow.action('2026', conv) is None
    result = turn(rig, 'Im asking you to go to the website and book the class', 'switch-to-site')[-1]
    assert 'Reply **yes**' in result['content'] and not rig[1]['posts']


def test_yes_with_changes_reprepares_the_class_without_submission(rig):
    review(rig)
    result = turn(rig, 'yes but 9:30 AM instead', 'edit')[-1]
    assert 'Reply **yes**' in result['content'] and not rig[1]['posts']
    assert rig[1]['calls'][-1]['details']['time'] == '09:30'


@pytest.mark.parametrize('reason', ['expired', 'trainer', 'stopped', 'cancel'])
def test_invalid_review_never_submits(rig, reason):
    review(rig)
    if reason == 'expired':
        with booking_store.BookingStore().db() as db: db.execute('UPDATE bookings SET updated=0')
    elif reason == 'trainer': rig[1]['changed_class'] = True
    elif reason == 'stopped': bots.set_status('browser-bot', 'stopped')
    else:
        assert 'Nothing was booked' in turn(rig, 'no', 'cancel')[-1]['content']
    turn(rig, 'yes', 'confirm')
    assert not rig[1]['posts']


def test_glofox_login_is_required_without_collecting_a_password(rig):
    rig[1]['login_required'] = True
    assert 'manual viewer' in turn(rig, 'Book my workout tomorrow at 8:30 AM', 'prepare')[-1]['content']
    assert not rig[1]['posts']


@pytest.mark.parametrize('reason, expected', [
    ('ChannelError: a browser host runs one task at a time', 'busy with another task'),
    ('BrowserChannelUnavailable: private-host-detail', 'Kyrex Cloud cannot reach'),
    ('HostUnavailable: browser host dispatch timed out waiting for a result', 'timeout'),
    ('ManualControlActive: browser profile is in manual control', 'manual control'),
    ('host level6training.com is not on this host\'s allowlist', 'site permissions'),
    ('browser tasks must be JSON of the form {"actions": []}', 'Rebuild its agent'),
    ('Exception: password=opaque-secret private@example.com', 'Check the Browser Host logs'),
])
@pytest.mark.parametrize('transport_error', [True, False])
def test_browser_failures_keep_actionable_reason_without_private_details(rig, monkeypatch, reason, expected, transport_error):
    def fail(**kw):
        rig[1]['calls'].append(kw)
        return (None, reason) if transport_error else ({'status': 'error', 'errors': [reason]}, None)
    monkeypatch.setattr(browser_host_bridge, 'request_browser_dispatch', fail)
    result = turn(rig, 'Book my workout tomorrow at 8:30 AM for level 6', 'failure')[-1]
    assert expected in result['content'] and 'Nothing was booked.' in result['content']
    assert not rig[1]['posts'] and len(rig[1]['calls']) == 1
    assert 'opaque-secret' not in result['content'] and 'private-host-detail' not in result['content']
    assert 'private@example.com' not in result['content']


def test_failed_submission_stays_unknown_and_cannot_retry(rig, monkeypatch):
    review(rig)
    calls = []
    def fail(**kw):
        calls.append(kw)
        return None, 'ChannelError: a browser host runs one task at a time'
    monkeypatch.setattr(browser_host_bridge, 'request_browser_dispatch', fail)
    result = turn(rig, 'yes', 'fail-submit')[-1]
    assert 'outcome is unknown' in result['content'] and 'Check My bookings in Glofox' in result['content']
    assert 'Nothing was booked' not in result['content']
    turn(rig, 'yes', 'another-confirmation')
    assert [json.loads(c['task_text'])[schema.ACTION]['stage'] for c in calls] == ['submit', 'verify']


def test_unrelated_latest_reply_cannot_approve_old_workout(rig):
    review(rig)
    conv = chat.get_conversation('alice', rig[0])
    chat._append_message('alice', conv, 'assistant', 'Your calendar is empty.'); chat._write('alice', conv)
    assert flow.action('yes', conv) is None and not rig[1]['posts']


def test_cancelled_turn_and_foreign_bot_cannot_prepare(rig):
    cancel = asyncio.Event(); cancel.set()
    assert turn(rig, 'Book my workout tomorrow at 8:30 AM', 'cancel', cancel=cancel)[-1]['status'] == 'cancelled'
    assert not rig[1]['calls']
    other = bots.add_bot('other', 'Other', 'openai:test-model', str(rig[2]), owner='bob', status='running', policy={'fitness:read': 0})
    conv = chat.get_conversation('alice', rig[0]); conv['bot_id'] = other['id']; chat._write('alice', conv)
    with pytest.raises(Exception): turn(rig, 'Book my workout tomorrow at 8:30 AM', 'foreign')
    assert not rig[1]['calls']


def test_workout_request_routes_separately_from_restaurants_and_health_reads():
    import booking_chat
    assert flow.action('Book my workout tomorrow at 8:30 AM', {}) == 'start'
    assert booking_chat.action('Book my workout tomorrow at 8:30 AM', {}) is None
    assert flow.action('Review my workout today', {}) is None
    assert flow.action('Book a table tomorrow at 8:30 PM', {}) is None
    assert flow.action('Schedule my workout on my calendar tomorrow', {}) is None


@pytest.mark.parametrize('stage', ['submit', 'verify'])
def test_workout_wire_is_owner_bound_single_use_and_rejects_a_changed_class(rig, stage):
    review(rig)
    store = booking_store.BookingStore(); conv = chat.get_conversation('alice', rig[0])
    entry = flow.restaurant.latest(conv)['workout_booking']
    row = store.claim('alice', entry['id'], entry['revision'], rig[0], 'turn-prepare-assistant')
    wire = store.wire(row, 'browser-bot', 'test-host', stage)
    tampered = json.loads(wire); tampered[schema.ACTION]['details']['event_id'] = 'b' * 24
    with pytest.raises(booking_store.BookingError): store.authorize('alice', 'browser-bot', 'test-host', json.dumps(tampered))
    with pytest.raises(booking_store.BookingError): store.authorize('bob', 'browser-bot', 'test-host', wire)
    store.authorize('alice', 'browser-bot', 'test-host', wire)
    assert store.active('alice', 'browser-bot', 'test-host', wire)
    with pytest.raises(booking_store.BookingError): store.authorize('alice', 'browser-bot', 'test-host', wire)
    store.request_cancel('alice', row['id'])
    assert not store.active('alice', 'browser-bot', 'test-host', wire)


@pytest.mark.parametrize('stage', ['prepare', 'submit'])
def test_disconnected_http_viewer_keeps_one_operation_and_recovers_saved_reply(rig, monkeypatch, stage):
    import chat_api
    if stage == 'submit': review(rig)
    real_dispatch = flow.dispatch

    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        async def paused(store, row, mode, tasks, cancel):
            if mode == stage:
                started.set()
                await release.wait()
            return await real_dispatch(store, row, mode, tasks, cancel)
        monkeypatch.setattr(flow, 'dispatch', paused)
        monkeypatch.setattr(chat_api, '_require_user', lambda request: request.owner)
        async def body():
            return {'conversation_id': rig[0], 'message': 'yes' if stage == 'submit' else 'Book my workout tomorrow at 8:30 AM',
                    'request_id': 'sleep'}
        response = await chat_api.chat(SimpleNamespace(owner='alice', json=body))
        viewer = response.body_iterator
        assert 'conversation' in await anext(viewer)
        assert 'workout_booking' in await anext(viewer)
        await asyncio.wait_for(started.wait(), 2)
        producer = flow.running('alice', 'sleep')
        await viewer.aclose()
        assert not producer.done(), 'Closing SSE must not cancel the booking producer.'
        assert 'sleep' in chat_api._active_streams, 'Explicit Stop remains usable after losing the viewer.'
        saved = chat.get_conversation('alice', rig[0])
        assert flow.pending(saved) and 'do not resend' in saved['messages'][-1]['content']
        duplicate = [f async for f in chat.stream_chat('alice', rig[0], 'yes', request_id='duplicate-live')]
        assert 'still running' in duplicate[-1]['content'] and not rig[1]['posts']
        assert flow.running('bob', 'sleep') is None
        assert not flow.cancel_running('bob', 'sleep')
        release.set()
        await asyncio.wait_for(producer, 2)
        await asyncio.sleep(0)
        assert 'sleep' not in chat_api._active_streams
        saved = chat.get_conversation('alice', rig[0])
        assert not flow.pending(saved)
        result = saved['messages'][-1]
        assert result['id'] == 'turn-sleep-assistant'
        assert ('Reply **yes**' if stage == 'prepare' else 'Glofox confirmed') in result['content']
        assert rig[1]['posts'] == (stage == 'submit')
        if stage == 'prepare':
            result = [f async for f in chat.stream_chat('alice', rig[0], 'yes', request_id='real-confirm')]
            assert 'Glofox confirmed' in result[-1]['content']
        await asyncio.sleep(0)
        again = [f async for f in chat.stream_chat('alice', rig[0], 'yes', request_id='sleep')]
        assert again[-1]['content'] and rig[1]['posts'] == 1
        assert len([m for m in chat.get_conversation('alice', rig[0])['messages'] if m['id'] == 'turn-sleep-assistant']) == 1
    asyncio.run(run())


def test_explicit_stop_after_disconnect_still_stops_preparation(rig, monkeypatch):
    import chat_api
    async def run():
        started = asyncio.Event()
        cancel = asyncio.Event()
        async def paused(store, row, mode, tasks, stop):
            started.set()
            await stop.wait()
            raise booking_store.BookingError('Workout preparation stopped. Nothing was booked.')
        monkeypatch.setattr(flow, 'dispatch', paused)
        stream = chat.stream_chat('alice', rig[0], 'Book my workout tomorrow at 8:30 AM', request_id='stop-after-sleep', cancel_event=cancel)
        await anext(stream)
        await asyncio.wait_for(started.wait(), 2)
        producer = flow.running('alice', 'stop-after-sleep')
        await stream.aclose()
        monkeypatch.setattr(chat_api, '_require_user', lambda _: 'alice')
        async def body(): return {'request_id': 'stop-after-sleep'}
        assert (await chat_api.cancel_chat(SimpleNamespace(json=body)))['cancelled']
        await asyncio.wait_for(producer, 2)
        saved = chat.get_conversation('alice', rig[0])
        assert 'preparation stopped' in saved['messages'][-1]['content']
        assert not flow.pending(saved) and not rig[1]['posts']
    asyncio.run(run())


@pytest.mark.parametrize('stage', ['prepare', 'submit'])
def test_bounded_producer_retires_authority_without_replaying_submission(rig, monkeypatch, stage, inline_class_lookup):
    if stage == 'submit': review(rig)
    monkeypatch.setattr(flow, 'TURN_SECONDS', .05)
    async def paused(*args): await asyncio.Event().wait()
    monkeypatch.setattr(flow, 'dispatch', paused)
    frames = turn(rig, 'yes' if stage == 'submit' else 'Book my workout tomorrow at 8:30 AM', 'deadline')
    answer = frames[-1]['content']
    assert inline_class_lookup
    assert ('unknown' in answer) if stage == 'submit' else ('Nothing was booked' in answer)
    if stage == 'prepare':
        assert 'reached its time limit' in answer and 'Browser Host preparation' in answer
        assert 'browser pass 1 of 16' in answer and 'interrupted' not in answer
    saved = chat.get_conversation('alice', rig[0])
    assert not flow.pending(saved) and not rig[1]['posts']
    row = booking_store.BookingStore().get('alice', saved['messages'][-1]['workout_booking']['id'])
    assert row['state'] == ('unknown' if stage == 'submit' else 'blocked')
    assert row['data']['cancel_requested']
    turn(rig, 'yes', 'repeat-deadline')
    assert not rig[1]['posts']


@pytest.mark.parametrize('phase', ['details', 'planner'])
def test_slow_preparation_model_has_its_own_deadline_and_saved_stage(rig, monkeypatch, phase):
    monkeypatch.setattr(flow, 'MODEL_SECONDS', .02)
    async def paused(**kw):
        await asyncio.Event().wait()
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=paused))
    text = 'Book my workout' if phase == 'details' else 'Book my workout tomorrow at 8:30 AM'
    result = turn(rig, text, 'slow-model')[-1]
    assert 'chat model exceeded its preparation step time limit' in result['content']
    assert flow.PREPARATION_STAGES[phase] in result['content']
    assert 'Nothing was booked' in result['content'] and not rig[1]['posts']
    saved = chat.get_conversation('alice', rig[0])
    assert not flow.pending(saved)
    row = booking_store.BookingStore().get('alice', saved['messages'][-1]['workout_booking']['id'])
    assert row['state'] == 'blocked'
    if phase == 'planner': assert row['data']['cancel_requested']
    assert row['data']['preparation']['phase'] == phase
    assert len(rig[1]['calls']) == (1 if phase == 'planner' else 0)


@pytest.mark.parametrize('retry,legacy_retry', [('Try again', False), ('Lets try again', True), (DIAGNOSTIC_RETRY, True)])
def test_overwatcher_try_again_reuses_the_timed_out_glofox_class(rig, monkeypatch, retry, legacy_retry):
    from test_chat_bot_policy import _bot
    _bot('chief', owner='alice', model='openai:test-model', policy=serve.coordinator_preset_policy())
    conv = chat.get_conversation('alice', rig[0]); conv['bot_id'] = 'chief'; chat._write('alice', conv)
    get_provider = chat.get_provider
    monkeypatch.setattr(flow, 'MODEL_SECONDS', .02)
    rig[1]['past_default'] = True  # The known date tile accounts for the first browser pass.

    class BookingClock(datetime):
        day = 8

        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, cls.day, 7, 47, tzinfo=tz)

    async def paused(**kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(flow, 'datetime', BookingClock)
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=paused))
    failed = turn(rig, 'Book Level 6 class today at 830am', 'initial-booking')[-1]
    assert 'browser pass 2 of 16' in failed['content'] and 'Nothing was booked' in failed['content']
    original = flow.restaurant.latest(chat.get_conversation('alice', rig[0]))['workout_booking']
    assert original['state'] == 'blocked'
    assert len(rig[1]['calls']) == 2 and not rig[1]['posts']

    if legacy_retry:
        conv = chat.get_conversation('alice', rig[0])
        chat._append_message('alice', conv, 'user', 'Try again')
        chat._append_message('alice', conv, 'assistant', 'Calendar Bot could not create the event.')
        chat._write('alice', conv)

    def wrong_route(*args, **kwargs):
        pytest.fail('A Glofox retry reached delegated work or generic intent routing')

    monkeypatch.setattr(chat, 'get_provider', get_provider)
    monkeypatch.setattr(chat, '_stream_writable_bot_task', wrong_route)
    monkeypatch.setattr(choice, 'classify', wrong_route)
    BookingClock.day = 9
    answer = turn(rig, retry, 'retry-booking')[-1]
    assert 'Reply **yes**' in answer['content'] and 'December 08, 2026 at 8:30 AM' in answer['content']
    assert {'2026-12-08'} == {call['details']['date'] for call in rig[1]['calls']}
    assert {'08:30'} == {call['details']['time'] for call in rig[1]['calls']}
    assert len({call['id'] for call in rig[1]['calls']}) == 2
    assert not chat._task_store().list_delegations(owner='alice')
    assert not rig[1]['posts']
    calls = len(rig[1]['calls'])
    assert turn(rig, retry, 'retry-booking')[-1] == answer
    assert len(rig[1]['calls']) == calls
    assert 'Glofox confirmed' in turn(rig, 'yes', 'approve-retry')[-1]['content']
    assert rig[1]['posts'] == 1


@pytest.mark.parametrize('parent_deadline', [False, True])
def test_model_wait_distinguishes_parent_deadline_from_worker_interruption(rig, monkeypatch, parent_deadline, inline_class_lookup):
    # Start the short deadline only once the tested planner is actually
    # waiting. CI filesystem/encryption work must not pick the outcome first.
    monkeypatch.setattr(flow, 'TURN_SECONDS', 10)
    monkeypatch.setattr(flow, 'MODEL_SECONDS', 10)
    parent_limits = []
    stream_turn = flow._stream_turn
    async def observe_limit(user, conv, text, request_id, cancel, workspace_id, limit=None, **kwargs):
        parent_limits.append(limit)
        async for frame in stream_turn(user, conv, text, request_id, cancel, workspace_id, limit, **kwargs):
            yield frame
    monkeypatch.setattr(flow, '_stream_turn', observe_limit)
    model_calls = []
    async def paused(**kw):
        model_calls.append(True)
        if not parent_deadline:
            raise asyncio.CancelledError()
        parent_limits[0].reschedule(asyncio.get_running_loop().time() + .02)
        await asyncio.Event().wait()
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=paused))
    result = turn(rig, 'Book my workout tomorrow at 8:30 AM', 'interrupted-model')[-1]
    assert inline_class_lookup
    assert len(model_calls) == 1
    assert ('reached its time limit' if parent_deadline else 'was interrupted') in result['content']
    assert 'chat model to choose a portal control' in result['content']
    assert 'browser pass 1 of 16' in result['content']
    assert 'model exceeded' not in result['content'] and not rig[1]['posts']
    saved = chat.get_conversation('alice', rig[0])
    row = booking_store.BookingStore().get('alice', saved['messages'][-1]['workout_booking']['id'])
    assert row['state'] == 'blocked' and row['data']['cancel_requested']
    assert not flow.pending(saved)


@pytest.mark.parametrize('approval', [False, True])
def test_class_lookup_deadline_reports_schedule_stage_before_any_submission(rig, monkeypatch, approval):
    if approval: review(rig)
    monkeypatch.setattr(flow, 'TURN_SECONDS', .1)
    to_thread = asyncio.to_thread
    async def paused(func, *args, **kwargs):
        if func is workout_class_reader.class_at:
            await asyncio.Event().wait()
        return await to_thread(func, *args, **kwargs)
    monkeypatch.setattr(asyncio, 'to_thread', paused)
    calls = len(rig[1]['calls'])
    result = turn(rig, 'yes' if approval else 'Book my workout tomorrow at 8:30 AM', 'slow-schedule')[-1]
    assert 'reached its time limit' in result['content'] and 'checking the public class schedule' in result['content']
    assert 'Nothing was booked' in result['content'] and 'unknown' not in result['content']
    assert len(rig[1]['calls']) == calls and not rig[1]['posts']
    assert not flow.pending(chat.get_conversation('alice', rig[0]))


@pytest.mark.parametrize('pages,expected_calls', [(['A', 'A'], 2), (['A', 'B', 'A'], 3)])
def test_repeated_portal_page_and_action_stops_without_replaying_again(rig, monkeypatch, pages, expected_calls):
    browser = browser_host_bridge.request_browser_dispatch
    def looping(**kw):
        result, error = browser(**kw)
        result.pop('review', None)
        snap = result['snapshot']
        snap['text'] += ' ' + pages[len(rig[1]['calls']) - 1]
        # Opaque reference renumbering must not defeat the loop guard.
        snap['controls'][0]['ref'] = 'c' + str(len(rig[1]['calls']))
        return result, error
    async def choose(**kw):
        data = json.loads(kw['messages'][1]['content'])
        ref = data['snapshot']['controls'][0]['ref']
        return {'content': json.dumps({'action': 'click', 'ref': ref})}
    monkeypatch.setattr(browser_host_bridge, 'request_browser_dispatch', looping)
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=choose))
    result = turn(rig, 'Book my workout tomorrow at 8:30 AM', 'looping-portal')[-1]
    assert 'repeated portal page/action loop' in result['content'] and 'Nothing was booked' in result['content']
    assert len(rig[1]['calls']) == expected_calls and not rig[1]['posts']
    saved = chat.get_conversation('alice', rig[0])
    row = booking_store.BookingStore().get('alice', saved['messages'][-1]['workout_booking']['id'])
    assert row['state'] == 'blocked' and row['data']['cancel_requested']
    assert len(row['data']['steps']) == expected_calls - 1


def test_repeated_control_with_changed_page_can_still_reach_review(rig, monkeypatch):
    browser = browser_host_bridge.request_browser_dispatch
    def progressing(**kw):
        result, error = browser(**kw)
        if len(rig[1]['calls']) < 3:
            result.pop('review', None)
            result['snapshot']['text'] += ' page ' + str(len(rig[1]['calls']))
        return result, error
    monkeypatch.setattr(browser_host_bridge, 'request_browser_dispatch', progressing)
    result = turn(rig, 'Book my workout tomorrow at 8:30 AM', 'progressing-portal')[-1]
    assert 'Reply **yes**' in result['content'] and len(rig[1]['calls']) == 3
    assert not rig[1]['posts']


@pytest.mark.parametrize('correction', ['book', 'repeat', 'unknown', 'changed_time', 'blocked', 'cancel'])
def test_repeated_action_gets_one_model_only_correction_with_history(rig, monkeypatch, correction):
    browser = browser_host_bridge.request_browser_dispatch
    plans = []
    cancel = asyncio.Event()

    def with_classes_tab(**kw):
        result, error = browser(**kw)
        tab = control()
        tab.update(ref='c-tab-' + str(len(rig[1]['calls'])), selector='css=#classes', label='Classes')
        tab['fingerprint'] = common.fingerprint(tab)
        result['snapshot']['controls'].insert(0, tab)
        return result, error

    async def choose(**kw):
        data = json.loads(kw['messages'][1]['content'])
        plans.append(data)
        tab = data['snapshot']['controls'][0]
        if data['rejected_action']:
            assert len(rig[1]['calls']) == 2, 'Replanning must not dispatch the repeated action.'
            assert len(data['previous_actions']) == 1
            assert data['previous_actions'][0]['control']['selector'] == 'css=#classes'
            assert data['previous_actions'][0]['control']['ref'] != tab['ref']
            assert data['rejected_action'] == {'action': 'click', 'ref': tab['ref']}
            if correction == 'book':
                plan = {'action': 'click', 'ref': 'c0'}
            elif correction == 'unknown':
                plan = {'action': 'click', 'ref': 'not-observed'}
            elif correction == 'changed_time':
                plan = {'action': 'fill', 'ref': 'c0', 'field': 'time', 'value': '09:30'}
            elif correction == 'blocked':
                plan = {'action': 'blocked', 'evidence': ''}
            else:
                plan = {'action': 'click', 'ref': tab['ref']}
        else:
            if correction == 'cancel' and data['previous_actions']:
                cancel.set()
            plan = {'action': 'click', 'ref': tab['ref']}
        return {'content': json.dumps(plan)}

    monkeypatch.setattr(browser_host_bridge, 'request_browser_dispatch', with_classes_tab)
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=choose))
    result = turn(rig, 'Book my workout tomorrow at 8:30 AM', 'correct-loop', cancel=cancel)[-1]
    assert not rig[1]['posts']
    assert len(plans) == (2 if correction == 'cancel' else 3)
    assert len(rig[1]['calls']) == (3 if correction == 'book' else 2)
    saved = chat.get_conversation('alice', rig[0])
    row = booking_store.BookingStore().get('alice', saved['messages'][-1]['workout_booking']['id'])
    assert [s['control']['selector'] for s in row['data']['steps']] == ['css=#classes']
    if correction == 'book':
        assert 'Reply **yes**' in result['content'] and row['state'] == 'proposed'
        assert row['data']['submit']['selector'] == 'css=#book'
    else:
        assert row['state'] in {'blocked', 'cancelled'}
        assert 'Reply **yes**' not in result['content']
        if correction == 'repeat':
            assert 'repeated portal page/action loop' in result['content']


@pytest.mark.parametrize('evidence', ['', '   ', 'An obstacle that is not on this page', None])
@pytest.mark.parametrize('recover', [False, True])
def test_ungrounded_blocked_plan_gets_one_correction_without_browser_replay(rig, monkeypatch, evidence, recover):
    browser = browser_host_bridge.request_browser_dispatch
    plans = []
    ref = 'bd-' + 'a' * 16

    def with_reference(**kw):
        result, error = browser(**kw)
        return dict(result, diagnostic_ref=ref), error

    async def choose(**kw):
        data = json.loads(kw['messages'][1]['content'])
        plans.append(data)
        assert len(rig[1]['calls']) == 1
        if len(plans) == 2:
            assert data['snapshot'] == plans[0]['snapshot']
            assert data['previous_actions'] == plans[0]['previous_actions'] == []
            assert data['rejected_action'] == {'action': 'blocked', 'reason': 'missing_page_evidence'}
        plan = ({'action': 'click', 'ref': 'c0'} if recover and len(plans) == 2
                else {'action': 'blocked', 'evidence': evidence})
        return {'content': json.dumps(plan)}

    monkeypatch.setattr(browser_host_bridge, 'request_browser_dispatch', with_reference)
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=choose))
    answer = turn(rig, 'Book my workout tomorrow at 8:30 AM', 'blocked-plan')[-1]['content']
    assert len(plans) == 2 and not rig[1]['posts']
    if recover:
        assert 'Reply **yes**' in answer and len(rig[1]['calls']) == 2
    else:
        assert 'supported next step' in answer and 'close the viewer' in answer
        assert 'Nothing was booked' in answer and ref in answer
        assert 'An obstacle that is not on this page' not in answer
        assert len(rig[1]['calls']) == 1
    before = len(plans), len(rig[1]['calls'])
    assert turn(rig, 'Book my workout tomorrow at 8:30 AM', 'blocked-plan')[-1]['content'] == answer
    assert (len(plans), len(rig[1]['calls'])) == before and not rig[1]['posts']


@pytest.mark.parametrize('diagnostic', ['bd-' + 'b' * 16, 'PRIVATE invalid diagnostic'])
def test_grounded_block_does_not_retry_and_preserves_only_valid_diagnostic(rig, monkeypatch, diagnostic):
    browser = browser_host_bridge.request_browser_dispatch
    plans = []

    def blocked_portal(**kw):
        result, error = browser(**kw)
        result['snapshot']['text'] = 'My bookings Group Fitness Class Full'
        result['diagnostic_ref'] = diagnostic
        return result, error

    async def choose(**kw):
        plans.append(kw)
        return {'content': json.dumps({'action': 'blocked', 'evidence': 'Group Fitness Class Full'})}

    monkeypatch.setattr(browser_host_bridge, 'request_browser_dispatch', blocked_portal)
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=choose))
    answer = turn(rig, 'Book my workout tomorrow at 8:30 AM')[-1]['content']
    assert 'The page says: Group Fitness Class Full' in answer
    assert 'Nothing was booked' in answer and len(plans) == len(rig[1]['calls']) == 1
    assert ('Diagnostic:' in answer) == diagnostic.startswith('bd-')
    assert 'PRIVATE' not in answer and not rig[1]['posts']


def test_preparation_failure_projects_only_allowlisted_stage_and_step():
    secret = 'private page and account data'
    answer = flow.preparation_failure({'preparation': {'phase': secret, 'step': secret}}, 'deadline')
    assert secret not in answer and 'Last stage' not in answer
    answer = flow.preparation_failure({'preparation': {'phase': 'browser', 'step': secret}}, 'interrupted')
    assert secret not in answer and 'Browser Host preparation' in answer and 'pass' not in answer


def test_worker_recovery_preserves_saved_preparation_stage_without_dispatch(rig):
    store = booking_store.BookingStore()
    row = store.create('alice', rig[0], 'abandoned-planning')
    row = store.update(row, {'kind': 'workout', 'preparation': {'phase': 'planner', 'step': 3}}, 'preparing')
    conv = chat.get_conversation('alice', rig[0])
    message = chat._append_message('alice', conv, 'assistant', 'Checking workout')
    message['workout_pending'] = {'deadline': 0, 'id': row['id']}
    chat._write('alice', conv)
    recovered = chat.get_conversation('alice', rig[0])
    answer = recovered['messages'][-1]['content']
    assert 'was interrupted' in answer and 'chat model to choose a portal control' in answer
    assert 'browser pass 3 of 16' in answer and 'Nothing was booked' in answer
    assert not flow.pending(recovered) and not rig[1]['calls']
    assert store.get('alice', row['id'])['state'] == 'blocked'


def test_model_deadline_while_changing_details_invalidates_old_proposal(rig, monkeypatch):
    review(rig)
    monkeypatch.setattr(flow, 'MODEL_SECONDS', .02)
    async def paused(**kw): await asyncio.Event().wait()
    monkeypatch.setattr(chat, 'get_provider', lambda *a, **k: SimpleNamespace(chat=paused))
    result = turn(rig, 'Please check the date again', 'change-slow')[-1]
    assert 'chat model exceeded' in result['content'] and 'Nothing was booked' in result['content']
    saved = chat.get_conversation('alice', rig[0])
    row = booking_store.BookingStore().get('alice', saved['messages'][-1]['workout_booking']['id'])
    assert row['state'] == 'blocked'
    turn(rig, 'yes', 'stale-yes')
    assert not rig[1]['posts']


@pytest.mark.parametrize('state,legacy', [('preparing', False), ('submitting', False),
                                       ('confirmed', False), ('preparing', True), ('submitting', True)])
def test_restart_and_legacy_recovery_never_dispatch_or_guess_success(rig, state, legacy):
    store = booking_store.BookingStore()
    conv = chat.get_conversation('alice', rig[0])
    row = store.create('alice', rig[0], 'workout:' + rig[0] + ':orphan')
    row = store.update(row, {'kind': 'workout', 'details': DETAILS,
                            'receipt': {'reference': 'recorded-receipt'}}, state)
    with store.db() as db: db.execute('UPDATE bookings SET updated=0 WHERE id=?', (row['id'],))
    chat._append_message('alice', conv, 'user', 'Book my workout tomorrow at 8:30 AM', identity='turn-orphan-user')
    if not legacy:
        message = chat._append_message('alice', conv, 'assistant', 'Checking the existing booking', identity='turn-orphan-assistant')
        message['workout_pending'] = {'deadline': 0, 'id': row['id']}
    chat._write('alice', conv)
    assert chat.get_conversation('bob', rig[0]) is None
    recovered = chat.get_conversation('alice', rig[0])
    answer = recovered['messages'][-1]['content']
    assert not flow.pending(recovered) and not rig[1]['calls']
    if state == 'confirmed':
        assert 'Glofox confirmed' in answer and 'recorded-receipt' in answer
    elif state == 'submitting':
        assert 'unknown' in answer and 'Nothing was booked' not in answer
    else:
        assert 'interrupted' in answer and 'Nothing was booked' in answer
    assert len(chat.get_conversation('alice', rig[0])['messages']) == 2


def test_stop_during_class_recheck_cannot_claim_or_dispatch_approval(rig, monkeypatch):
    review(rig)
    real_class_at = workout_class_reader.class_at
    async def run():
        cancel = asyncio.Event()
        loop = asyncio.get_running_loop()
        def recheck(*args):
            loop.call_soon_threadsafe(cancel.set)
            return real_class_at(*args)
        monkeypatch.setattr(workout_class_reader, 'class_at', recheck)
        count = len(rig[1]['calls'])
        frames = [f async for f in chat.stream_chat('alice', rig[0], 'yes', request_id='stop-recheck', cancel_event=cancel)]
        assert frames[-1]['status'] == 'cancelled'
        assert len(rig[1]['calls']) == count and not rig[1]['posts']
        assert not flow.pending(chat.get_conversation('alice', rig[0]))
    asyncio.run(run())


def test_another_worker_reads_unexpired_pending_turn_without_retiring_it(rig):
    store = booking_store.BookingStore()
    conv = chat.get_conversation('alice', rig[0])
    row = store.create('alice', rig[0])
    row = store.update(row, {'kind': 'workout'}, 'preparing')
    message = chat._append_message('alice', conv, 'assistant', 'Checking the existing booking')
    message['workout_pending'] = {'id': row['id'], 'deadline': flow.time.time() + 60}
    chat._write('alice', conv)
    assert flow.pending(chat.get_conversation('alice', rig[0]))
    assert store.get('alice', row['id'])['revision'] == row['revision']
    assert not rig[1]['calls']


@pytest.mark.parametrize('prompt', [
    'Book me a Level 6 class tomorrow at 8:30am',
    'Could you get me into the Level 6 session tomorrow at 8:30am?',
    '“Schedule my Level 6 workout tomorrow at 8:30am',
])
def test_ambiguous_class_intent_asks_before_any_preparation(rig, monkeypatch, prompt):
    classifications = []
    async def classify(user, conv, text, cancel):
        classifications.append(text)
        return {'action': 'clarify' if len(classifications) == 1 else 'booking', 'evidence': text}
    monkeypatch.setattr(choice, 'classify', classify)
    first = turn(rig, prompt, 'choose-action')[-1]
    assert 'book a place through Level 6' in first['content']
    assert 'calendar' in first['content'] and rig[1]['calls'] == [] and rig[1]['posts'] == 0
    # A retry of the question is not another inference or a booking attempt.
    assert turn(rig, prompt, 'choose-action')[-1] == first
    assert classifications == [prompt]
    second = turn(rig, 'Please register me with the gym', 'choose-studio')[-1]
    assert 'Reply **yes**' in second['content'] and rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['date'] == DAY
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert 'Glofox confirmed' in turn(rig, 'yes', 'approve-selected-studio')[-1]['content']
    turn(rig, 'yes', 'duplicate-selected-studio')
    assert rig[1]['posts'] == 1


def test_unclear_mode_answer_never_becomes_booking_approval(rig, monkeypatch):
    async def ambiguous(user, conv, text, cancel):
        return {'action': 'clarify', 'evidence': text}
    monkeypatch.setattr(choice, 'classify', ambiguous)
    turn(rig, 'Book my Level 6 class tomorrow at 8:30am', 'mode-question')
    async def unsafe_yes(user, conv, text, cancel):
        return {'action': 'booking', 'evidence': text}
    monkeypatch.setattr(choice, 'classify', unsafe_yes)
    result = turn(rig, 'yes', 'ambiguous-yes')[-1]
    assert result['content'] == choice.QUESTION
    assert rig[1]['calls'] == [] and rig[1]['posts'] == 0
    assert choice.pending(chat.get_conversation('alice', rig[0]))


@pytest.mark.parametrize('reply', [
    'Studio signup', 'Level6', 'Gym registration', '“Studio signup.”',
    'Through level 6', 'book a place through Level 6,', 'Via Glofox, please!',
])
def test_explicit_pending_studio_choice_advances_even_when_model_keeps_clarifying(rig, monkeypatch, reply):
    from test_chat_bot_policy import _bot
    browser = bots.get_bot('browser-bot')
    _bot('chief', owner='alice', model='openai:test-model', rift=browser['rift'],
         policy=serve.coordinator_preset_policy())
    conv = chat.get_conversation('alice', rig[0]); conv['bot_id'] = 'chief'; chat._write('alice', conv)
    classifications = []
    async def ambiguous(user, conv, text, cancel):
        classifications.append(text)
        return {'action': 'clarify', 'evidence': text}
    monkeypatch.setattr(choice, 'classify', ambiguous)
    # Keep the fixed-year assertion independent of the day CI runs.
    original = '“Book Level 6 for November 2, 2026 at 8:30 AM.”'
    assert 'book a place through Level 6' in turn(rig, original, 'destination-question')[-1]['content']
    result = turn(rig, reply, 'studio-choice')[-1]
    assert 'Reply **yes**' in result['content'] and 'November 02' in result['content']
    assert classifications == [original] and not rig[1]['posts']
    assert rig[1]['calls'][-1]['details']['date'] == '2026-11-02'
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert not choice.pending(chat.get_conversation('alice', rig[0]))
    before = len(rig[1]['calls']), rig[1]['model']
    assert turn(rig, reply, 'studio-choice')[-1] == result
    assert (len(rig[1]['calls']), rig[1]['model']) == before
    assert 'Glofox confirmed' in turn(rig, 'yes', 'studio-choice-approval')[-1]['content']
    turn(rig, 'yes', 'studio-choice-duplicate')
    assert rig[1]['posts'] == 1 and len(chat.list_conversations('alice')) == 1


@pytest.mark.parametrize('reply', ['yes', 'Not studio signup', 'Studio signup and calendar',
                                 'Cancel', 'For example: Studio signup',
                                 'Don’t book a place through Level 6'])
def test_non_selection_does_not_use_the_short_destination_path(rig, monkeypatch, reply):
    seen = []
    async def ambiguous(user, conv, text, cancel):
        seen.append(text)
        return {'action': 'clarify', 'evidence': text}
    monkeypatch.setattr(choice, 'classify', ambiguous)
    turn(rig, 'Book Level 6 tomorrow at 8:30am', 'ask-mode')
    assert choice.destination_reply(reply) is None
    result = turn(rig, reply, 'not-a-selection')[-1]
    assert result['content'] == choice.QUESTION
    assert seen[-1] == reply and not rig[1]['calls'] and not rig[1]['posts']


@pytest.mark.parametrize('stale', ['expired', 'other-bot', 'other-conversation', 'unrelated-answer'])
def test_short_destination_only_resolves_the_live_bound_question(rig, monkeypatch, stale):
    async def ambiguous(user, conv, text, cancel):
        return {'action': 'clarify', 'evidence': text}
    monkeypatch.setattr(choice, 'classify', ambiguous)
    turn(rig, 'Book Level 6 tomorrow at 8:30am', 'ask-mode')
    conv = chat.get_conversation('alice', rig[0])
    if stale == 'expired': conv[choice.KEY]['created_at'] -= choice.TTL + 1
    elif stale == 'other-bot': conv['bot_id'] = 'browser-bot'
    elif stale == 'other-conversation': conv = chat.get_conversation('alice', chat.create_conversation('alice')['conversation_id'])
    else: chat._append_message('alice', conv, 'assistant', 'Your email summary.')
    assert not choice.pending(conv)
    async def forbidden(*a, **k): pytest.fail('A stale short answer must not restart class intent.')
    monkeypatch.setattr(choice, 'classify', forbidden)
    assert asyncio.run(choice.resolve('alice', conv, 'Studio signup', None, chat._WORKSPACE_UNSET)) is None
    assert not rig[1]['calls'] and not rig[1]['posts']


def test_destination_with_time_correction_keeps_the_model_interpreter(rig, monkeypatch):
    seen = []
    async def classify(user, conv, text, cancel):
        seen.append(text)
        return {'action': 'clarify' if len(seen) == 1 else 'booking', 'evidence': text}
    monkeypatch.setattr(choice, 'classify', classify)
    turn(rig, 'Book Level 6 tomorrow at 8:30 AM', 'ask-mode')
    reply = 'Studio signup, but at 9:30 AM'
    assert choice.destination_reply(reply) is None
    assert 'Reply **yes**' in turn(rig, reply, 'changed-time')[-1]['content']
    assert seen[-1] == reply and rig[1]['calls'][-1]['details']['time'] == '09:30'
    assert not rig[1]['posts']


@pytest.mark.parametrize('bad', [{'action': 'booking', 'evidence': 'not in the owner request'},
                               {'action': 'submit', 'evidence': 'Book'}, None])
def test_invalid_model_mode_is_a_question_not_an_effect(rig, monkeypatch, bad):
    async def classify(*args):
        return bad
    monkeypatch.setattr(choice, 'classify', classify)
    result = turn(rig, 'Book my Level 6 class tomorrow at 8:30am', 'invalid-mode')[-1]
    assert result['content'] == choice.QUESTION
    assert rig[1]['calls'] == [] and rig[1]['posts'] == 0


@pytest.mark.parametrize('reply', ['Just put it on my calendar', 'Calendar', 'Google Calendar'])
def test_calendar_choice_retains_date_time_and_uses_existing_review(rig, monkeypatch, reply):
    conv = chat.get_conversation('alice', rig[0])
    conv['bot_id'] = 'browser-bot'
    chat._write('alice', conv)
    decisions = iter(['clarify', 'calendar'])
    async def classify(user, conv, text, cancel):
        return {'action': next(decisions), 'evidence': text}
    monkeypatch.setattr(choice, 'classify', classify)
    monkeypatch.setattr(chat.dev_bot, 'calendar_editor_route_ready', lambda bot: True)
    monkeypatch.setattr(chat.bot_provider, 'resolve_bot_provider', lambda *args: {
        'provider': 'openai', 'profile': 'test', 'model': 'test-model',
        'api_key': 'test-key', 'base_url': None, 'headers': {}})
    submitted = []
    async def prepare(*args, **kwargs):
        submitted.append(kwargs['calendar_intent'])
        yield {'type': 'status', 'status': 'complete', 'content': 'Prepared for Calendar approval.'}
    monkeypatch.setattr(chat, '_stream_writable_bot_task', prepare)
    turn(rig, 'Book me a Level 6 class tomorrow at 8:30am', 'ask-destination')
    result = turn(rig, reply, 'choose-calendar')[-1]
    assert 'How long' in result['content']
    saved = chat.get_conversation('alice', rig[0])['calendar_create_draft']
    assert saved['date'] == DAY and saved['time'] == '08:30'
    assert submitted == [] and rig[1]['calls'] == [] and rig[1]['posts'] == 0
    result = turn(rig, '45 minutes', 'calendar-duration')[-1]
    assert result['content'] == 'Prepared for Calendar approval.'
    assert submitted == [{'title': 'Level 6 class', 'start': DAY + 'T08:30:00',
                          'end': DAY + 'T09:15:00', 'all_day': False}]
    assert rig[1]['calls'] == [] and rig[1]['posts'] == 0


def test_real_mode_classifier_uses_current_reply_and_preserves_original_request(rig, monkeypatch):
    monkeypatch.setattr(choice, 'classify', _REAL_CLASSIFY)
    original_provider = chat.get_provider
    seen = []
    def provider(*args, **kwargs):
        base = original_provider(*args, **kwargs)
        async def respond(**options):
            if 'Choose the class action' in options['messages'][0]['content']:
                data = json.loads(options['messages'][1]['content'])
                seen.append(data)
                action = 'booking' if data['pending_choice'] else 'clarify'
                return {'content': json.dumps({'action': action, 'evidence': data['current_reply']})}
            return await base.chat(**options)
        return SimpleNamespace(chat=respond)
    monkeypatch.setattr(chat, 'get_provider', provider)
    prompt = 'Could you get me into the Level 6 session tomorrow at 8:30am?'
    assert turn(rig, prompt, 'semantic-question')[-1]['content'] == choice.QUESTION
    assert rig[1]['calls'] == []
    answer = turn(rig, 'I want a spot with the gym, please', 'semantic-destination')[-1]
    assert 'Reply **yes**' in answer['content'] and rig[1]['posts'] == 0
    assert len(seen) == 2
    assert seen[1]['original_request'] == prompt
    assert seen[1]['current_reply'] == 'I want a spot with the gym, please'
    assert rig[1]['calls'][-1]['details']['date'] == DAY
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'


def test_direct_studio_booking_prepares_exact_review_without_calendar_question(rig, monkeypatch):
    text = 'Reserve a Level 6 class tomorrow at 8:30am'
    monkeypatch.setattr(choice, 'classify', _REAL_CLASSIFY)
    original_provider = chat.get_provider
    seen = []

    def provider(*args, **kwargs):
        base = original_provider(*args, **kwargs)
        async def respond(**options):
            prompt = options['messages'][0]['content']
            if 'Choose the class action' in prompt:
                data = json.loads(options['messages'][1]['content'])
                seen.append(data)
                # Exercise the real classifier transport with the corrected
                # policy and a controlled model response, never live inference.
                assert 'A direct request to book/reserve a class' in prompt
                assert 'A bare "book a class"' not in prompt
                return {'content': json.dumps({'action': 'booking', 'evidence': data['current_reply']})}
            return await base.chat(**options)
        return SimpleNamespace(chat=respond)

    monkeypatch.setattr(chat, 'get_provider', provider)
    answer = turn(rig, text, 'direct-studio')[-1]['content']
    assert 'Reply **yes**' in answer and 'calendar' not in answer.lower()
    assert len(seen) == 1 and seen[0]['current_reply'] == text
    assert rig[1]['calls'][-1]['details']['date'] == DAY
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert not rig[1]['posts'] and not choice.pending(chat.get_conversation('alice', rig[0]))
    before = rig[1]['model'], len(rig[1]['calls'])
    assert turn(rig, text, 'direct-studio')[-1]['content'] == answer
    assert (rig[1]['model'], len(rig[1]['calls'])) == before and len(seen) == 1


@pytest.mark.parametrize('text,day', [
    ('Book me a class at l6 today at 8:30am', datetime.now(ZoneInfo('America/New_York')).date().isoformat()),
    ('Book a class at L6 training tomorrow at 8:30am', DAY),
])
def test_complete_studio_request_prepares_even_if_classifier_is_down(rig, monkeypatch, text, day):
    from test_chat_bot_policy import _bot
    browser = bots.get_bot('browser-bot')
    _bot('chief', owner='alice', model='openai:test-model', rift=browser['rift'],
         policy=serve.coordinator_preset_policy())
    conv = chat.get_conversation('alice', rig[0])
    conv['bot_id'] = 'chief'
    chat._write('alice', conv)

    async def unavailable(*args):
        pytest.fail('A complete studio booking should not reach the destination classifier.')

    monkeypatch.setattr(choice, 'classify', unavailable)
    answer = turn(rig, text, 'explicit-studio')[-1]['content']
    assert 'Reply **yes**' in answer
    assert 'calendar' not in answer.lower()
    assert rig[1]['calls'][-1]['details']['date'] == day
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert not rig[1]['posts']
    assert not choice.pending(chat.get_conversation('alice', rig[0]))


@pytest.fixture
def conversational_class(rig, monkeypatch):
    monkeypatch.setattr(choice, 'classify', _REAL_CLASSIFY)
    original_class = workout_class_reader.class_at
    monkeypatch.setattr(workout_class_reader, 'class_at', lambda day, clock, **kw: original_class(day, clock))
    original_provider = chat.get_provider
    seen, result = [], {'action': 'booking'}
    def provider(*args, **kwargs):
        base = original_provider(*args, **kwargs)
        async def respond(**options):
            if 'Choose the class action' in options['messages'][0]['content']:
                data = json.loads(options['messages'][1]['content']); seen.append(data)
                reply = {'action': result['action'], 'evidence': data['current_reply']}
                if result.get('reference', True) and data['class_references']:
                    reply['reference_id'] = data['class_references'][result.get('reference_index', 0)]['id']
                reply.update(result.get('override', {}))
                return {'content': json.dumps(reply)}
            return await base.chat(**options)
        return SimpleNamespace(chat=respond)
    monkeypatch.setattr(chat, 'get_provider', provider)
    turn(rig, 'Look up who is the trainer for tomorrow L6 class at 8:30am', 'class-lookup')
    return seen, result


@pytest.mark.parametrize('followup', [
    'Book me for this class',
    'Please get me a place in that one',
    'Sign me up for the one we just checked',
])
def test_semantic_booking_followup_reads_conversation_and_requires_review(rig, conversational_class, followup):
    seen, _ = conversational_class
    answer = turn(rig, followup, 'class-handoff')[-1]['content']
    assert 'Reply **yes**' in answer and 'restaurant' not in answer.lower()
    assert 'Donna Albertone' in answer and rig[1]['calls'][-1]['details']['date'] == DAY
    payload = seen[0]
    assert payload['current_reply'] == followup
    assert payload['class_references'][0]['details'] == {'date': DAY, 'time': '08:30'}
    assert payload['class_references'][0]['observed_class']['event_id'] == DETAILS['event_id']
    assert 'Glofox lists' in json.dumps(payload['recent_conversation'])
    assert rig[1]['posts'] == 0
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert turn(rig, followup, 'class-handoff')[-1]['content'] == answer
    assert len(seen) == 1
    turn(rig, 'yes', 'approve-handoff')
    turn(rig, 'yes', 'repeat-handoff-approval')
    assert rig[1]['posts'] == 1


def test_legacy_native_class_reply_can_supply_owner_details_without_trusting_prose(rig, conversational_class):
    conv = chat.get_conversation('alice', rig[0])
    for message in conv['messages']:
        message.pop('class_schedule_result', None)
    chat._append_message('alice', conv, 'user', 'Book me for this class')
    mistaken = chat._append_message('alice', conv, 'assistant', 'I need your restaurant, city and party size.')
    mistaken['booking'] = {'id': 'old-restaurant-row', 'state': 'collecting'}
    chat._write('alice', conv)
    answer = turn(rig, 'Book me for this class')[-1]['content']
    assert 'Reply **yes**' in answer and rig[1]['calls'][-1]['details']['date'] == DAY and not rig[1]['posts']
    assert 'observed_class' not in conversational_class[0][0]['class_references'][0]


@pytest.mark.parametrize('override', [
    {'reference_id': 'foreign-message'},
    {'evidence': 'Not the current owner request'},
])
def test_class_reference_selection_must_match_owner_context_and_current_request(rig, conversational_class, override):
    conversational_class[1]['override'] = override
    turn(rig, 'Book me for this class')
    assert not rig[1]['calls'] and not rig[1]['posts']


def test_yes_after_read_is_not_booking_approval(rig, conversational_class):
    turn(rig, 'yes')
    assert not rig[1]['calls'] and not rig[1]['posts']


def test_class_followup_can_change_time_before_exact_review(rig, conversational_class):
    turn(rig, 'Book me for this class at 9:30am')
    assert rig[1]['calls'][-1]['details']['time'] == '09:30'
    assert not rig[1]['posts']


@pytest.mark.parametrize('already_misrouted', [False, True])
def test_overwatcher_casual_class_booking_stays_out_of_calendar(rig, monkeypatch, already_misrouted):
    from test_chat_bot_policy import _bot
    chief = _bot('chief', owner='alice', policy=serve.coordinator_preset_policy())
    conv = chat.get_conversation('alice', rig[0])
    conv['bot_id'] = chief['id']
    for role, content in [
        ('user', 'Good morning'),
        ('assistant', 'Hope you enjoyed the cardio rep ladders this morning.'),
        ('user', "I skipped it. Wasn't feeling it today"),
        ('assistant', "Tomorrow it's lower body ladder sets with Austin if you're feeling it."),
    ]:
        chat._append_message('alice', conv, role, content)
    request = 'Yeah i think so can you go ahead and book the class for me'
    if already_misrouted:
        chat._append_message('alice', conv, 'user', request)
        chat._append_message('alice', conv, 'assistant', 'Calendar Bot failed. The class was at 7 AM.')
        chat._append_message('alice', conv, 'user', 'Try again')
        chat._append_message('alice', conv, 'assistant', 'Calendar Bot failed again.')
    chat._write('alice', conv)

    def unavailable(*args, **kwargs):
        pytest.fail('An explicit class signup cannot fall through to generic coordination or Calendar.')

    monkeypatch.setattr(chat, '_get_engine_session', unavailable)
    monkeypatch.setattr(choice, 'classify', unavailable)
    current_text = 'Lets try again' if already_misrouted else request
    answer = turn(rig, current_text, 'casual-booking')[-1]['content']
    assert answer == choice.CLASS_DETAILS_QUESTION
    assert turn(rig, current_text, 'casual-booking')[-1]['content'] == answer
    assert not rig[1]['calls'] and not chat._task_store().list_tasks()
    history = chat.get_conversation('alice', rig[0])['messages']
    assert sum(message['content'] == answer for message in history) == 1

    proposal = turn(rig, 'Level 6 tomorrow at 8:30 AM', 'casual-details')[-1]['content']
    assert 'Reply **yes**' in proposal
    assert rig[1]['calls'][-1]['details']['date'] == DAY
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert not rig[1]['posts']


@pytest.mark.parametrize('intervening', ['Show my email', 'stale'])
def test_retry_does_not_pick_up_an_unrelated_or_stale_class_request(rig, intervening):
    conv = chat.get_conversation('alice', rig[0])
    original = chat._append_message('alice', conv, 'user', 'Book the class for me')
    if intervening == 'stale':
        original['created_at'] = '2020-01-01T00:00:00+00:00'
    else:
        chat._append_message('alice', conv, 'user', intervening)
    chat._append_message('alice', conv, 'assistant', 'Something failed.')
    assert not choice.candidate('Lets try again', conv)


def test_explicit_class_signup_uses_verified_lookup_even_if_model_selects_calendar(rig, conversational_class):
    conversational_class[1]['action'] = 'calendar'
    answer = turn(rig, 'Can you go ahead and book the class for me?', 'signup-not-calendar')[-1]['content']
    assert 'Reply **yes**' in answer
    assert rig[1]['calls'][-1]['details']['time'] == '08:30'
    assert not rig[1]['posts'] and not chat._task_store().list_tasks()


def test_owned_overwatcher_resolves_lookup_then_booking_with_its_model(rig, conversational_class):
    from test_chat_bot_policy import _bot
    chief = _bot('chief', owner='alice', policy=serve.coordinator_preset_policy())
    conv = chat.get_conversation('alice', rig[0]); conv['bot_id'] = chief['id']; chat._write('alice', conv)
    turn(rig, 'Look up who is the trainer for tomorrow L6 class at 8:30am')
    answer = turn(rig, 'Book me for this class')[-1]['content']
    assert 'Reply **yes**' in answer and not rig[1]['posts']
    assert conversational_class[0][-1]['class_references'][0]['observed_class']['trainer_name'] == 'Donna Albertone'


def test_model_can_resolve_earlier_class_from_more_than_one_lookup(rig, conversational_class):
    turn(rig, 'Look up the L6 trainer tomorrow at 9:30am')
    conversational_class[1]['reference_index'] = 1
    answer = turn(rig, 'Book the earlier one')[-1]['content']
    assert 'Reply **yes**' in answer and rig[1]['calls'][-1]['details']['time'] == '08:30'
    references = conversational_class[0][-1]['class_references']
    assert [r['details']['time'] for r in references[:2]] == ['09:30', '08:30']
    assert not rig[1]['posts']


def test_new_explicit_class_choice_does_not_require_reusing_an_older_lookup(rig, conversational_class):
    conversational_class[1].update(action='clarify', reference=False)
    turn(rig, 'Book my Level 6 class tomorrow at 9:30am')
    conversational_class[1]['action'] = 'booking'
    answer = turn(rig, 'Studio registration please')[-1]['content']
    assert 'Reply **yes**' in answer and rig[1]['calls'][-1]['details']['time'] == '09:30'
    assert not rig[1]['posts']


def test_model_can_keep_unrelated_followup_out_of_class_actions(rig, conversational_class):
    conversational_class[1]['action'] = 'none'
    conv = chat.get_conversation('alice', rig[0])
    decision = asyncio.run(choice.resolve('alice', conv, 'Tell me a joke', None, chat._WORKSPACE_UNSET))
    assert decision['action'] == 'none' and not decision['class_details']
    assert not rig[1]['calls']


def test_expired_class_reference_cannot_seed_generic_booking(rig, conversational_class):
    import workout_schedule_chat
    conv = chat.get_conversation('alice', rig[0])
    for message in conv['messages']:
        message['created_at'] = '2020-01-01T00:00:00+00:00'
    assert not workout_schedule_chat.class_references(conv)
    result = asyncio.run(choice.resolve('alice', conv, 'Book me for this class', None, chat._WORKSPACE_UNSET))
    assert result['action'] == 'clarify' and not result['class_details']
    assert flow.restaurant.action('Book me for this class', conv) is None


def test_calendar_followup_keeps_class_date_time_but_still_needs_duration():
    import cal_writer
    with pytest.raises(cal_writer.CalendarClarification) as raised:
        choice.calendar_draft(['Add this class to my calendar'], initial_details={'date': DAY, 'time': '08:30'})
    assert raised.value.draft['date'] == DAY and raised.value.draft['time'] == '08:30'


def test_calendar_destination_reply_can_change_date_time_before_review():
    intent = choice.calendar_draft([
        'Book my Level 6 class on 2026-10-22 at 8:30am for 45 minutes',
        'Just put it on my calendar on Friday, October 23, 2026 at 9:30am for 30 minutes',
    ])
    assert intent['start'] == '2026-10-23T09:30:00'
    assert intent['end'] == '2026-10-23T10:00:00'



def test_clarification_question_can_follow_the_model_instead_of_fixed_wording(rig, monkeypatch):
    question = 'Are you asking me to reserve a spot, or only block off that time?'
    async def classify(user, conv, text, cancel):
        return {'action': 'clarify', 'evidence': text, 'question': question}
    monkeypatch.setattr(choice, 'classify', classify)
    result = turn(rig, 'Could you get me into the Level 6 session tomorrow at 8:30am?', 'natural-question')[-1]
    assert result['content'] == question
    assert rig[1]['calls'] == [] and rig[1]['posts'] == 0
