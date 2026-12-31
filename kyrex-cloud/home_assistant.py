"""Owner-bound Home Assistant switch control over an operator's private proxy."""

from dataclasses import dataclass, field
import hashlib
from ipaddress import IPv4Address, IPv4Network
import json
import os
import re
import time
from urllib.parse import urlsplit

import requests

import home_devices as hd
import home_announcements as announcements
import home_specialist as specialist
import bots
import policy
from task_store import CloudTaskStore, DuplicateTaskId, STATUS_RUNNING


EXECUTOR = 'home_assistant'
ENV_PREFIX = 'KYREX_HOME_ASSISTANT_'
TAILSCALE_IPS = IPv4Network('100.64.0.0/10')
MAX_STATE_BYTES = 32_768
_ENTITY = re.compile(r'switch\.[a-z0-9_]{1,160}')
_ALIAS = re.compile(r'[A-Za-z0-9][A-Za-z0-9 -]{1,59}')
_PROXY = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.railway\.internal')


class HomeAssistantError(ValueError):
    """An error with a fixed, safe user-facing message."""


class HomeRequestBlocked(HomeAssistantError):
    """User-correctable device selection or capability issue before submission."""


@dataclass(frozen=True)
class Connection:
    owner: str
    bot_id: str
    label: str
    entity: str
    base: str
    proxy: str
    token: str = field(repr=False)
    read_only: bool = False
    discovery: bool = False
    tv_entity: str = ""
    light_rooms: str = ""
    speakers: str = ""

    @property
    def revision(self):
        data = json.dumps([self.owner, self.bot_id, self.label, self.entity, self.base, self.proxy,
                           hashlib.sha256(self.token.encode()).hexdigest(), self.read_only, self.discovery, self.tv_entity] +
                          ([self.light_rooms] if self.light_rooms else []) +
                          ([{"speakers": self.speakers}] if self.speakers else []))
        return hashlib.sha256(data.encode()).hexdigest()


def owner_label(owner):
    if not owner or owner != os.environ.get(ENV_PREFIX + 'OWNER', '').strip():
        return ''
    label = os.environ.get(ENV_PREFIX + 'SWITCH_NAME', '').strip()
    return label if _ALIAS.fullmatch(label) else ''


def _origin(value):
    if not re.fullmatch(r'http://[a-z0-9.-]+(?::[1-9][0-9]{0,4})?/?', value):
        raise ValueError
    parsed = urlsplit(value)
    return parsed.hostname, parsed.port


def _connection(owner):
    label = owner_label(owner)
    if not label:
        raise HomeAssistantError('Home Assistant is not configured for this account.')
    bot_id, entity, base, proxy, token = (
        os.environ.get(ENV_PREFIX + key, '').strip()
        for key in ('BOT', 'ENTITY', 'URL', 'PROXY', 'TOKEN')
    )
    mode = os.environ.get(ENV_PREFIX + 'MODE', 'control').strip().lower()
    if mode not in ('read_only', 'control'):
        raise HomeAssistantError('Set Home Assistant mode to read_only or control in Railway.')
    try:
        host, port = _origin(base)
        proxy_host, proxy_port = _origin(proxy)
        if (IPv4Address(host) not in TAILSCALE_IPS or port not in (None, 80, 8123)
                or not _PROXY.fullmatch(proxy_host) or not proxy_port
                or not bot_id or not _ENTITY.fullmatch(entity)
                or not re.fullmatch(r'[A-Za-z0-9._~-]{16,2048}', token)):
            raise ValueError
    except ValueError:
        raise HomeAssistantError('Check the private Home Assistant connection settings in Railway.') from None
    tv = os.environ.get(ENV_PREFIX + 'TV_ENTITY', '').strip()
    if tv and not re.fullmatch(r'media_player\.[a-z0-9_]{1,160}', tv):
        raise HomeAssistantError('Check the Home Assistant TV entity ID in Railway.')
    return Connection(owner, bot_id, label, entity, base.rstrip('/'), proxy.rstrip('/'), token, mode == 'read_only',
                      os.environ.get(ENV_PREFIX + 'DISCOVERY') == '1', tv,
                      os.environ.get(ENV_PREFIX + 'LIGHT_ROOMS', '').strip(),
                      os.environ.get(ENV_PREFIX + 'SPEAKERS', '').strip())


