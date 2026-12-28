"""Narrow, opt-in Gmail calendar attachment reader. Never execute MIME content."""
import base64
import hashlib
import re
from datetime import datetime, timedelta
from email import policy
from email.parser import HeaderParser
from zoneinfo import ZoneInfo

import cal_writer
from calendar_watch_events import intent_from_fields


def parse(raw):
    lines = re.sub(r'\r?\n[ \t]', '', raw.decode('utf-8-sig')).strip().splitlines()
    stack, props = [], {}
    seen = False
    for line in lines:
        key, sep, value = line.partition(':')
        key = key.upper()
        name = key.split(';')[0]
        if not sep or not value.strip() and name in ('UID', 'SUMMARY'):
            raise ValueError
        if key == 'BEGIN':
            if (stack, value) == ([], 'VCALENDAR') and not seen:
                pass
            elif (stack, value) == (['VCALENDAR'], 'VEVENT') and not seen:
                seen = True
            elif stack != ['VCALENDAR', 'VEVENT'] or value != 'VALARM':
                raise ValueError
            stack.append(value)
        elif key == 'END':
            if not stack or stack.pop() != value:
                raise ValueError
        elif not stack or name in ('RRULE','RDATE','EXDATE','EXRULE','RECURRENCE-ID','DURATION'):
            raise ValueError
        elif name == 'METHOD':
            if stack != ['VCALENDAR'] or value not in ('REQUEST','PUBLISH') or name in props:
                raise ValueError
            props[name] = value
        elif stack[-1] == 'VEVENT' and name in ('SUMMARY','UID','DTSTART','DTEND','LOCATION','STATUS','SEQUENCE'):
            if name in props or (key != name and name not in ('DTSTART','DTEND')):
                raise ValueError
            props[name] = value
            props[name + '_key'] = key
    if stack or not seen or props.get('STATUS','CONFIRMED') != 'CONFIRMED' or props.get('SEQUENCE','0') != '0':
        raise ValueError
    zone = ZoneInfo(cal_writer.TIMEZONE)
    def when(name):
        key, value = props[name + '_key'], props[name]
        if key == name + ';VALUE=DATE' and re.fullmatch(r'\d{8}', value):
            return datetime.strptime(value, '%Y%m%d').date()
        if not re.fullmatch(r'\d{8}T\d{4}00Z?', value):
            raise ValueError
        dt = datetime.strptime(value.rstrip('Z'), '%Y%m%dT%H%M%S')
        if key == name and value.endswith('Z'):
            return dt.replace(tzinfo=ZoneInfo('UTC')).astimezone(zone)
        if key == name + ';TZID=' + cal_writer.TIMEZONE.upper() and not value.endswith('Z'):
            return dt.replace(tzinfo=zone)
        raise ValueError
    start, end = when('DTSTART'), when('DTEND')
    timed = isinstance(start, datetime)
    if type(start) != type(end) or (start.date() != end.date() or start >= end if timed else end != start + timedelta(days=1)):
        raise ValueError
    fields = dict(title=props['SUMMARY'].replace(r'\,', ','), location=props.get('LOCATION','').replace(r'\,', ','),
                  date=start.strftime('%Y-%m-%d'), all_day=not timed,
                  start=start.strftime('%H:%M') if timed else '', end=end.strftime('%H:%M') if timed else '')
    return dict(fields=fields, intent=intent_from_fields(fields), needs=[], kind='create',
                evidence='Forwarded calendar attachment', uid=hashlib.sha256(props['UID'].encode()).hexdigest())


