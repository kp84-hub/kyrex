"""Deterministic, scoped Home Assistant discovery and target selection."""
from dataclasses import dataclass
import hashlib
import json
import re

import home_specialist as specialist
from home_specialist import DeviceError

# Fixed server-authored template. User input is never interpreted as Jinja.
INVENTORY = """[
{% for s in (states.light | list) + (states.switch | list) + (states.media_player | list) %}
{{ [s.entity_id, s.name, s.state, s.attributes.get('device_class'),
    area_name(s.entity_id), device_id(s.entity_id), s.attributes.get('entity_id') is not none,
    {
     'supported_features': s.attributes.get('supported_features'),
     'volume_level': s.attributes.get('volume_level'),
     'is_volume_muted': s.attributes.get('is_volume_muted'),
     'app_id': s.attributes.get('app_id'),
     'brightness': s.attributes.get('brightness'),
     'rgb_color': s.attributes.get('rgb_color'),
     'supported_color_modes': s.attributes.get('supported_color_modes'),
     'color_temp_kelvin': s.attributes.get('color_temp_kelvin'),
     'min_color_temp_kelvin': s.attributes.get('min_color_temp_kelvin'),
     'max_color_temp_kelvin': s.attributes.get('max_color_temp_kelvin')}] | to_json }}
{{ "," if not loop.last else "" }}
{% endfor %}
]"""
ID = re.compile(r'(light|switch|media_player)\.[a-z0-9_]{1,160}')
NAME = re.compile(r"[\w][\w '’&.-]{0,78}", re.UNICODE)
KINDS = {'bulbs': 'light', 'tvs': 'tv', 'lights': 'light', 'lamps': 'light', 'outlets': 'outlet', 'plugs': 'outlet'}
MAX_GROUP = 20


@dataclass(frozen=True)
class Device:
    entity: str
    name: str
    state: str
    area: str
    device: str
    kind: str
    attrs: dict

    @property
    def display(self):
        return f'{self.name} ({self.area})' if self.area else self.name


def normalize(text):
    return ' '.join(text.casefold().replace('’', "'").replace('-', ' ').split())