def requested(text, label):
    """Accept one explicit command referring to the configured switch by name."""
    if not label or not isinstance(text, str) or len(text) > 240 or '\n' in text or '\r' in text:
        return None
    text = ' '.join(text.split()).rstrip('.!?').casefold()
    text = re.sub(r'^(?:(?:hey )?kyrex[, ]+)?(?:(?:can|could|would) you )?(?:please )?', '', text)
    if re.fullmatch(r'test (?:my |our |the )?(?:home assistant|homeclaw)(?: connection)?', text):
        return 'read'
    name = r'(?:the )?' + re.escape(' '.join(label.casefold().split()))
    for state in ('on', 'off'):
        if re.fullmatch(rf'(?:turn|switch) (?:{state} {name}|{name} {state})(?: please)?', text):
            return state
    if re.fullmatch(rf'(?:is {name} (?:on|off|on or off)|(?:check|tell me) (?:if|whether) {name} is (?:on|off|on or off))', text):
        return 'read'
    return None


def _authorize(connection, bot, operation):
    from serve import coordinator_granted

    if ((bot.get('owner'), bot.get('id')) != (connection.owner, connection.bot_id)
            or not bots.is_running(bot) or not coordinator_granted(bot)):
        raise HomeAssistantError('Use the running Overwatcher connected to this Home Assistant switch.')
    if connection.read_only and operation != 'read':
        raise HomeAssistantError('Home Assistant is in read-only mode. Device changes are disabled.')
    # Discovery extends the same explicit owner/Bot grant.
    # An explicit Bot policy can deny or raise the tier for either operation.
    operations = ('home:read',) if operation == 'read' else ('home:read', 'home:switch')
    if operation == 'automation':
        operations += ('home:automation',)
    if operation == 'announce':
        operations += ('home:announce',)
    for name in operations:
        decision = policy.evaluate(bot['policy'], name, 0)
        if decision['matched_rule'] is not None and decision['effective_tier'] != 0:
            raise HomeAssistantError('This Bot’s policy blocks direct Home Assistant control.')


def setup_summary(owner, bot):
    """Describe local configuration only. Never probe a device or disclose credentials."""
    support = 'Kyrex supports Home Assistant lights and outlets.'
    if not owner or not bot or bot.get('owner') != owner:
        return support + ' Open your own Kyrex conversation to check setup.'
    if owner != os.environ.get(ENV_PREFIX + 'OWNER', '').strip():
        return support + ' It isn’t configured for this account.'
    bound_bot = os.environ.get(ENV_PREFIX + 'BOT', '').strip()
    if bound_bot and bot.get('id') != bound_bot:
        return support + ' Open the Kyrex conversation linked to Home Assistant.'
    fields = {'BOT': 'Kyrex bot ID', 'TOKEN': 'Home Assistant access token',
              'ENTITY': 'switch entity', 'SWITCH_NAME': 'switch name',
              'URL': 'server address', 'PROXY': 'private proxy'}
    missing = [label for key, label in fields.items() if not os.environ.get(ENV_PREFIX + key, '').strip()]
    if missing:
        names = ', '.join(missing[:-1]) + ' and ' + missing[-1] if len(missing) > 1 else missing[0]
        return (support + ' Setup is incomplete. The server needs the ' + names
                + '. Configure these privately in Railway. Start in read-only mode. '
                'Verify the new server’s Tailscale address and switch in Home Assistant. '
                'Keep the token out of Chat.')
    try:
        connection = _connection(owner)
        _authorize(connection, bot, 'read')
    except HomeAssistantError as exc:
        return support + ' ' + str(exc)
    try:
        _authorize(connection, bot, 'on')
        access = 'I can read states and request supported changes.'
    except HomeAssistantError:
        access = ('Read-only mode allows state checks only.' if connection.read_only
                  else 'The current policy allows state checks only.')
    if connection.discovery:
        return f'Home Assistant discovery covers lights, outlets and TVs. {access} Device support varies. I haven’t checked connectivity. Say “List home devices” to check live states.'
    return (f'Home Assistant is configured for {connection.label}. {access} '
            f'I haven’t checked connectivity. Say “Test Home Assistant” for a read-only check.')


