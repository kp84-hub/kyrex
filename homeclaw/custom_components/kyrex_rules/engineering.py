"""Inspect selected UI rules locally. Never execute or export their YAML."""
import re
import yaml

from .rules import ENTITY, event_rule, rule, timed, vacation, validate


def load_ui(path, selected):
    if path.is_symlink():
        raise ValueError
    with path.open('rb') as stream:
        data = stream.read(1048577)
    if len(data) > 1048576:
        raise ValueError
    try:
        if any(isinstance(t, yaml.tokens.AliasToken) for t in yaml.scan(data)):
            raise ValueError
        rows = yaml.safe_load(data)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError from exc
    if not isinstance(rows, list):
        raise ValueError
    return [(selected[str(row['id'])], row) for row in rows
            if isinstance(row, dict) and 'id' in row and str(row['id']) in selected]


def references(value):
    if isinstance(value, list):
        for item in value:
            yield from references(item)
    elif isinstance(value, dict):
        for k, v in value.items():
            if k == 'entity_id':
                for key in v if isinstance(v, list) else [v]:
                    if isinstance(key, str) and re.fullmatch(r'[a-z_]+\.[a-z0-9_]+', key):
                        yield key
            elif k not in ('variables', 'data_template'):
                yield from references(v)


def audit(entries, existing, focus=None):
    lines = []
    slots = {}
    for label, row in entries:
        refs = set(references(row))
        if focus and focus not in refs:
            continue
        missing = sorted(refs - existing)
        if missing:
            lines.append(label + ' — check renamed or removed entities: ' + ', '.join(missing))
        triggers = row.get('triggers', row.get('trigger', []))
        actions = row.get('actions', row.get('action', []))
        for action in actions if isinstance(actions, list) else [actions]:
            if not isinstance(action, dict):
                continue
            service = action.get('action', action.get('service'))
            if service not in ('light.turn_on', 'light.turn_off', 'switch.turn_on', 'switch.turn_off'):
                continue
            for key in set(references(action)):
                if focus == key:
                    lines.append(f'{label} can call {service} on {key}. Inspect its trace.')
                for trigger in triggers if isinstance(triggers, list) else [triggers]:
                    if not isinstance(trigger, dict):
                        continue
                    at = trigger.get('at')
                    if isinstance(at, str) and re.fullmatch(r'\d\d:\d\d(?::00)?', at):
                        slots.setdefault((key, at[:5]), set()).add(label + ' ' + service)
    for (key, at), callers in slots.items():
        if len(callers) > 1:
            lines.append(f'Possible overlap {key} at {at}: ' + ', '.join(sorted(callers)))
    return lines


def retarget(rows, short, target, names):
    if not ENTITY.fullmatch(target) or target not in names:
        raise ValueError
    old, = [r for r in rows if r['id'][-8:] == short]
    first = old['actions'][0]
    action = first['action'].split('_')[-1]
    trigger = old['triggers'][0]
    if trigger['trigger'] == 'state':
        new = event_rule(target, action, trigger, old['conditions'], names)
    else:
        new = rule(target, action, trigger.get('event') or trigger['at'][:-3])
    if len(old['actions']) > 1:
        new = timed(new, old['actions'][1]['delay']['minutes'])
    if trigger['trigger'] != 'state' and old.get('conditions'):
        new = vacation(new, names)
    if new == old:
        raise ValueError
    return validate([new if r == old else r for r in rows], names)
