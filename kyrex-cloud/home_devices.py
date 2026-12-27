"""Deterministic, scoped Home Assistant discovery and target selection."""
from dataclasses import dataclass
import hashlib
import json
import re

# Fixed server-authored template. User input is never interpreted as Jinja.
INVENTORY = """[
{% for s in (states.light | list) + (states.switch | list) %}
{{ [s.entity_id, s.name, s.state, s.attributes.get('device_class'),
    area_name(s.entity_id), device_id(s.entity_id), s.attributes.get('entity_id') is not none] | to_json }}
{{ "," if not loop.last else "" }}
{% endfor %}
]"""
ID = re.compile(r'(light|switch)\.[a-z0-9_]{1,160}')
NAME = re.compile(r"[\w][\w '’&.-]{0,78}", re.UNICODE)
KINDS = {'lights': 'light', 'lamps': 'light', 'outlets': 'outlet', 'plugs': 'outlet'}
MAX_GROUP = 20


class DeviceError(ValueError):
    pass


@dataclass(frozen=True)
class Device:
    entity: str
    name: str
    state: str
    area: str
    device: str
    kind: str

    @property
    def display(self):
        return f'{self.name} ({self.area})' if self.area else self.name


def normalize(text):
    return ' '.join(text.casefold().replace('’', "'").replace('-', ' ').split())


def command(text):
    if not isinstance(text, str) or len(text) > 240 or not text.isprintable():
        return None
    value = normalize(text).rstrip('.!?')
    # A pasted example can be a question. Never execute a quoted action.
    if len(value) >= 2 and (value[0], value[-1]) in (
            ('“', '”'), ('"', '"'), ("'", "'"), ('‘', "'")):
        parsed = _command(value[1:-1].strip().rstrip('.!?'))
        return parsed if parsed and parsed[0] == 'read' else None
    return _command(value)


def _command(value):
    value = re.sub(r'^(?:(?:hey )?kyrex[, ]+)?(?:(?:can|could|would) you )?(?:please )?', '', value)
    value = value.removesuffix(' please')
    if re.fullmatch(r'(?:list|show(?: me)?|discover|find|refresh|scan for) (?:all )?(?:my |the )?(?:home assistant|homeclaw|smart home|home) devices', value):
        return 'read', 'list', ''
    if re.fullmatch(r'(?:what|which) (?:home assistant |smart home )?devices (?:do i have|can you (?:see|control))', value):
        return 'read', 'list', ''
    explicit_home = value.startswith(('home assistant ', 'home assistant, '))
    value = value.removeprefix('home assistant, ').removeprefix('home assistant ')
    match = re.fullmatch(r'(?:what|which) (.+?) (?:are|is) (?:still )?on', value)
    if match:
        return ('read', 'active', match[1]) if _group(match[1]) else None
    if value in ("what's still on", 'what is still on', "what's on at home"):
        return 'read', 'active', 'devices'
    match = re.fullmatch(r'(?:list|show(?: me)?) (?:my |the )?(.+)', value)
    if match and _group(match[1]):
        return 'read', 'state', match[1]
    match = re.fullmatch(r'(?:turn|switch) (?:(on|off) (.+)|(.+) (on|off))', value)
    if match:
        op, target = match[1] or match[4], match[2] or match[3]
    else:
        match = re.fullmatch(r'(?:is|are) (.+?) (?:on or off|on|off)', value)
        if not match:
            return None
        op, target = 'read', match[1]
    if re.search(r'\b(?:except|unless|later|then|after|before|tomorrow|tonight|every|at|in \d+|not|or)\b', target):
        return None
    if not explicit_home and not _group(target) and not re.search(r'\b(?:lights?|lamps?|outlets?|plugs?|switch(?:es)?)\b', target):
        return None
    return op, 'state', target