def discovery_request(owner, text):
    label = owner_label(owner)
    if (not label or os.environ.get(ENV_PREFIX + 'DISCOVERY') != '1'
            or requested(text, label) is not None):
        return None
    return hd.command(text)


def _read_json(response):
    data = bytearray()
    deadline = time.monotonic() + 6
    for chunk in response.iter_content(chunk_size=16384):
        if len(data) + len(chunk) > 4194304 or time.monotonic() > deadline:
            raise HomeAssistantError('Home Assistant inventory exceeded its read limit.')
        data.extend(chunk)
    return json.loads(data)


def _inventory(session, connection, include_areas=True):
    try:
        status = None
        if include_areas:
            with _call(session, connection, 'POST', '/api/template', {'template': hd.INVENTORY}) as response:
                status = response.status_code
                if status == 200:
                    try:
                        rows = _read_json(response)
                        if isinstance(rows, list) and all(isinstance(row, list) and len(row) in (7, 8) for row in rows):
                            return rows
                    except (ValueError, RecursionError):
                        pass  # A proxy can return HTML even with HTTP 200.
                elif status in (401, 407, 429):
                    raise HomeAssistantError(f'Home Assistant inventory request rejected (HTTP {status}).')
        # Some installations disable template access. Never infer areas.
        with _call(session, connection, 'GET', '/api/states') as response:
            if response.status_code != 200:
                if status is None:
                    raise HomeAssistantError(
                        f'Home Assistant states request failed (HTTP {response.status_code}). '
                        'Run Test Home Assistant to check the connection.')
                raise HomeAssistantError(
                    f'Home Assistant inventory failed (template HTTP {status}, states HTTP {response.status_code}). '
                    'Check the private proxy and Home Assistant read permissions.')
            states = _read_json(response)
        if not isinstance(states, list):
            raise ValueError
        rows = []
        for state in states:
            entity = state['entity_id']
            if not hd.ID.fullmatch(entity):
                continue
            attrs = state['attributes']
            rows.append([entity, attrs.get('friendly_name'), state['state'],
                         attrs.get('device_class'), None, None, 'entity_id' in attrs, attrs])
        return rows
    except HomeAssistantError:
        raise
    except requests.Timeout:
        raise HomeAssistantError('Home Assistant inventory timed out. Check the Tailscale connection.') from None
    except requests.RequestException:
        raise HomeAssistantError('Home Assistant inventory connection failed or was interrupted. Check the private proxy.') from None
    except (KeyError, TypeError, AttributeError, ValueError, RecursionError):
        raise HomeAssistantError('Home Assistant returned an invalid inventory response. Check the server address.') from None