def command(text):
    if not isinstance(text, str) or len(text) > 240 or not text.isprintable():
        return None
    if re.search(r'(?:^|\s)[-−] *[0-9]', text):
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
    value = value.removesuffix(' please').rstrip(',')
    if re.fullmatch(r'(?:list|show(?: me)?|discover|find|refresh|scan for) (?:all )?(?:my |the )?(?:home assistant|homeclaw|smart home|home) devices', value):
        return 'read', 'list', ''
    if re.fullmatch(r'(?:what|which) (?:home assistant |smart home )?devices (?:do i have|can you (?:see|control))', value):
        return 'read', 'list', ''
    explicit_home = value.startswith(('home assistant ', 'home assistant, '))
    value = value.removeprefix('home assistant, ').removeprefix('home assistant ')
    if re.search(r'\b(?:except|unless|later|then|after|before|tomorrow|tonight|every|in \d+)\b', value):
        return None
    value = re.sub(r'\b([a-z]) ([a-z]) (?=lights?\b|bulbs?\b|lamps?\b|[0-9]+\b)', r'\1\2 ', value)
    if value.endswith(' on or off') and value.startswith(('is ', 'are ')):
        value = value.removesuffix(' or off')
    if re.search(r"\b(?:never|not(?! responding$)|don't|dont|no|instead|if|when|without|until|or)\b", value):
        return None
    value = re.sub(r'^(?:please |go ahead and |(?:can|could|would) you |i (?:want|need) you to )+', '', value)
    value = re.sub(r' (?:for me|right now|please)$', '', value).rstrip(',')
    value = re.sub(r'^(?:power|shut|cut|flip) ', 'turn ', value)
    value = re.sub(r'^(?:set|make) (.+?) (?:to )?(on|off)$', r'turn \1 \2', value)
    value = re.sub(r'\b([a-z]{1,5})([0-9]{1,3})\b', r'\1 \2', value)
    value = re.sub(r'\b(one|two|three|four|five|six|seven|eight|nine|ten)\b(?= (?:on|off|to|up|down|percent)|$)',
                   lambda m: str('zero one two three four five six seven eight nine ten'.split().index(m[1])), value)
    tens = 'zero ten twenty thirty forty fifty sixty seventy eighty ninety'.split()
    value = re.sub(r'\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?: ([1-9]))? percent$',
                   lambda m: str(tens.index(m[1]) * 10 + int(m[2] or 0)) + '%', value)
    value = value.replace(' %', '%')
    value = re.sub(r'^(turn|dim|set|change|bring|take|lower|raise|drop) (?:up |down )?(.+?) (?:up |down )?to (\d+ ?(?:%|percent))$',
                   r'set \2 to \3', value)
    if re.fullmatch(r'(?!set |make |dim |turn |change |volume )[^,]+ to \d+(?:%| percent)', value):
        value = 'set ' + value
    if re.fullmatch(r'(?!(?:turn|switch|is|are|what|which|show|list|check|why|did|was|were|keep|leave|when|how|who|can|should|do|does|tell|explain) )(?:[a-z]{1,8} [0-9]{1,3}|[a-z0-9 ]+ (?:string|lights?|bulbs?|lamps?|socket|plug|outlet)) (?:on|off)', value):
        value = 'turn ' + value
    special = specialist.parse(value, explicit_home)
    if not special and re.fullmatch(r'(?:set|dim|turn|make|change) (?!volume\b)[a-z0-9 ]+', value.replace('%', ' percent')):
        candidate = specialist.parse(value, True)
        if candidate and candidate[1].startswith(('brightness:', 'color:', 'kelvin:')):
            special = candidate
    if special and (special[0] == 'read' or not re.search(r'\bnot\b', value)):
        return special
    if re.search(r'\bat\b', value) and value != "what's on at home":
        return None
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
    if re.search(r'\b(?:except|unless|later|then|after|before|tomorrow|tonight|every|in \d+|not|or)\b', target):
        return None
    if re.fullmatch(r'(?:the |my )?[a-z0-9 ]+ string lights', target) and not target.startswith('all '):
        target = target.removesuffix(' lights')
    if specialist.numbered_names(target) or specialist.tv_name(target) or re.search(r'\bbulbs?\b', target):
        return op, 'state', target
    if not explicit_home and not _group(target):
        if target in ('everything', 'all', 'it', 'this', 'that', 'them', 'voice', 'bluetooth', 'wifi', 'wi fi'):
            return None
        if not NAME.fullmatch(target) or re.search(r'\b(?:mode|notifications?|microphone|camera|computer|phone|music|volume|alarm)\b', target):
            return None
    return op, 'state', target