def _group(target):
    target = target.removeprefix('all ').removeprefix('the ')
    combined = re.fullmatch(r"(?:everything|lights and outlets|outlets and lights) (?:in )?(?:the )?(.+)", target)
    if combined and NAME.fullmatch(combined[1]):
        return 'room', combined[1]
    if target == 'devices':
        return 'devices', ''
    for word, kind in KINDS.items():
        if target == word:
            return kind, ''
        if target.startswith(word + ' '):
            area = target[len(word)+1:].removeprefix('in ').removeprefix('the ')
        elif target.endswith(' ' + word):
            area = target[:-len(word)-1]
        else:
            continue
        if NAME.fullmatch(area) and not re.search(r'\band\b', area):
            return kind, area
    return None


def devices(rows, connection):
    if not isinstance(rows, list) or len(rows) > 4096:
        raise DeviceError('Home Assistant returned an invalid device list.')
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 7:
            raise DeviceError('Home Assistant returned incomplete device information.')
        entity, name, state, cls, area, device, group = row
        if not isinstance(entity, str) or not ID.fullmatch(entity) or group is not False:
            continue
        if entity in seen:
            raise DeviceError('Home Assistant returned duplicate devices. Nothing was changed.')
        seen.add(entity)
        if entity == connection.entity:
            name = connection.label
        if not isinstance(name, str) or not NAME.fullmatch(name):
            continue
        if entity.startswith('light.'):
            kind = 'light'
        elif entity == connection.entity or cls == 'outlet' or (
                cls in (None, 'switch') and re.search(r'\b(?:plug|outlet)(?: \d+)?$', name, re.I)):
            kind = 'outlet'
        else:
            continue
        area = area if isinstance(area, str) and NAME.fullmatch(area) else ''
        result.append(Device(entity, name, state if state in ('on','off') else 'unavailable',
                             area, device if isinstance(device, str) else '', kind))
    return sorted(result, key=lambda d: d.entity)


def select(rows, connection, request):
    op, mode, target = request
    available = devices(rows, connection)
    group = _group(target)
    if mode == 'list':
        return available
    if group:
        kind, area = group
        if kind == 'devices' and op != 'read':
            raise DeviceError('Specify lights or outlets to change a group.')
        matches = [d for d in available if (kind in ('room', 'devices') or d.kind == kind)
                   and (not area or normalize(d.area) == area)]
        if not matches:
            raise DeviceError('No matching devices. Check the area in Home Assistant or say “List home devices”.')
        return matches
    chosen = []
    for part in re.split(r',\s*(?:and )?|\s+and\s+', target):
        key = part.removeprefix('the ')
        matches = []
        for d in available:
            name = normalize(d.name)
            aliases = {name, name + ' ' + d.kind}
            if d.kind == 'light':
                aliases.add(name + ' lamp')
            if d.area:
                aliases.update({normalize(d.area) + ' ' + name, name + ' in ' + normalize(d.area)})
            if key in aliases:
                matches.append(d)
        if len(matches) != 1:
            raise DeviceError('I need one exact name per device. Say “List home devices” and include the area for duplicate names.')
        if matches[0] not in chosen:
            chosen.append(matches[0])
    return chosen


def binding(selected):
    return hashlib.sha256(json.dumps([(d.entity, d.name, d.device, d.area, d.kind)
                                      for d in selected]).encode()).hexdigest()


def validate_write(selected):
    if not 1 <= len(selected) <= MAX_GROUP:
        raise DeviceError('Choose between 1 and 20 lights or outlets.')
    if any(d.state == 'unavailable' for d in selected):
        raise DeviceError('At least one requested device is unavailable. Nothing was changed.')


def report(selected, mode):
    if not selected:
        return 'No supported lights or outlets were found.'
    shown = [d for d in selected if mode != 'active' or d.state != 'off']
    if not shown:
        return 'All matching devices are off.'
    lines = [f'- {d.display} — {d.state}' for d in shown[:60]]
    if len(shown) > 60:
        lines.append(f'Plus {len(shown)-60} more. Ask for one area.')
    return 'Home Assistant\n' + '\n'.join(lines)