def extract(message, rule, fetch):
    sender, since = rule
    payload = message['payload']
    def header(name):
        values = [h['value'] for h in payload['headers'] if h['name'].lower() == name]
        return values[0] if len(values) == 1 else ''
    if int(message['internalDate']) <= since * 1000 or set(message.get('labelIds', [])) & {'SENT','DRAFT','SPAM','TRASH'}:
        return None
    subject = header('subject')
    if not re.match(r'(?i)^\s*fwd?:', subject):
        return None
    address = HeaderParser(policy=policy.default).parsestr('From: ' + header('from'))['From']
    if address.defects or len(address.addresses) != 1 or address.addresses[0].addr_spec.lower() != sender:
        return None
    auth = header('authentication-results').lower().strip()
    domain = re.escape(sender.split('@')[1])
    if not (auth.startswith('mx.google.com;')
            and re.search(r';\s*dkim=pass\s[^;]*\bheader\.i=@'+domain+r'(?=[;\s]|$)', auth)
            and re.search(r';\s*dmarc=pass\s[^;]*\bheader\.from='+domain+r'(?=[;\s]|$)', auth)):
        return None
    parts, calendars = [payload], []
    for part in parts:
        if len(parts) > 100:
            raise ValueError
        parts.extend(part.get('parts', []))
        if part.get('mimeType','').lower() == 'text/calendar' or part.get('filename','').lower().endswith('.ics'):
            calendars.append(part['body'])
    if not calendars:
        return None
    try:
        body, = calendars
        if re.search(r'(?i)\b(cancel\w*|updated?|reschedul\w*|changed?|postponed?)\b', subject):
            raise ValueError
        if not 0 < int(body['size']) <= 131072:
            raise ValueError
        data = body.get('data')
        if not data:
            aid = body['attachmentId']
            if not re.fullmatch('[a-zA-Z0-9_-]{1,2048}', aid):
                raise ValueError
            data = fetch(aid)['data']
        if len(data) > 175000:
            raise ValueError
        raw = base64.b64decode(data + '=' * (-len(data) % 4), altchars=b'-_', validate=True)
        if len(raw) != int(body['size']):
            raise ValueError
        return parse(raw)
    except (ValueError, KeyError, TypeError, OverflowError, cal_writer.CalendarWriterError):
        return dict(fields=dict(title=subject[:120], date='', start='', end='', location='', all_day=False),
                    intent=None, needs=['check forwarded invitation'], kind='create', evidence='Check the original invitation before adding.')


def conflict(event, existing):
    zone = ZoneInfo(cal_writer.TIMEZONE)
    def instant(value):
        if value.get('date'):
            return datetime.strptime(value['date'], '%Y-%m-%d').replace(tzinfo=zone).timestamp()
        dt = datetime.fromisoformat(value['dateTime'].replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(value['timeZone']))
        return dt.timestamp()
    try:
        a, b = instant(event['start']), instant(event['end'])
        for item in existing:
            if item.get('status') == 'cancelled':
                continue
            c, d = instant(item['start']), instant(item['end'])
            if c >= d or (a < d and c < b):
                return True
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return True
    return False


def family_label(title, cfg):
    def matches(term):
        return bool(term.strip() and re.search(r'(?<!\w)' + re.escape(term.strip()) + r'(?!\w)', title, re.I))
    if any(matches(word) for word in cfg['child_terms'].split(',')):
        return '🟣 ' + cfg['child_terms'].split(',')[0].strip()
    if re.search(r'\b(family|everyone|all of us)\b', title, re.I):
        return '🟢 Family'
    return '🔴 ' + cfg['organizer_name']


def family_alerts(items, cfg):
    """One receipt per series, with a separate warning if a conflict appears later."""
    zone = ZoneInfo(cal_writer.TIMEZONE)
    busy, incoming = {}, {}
    for item in items:
        if item.get('status') == 'cancelled':
            continue
        guests = [a for a in item.get('attendees', []) if a.get('self')]
        if any(a.get('responseStatus') == 'declined' for a in guests):
            continue
        uid = item.get('iCalUID') or item.get('recurringEventId') or item['id']
        if item.get('transparency') != 'transparent':
            busy.setdefault(uid, []).append(item)
        org = item.get('organizer') or {}
        if not guests or org.get('self') or org.get('email', '').lower() != cfg['family_organizer']:
            continue
        changed = item.get('updated') or item.get('created')
        if not changed or datetime.fromisoformat(changed.replace('Z', '+00:00')).timestamp() < cfg['family_since']:
            continue
        incoming.setdefault(uid, []).append(item)
    for uid, series in incoming.items():
        others = [e for k, group in busy.items() if k != uid for e in group]
        clash = next((e for e in series if e.get('transparency') != 'transparent' and conflict(e, others)), None)
        event = clash or series[0]
        title = ' '.join((event.get('summary') or 'Invitation').split())
        start = event['start']
        when = start.get('date') or datetime.fromisoformat(
            start['dateTime'].replace('Z', '+00:00')).astimezone(zone).strftime('%b %d %I:%M %p')
        yield uid, bool(clash), f"{family_label(title, cfg)} · {when} · {title}"