def _group(target):
    target = target.removeprefix('my ').removeprefix('all ').removeprefix('the ')
    combined = re.fullmatch(r"(?:everything|lights and outlets|outlets and lights) (?:in )?(?:the )?(.+)", target)
    if combined and NAME.fullmatch(combined[1]):
        return ('room' if target.startswith('everything ') else 'lighting'), combined[1]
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
        if not isinstance(row, list) or len(row) not in (7, 8):
            raise DeviceError('Home Assistant returned incomplete device information.')
        entity, name, state, cls, area, device, group = row[:7]
        attrs = dict(row[7]) if len(row) == 8 and isinstance(row[7], dict) else {}
        if not isinstance(entity, str) or not ID.fullmatch(entity) or group is not False:
            continue
        if entity in seen:
            raise DeviceError('Home Assistant returned duplicate devices. Nothing was changed.')
        seen.add(entity)
        if entity == connection.entity:
            name = connection.label
        pinned_tv = entity == getattr(connection, 'tv_entity', '')
        if entity.startswith('media_player.') and (cls == 'tv' or pinned_tv) and (
                not isinstance(name, str) or not NAME.fullmatch(name)):
            name = entity.split('.', 1)[1].replace('_', ' ').strip().title()
        if not isinstance(name, str) or not NAME.fullmatch(name):
            continue
        if entity.startswith('light.'):
            kind = 'light'
        elif entity.startswith('media_player.'):
            if cls != 'tv' and not (pinned_tv and cls is None):
                continue
            kind = 'tv'
            if state in ('playing', 'paused', 'idle', 'buffering', 'on'):
                attrs['playback'] = state
                state = 'on'
        elif entity == connection.entity or cls == 'outlet' or (
                cls in (None, 'switch') and re.search(r'\b(?:plug|outlet)(?: \d+)?$', name, re.I)):
            kind = 'outlet'
        else:
            continue
        area = area if isinstance(area, str) and NAME.fullmatch(area) else ''
        result.append(Device(entity, name, state if state in ('on','off') else 'unavailable',
                             area, device if isinstance(device, str) else '', kind, attrs))
    return sorted(result, key=lambda d: d.entity)


def series_prefix(target):
    """A short label before a plural light noun can name a numbered series."""
    match = re.fullmatch(r'(?:(?:all )?(?:my |the )?)?([a-z]{2,3}) (?:lights|bulbs|lamps)', target)
    if match and match[1] not in ('all', 'my', 'the', 'in', 'on', 'off', 'and', 'not'):
        return match[1]
    return None


def needs_areas(request):
    _, mode, target = request
    group = _group(target)
    return bool(group and (group[1] or (mode == 'active' and target != 'devices')))


class AreaRequired(DeviceError):
    """A group needs area metadata."""


class NameNotFound(DeviceError):
    """A name may need area metadata to resolve."""


def near_word(a, b):
    """One typo in a substantial word, never a number or short identifier."""
    if {a, b} & {'right', 'upper', 'lower', 'front', 'north', 'south', 'white', 'black'}:
        return False
    if min(len(a), len(b)) < 5 or not (a.isalpha() and b.isalpha()):
        return False
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1:
        return False
    i = next((j for j, pair in enumerate(zip(a, b)) if pair[0] != pair[1]), len(a))
    if i == len(a):
        return True
    if len(a) != len(b):
        return a[i:] == b[i+1:]
    return a[i+1:] == b[i+1:] or a[i:i+2][::-1] + a[i+2:] == b[i:]


def close_label(key, name, kind):
    if kind not in ('outlet', 'light') or specialist.tv_name(key):
        return False
    def tokens(text):
        text = re.sub(r'([a-z])([0-9])', r'\1 \2', text)
        text = re.sub(r'\b(?:master bedroom|master bed)\b', 'masterbed', text)
        return re.sub(r' (?:socket|plug|outlet)$' if kind == 'outlet' else
                      r' (?:light|lamp|bulb)$', '', text).split()
    left, right = tokens(key), tokens(name)
    if not left or len(left) != len(right) or left in (['the'], ['my'], ['all']):
        return False
    if left == right:
        return True
    if len(left) > 1 and sorted(left) == sorted(right) and not any(x.isdigit() for x in left):
        return True
    diff = [(x, y) for x, y in zip(left, right) if x != y]
    return len(diff) == 1 and near_word(*diff[0])


