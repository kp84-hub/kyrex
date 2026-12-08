"""Match an incoming Resy opening email to one owner-configured reservation watch."""
import re
import unicodedata
from datetime import date, datetime
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import email_event

_FIELDS = {'venue', 'url', 'date_from', 'date_to', 'time_from', 'time_to', 'party_size', 'timezone'}
_VENUE_PATH = re.compile(r'/cities/[a-z0-9-]+/venues/[a-z0-9-]+/?')
_OTHER_MAIL = re.compile(
    r'^(?:re|fw|fwd):|\b(?:confirm(?:ed|ation)|cancel(?:l?ed|lation)|reminder|receipt|'
    r'notify (?:request|created|list)|no (?:online )?availability|on the waitlist)\b', re.I)
_CONDITIONAL = re.compile(r'\b(?:if|when|whenever|once|unless)\b', re.I)
_OPENING = re.compile(
    r'\b(?:table|reservation|spot|time slot)\b[^.!?\n]{0,90}'
    r'\b(?:is (?:now )?available|(?:has |just )?(?:opened up|become available|became available))\b'
    r'|\b(?:a|new) (?:table|reservation|spot|time slot) (?:is open|available)\b', re.I)
_PARTY = re.compile(
    r'\b(?:party (?:of|size\s*:?)|table for)\s+(\d{1,2})\b|\b(\d{1,2})\s+(?:guests?|people|diners?)\b', re.I)
_CLOCK = re.compile(r'(?:[01]\d|2[0-3]):[0-5]\d')


def validate(value, sender):
    if not isinstance(value, dict) or set(value) != _FIELDS or not sender.endswith('@resy.com'):
        raise ValueError('Enter a Resy Notify sender and all reservation alert details.')
    venue, url, zone = (value.get(key) for key in ('venue', 'url', 'timezone'))
    if (not isinstance(venue, str) or not 2 <= len(venue.strip()) <= 120
            or any(unicodedata.category(c).startswith('C') for c in venue)):
        raise ValueError('Enter the restaurant name as it appears on Resy.')
    try:
        if not isinstance(url, str) or len(url) > 512 or any(c.isspace() for c in url):
            raise ValueError()
        parts = urlsplit(url)
        if (parts.scheme != 'https' or parts.netloc != 'resy.com'
                or not _VENUE_PATH.fullmatch(parts.path)):
            raise ValueError()
    except ValueError:
        raise ValueError('Enter the public Resy restaurant page URL.') from None
    try:
        start, end = (date.fromisoformat(value[key]) for key in ('date_from', 'date_to'))
        if (start.isoformat() != value['date_from'] or end.isoformat() != value['date_to']
                or end < start):
            raise ValueError()
    except (TypeError, ValueError):
        raise ValueError('Choose a valid first and last date.') from None
    times = (value['time_from'], value['time_to'])
    if not all(isinstance(t, str) and _CLOCK.fullmatch(t) for t in times) or times[0] > times[1]:
        raise ValueError('Choose an earliest and latest time on the same day.')
    if type(value['party_size']) is not int or not 1 <= value['party_size'] <= 20:
        raise ValueError('Enter a party size from 1 to 20.')
    try:
        if not isinstance(zone, str) or '/' not in zone or len(zone) > 80:
            raise ValueError()
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError('Enter the restaurant time zone, such as America/New_York.') from None
    # Drop query/fragment data from the pasted URL. Only the venue is saved.
    return {**value, 'venue': ' '.join(venue.split()), 'url': 'https://resy.com' + parts.path.rstrip('/')}


def _local_now(watch, now):
    zone = ZoneInfo(watch['timezone'])
    return (now or datetime.now(zone)).astimezone(zone).replace(tzinfo=None)


def expired(watch, *, now=None):
    last = datetime.fromisoformat(watch['date_to'] + 'T' + watch['time_to'])
    return last <= _local_now(watch, now)


def _venue_text(text):
    return ' '.join(unicodedata.normalize('NFKC', text).replace('’', "'").casefold().split())


def _opening(text):
    for line in re.split(r'(?<=[.!?])\s+|\n', text):
        for found in _OPENING.finditer(line):
            if not _CONDITIONAL.search(line[:found.start()]):
                return True
    return False


def match(watch, message, *, now=None):
    headers = message.get('headers') or {}
    subject = str(headers.get('Subject') or '').strip()
    body = str(message.get('body') or '')
    if not subject or _OTHER_MAIL.search(subject) or message.get('truncated'):
        return None
    text = subject + '\n' + body
    if not _opening(text) or not re.search(
            r'(?<!\w)' + re.escape(_venue_text(watch['venue'])) + r'(?!\w)', _venue_text(text)):
        return None
    parties = {int(a or b) for a, b in _PARTY.findall(text)}
    if parties != {watch['party_size']}:
        return None
    # Resy may omit the year. The owner-approved date range supplies a year
    # only when the same calendar date maps to exactly one watched day.
    dates, _ = email_event._collect_dates(text, None)
    first_year, last_year = (int(watch[key][:4]) for key in ('date_from', 'date_to'))
    dated, _ = email_event._collect_dates(text, first_year)
    if dated - dates and last_year - first_year > 1:
        return None
    for value in dated - dates:
        candidates = [f'{year:04d}' + value[4:] for year in range(first_year, last_year + 1)]
        matched = [day for day in candidates if watch['date_from'] <= day <= watch['date_to']]
        if len(matched) != 1:
            return None
        dates.add(matched[0])
    times = {email_event._parse_time(m[0])[0] if 1 <= int(m[1]) <= 12 else None
             for m in email_event._TIME_RE.finditer(text)}
    if len(dates) != 1 or len(times) != 1:
        return None
    day, clock = next(iter(dates)), next(iter(times))
    if (clock is None or not watch['date_from'] <= day <= watch['date_to']
            or not watch['time_from'] <= clock <= watch['time_to']):
        return None
    try:
        when = datetime.fromisoformat(day + 'T' + clock)
    except ValueError:
        return None
    if when <= _local_now(watch, now):
        return None
    # The email never supplies a clickable destination or creates a booking.
    url = watch['url'] + '?' + urlencode({'date': day, 'seats': watch['party_size']})
    venue = re.sub(r'([\\`*_{}\[\]<>])', r'\\\1', watch['venue'])
    return (f"Resy reported an opening for **{watch['party_size']}** at **{venue}** "
            f"on **{when:%B %d, %Y at %I:%M %p}** ({watch['timezone']}).\n\n"
            f"[Check and claim the table on Resy]({url})")
