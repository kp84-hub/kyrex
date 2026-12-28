"""Home Assistant specialist. Parse explicit actions and build fixed service calls."""
import re

TV = r'(?:tv|television)'
APPS = {
    'youtube': 'com.google.android.youtube.tv', 'netflix': 'com.netflix.ninja',
    'prime video': 'com.amazon.amazonvideo.livingroom', 'disney+': 'com.disney.disneyplus',
    'plex': 'com.plexapp.android', 'kodi': 'org.xbmc.kodi', 'twitch': 'tv.twitch.android.app',
}
COLORS = {
    'red': (255, 0, 0), 'green': (0, 255, 0), 'blue': (0, 0, 255),
    'orange': (255, 165, 0), 'purple': (128, 0, 255), 'pink': (255, 105, 180),
    'yellow': (255, 255, 0), 'cyan': (0, 255, 255), 'white': (255, 255, 255),
}
WHITES = {'warm white': 2700, 'soft white': 3000, 'neutral white': 4000,
          'cool white': 5000, 'daylight': 6500}
# Home Assistant MediaPlayerEntityFeature flags.
MEDIA = {
    'pause': ('media_pause', 1), 'resume': ('media_play', 16384),
    'play': ('media_play', 16384), 'stop': ('media_stop', 4096),
    'volume': ('volume_set', 4), 'mute': ('volume_mute', 8),
    'unmute': ('volume_mute', 8), 'up': ('volume_up', 1024),
    'down': ('volume_down', 1024), 'app': ('play_media', 512),
    'on': ('turn_on', 128), 'off': ('turn_off', 256),
}


class DeviceError(ValueError):
    """A safe explanation for the requesting owner."""


def tv_name(value):
    return bool(re.search(r'\b' + TV + r'\b', value))


def numbered_names(target):
    """Recognize explicit numbered device labels without guessing room membership."""
    return all(re.fullmatch(r'(?:the |my )?[a-z]{1,8} [0-9]{1,3}', part)
               for part in re.split(r',\s*(?:and )?|\s+and\s+', target))


def parse(value, explicit_home=False):
    """Match the entire utterance. No untrusted service, URL or package input."""
    if re.fullmatch(r"(?:what's|what is|whats) (?:still )?on (?:in (?:the |my )?house|at home)", value):
        return 'read', 'active', 'devices'
    m = re.fullmatch(r"(?:what's|what is|whats) (?:still )?on (?:in (?:the )?)?(.+)", value)
    if m and not tv_name(m[1]) and (m[1] in ('downstairs', 'upstairs') or
                                   re.fullmatch(r'[a-z ]+ (?:room|bedroom|kitchen|office|garage)', m[1])
                                   or m[1] in ('bedroom', 'kitchen', 'office', 'garage')):
        return 'read', 'active', 'everything ' + m[1]
    if value in ('home status', 'home assistant diagnostics', 'which devices are unavailable',
                 'what devices are offline', 'check my home devices'):
        return 'read', 'diagnose', 'devices'
    m = re.fullmatch(r"(?:why (?:is|are)|check|(?:what's|what is) the status of) (.+?)(?: (?:offline|unavailable|not responding))?", value)
    if m and re.search(r"\b(?:tv|television|bulbs?|lights?|lamps?|outlets?|plugs?)\b", m[1]):
        if not value.startswith('why ') or value.endswith((' offline', ' unavailable', ' not responding')):
            return 'read', 'diagnose', m[1]
    m = re.fullmatch(r'(?:turn|switch) everything (on|off) (?:in )?(?:the )?(.+)', value)
    if m:
        return m[1], 'state', 'everything ' + m[2]
    m = re.fullmatch(r"(?:what's|what is|check) (?:the )?(.+?) (?:volume|status)", value)
    if m and tv_name(m[1]):
        return 'read', 'state', m[1]
    m = re.fullmatch(r'(mute|unmute|pause|play|resume|stop) (.+)', value)
    if m and tv_name(m[2]):
        return 'adjust', m[1], m[2]
    m = re.fullmatch(r'(?:open|launch|start) (.+?) on (.+)', value)
    if m and tv_name(m[2]):
        return 'adjust', 'app:' + m[1], m[2]
    m = re.fullmatch(r'(?:turn )?(?:the )?volume (up|down) on (.+)', value)
    if m and tv_name(m[2]):
        return 'adjust', m[1], m[2]
    m = re.fullmatch(r'(?:turn )?(?:the )?(.+?) volume (up|down)', value)
    if m and tv_name(m[1]):
        return 'adjust', m[2], m[1]
    m = re.fullmatch(r'(?:turn )?(up|down) (?:the )?volume on (.+)', value)
    if m and tv_name(m[2]):
        return 'adjust', m[1], m[2]
    m = re.fullmatch(r'(?:set|turn) (?:the )?(?:volume on (.+?)|(.+?) volume) to (\d{1,3})(?:%| percent)?', value)
    if m and tv_name(m[1] or m[2]):
        return 'adjust', 'volume:' + m[3], m[1] or m[2]
    m = re.fullmatch(r'(?:set|dim|change|turn|make) (.+?) (?:to )?(\d{1,5}(?:%| percent| ?k| kelvin)|[a-z]+(?: white)?)', value)
    if m and (explicit_home or re.search(r'\b(?:lights?|lamps?|bulbs?)\b', m[1])
              or numbered_names(m[1].removesuffix(' brightness').removesuffix(' color temperature'))):
        target, setting = m[1].removesuffix(' brightness').removesuffix(' color temperature'), m[2]
        if setting in ('on', 'off'):
            return None
        if setting in COLORS:
            return 'adjust', 'color:' + setting, target
        if setting in WHITES:
            return 'adjust', 'kelvin:' + str(WHITES[setting]), target
        number = re.match(r'\d+', setting)
        if number:
            kind = 'brightness' if setting.endswith(('%', 'percent')) else 'kelvin'
            return 'adjust', kind + ':' + number[0], target
    return None