def select(rows, connection, request):
    op, mode, target = request
    available = devices(rows, connection)
    group = _group(target)
    if mode == 'list':
        return available
    prefix = series_prefix(target)
    if prefix:
        series = [d for d in available if d.kind == 'light'
                  and re.fullmatch(prefix + r' [0-9]{1,3}', normalize(d.name))]
        if series:
            if len({normalize(d.name) for d in series}) != len(series) or any(
                    normalize(d.name) == target.removeprefix('all ').removeprefix('my ').removeprefix('the ') for d in available):
                raise DeviceError('Several lights share that label. Please specify the exact devices.')
            return series
    if group:
        kind, area = group
        if area and not any(d.area for d in available):
            raise AreaRequired('I could not read any Home Assistant room assignments. Check areas and template access, or use exact device names.')
        if kind == 'devices' and op != 'read':
            raise DeviceError('Specify lights, outlets or TVs to change a group.')
        matches = [d for d in available if (kind in ('room', 'devices') or d.kind == kind
                       or (kind == 'lighting' and d.kind in ('light', 'outlet')))
                   and (not area or normalize(d.area) == area)]
        if not matches:
            raise DeviceError('No matching devices. Check the area in Home Assistant or say “List home devices”.')
        return matches
    chosen = []
    for part in re.split(r',\s*(?:and )?|\s+and\s+', target):
        key = part.removeprefix('the ').removeprefix('my ')
        matches = []
        for d in available:
            if specialist.tv_name(key) and d.kind != 'tv':
                continue
            name = normalize(d.name)
            aliases = {name, name + ' ' + d.kind}
            if d.kind == 'outlet':
                stem = re.sub(r' (?:socket|plug|outlet)$', '', name)
                aliases.update(stem + ' ' + suffix for suffix in ('plug', 'outlet', 'socket'))
                if stem.endswith(' string'):
                    aliases.add(stem)
                    aliases.add(stem + ' light')
            if d.kind == 'light':
                aliases.update({name + ' lamp', name + ' bulb'})
            if d.kind == 'tv':
                aliases.update({'tv', 'television', 'android tv', 'android television'})
                if d.area:
                    aliases.add(normalize(d.area) + ' tv')
            if d.area:
                aliases.update({normalize(d.area) + ' ' + name, name + ' in ' + normalize(d.area)})
            if key in aliases or close_label(key, name, d.kind):
                matches.append(d)
        if specialist.tv_name(key) and not matches:
            if not any(d.kind == 'tv' for d in available):
                raise DeviceError('Home Assistant responded but no supported TV was listed. '
                                  'Check that Android TV Remote has an enabled media_player entity. '
                                  'For an unclassified TV, set KYREX_HOME_ASSISTANT_TV_ENTITY to its exact ID.')
            raise DeviceError('No matching TV. Say “List my home devices” and use the exact TV name.')
        if not matches:
            raise NameNotFound('No matching device. Check the exact name in “List home devices”.')
        if len(matches) != 1:
            raise DeviceError('Which device did you mean? ' + ' or '.join(d.display for d in matches[:4]) + '? Include the area for duplicate names.')
        if matches[0] not in chosen:
            chosen.append(matches[0])
    return chosen


def binding(selected):
    return hashlib.sha256(json.dumps([(d.entity, d.name, d.device, d.area, d.kind)
                                      for d in selected]).encode()).hexdigest()


def validate_write(selected):
    if not 1 <= len(selected) <= MAX_GROUP:
        raise DeviceError('Choose between 1 and 20 lights, outlets or TVs.')
    if any(d.state == 'unavailable' for d in selected):
        missing = ', '.join(d.display for d in selected if d.state == 'unavailable')
        raise DeviceError('Home Assistant reports unavailable devices — ' + missing + '. Nothing was changed.')


def report(selected, mode):
    if not selected:
        return 'No supported lights, outlets or TVs were found.'
    shown = [d for d in selected if mode != 'active' or d.state != 'off']
    if not shown:
        return 'All matching devices are off.'
    lines = [f'- {d.display} — {specialist.details(d)}' for d in shown[:60]]
    if len(shown) > 60:
        lines.append(f'Plus {len(shown)-60} more. Ask for one area.')
    if mode in ('list', 'diagnose', 'state') and any(d.state == 'unavailable' for d in shown):
        lines.append('Home Assistant responded but did not report a usable state for every device. '
                     'Check power and the device integration. The cause is unknown.')
    return 'Home Assistant\n' + '\n'.join(lines)
