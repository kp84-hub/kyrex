"""Closed grammar: never accept a service, template or YAML from the caller."""
import hashlib
import json
import re

ENTITY = re.compile(r'(light|switch)\.[a-z0-9_]{1,120}')
WHEN = r'(?:sunset|sunrise|midnight|noon|(?:[01]?\d|2[0-3])(?::[0-5]\d)?(?: ?[ap]m)?)'


def clock(value):
    if value in ('sunrise', 'sunset'):
        return {'trigger': 'sun', 'event': value}
    value = {'midnight': '00:00', 'noon': '12:00'}.get(value, value)
    m = re.fullmatch(r'(\d{1,2})(?::(\d\d))? ?([ap]m)?', value)
    if not m:
        raise ValueError
    hour = int(m[1])
    if m[3]:
        if not 1 <= hour <= 12:
            raise ValueError
        hour = hour % 12 + 12 * (m[3] == 'pm')
    elif not m[2]:
        raise ValueError('Specify AM or PM.')
    if hour > 23 or int(m[2] or 0) > 59:
        raise ValueError
    return {'trigger': 'time', 'at': f"{hour:02}:{m[2] or '00'}:00"}


def rule(entity, action, when):
    if not ENTITY.fullmatch(entity) or action not in ('on', 'off'):
        raise ValueError
    trigger = clock(when)
    at = trigger.get('event') or trigger['at']
    key = hashlib.sha256(f'{entity}/{at}/{action}'.encode()).hexdigest()[:16]
    return {'id': 'kyrex_' + key, 'alias': f'Kyrex {entity} {action} at {at}',
            'triggers': [trigger], 'actions': [{'action': entity.split('.')[0] + '.turn_' + action,
                                                'target': {'entity_id': entity}}], 'mode': 'single'}


def validate(rows, allowed):
    if not isinstance(rows, list) or len(rows) > 64:
        raise ValueError
    seen = set()
    for row in rows:
        entity = row['actions'][0]['target']['entity_id']
        action = row['actions'][0]['action'].split('_')[-1]
        trigger = row['triggers'][0]
        when = trigger.get('event') or trigger['at'].removesuffix(':00')
        if entity not in allowed or row != rule(entity, action, when) or (entity, when) in seen:
            raise ValueError
        seen.add((entity, when))
    return rows


def propose(text, rows, names):
    m = re.fullmatch(r'(?:every (?:day|evening|night) )?turn (on|off) (?:the )?([a-z0-9_. -]+?) at (' + WHEN +
                     r')(?: and (?:turn )?(?:(?:it|them) )?(on|off) at (' + WHEN + r'))?(?: every day)?', text)
    if not m:
        raise ValueError
    matches = [k for k, v in names.items() if m[2] in (k, v.casefold(), k.split('.')[1].replace('_',' '))]
    if len(matches) != 1:
        raise ValueError
    entity, = matches
    extra = [rule(entity, m[1], m[3])]
    if m[4]:
        extra.append(rule(entity, m[4], m[5]))
    return validate(rows + extra, names)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
