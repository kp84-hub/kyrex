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


SOURCE = re.compile(r'(binary_sensor|person|weather)\.[a-z0-9_]{1,120}')
STATES = {
    'binary_sensor': {'on', 'off'},
    'person': {'home', 'not_home'},
    'weather': {'rainy', 'sunny', 'snowy', 'cloudy', 'pouring', 'lightning', 'fog'},
    'sun': {'below_horizon', 'above_horizon'},
}


def signal(key, value, allowed):
    if key != 'sun.sun' and (key not in allowed or not SOURCE.fullmatch(key)):
        raise ValueError
    if value not in STATES[key.split('.')[0]]:
        raise ValueError
    return {'entity_id': key, 'state': value}


def event_rule(entity, action, trigger, conditions, allowed):
    if not ENTITY.fullmatch(entity) or action not in ('on', 'off') or len(conditions) > 3:
        raise ValueError
    key = trigger['entity_id']
    if key == 'sun.sun':
        raise ValueError
    first = signal(key, trigger['to'], allowed)
    seen = {key}
    checks = []
    labels = [key + ' changes to ' + first['state']]
    for item in conditions:
        source = item['entity_id']
        if source in seen:
            raise ValueError
        seen.add(source)
        checks.append({'condition': 'state', **signal(source, item['state'], allowed)})
        labels.append(source + ' is ' + item['state'])
    alias = f'Kyrex {entity} {action} when ' + ' and '.join(labels)
    if len(alias) > 240:
        raise ValueError
    return {'id': 'kyrex_' + digest(alias)[:16], 'alias': alias,
            'triggers': [{'trigger': 'state', 'entity_id': key, 'to': first['state'],
                          'not_from': ['unknown', 'unavailable']}],
            'conditions': checks, 'mode': 'single',
            'actions': [{'action': entity.split('.')[0] + '.turn_' + action,
                         'target': {'entity_id': entity}}]}


def resolve(label, names, pattern):
    matches = [k for k, v in names.items() if pattern.fullmatch(k)
               and label in (k, v.casefold(), k.split('.')[1].replace('_', ' '))]
    if len(matches) != 1:
        raise ValueError
    return matches[0]


def parse_signal(part, names):
    if part in ('after sunset', 'after dark', 'during daylight'):
        return {'entity_id': 'sun.sun', 'state': 'above_horizon' if part == 'during daylight' else 'below_horizon'}
    m = re.fullmatch(r'(?:the )?(.+?) (detects motion|clears|turns on|turns off|arrives home|leaves home|is .+)', part)
    if not m:
        raise ValueError
    key = resolve(m[1], names, SOURCE)
    value = {'detects motion': 'on', 'clears': 'off', 'turns on': 'on', 'turns off': 'off',
             'arrives home': 'home', 'leaves home': 'not_home', 'is away': 'not_home',
             'is raining': 'rainy'}.get(m[2], m[2].removeprefix('is '))
    return signal(key, value, names)


def timed(row, minutes):
    first = row['actions'][0]
    if type(minutes) is not int or not 1 <= minutes <= 180 or not first['action'].endswith('.turn_on'):
        raise ValueError
    alias = row['alias'] + f', then off after {minutes} min'
    if len(alias) > 240:
        raise ValueError
    off = {'action': first['action'].removesuffix('on') + 'off', 'target': first['target'].copy()}
    return {**row, 'alias': alias, 'id': 'kyrex_' + digest(alias)[:16], 'mode': 'restart',
            'actions': [first, {'delay': {'minutes': minutes}}, off]}


VACATION = 'input_boolean.kyrex_vacation'


def vacation(row, allowed):
    if VACATION not in allowed or row['triggers'][0]['trigger'] == 'state':
        raise ValueError
    alias = row['alias'] + ' only in vacation mode'
    return {**row, 'alias': alias, 'id': 'kyrex_' + digest(alias)[:16],
            'conditions': [{'condition': 'state', 'entity_id': VACATION, 'state': 'on'}]}


def validate(rows, allowed):
    if not isinstance(rows, list) or len(rows) > 64:
        raise ValueError
    seen = set()
    for row in rows:
        entity = row['actions'][0]['target']['entity_id']
        action = row['actions'][0]['action'].split('_')[-1]
        trigger = row['triggers'][0]
        if trigger['trigger'] == 'state':
            expected = event_rule(entity, action, trigger, row['conditions'], allowed)
            when = (trigger['entity_id'], trigger['to'])
        else:
            when = trigger.get('event') or trigger['at'].removesuffix(':00')
            expected = rule(entity, action, when)
        if len(row['actions']) > 1:
            expected = timed(expected, row['actions'][1].get('delay', {}).get('minutes'))
        if trigger['trigger'] != 'state' and 'conditions' in row:
            expected = vacation(expected, allowed)
        if entity not in allowed or row != expected or (entity, when) in seen:
            raise ValueError
        seen.add((entity, when))
    return rows


def propose(text, rows, names):
    if text.startswith('in vacation mode '):
        proposed = propose(text.removeprefix('in vacation mode '), rows, names)
        if any('conditions' in r for r in proposed[len(rows):]):
            raise ValueError
        return validate(rows + [vacation(r, names) for r in proposed[len(rows):]], names)
    duration = re.search(r' (?:for |(?:and |then |and then )?turn (?:it |them )?off after )'
                         r'([1-9][0-9]{0,2}) minutes?(?=$| when | at )', text)
    if duration:
        base = text[:duration.start()] + text[duration.end():]
        proposed = propose(base, rows, names)
        if len(proposed) != len(rows) + 1 or len(proposed[-1]['actions']) != 1:
            raise ValueError
        return validate(rows + [timed(proposed[-1], int(duration[1]))], names)
    event = re.fullmatch(r'turn (on|off) (?:the )?(.+?) when (.+)', text)
    if event:
        entity = resolve(event[2], names, ENTITY)
        first, *checks = [parse_signal(part, names) for part in event[3].split(' and ')]
        trigger = {'entity_id': first['entity_id'], 'to': first['state']}
        return validate(rows + [event_rule(entity, event[1], trigger, checks, names)], names)
    m = re.fullmatch(r'(?:every (?:day|evening|night) )?turn (on|off) (?:the )?([a-z0-9_. -]+?) at (' + WHEN +
                     r')(?: and (?:turn )?(?:(?:it|them) )?(on|off) at (' + WHEN + r'))?(?: every day)?', text)
    if not m:
        raise ValueError
    entity = resolve(m[2], names, ENTITY)
    extra = [rule(entity, m[1], m[3])]
    if m[4]:
        extra.append(rule(entity, m[4], m[5]))
    return validate(rows + extra, names)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
