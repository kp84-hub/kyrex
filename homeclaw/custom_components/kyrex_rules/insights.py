"""Local home inventory, configuration review and bounded routine detection."""
from collections import Counter
from datetime import timedelta
import re

from .rules import propose


def inventory(states, details, page):
    # Do not export attributes, coordinates, URLs or state values.
    keys = sorted(s.entity_id for s in states)
    counts = Counter(k.partition('.')[0] for k in keys)
    lines = [f'{len(keys)} entities. ' + ', '.join(f'{d} ({n})' for d, n in sorted(counts.items()))]
    if details:
        start = (page - 1) * 40
        lines += [s.entity_id + (' — unavailable' if s.state in ('unknown', 'unavailable') else '')
                  for s in sorted(states, key=lambda s: s.entity_id)[start:start + 40]]
        if len(keys) > start + 40:
            lines.append(f'Next: discover my home {page + 1}')
    return '\n'.join(lines)


def edit(cmd, rows, names):
    m = re.fullmatch(r'(delete|edit) home automation ([a-f0-9]{8})(?: to (.+))?', cmd)
    if not m or bool(m[3]) != (m[1] == 'edit'):
        raise ValueError
    remaining = [r for r in rows if r['id'][-8:] != m[2]]
    if len(remaining) != len(rows) - 1:
        raise ValueError
    return propose(m[3], remaining, names) if m[3] else remaining


def review(rows, states, now):
    issues = []
    times = {}
    for row in rows:
        first = row['actions'][0]
        key = first['target']['entity_id']
        trigger = row['triggers'][0]
        if 'at' in trigger:
            hour, minute, _ = map(int, trigger['at'].split(':'))
            at = hour * 60 + minute
            times.setdefault((key, at), []).append((row, first['action']))
            if len(row['actions']) > 1:
                end = (at + row['actions'][1]['delay']['minutes']) % 1440
                times.setdefault((key, end), []).append((row, 'timer off'))
    for (key, minute), entries in times.items():
        if len(entries) > 1:
            ids = ', '.join(r['id'][-8:] + ' ' + action for r, action in entries)
            issues.append(f'Overlapping actions on {key} at {minute//60:02}:{minute%60:02} — {ids}')
    for state in states:
        if state is None:
            continue
        if state.state in ('unknown', 'unavailable'):
            issues.append(state.entity_id + ' is unavailable. Check connectivity.')
        elif state.state == 'on' and state.entity_id.startswith('light.') and now - state.last_changed >= timedelta(hours=6):
            issues.append(state.entity_id + ' has been on for at least six hours. Consider a shutoff timer.')
    return issues or ['No fixed-time overlaps, unavailable devices or long-running lights found in checked scope.']


def observe(history, key, action, today, hour):
    # Distinct local dates only. No identities or raw event stream.
    cutoff = (today - timedelta(days=6)).isoformat()
    for bucket in list(history):
        history[bucket] = [day for day in history[bucket] if cutoff <= day <= today.isoformat()]
        if not history[bucket]:
            del history[bucket]
    bucket = f'{key} {action} {hour:02}'
    dates = history.setdefault(bucket, [])
    if today.isoformat() in dates:
        return False
    dates.append(today.isoformat())
    return len(dates) == 3


def suggestions(history, today, allowed, rows):
    cutoff = (today - timedelta(days=6)).isoformat()
    result = []
    for bucket, dates in sorted(history.items()):
        key, action, hour = bucket.split()
        if key not in allowed or len({d for d in dates if cutoff <= d <= today.isoformat()}) < 3:
            continue
        if any(r['actions'][0]['target']['entity_id'] == key and
               r['triggers'][0].get('at', '').startswith(hour + ':') for r in rows):
            continue
        result.append(f'{key} switched {action} during the {hour}:00 hour on 3+ days this week. '
                      f'Possible draft: create home automation turn {action} {key} at {hour}:00')
    return result
