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

    @property
    def revision(self):
        data = json.dumps([self.owner, self.bot_id, self.label, self.entity, self.base, self.proxy,
                           hashlib.sha256(self.token.encode()).hexdigest(), self.read_only])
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
    return Connection(owner, bot_id, label, entity, base.rstrip('/'), proxy.rstrip('/'), token, mode == 'read_only')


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
        raise HomeAssistantError('Home Assistant is in read-only mode. Switch changes are disabled.')
    # The operator's exact owner/Bot/switch configuration supplies the grant.
    # An explicit Bot policy can deny or raise the tier for either operation.
    operations = ('home:read',) if operation == 'read' else ('home:read', 'home:switch')
    for name in operations:
        decision = policy.evaluate(bot['policy'], name, 0)
        if decision['matched_rule'] is not None and decision['effective_tier'] != 0:
            raise HomeAssistantError('This Bot’s policy blocks direct Home Assistant control.')


def setup_summary(owner, bot):
    """Describe local configuration only. Never probe a device or disclose credentials."""
    support = 'Kyrex supports one Home Assistant switch.'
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
        access = 'I can check it and request on or off changes.'
    except HomeAssistantError:
        access = ('Read-only mode allows state checks only.' if connection.read_only
                  else 'The current policy allows state checks only.')
    return (f'Home Assistant is configured for {connection.label}. {access} '
            f'I haven’t checked connectivity. Say “Test Home Assistant” for a read-only check.')


def submit(owner, bot, conversation, text, turn, store):
    label = owner_label(owner)
    operation = requested(text, label)
    if operation is None:
        raise HomeAssistantError('Ask for the configured switch by name and specify on, off, or check its state.')
    task_id = 'home-assistant-' + hashlib.sha256(json.dumps([owner, conversation, turn]).encode()).hexdigest()[:32]
    connection = _connection(owner)
    _authorize(connection, bot, operation)
    payload = json.dumps({'operation': operation, 'revision': connection.revision}, sort_keys=True)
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
    return session.request(method, connection.base + path, json=payload, timeout=(3, 3),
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
        if not isinstance(payload, dict) or set(payload) != {'operation', 'revision'}:
            raise HomeAssistantError('This Home Assistant request is invalid.')
        operation = payload['operation']
        if operation not in ('read', 'on', 'off'):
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
        answer = _execute(connection, operation, before_write)
        if answer is not None and on_result:
            on_result({'status': 'no_changes', 'mode': EXECUTOR, 'final_response': answer})
    except HomeAssistantError as exc:
        if on_result:
            on_result({'status': 'error', 'mode': EXECUTOR, 'errors': [str(exc)]})
    except (ValueError, TypeError):
        if on_result:
            on_result({'status': 'error', 'mode': EXECUTOR, 'errors': ['This Home Assistant request is invalid.']})
    finally:
        store.close()