def number(value):
    return type(value) in (float, int) and -100000 <= value <= 100000


def plan(request, selected):
    """Validate every target before submitting a single service request."""
    operation, mode, _ = request
    kind, _, value = mode.partition(':')
    if operation in ('on', 'off'):
        for d in selected:
            if d.kind == 'tv' and d.state != operation:
                check_feature(d, operation)
        return 'homeassistant/turn_' + operation, {}
    if kind in MEDIA:
        if len(selected) != 1 or selected[0].kind != 'tv':
            raise DeviceError('Choose one TV by name.')
        d = selected[0]
        if d.state == 'off':
            raise DeviceError(f'{d.display} is off. Turn it on first.')
        check_feature(d, kind)
        data = {}
        if kind == 'volume':
            if int(value) > 100:
                raise DeviceError('Choose a TV volume between 0 and 100%.')
            data['volume_level'] = int(value) / 100
        elif kind in ('mute', 'unmute'):
            data['is_volume_muted'] = kind == 'mute'
        elif kind == 'app':
            if value not in APPS:
                raise DeviceError('Supported TV apps include YouTube, Netflix, Prime Video, Disney+, Plex, Kodi and Twitch.')
            data = {'media_content_type': 'app', 'media_content_id': APPS[value]}
        return 'media_player/' + MEDIA[kind][0], data

    if kind not in ('brightness', 'color', 'kelvin'):
        raise DeviceError('Choose a supported light setting.')
    for d in selected:
        if d.kind != 'light':
            raise DeviceError('Choose only lights for brightness or color changes.')
        modes = d.attrs.get('supported_color_modes')
        if not isinstance(modes, list):
            modes = []
        if kind == 'brightness':
            if not 1 <= int(value) <= 100:
                raise DeviceError('Choose brightness from 1 to 100%, or say turn off.')
            if not any(m in modes for m in ('brightness','color_temp','hs','rgb','rgbw','rgbww','xy','white')):
                raise DeviceError(f'{d.display} does not report dimming support.')
            data = {'brightness_pct': int(value)}
        elif kind == 'kelvin':
            lo, hi = d.attrs.get('min_color_temp_kelvin'), d.attrs.get('max_color_temp_kelvin')
            if 'color_temp' not in modes or not number(lo) or not number(hi):
                raise DeviceError(f'{d.display} does not report an adjustable white temperature range.')
            if not lo <= int(value) <= hi:
                raise DeviceError(f'{d.display} supports {lo}–{hi} K.')
            data = {'color_temp_kelvin': int(value)}
        else:
            if not any(m in modes for m in ('hs','rgb','rgbw','rgbww','xy')):
                raise DeviceError(f'{d.display} does not report color support.')
            data = {'rgb_color': list(COLORS[value])}
    return 'light/turn_on', data


def check_feature(device, action):
    flags = device.attrs.get('supported_features')
    if type(flags) is not int or flags < 0 or not flags & MEDIA[action][1]:
        raise DeviceError(f'{device.display} does not advertise support for that TV command.')


def matches(request, before, after):
    """Never treat a transport acknowledgement as verified device state."""
    if after.state != 'on':
        return False
    kind, _, value = request[1].partition(':')
    attrs = after.attrs
    if kind == 'color':
        rgb = attrs.get('rgb_color')
        return (isinstance(rgb, list) and len(rgb) == 3 and
                all(number(x) and abs(x-y) <= 8 for x, y in zip(rgb, COLORS[value])))
    if kind in ('mute', 'unmute'):
        return attrs.get('is_volume_muted') is (kind == 'mute')
    if kind == 'app':
        return attrs.get('app_id') == APPS[value]
    if kind in ('play', 'resume', 'pause', 'stop'):
        return attrs.get('playback') == {'pause':'paused', 'stop':'idle'}.get(kind, 'playing')
    if kind in ('up', 'down', 'volume'):
        current = attrs.get('volume_level')
        if not number(current):
            return False
        if kind == 'volume':
            return abs(current*100 - int(value)) < 0.51
        old = before.attrs.get('volume_level')
        return number(old) and (current > old if kind == 'up' else current < old)
    if kind == 'brightness':
        current = attrs.get('brightness')
        return number(current) and abs(current - int(value)*2.55) <= 1
    current = attrs.get('color_temp_kelvin')
    return kind == 'kelvin' and number(current) and abs(current - int(value)) <= 25


def details(device):
    if device.state != 'on':
        return device.state
    a = device.attrs
    parts = ['on']
    if device.kind == 'tv':
        if a.get('playback') in ('playing', 'paused', 'idle', 'buffering'):
            parts.append(a['playback'])
        if number(a.get('volume_level')):
            parts.append(f"volume {a['volume_level']:.0%}")
        if a.get('is_volume_muted') is True:
            parts.append('muted')
        for name, package in APPS.items():
            if a.get('app_id') == package:
                parts.append(name)
    if device.kind == 'light':
        if number(a.get('brightness')):
            parts.append(f"{a['brightness']/255:.0%} brightness")
        if number(a.get('color_temp_kelvin')):
            parts.append(f"{a['color_temp_kelvin']} K")
    return ', '.join(parts)


def describe(mode):
    kind, _, value = mode.partition(':')
    if kind in ('brightness', 'volume'):
        return f'{kind} {value}%'
    if kind == 'kelvin':
        return value + ' K'
    if kind == 'app':
        return 'launch ' + value
    if kind == 'color':
        return value
    return 'volume ' + kind if kind in ('up', 'down') else kind