def _mapped_lights(session, connection, request):
    """Only explicitly mapped plural light requests use states-only routing."""
    raw = getattr(connection, 'light_rooms', '')
    group = hd._group(request[2])
    if not raw or not group or group[0] != 'light' or not group[1]:
        return None
    try:
        rooms = json.loads(raw)
        if not isinstance(rooms, dict):
            raise ValueError
        ids = rooms.get(group[1])
        if group[1] not in rooms:
            return None
        if (not isinstance(ids, list) or not 1 <= len(ids) <= hd.MAX_GROUP
                or not all(isinstance(k, str) and k.startswith('light.') and hd.ID.fullmatch(k) for k in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError
    except ValueError:
        raise HomeAssistantError('Check KYREX_HOME_ASSISTANT_LIGHT_ROOMS. Use unique light IDs.') from None
    devices = hd.devices(_inventory(session, connection, False), connection)
    indexed = {d.entity: d for d in devices}
    if not all(k in indexed for k in ids):
        raise hd.DeviceError('A configured room light is missing or unsupported. Check the room mapping.')
    return [indexed[k] for k in ids]


def _targets(session, connection, request):
    mapped = _mapped_lights(session, connection, request)
    if mapped is not None:
        if request[0] != 'read':
            hd.validate_write(mapped)
            specialist.plan(request, mapped)
        return mapped
    series = hd.series_prefix(request[2])
    rows = _inventory(session, connection, hd.needs_areas(request) and not series)
    try:
        selected = hd.select(rows, connection, request)
    except hd.AreaRequired:
        if not series:
            raise
        selected = hd.select(_inventory(session, connection, True), connection, request)
    except hd.NameNotFound:
        # Only consult areas when a supplied label could be area-qualified.
        # Never retry an ambiguous match or a failed authenticated request.
        if hd.needs_areas(request) or specialist.numbered_names(request[2]):
            raise
        selected = hd.select(_inventory(session, connection, True), connection, request)
    if request[0] != 'read':
        hd.validate_write(selected)
        specialist.plan(request, selected)
    return selected


def prepare(owner, bot, text):
    """Bind names and room membership before queuing a multi-device write."""
    request = discovery_request(owner, text)
    if not request or request[0] == 'read':
        return None
    connection = _connection(owner)
    _authorize(connection, bot, request[0])
    try:
        with requests.Session() as session:
            session.trust_env = False
            return connection.revision, hd.binding(_targets(session, connection, request))
    except hd.DeviceError as exc:
        raise HomeRequestBlocked(str(exc)) from None


def _execute_devices(connection, request, binding, before_write):
    operation, mode, _ = request
    with requests.Session() as session:
        session.trust_env = False
        try:
            selected = _targets(session, connection, request)
        except hd.DeviceError as exc:
            if operation == 'read':
                return str(exc)
            raise
        if operation == 'read':
            return hd.report(selected, mode)
        if hd.binding(selected) != binding:
            raise HomeAssistantError('The selected Home Assistant devices changed. Review them and try again.')
        service, parameters = specialist.plan(request, selected)
        pending = [d for d in selected if d.state != operation]
        if not pending:
            return 'Already ' + operation + ' — ' + ', '.join(d.display for d in selected)
        if connection.read_only or not connection.discovery:
            raise HomeAssistantError('Home Assistant device control is disabled.')
        payload = {'entity_id': [d.entity for d in pending], **parameters}
        if not before_write():
            return None
        # One call, even after a timeout. Only read back during reconciliation.
        accepted = False
        try:
            with _call(session, connection, 'POST', '/api/services/' + service, payload) as response:
                if 400 <= response.status_code < 500:
                    raise HomeAssistantError(f'Home Assistant rejected the command (HTTP {response.status_code}).')
                accepted = 200 <= response.status_code < 300
        except requests.RequestException:
            pass
        confirmed = set()
        sent_only = None
        delays = (0, .25, .75)
        if accepted and all(d.kind in ('light', 'outlet') for d in selected):
            delays += (1.5, 2.5, 5)
        deadline = time.monotonic() + 10
        for delay in delays:
            if delay:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(delay, remaining))
            try:
                areas = any(d.area or d.device for d in selected) or (
                    hd.needs_areas(request) and not hd.series_prefix(request[2]))
                fresh = _mapped_lights(session, connection, request)
                if fresh is None:
                    fresh = hd.devices(_inventory(session, connection, areas), connection)
            except (HomeAssistantError, hd.DeviceError):
                sent_only = None
                break
            sent_only = None
            current = {d.entity: d for d in fresh}
            confirmed = set()
            for d in selected:
                now = current.get(d.entity)
                if not now or hd.binding([d]) != hd.binding([now]):
                    continue
                if accepted and operation == 'adjust' and len(selected) == 1 and now.state == 'on':
                    # Android TV Remote can report power without playback or mute status.
                    # Only acknowledge delivery when fresh state lacks this feedback.
                    if mode in ('pause', 'play', 'resume', 'stop') and now.attrs.get('playback') == 'on':
                        sent_only = f'Sent {mode} to {d.name}. The TV didn’t report playback status.'
                    elif mode in ('mute', 'unmute') and now.attrs.get('is_volume_muted') is None:
                        sent_only = f'Sent {mode} to {d.name}. The TV didn’t report mute status.'
                if (specialist.matches(request, d, now) if operation == 'adjust' else now.state == operation):
                    confirmed.add(d.entity)
            if len(confirmed) == len(selected):
                break
        yes = [d.display for d in selected if d.entity in confirmed]
        unknown = [d.display for d in selected if d.entity not in confirmed]
        description = specialist.describe(mode) if operation == 'adjust' else operation
        if unknown:
            if sent_only:
                return sent_only
            detail = ('Confirmed ' + description + ' — ' + ', '.join(yes) + '. ') if yes else ''
            if accepted and (operation == 'adjust' or all(d.kind in ('light', 'outlet') for d in selected)):
                return detail + 'Home Assistant accepted ' + description + ' but could not verify it on ' + ', '.join(unknown) + '.'
            raise HomeAssistantError(detail + 'Could not verify ' + description + ' — ' +
                                     ', '.join(unknown) + '. Check their states before retrying.')
        return 'Home Assistant confirms ' + description + ' — ' + ', '.join(yes) + '.'


RULE_PATH = '/api/services/kyrex_rules/manage?return_response'


def announcement_request(owner, text):
    return bool(owner_label(owner) and os.environ.get(ENV_PREFIX + 'SPEAKERS', '').strip()
                and announcements.intent(text))


def rule_request(owner, text):
    if (os.environ.get(ENV_PREFIX + 'AUTOMATIONS') != '1' or not owner_label(owner)
            or not isinstance(text, str) or len(text) > 300):
        return None
    command = text.lower().strip().rstrip('.')
    if re.fullmatch(r'(?:audit home automations|publish camera dashboard|undo camera dashboard'
                    r'|repair home automation [0-9a-f]{8} using (?:light|switch)\.[a-z0-9_]+)', command):
        return command
    if re.fullmatch(r'why did (?:light|switch)\.[a-z0-9_]{1,120} change[?]?', command):
        return command.rstrip('?')
    if re.fullmatch(r'(?:discover my home(?: [1-9][0-9]{0,2})?|review my home|suggest home automations'
                    r'|delete home automation [a-f0-9]{8}|edit home automation [a-f0-9]{8} to [a-z0-9_. :\-]+'
                    r'|build camera dashboard|explain home automation [a-f0-9]{8})', command):
        return command
    if re.fullmatch(r'(?:check|diagnose|troubleshoot) (?:my )?home automations[?]?', command):
        return 'check home automations'
    if re.fullmatch(r'make (?:the|that) timer [1-9][0-9]{0,2} minutes?', command):
        return command
    draft = re.fullmatch(r'(?:kyrex,? )?(?:(?:can|could) you |please )?'
                         r'(?:(?:create|set up|add) (?:an? )?(?:home )?(?:automation|rule) (?:to )?'
                         r'|automatically |(?=whenever ))([a-z0-9_. :,\-]+)[?]?', command)
    if draft:
        body = draft[1].replace(',', '').replace('whenever ', 'when ', 1)
        prefix = re.fullmatch(r'when (.+?) (turn .+)', body)
        if prefix:
            body = prefix[2] + ' when ' + prefix[1]
        body = re.sub(r'^turn (?!on |off )(?:the )?(.+?) (on|off) (?=when |at |for )', r'turn \2 \1 ', body)
        normalized = 'create home automation ' + body
        return normalized if len(normalized) <= 300 else None
    if re.fullmatch(r'(?:create home automation [a-z0-9_. :\-]+|(?:check|list|repair) home automations'
                    r'|undo last automation|approve automation [0-9a-f]{12})', command):
        return command


def _manage_rules(connection, command, conversation):
    scope = hashlib.sha256(json.dumps([connection.owner, connection.bot_id, conversation,
                                       connection.revision]).encode()).hexdigest()
    try:
        with requests.Session() as session:
            session.trust_env = False
            with _call(session, connection, 'POST', RULE_PATH,
                       {'scope': scope, 'command': command}) as response:
                if response.status_code == 200:
                    answer = _read_json(response)['service_response']['answer']
                    if isinstance(answer, str) and 0 < len(answer) <= 16384:
                        return answer
    except (requests.RequestException, KeyError, TypeError, ValueError):
        pass
    raise HomeAssistantError('Automation status unknown. Check Home Assistant before retrying.')


def submit(owner, bot, conversation, text, turn, store, prepared=None):
    label = owner_label(owner)
    speaking = announcement_request(owner, text)
    command = text if speaking else rule_request(owner, text)
    operation = 'announce' if speaking else 'automation' if command else requested(text, label)
    request = None if command else discovery_request(owner, text)
    if request:
        operation = request[0]
    if operation is None:
        raise HomeAssistantError('Ask for the configured switch by name and specify on, off, or check its state.')
    task_id = 'home-assistant-' + hashlib.sha256(json.dumps([owner, conversation, turn]).encode()).hexdigest()[:32]
    connection = _connection(owner)
    _authorize(connection, bot, operation)
    data = {'operation': operation, 'revision': connection.revision}
    if command:
        data.update(command=command, binding=None)
    elif request:
        if operation != 'read' and (not prepared or prepared[0] != connection.revision):
            raise HomeAssistantError('Review the current Home Assistant devices before requesting a change.')
        data.update(command=text, binding=prepared[1] if prepared else None)
    payload = json.dumps(data, sort_keys=True)
    try:
        return store.submit(bot['id'], payload, executor_prefix=EXECUTOR, bot_id=bot['id'],
                            chat_id=owner, conversation_id=conversation, task_id=task_id,
                            resolve_bot=False)
    except DuplicateTaskId:
        task = store.get(task_id) or {}
        if (task.get('chat_id'), task.get('bot_id'), task.get('conversation_id'),
                task.get('executor_prefix'), task.get('task_text')) == (
                owner, bot['id'], conversation, EXECUTOR, payload):
            return task_id
        raise HomeAssistantError('This request no longer matches the configured switch. Send a new request.') from None


def _call(session, connection, method, path, payload=None):
    # The proxy can accept immediately while Tailscale establishes a route.
    # Allow a cold route for discovery only. Never retry a service call.
    inventory = (method, path) in (('GET', '/api/states'), ('POST', '/api/template'))
    return session.request(method, connection.base + path, json=payload, timeout=(3, 20 if path == RULE_PATH else 12 if inventory else 3),
                           allow_redirects=False, stream=True,
                           proxies={'http': connection.proxy},
                           headers={'Authorization': f'Bearer {connection.token}',
                                    'Accept': 'application/json'})


def _state(session, connection):
    try:
        with _call(session, connection, 'GET', '/api/states/' + connection.entity) as response:
            if response.status_code in (401, 403):
                raise HomeAssistantError('Home Assistant rejected the connection credential. Check its token and permissions.')
            if response.status_code == 404:
                raise HomeAssistantError('Home Assistant could not find the configured switch. Check its entity ID.')
            if response.status_code != 200:
                raise HomeAssistantError('Unexpected server response. Check the private proxy and Home Assistant address.')
            body = bytearray()
            deadline = time.monotonic() + 3
            for chunk in response.iter_content(chunk_size=4096):
                if len(body) + len(chunk) > MAX_STATE_BYTES or time.monotonic() > deadline:
                    return None
                body.extend(chunk)
        value = json.loads(body)
    except HomeAssistantError:
        raise
    except requests.Timeout:
        raise HomeAssistantError('Home Assistant timed out. Check gateway power and the Tailscale route.') from None
    except requests.RequestException:
        raise HomeAssistantError('Could not reach Home Assistant. Check the private proxy, Tailscale and server port.') from None
    except (ValueError, RecursionError):
        return None
    if isinstance(value, dict) and value.get('entity_id') == connection.entity:
        state = value.get('state')
        if state in ('unknown', 'unavailable'):
            raise HomeAssistantError('Home Assistant responded, but the switch has no current state. Check it in the dashboard.')
        return state if state in ('on', 'off') else None
    return None


def _execute(connection, operation, before_write):
    with requests.Session() as session:
        session.trust_env = False
        state = _state(session, connection)
        label = connection.label
        if state is None:
            raise HomeAssistantError(f'Home Assistant could not report whether {label} is on or off.')
        if operation == 'read':
            return f'Home Assistant reports {label} is {state}.'
        if state == operation:
            return f'{label} is already {state}.'
        if not before_write():
            return None
        try:
            with _call(session, connection, 'POST', '/api/services/switch/turn_' + operation,
                       {'entity_id': connection.entity}):
                pass
        except requests.RequestException:
            # A timeout could mean the action was applied. Only read after it.
            pass
        for delay in (0, 0.25, 0.75):
            if delay:
                time.sleep(delay)
            try:
                observed = _state(session, connection)
            except HomeAssistantError:
                break
            if observed == operation:
                return f'Home Assistant confirms {label} is now {operation}.'
        raise HomeAssistantError(f'Home Assistant could not verify that {label} switched {operation}. Check its state before trying again.')


def run_task(ctx, owner, task_text, task_id, conversation, on_result):
    store = CloudTaskStore()
    try:
        task = store.get(task_id) or {}
        if (not conversation or owner != ctx.bot_owner or task.get('parent_delegation_id')
                or (task.get('status'), task.get('chat_id'), task.get('bot_id'), task.get('conversation_id'),
                    task.get('executor_prefix'), task.get('task_text')) != (
                    STATUS_RUNNING, owner, ctx.bot_id, conversation, EXECUTOR, task_text)):
            raise HomeAssistantError('This Home Assistant task is no longer authorized.')
        payload = json.loads(task_text)
        if not isinstance(payload, dict) or set(payload) not in (
                {'operation', 'revision'}, {'operation', 'revision', 'command', 'binding'}):
            raise HomeAssistantError('This Home Assistant request is invalid.')
        operation = payload['operation']
        if operation not in ('read', 'on', 'off') and not (operation in ('adjust', 'automation', 'announce') and 'command' in payload):
            raise HomeAssistantError('This Home Assistant request is invalid.')

        def live_connection():
            live = _connection(owner)
            if live.revision != payload['revision']:
                raise HomeAssistantError('The Home Assistant connection changed. Send a new request.')
            _authorize(live, bots.load_bots().get(ctx.bot_id) or {}, operation)
            return live

        def before_write():
            live_connection()
            return store.status(task_id) == STATUS_RUNNING and not store.is_cancel_requested(task_id)

        connection = live_connection()
        if store.is_cancel_requested(task_id):
            return
        if operation == 'announce':
            if payload['binding'] is not None or not announcement_request(owner, payload['command']):
                raise HomeAssistantError('Invalid announcement.')
            answer = announcements.announce(connection, payload['command'], before_write)
        elif operation == 'automation':
            command = rule_request(owner, payload['command'])
            if not command or command != payload['command'] or payload['binding'] is not None:
                raise HomeAssistantError('Invalid automation request.')
            if not before_write():
                return
            answer = _manage_rules(connection, command, conversation)
        elif 'command' in payload:
            request = discovery_request(owner, payload['command'])
            if not request or request[0] != operation or not connection.discovery:
                raise HomeAssistantError('Invalid Home Assistant device request.')
            answer = _execute_devices(connection, request, payload['binding'], before_write)
        else:
            answer = _execute(connection, operation, before_write)
        if answer is not None and on_result:
            on_result({'status': 'no_changes', 'mode': EXECUTOR, 'final_response': answer})
    except (HomeAssistantError, hd.DeviceError, announcements.AnnouncementError) as exc:
        if on_result:
            on_result({'status': 'error', 'mode': EXECUTOR, 'errors': [str(exc)]})
    except (ValueError, TypeError):
        if on_result:
            on_result({'status': 'error', 'mode': EXECUTOR, 'errors': ['This Home Assistant request is invalid.']})
    finally:
        store.close()
