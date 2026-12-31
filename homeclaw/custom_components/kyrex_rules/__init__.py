"""Local, restricted automation authoring for one Kyrex account."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
from datetime import datetime, timezone

import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .engineering import audit, load_ui, retarget
from .insights import edit, inventory, observe, review, suggestions
from .rules import ENTITY, SOURCE, VACATION, digest, event_rule, propose, rule, timed, validate

DOMAIN = 'kyrex_rules'
CONFIG_SCHEMA = vol.Schema({vol.Required(DOMAIN): {
    vol.Required('user_id'): cv.string,
    vol.Optional('vacation', default=False): cv.boolean,
    vol.Optional('dashboard', default=False): cv.boolean,
    vol.Optional('inventory', default=False): cv.boolean,
    vol.Optional('learn', default=False): cv.boolean,
    vol.Optional('cameras', default=list): [vol.Match(r'^camera\.[a-z0-9_]{1,120}$')],
    vol.Optional('monitor', default=list): [vol.Match(r'^automation\.[a-z0-9_]{1,120}$')],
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
    if cfg.get('vacation'):
        allowed.append(VACATION)
    path = Path(hass.config.path('kyrex_rules.yaml'))
    backup = path.with_suffix('.backup.json')
    jobs = hass.async_add_executor_job
    lock = asyncio.Lock()
    pending = {}

    history = {}
    if cfg.get('learn'):
        from homeassistant.helpers.event import async_track_state_change_event
        from homeassistant.helpers.storage import Store
        from homeassistant.util import dt

        storage = Store(hass, 1, 'kyrex_rules.routines')
        history = await storage.async_load() or {}

        async def track(event):
            before = event.data.get('old_state')
            after = event.data.get('new_state')
            if not before or not after or {before.state, after.state} != {'on', 'off'}:
                return
            now = dt.now()
            notify = observe(history, after.entity_id, after.state, now.date(), now.hour)
            storage.async_delay_save(lambda: history, 30)
            if notify:
                await hass.services.async_call('persistent_notification', 'create', {
                    'notification_id': 'kyrex_routines', 'title': 'Kyrex home routines',
                    'message': 'A repeated switch pattern was detected. Ask Kyrex to suggest home automations.'})

        if cfg['entities']:
            async_track_state_change_event(hass, cfg['entities'], track)

    def states():
        return {s.attributes.get('id'): s for s in hass.states.async_all('automation')}

    async def reload_rules(rows, removed):
        await hass.services.async_call('automation', 'reload', {}, blocking=True)
        current = states()
        if any(r['id'] not in current or current[r['id']].state != 'on' for r in rows) or removed & current.keys():
            raise ValueError

    def diagnose(label, state, row=None):
        if state is None:
            return label + ' — missing. Check the entity ID and configuration logs.'
        notes = []
        if state.state == 'off':
            notes.append('disabled. Enable it in Home Assistant if intended')
        elif state.state != 'on':
            notes.append('unavailable. Check Home Assistant logs')
        else:
            notes.append('enabled')
        last = state.attributes.get('last_triggered')
        notes.append(f'last triggered {last}' if last else 'no recorded trigger')
        if state.attributes.get('current'):
            notes.append('currently running')
        if row:
            trigger = row['triggers'][0]
            keys = [row['actions'][0]['target']['entity_id']]
            if trigger.get('entity_id'):
                keys.append(trigger['entity_id'])
            for key in keys:
                device = hass.states.get(key)
                if not device or device.state in ('unknown', 'unavailable'):
                    notes.append(f'check connection for {key}')
            for check in row.get('conditions', []):
                current = hass.states.get(check['entity_id'])
                if not current or current.state != check['state']:
                    notes.append(f"condition currently unmet: {check['entity_id']} needs {check['state']}")
        return label + ' — ' + ', '.join(notes)

    board = path.with_name('kyrex_cameras.yaml')
    board_backup = board.with_suffix('.backup.json')

    def dashboard(file):
        if file.is_symlink():
            raise ValueError
        data = json.loads(file.read_text())
        view, = data['views']
        keys = [card['entity'] for card in view['cards']]
        if not set(keys).issubset(cfg.get('cameras', [])) or data != layout(keys):
            raise ValueError
        return data

    def layout(keys):
        cards = [{'type': 'picture-entity', 'entity': key, 'show_state': False} for key in keys]
        return {'views': [{'title': 'Cameras', 'path': 'cameras', 'cards': cards}]}

    def publish(expected, new):
        if dashboard(board) != expected:
            raise ValueError
        save(board_backup, expected)
        save(board, new)
        if dashboard(board) != new:
            raise ValueError

    async def inspect_rules(old, focus=None):
        entries = [(r['id'][-8:], r) for r in old]
        selected = {}
        notes = []
        for key in cfg.get('monitor', []):
            state = hass.states.get(key)
            if state and state.attributes.get('id'):
                selected[str(state.attributes['id'])] = key
            else:
                notes.append(key + ' missing or lacks a configuration ID.')
        if selected:
            try:
                ui = await jobs(load_ui, path.with_name('automations.yaml'), selected)
                entries.extend(ui)
                for key in set(selected.values()) - {name for name, _ in ui}:
                    notes.append(key + ' not found in automations.yaml.')
            except (OSError, ValueError):
                notes.append('UI rules skipped. Check file size, tags and YAML syntax.')
        known = {s.entity_id for s in hass.states.async_all()}
        return notes + audit(entries, known, focus)

    async def manage(cmd, scope):
        names = {}
        for key in allowed:
            state = hass.states.get(key)
            if state and state.state not in ('unknown', 'unavailable'):
                names[key] = state.name
        if cmd.startswith('discover my home') and not cfg.get('inventory'):
            return 'Full inventory is off. Use list home automations for approved devices.'
        if cmd.startswith('discover my home'):
            page = int(cmd.split()[3]) if len(cmd.split()) == 4 else 1
            return inventory(hass.states.async_all(), True, page)
        if cmd in ('build camera dashboard', 'publish camera dashboard', 'undo camera dashboard'):
            cameras = cfg.get('cameras', [])
            if not cameras:
                return 'Configure cameras in kyrex_rules first.'
            new = layout(cameras)
            if cmd == 'build camera dashboard':
                return 'Dashboard draft for review.\n' + json.dumps(new, indent=2)
            if not cfg.get('dashboard'):
                return 'Enable the dedicated Kyrex dashboard in Home Assistant first.'
            current = await jobs(dashboard, board)
            if cmd == 'undo camera dashboard':
                new = await jobs(dashboard, board_backup)
            if current == new:
                pending.pop(scope, None)
                return 'Dashboard already matches.'
            approval = 'approve automation ' + secrets.token_hex(6)
            pending[scope] = (approval, time.monotonic() + 300, 'dashboard', current, None, new)
            return ('Replace the dedicated camera dashboard. Check viewer permissions. Current: ' +
                    json.dumps(current) + '\nProposed: ' + json.dumps(new) +
                    '\nTo apply within five minutes reply exactly: ' + approval)
        draft = pending.get(scope)
        if cmd.startswith('approve automation ') and draft and draft[2] == 'dashboard':
            if cmd != draft[0] or draft[1] < time.monotonic() or not cfg.get('dashboard'):
                return 'Request a fresh dashboard preview.'
            pending.pop(scope)
            await jobs(publish, draft[3], draft[5])
            return 'Verified the saved dashboard file. Refresh the dashboard to check the cards.'
        old = await jobs(read, path, allowed)
        active = states()
        if cmd == 'audit home automations':
            findings = await inspect_rules(old)
            return '\n'.join(findings[:40]) or 'No missing static references or direct clock overlaps found. Check traces for dynamic actions.'
        if cmd == 'suggest home automations':
            if not cfg.get('learn'):
                return 'Routine learning is off. Enable learn in kyrex_rules to collect local patterns.'
            return '\n'.join(suggestions(history, dt.now().date(), cfg['entities'], old)[:20]) or 'No new three-day patterns yet.'
        if cmd.startswith('why did '):
            key = cmd.split()[2]
            if key not in cfg['entities']:
                return 'Choose an approved light or switch entity ID.'
            state = hass.states.get(key)
            if not state:
                return 'Device is missing.'
            lines = [f'{key} last changed at {state.last_changed} and is now {state.state}.']
            for automation in hass.states.async_all('automation'):
                if (automation.entity_id not in cfg.get('monitor', []) and
                        automation.attributes.get('id') not in {r['id'] for r in old}):
                    continue
                if automation.context.id and automation.context.id in (state.context.id, state.context.parent_id):
                    lines.append('Matching Home Assistant context: ' + automation.entity_id + '. Check its trace.')
            if len(lines) == 1:
                lines.append('No current automation context matched. Check the device activity log for earlier changes.')
            lines.extend((await inspect_rules(old, key))[:20])
            return '\n'.join(lines)
        if cmd == 'review my home':
            issues = review(old, [hass.states.get(k) for k in allowed], datetime.now(timezone.utc))
            missing = [key + ' is missing.' for key in allowed if hass.states.get(key) is None]
            if missing and issues[0].startswith('No fixed'):
                return '\n'.join(missing[:40])
            return '\n'.join((missing + issues)[:40])
        if cmd.startswith('explain home automation '):
            row, = [r for r in old if r['id'][-8:] == cmd.split()[-1]]
            return diagnose(row['alias'], active.get(row['id']), row) + '\n' + json.dumps(row, indent=2)
        if cmd in ('list home automations', 'check home automations'):
            lines = ['Available devices: ' + (', '.join(names) or 'none')]
            lines.extend(diagnose(row['id'][-8:] + ' ' + row['alias'], active.get(row['id']), row) for row in old)
            lines.extend(diagnose(key, hass.states.get(key)) for key in cfg.get('monitor', []))
            if len(lines) == 1:
                lines.append('No monitored automations.')
            lines.append('For past failures, open the automation in Home Assistant and inspect Traces.')
            return '\n'.join(lines)

        version = digest([old, names, hass.config.time_zone])
        if cmd.startswith('approve automation '):
            draft = pending.get(scope)
            if not draft or draft[0] != cmd or draft[1] < time.monotonic() or draft[2] != version:
                return 'Approval expired or changed. Request a fresh preview.'
            pending.pop(scope)
            if any(s.attributes.get('current', 0) for s in hass.states.async_all('automation')):
                return 'An automation is running. Wait until it finishes and request a new preview.'
            rows = draft[3]
            changed = rows != old
            if changed:
                await jobs(replace, path, backup, old, rows, allowed)
            try:
                await reload_rules(rows, {r['id'] for r in old} - {r['id'] for r in rows})
            except Exception:
                if changed:
                    await jobs(replace, path, None, rows, old, allowed)
                    await hass.services.async_call('automation', 'reload', {}, blocking=True)
                return 'Reload verification failed. Previous file retained. Check Home Assistant before retrying.'
            return 'Verified Kyrex schedules in Home Assistant. Run check home automations for details.'

        previous = pending.pop(scope, None)
        if cmd.startswith(('make the timer ', 'make that timer ')):
            if (not previous or previous[1] < time.monotonic() or previous[2] != version
                    or not previous[4]):
                return 'Request a fresh single turn-on preview before changing its timer.'
            rows = validate(old + [timed(previous[4], int(cmd.split()[3]))], names)
            original = previous[4]
        else:
            original = None
        if cmd.startswith('repair home automation '):
            rows = retarget(old, cmd.split()[3], cmd.split()[5], names)
        elif cmd.startswith(('edit home automation ', 'delete home automation ')):
            rows = edit(cmd, old, names)
        elif cmd == 'undo last automation':
            rows = await jobs(read, backup, names)
        elif cmd == 'repair home automations':
            rows = old
        elif cmd.startswith('create home automation '):
            rows = propose(cmd.removeprefix('create home automation '), old, names)
            if (len(rows) == len(old) + 1 and rows[-1]['actions'][0]['action'].endswith('.turn_on')
                    and not cmd.startswith('create home automation in vacation mode ')):
                original = rows[-1]
                if len(original['actions']) > 1:
                    # Rebuild the untimed rule from its validated fields.
                    trigger = original['triggers'][0]
                    target = original['actions'][0]['target']['entity_id']
                    if trigger['trigger'] == 'state':
                        original = event_rule(target, 'on', trigger, original['conditions'], names)
                    else:
                        original = rule(target, 'on', trigger.get('event') or trigger['at'][:-3])
        elif original is None:
            raise ValueError
        validate(rows, names)
        approval = 'approve automation ' + secrets.token_hex(6)
        pending[scope] = (approval, time.monotonic() + 300, version, rows, original)
        return '\n'.join([f'Proposed automations ({hass.config.time_zone})'] +
                         [r['alias'] for r in rows] +
                         [msg for msg in review(rows, [], datetime.now(timezone.utc)) if msg.startswith('Overlapping')] +
                         ['Remove ' + r['alias'] for r in old if r not in rows] +
                         ['Reload stops running automations. Reload or restart can cancel pending shutoffs and leave devices on.',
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
