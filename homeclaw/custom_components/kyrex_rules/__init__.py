"""Local, restricted automation authoring for one Kyrex account."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import tempfile
import time

import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .rules import ENTITY, SOURCE, digest, propose, validate

DOMAIN = 'kyrex_rules'
CONFIG_SCHEMA = vol.Schema({vol.Required(DOMAIN): {
    vol.Required('user_id'): cv.string,
    vol.Optional('sources', default=list): [vol.Match(SOURCE.pattern + '$')],
    vol.Required('entities'): [vol.Match(ENTITY.pattern + '$')],
}}, extra=vol.ALLOW_EXTRA)


def save(path, rows):
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as f:
        json.dump(rows, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def read(path, allowed):
    return validate(json.loads(path.read_text()), allowed)


def replace(path, backup, expected, rows, allowed):
    old = read(path, allowed)
    if old != expected:
        raise ValueError
    if backup:
        save(backup, old)
    save(path, rows)


async def async_setup(hass, config):
    cfg = config[DOMAIN]
    allowed = cfg['entities'] + cfg.get('sources', [])
    path = Path(hass.config.path('kyrex_rules.yaml'))
    backup = path.with_suffix('.backup.json')
    jobs = hass.async_add_executor_job
    lock = asyncio.Lock()
    pending = {}

    def states():
        return {s.attributes.get('id'): s for s in hass.states.async_all('automation')}

    async def reload_rules(rows, removed):
        await hass.services.async_call('automation', 'reload', {}, blocking=True)
        current = states()
        if any(r['id'] not in current or current[r['id']].state != 'on' for r in rows) or removed & current.keys():
            raise ValueError

    async def manage(cmd, scope):
        names = {}
        for key in allowed:
            state = hass.states.get(key)
            if state and state.state not in ('unknown', 'unavailable'):
                names[key] = state.name
        old = await jobs(read, path, allowed)
        active = states()
        if cmd in ('list home automations', 'check home automations'):
            lines = ['Available devices: ' + (', '.join(names) or 'none')]
            for row in old:
                s = active.get(row['id'])
                lines.append(row['alias'] + (' — missing' if not s else
                             f" — {s.state}, last triggered {s.attributes.get('last_triggered')}"))
            return '\n'.join(lines + ([] if old else ['No Kyrex schedules.']))

        version = digest([old, names, hass.config.time_zone])
        if cmd.startswith('approve automation '):
            draft = pending.pop(scope, None)
            if not draft or draft[0] != cmd or draft[1] < time.monotonic() or draft[2] != version:
                return 'Approval expired or changed. Request a fresh preview.'
            rows = draft[3]
            changed = rows != old
            if changed:
                await jobs(replace, path, backup, old, rows, names)
            try:
                await reload_rules(rows, {r['id'] for r in old} - {r['id'] for r in rows})
            except Exception:
                if changed:
                    await jobs(replace, path, None, rows, old, names)
                    await hass.services.async_call('automation', 'reload', {}, blocking=True)
                return 'Reload verification failed. Previous file retained. Check Home Assistant before retrying.'
            return 'Verified Kyrex schedules in Home Assistant. Run check home automations for details.'

        pending.pop(scope, None)
        validate(old, names)
        if cmd == 'undo last automation':
            rows = await jobs(read, backup, names)
        elif cmd == 'repair home automations':
            rows = old
        elif cmd.startswith('create home automation '):
            rows = propose(cmd.removeprefix('create home automation '), old, names)
        else:
            raise ValueError
        approval = 'approve automation ' + secrets.token_hex(6)
        pending[scope] = (approval, time.monotonic() + 300, version, rows)
        return '\n'.join([f'Proposed automations ({hass.config.time_zone})'] +
                         [r['alias'] for r in rows] +
                         ['Remove ' + r['alias'] for r in old if r not in rows] +
                         ['Reloading stops running automations across Home Assistant.',
                          'To apply within five minutes reply exactly: ' + approval])

    async def handle(call):
        if not call.context.user_id or call.context.user_id != cfg['user_id']:
            raise HomeAssistantError('Unauthorized')
        async with lock:
            try:
                answer = await manage(call.data['command'], call.data['scope'])
            except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError):
                answer = ('Cannot verify this request. Check devices, times, duplicate schedules and files. '
                          'Check Home Assistant before retrying.')
            return {'answer': answer}

    hass.services.async_register(DOMAIN, 'manage', handle, supports_response=SupportsResponse.ONLY,
                                 schema=vol.Schema({vol.Required('command'): vol.All(str, vol.Length(max=300)),
                                                    vol.Required('scope'): vol.Match(r'^[a-f0-9]{64}$')}))
    return True
