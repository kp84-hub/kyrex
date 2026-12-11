"""Use a saved class routine to check signup during an Overwatcher greeting."""
from datetime import datetime, timedelta
import hashlib
import json
import re

import booking_chat
import chat_memory
import chat_privacy
import member_bookings
import member_bookings_schema as schema
from workout_booking_chat import STUDIO_NAME, TIME
from workout_booking_intent import normalize_booking_text


_GREETING = re.compile(
    r'(?:hey[ ,]+|hi[ ,]+)?(?:good[ ]+)?morning(?:[ ,]+(?:kyrex|overwatcher))?[!. ]*', re.I)
_DAILY = re.compile(r'\b(?:daily|every[ -]?day|each day|every morning)\b', re.I)
_WEEKDAYS = re.compile(r'\b(?:weekdays|monday (?:through|to) friday)\b', re.I)
_WEEKENDS = re.compile(r'\b(?:weekends|saturday and sunday)\b', re.I)
_EXCEPTIONS = re.compile(
    r"\b(?:don't|do not|not|never|used to|except|unless|only when|no longer|sometimes)\b", re.I)
_SELF = re.compile(r'^(?:i\s+(?:(?:usually|normally|regularly|always)\s+)?'
                   r'(?:go|take|attend|do|have|train|work out)|my (?:daily )?(?:class|workout))\b', re.I)
_ACCEPT = {'yeah', 'yep', 'sure', 'please do', 'go for it', 'sign me up', 'please sign me up'}


def greeting(text):
    return bool(_GREETING.fullmatch(text.strip()))


def _saved_time(items, day):
    clocks = set()
    for item in items:
        text = normalize_booking_text(item['text'])
        if not _SELF.search(text) or not STUDIO_NAME.search(text) or _EXCEPTIONS.search(text):
            continue
        cadence = [_DAILY.search(text), _WEEKDAYS.search(text), _WEEKENDS.search(text)]
        if sum(bool(match) for match in cadence) != 1:
            continue
        if cadence[1] and day.weekday() >= 5 or cadence[2] and day.weekday() < 5:
            continue
        times = list(TIME.finditer(text))
        if len(times) != 1:
            continue
        hours, minutes, meridiem = times[0].groups()
        hour, minute = int(hours), int(minutes or '0')
        if 1 <= hour <= 12 and 0 <= minute < 60 and meridiem.lower() == 'a':
            clocks.add(f'{hour % 12:02d}:{minute:02d}')
    return clocks.pop() if len(clocks) == 1 else None


def saved_time(owner, day):
    if not chat_memory.configured() or not chat_privacy.settings(owner)['share_saved_memory']:
        return None
    try:
        return _saved_time(chat_memory.list_memories(owner), day)
    except chat_memory.MemoryError:
        return None


def check_request(store, owner, bot, conversation_id, request_id, *, now=None):
    """Build a scoped member read from saved facts, with replay by owner turn."""
    identity = None
    if request_id:
        key = json.dumps([owner, bot['id'], conversation_id, request_id])
        identity = 'task-morning-' + hashlib.sha256(key.encode()).hexdigest()[:32]
        previous = store.get(identity)
        if previous:
            if (previous['chat_id'], previous['bot_id'], previous['conversation_id'],
                    previous['executor_prefix']) != (owner, bot['id'], conversation_id, member_bookings.PREFIX):
                raise member_bookings.FlowError('This request already belongs to another booking check.')
            payload = member_bookings.validate_task(json.loads(previous['task_text']))
            if 'morning_time' not in payload:
                raise member_bookings.FlowError('This request already belongs to another booking check.')
            return payload, identity
    current = (now or datetime.now(schema.TZ)).astimezone(schema.TZ)
    day = current.date()
    clock = saved_time(owner, day)
    if clock is None or datetime.fromisoformat(f'{day}T{clock}').replace(tzinfo=schema.TZ) <= current:
        return None
    return {'operation': 'read', 'source_task': None, 'morning_time': clock,
            'window': {'url': schema.URL, 'start': day.isoformat(),
                       'end': (day + timedelta(days=1)).isoformat()}}, identity


def accepts(text):
    normalized = ' '.join(text.lower().strip().rstrip('!.').split())
    return normalized in booking_chat.YES or normalized in _ACCEPT


def booking_offer(store, owner, bot, conv):
    """Continue only the offer shown immediately before the owner's reply."""
    latest = next((m for m in reversed(conv.get('messages', [])) if m.get('role') in ('user', 'assistant')
                   and not m.get('coordinator_notification')), {})
    match = re.fullmatch(r'task-(task-morning-[a-f0-9]{32})-result', str(latest.get('id', '')))
    if not match or latest.get('role') != 'assistant':
        return None
    task = store.get(match[1]) or {}
    if (task.get('chat_id'), task.get('bot_id'), task.get('conversation_id'),
            task.get('executor_prefix'), task.get('status')) != (
            owner, bot['id'], conv['conversation_id'], member_bookings.PREFIX, 'done'):
        return None
    result = task.get('result') or {}
    if result.get('verified_bookings') is not True or result.get('morning_check') is not True:
        return None
    payload = member_bookings.validate_task(json.loads(task['task_text']))
    expected = {'date': payload['window']['start'], 'time': payload.get('morning_time')}
    return expected if expected['time'] and result.get('morning_offer') == expected else None
