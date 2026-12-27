#!/usr/bin/env python3
"""cal_writer.py — bounded, deterministic Calendar WRITER core.

Pure, dependency-free heart of the Calendar Writer capability: it turns the
OWNER's own text into ONE safe create intent, validates it against a bounded
field set, renders the EXACT payload shown at the confirmation gate, and
formats the safe receipt. Nothing here touches the network or a model.

Boundary: the owner's selected calendar, America/New_York, and one event or
one daily reminder series. Arbitrary recurrence, guests, updates, deletes,
attachments, conferencing and caller-supplied calendar IDs are rejected.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

CALENDAR_ID = "primary"
TIMEZONE = "America/New_York"
MAX_TITLE_CHARS = 200
REQUIRED_FIELDS = frozenset({"title", "start", "end", "all_day"})
DETAIL_LIMITS = {"location": 500, "description": 2000}
ALLOWED_FIELDS = REQUIRED_FIELDS | frozenset(DETAIL_LIMITS) | {"daily_reminder"}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2}):00$")
_MONTH_NAMES = ("january", "february", "march", "april", "may", "june",
                "july", "august", "september", "october", "november", "december")
_MONTHS = {name: n for n, name in enumerate(_MONTH_NAMES, 1)}
_MONTHS.update({name[:3]: n for n, name in enumerate(_MONTH_NAMES, 1)})
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY = "(?:" + "|".join(_WEEKDAYS) + ")"
_EXPLICIT_REQUEST_DATE = (r"(?:\d{4}-\d{2}-\d{2}|(?:"
                 + "|".join(_MONTHS)
                 + r")[.]?\s+\d{1,2}(?:st|nd|rd|th)?(?:(?:,\s*|\s+)\d{4})?)")
_REQUEST_DATE = (r"(?:(?:" + _WEEKDAY + r"(?:,\s*|\s+))?"
                 + _EXPLICIT_REQUEST_DATE + r"|today|tomorrow|(?:next\s+)?" + _WEEKDAY + r")")
_ALLDAY_REQUEST_RE = re.compile(
    r"^\s*(?:create|add|schedule|book)\s+(?:an?\s+)?all[\s-]*day\s+"
    r"(?P<title>.+?)(?:\s+event)?\s+on\s+(?P<date>" + _REQUEST_DATE + r")[.]?\s*$",
    re.IGNORECASE,
)
_INTENT_RE = re.compile(
    r"^\s*(?:create|add|schedule|book)\s+(?P<title>.+?)\s+on\s+"
    r"(?P<date>" + _REQUEST_DATE + r")\s+"
    r"(?:"
    r"from\s+(?P<start>\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s+"
    r"to\s+(?P<end>\d{1,2}(?::\d{2})?\s*(?:am|pm)?)"
    r"|"
    r"at\s+(?P<start2>\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s+"
    r"for\s+(?P<dur>\d+)\s*(?P<unit>minutes?|mins?|hours?|hrs?)"
    r"|"
    r"(?P<allday>all[\s-]*day)"
    r")[.]?\s*$",
    re.IGNORECASE,
)
_TITLE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_TITLE_WRAPPER_RE = re.compile(
    r"^(?:(?:an?\s+)?calendar\s+event(?:\s+(?:titled|called|named))?"
    r"|an?\s+event(?:\s+(?:titled|called|named))?"
    r"|event\s+(?:titled|called|named))\s+",
    re.IGNORECASE,
)
_REMINDER_REFERENCE_RE = re.compile(
    r"(?:set\s+up|set|add|create|schedule|make)\s+(?:an?\s+)?calendar\s+reminder\s+"
    r"for\s+(?:that|this|it)(?:\s+(?:event|drop))?[.!?]?", re.IGNORECASE,
)
_CALENDAR_REFERENCE = (r"(?:add|put|schedule)\s+(?:that|this|it)\s+"
                       r"(?:to|on|in)\s+(?:my|the)\s+calendar")
_CALENDAR_AND_PURCHASE_QUESTION_RE = re.compile(
    _CALENDAR_REFERENCE + r"(?:,?\s+and|[.?])\s+(?:are\s+you\s+able\s+to|can\s+you|could\s+you)\s+"
    r"(?:buy|purchase)\s+(?:that|this|it)(?:\s+for\s+me)?"
    r"(?:\s+when\s+it\s+(?:drops|goes\s+on\s+sale|is\s+released))?[.!?]?", re.I,
)
_CONTEXT_START_RE = re.compile(
    r"(?<!\w)(?P<date>(?:" + _WEEKDAY + r"(?:,\s*|\s+))?"
    + _EXPLICIT_REQUEST_DATE + r")\s+at\s+"
    r"(?P<clock>\d{1,2}(?::\d{2})?\s*[ap]\.?m|\d{1,2}:\d{2})(?!\w)",
    re.IGNORECASE,
)
_DAILY = r"(?:daily|every\s+day)"
_DAILY_REMINDER_REQUEST = re.compile(
    r"(?:(?:set up|set|add|create|schedule|make)\s+(?:me\s+)?(?:an?\s+)?"
    r"(?P<daily>daily\s+)?(?:calendar\s+)?reminder\b|remind me\b)"
    r"(?P<details>[^\r\n]*)", re.I)
_REMINDER_CLOCK = re.compile(
    r"(?P<title>.+?)\s+at\s+(?P<hour>\d{1,2})(?:[:.](?P<minute>\d{2}))?\s*(?P<period>[ap])\.?\s*m\.?"
    r"(?:\s+(?:ET|EST|EDT|Eastern(?:\s+(?:(?:Standard|Daylight)\s+)?Time)?|America/New_York))?"
    r"(?:\s+starting\s+(?P<date>" + _REQUEST_DATE + r"))?", re.I)
DAILY_REMINDER_QUESTION = "What should I remind you about, and at what time each day? Include AM or PM."
DAILY_REMINDER_EXAMPLE = "Give the reminder and one Eastern time, for example “Remind me to water the plants every day at 10:30 AM.”"


class CalendarWriterError(Exception):
    """A create request or intent is refused (fail closed, with a clear reason)."""


def _parse_time(token: str) -> str:
    raw = str(token or "").strip().lower().replace(" ", "")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(am|pm)?", raw)
    if not m:
        raise CalendarWriterError(
            f"unrecognised time {token!r} — use HH:MM or e.g. 3pm")
    hour = int(m.group(1))
    minute = int(m.group(2)) if m.group(2) is not None else 0
    meridiem = m.group(3)
    if meridiem:
        if not 1 <= hour <= 12:
            raise CalendarWriterError(f"invalid 12-hour time {token!r}")
        hour = (hour % 12) + (12 if meridiem == "pm" else 0)
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise CalendarWriterError(f"time out of range: {token!r}")
    return f"{hour:02d}:{minute:02d}"


def _valid_date(value: str) -> str:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise CalendarWriterError(f"invalid date {value!r} — use YYYY-MM-DD")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise CalendarWriterError(f"invalid calendar date {value!r}")
    return value


def _request_date(value: str, now=None) -> str:
    current = now or datetime.now(ZoneInfo(TIMEZONE))
    if current.tzinfo is not None:
        current = current.astimezone(ZoneInfo(TIMEZONE))
    word = value.lower().strip()
    if word in {"today", "tomorrow"}:
        return (current + timedelta(days=word == "tomorrow")).strftime("%Y-%m-%d")
    dated_weekday = re.fullmatch(
        r"(" + _WEEKDAY + r")(?:,\s*|\s+)(" + _EXPLICIT_REQUEST_DATE + r")", word, re.I)
    if dated_weekday:
        date = _request_date(dated_weekday[2], now)
        if datetime.strptime(date, "%Y-%m-%d").weekday() != _WEEKDAYS.index(dated_weekday[1]):
            raise CalendarWriterError("The weekday and date disagree. Which date should I use?")
        return date
    days = _WEEKDAYS
    if word.removeprefix("next ") in days:
        offset = (days.index(word.removeprefix("next ")) - current.weekday()) % 7
        if word.startswith("next ") and offset == 0:
            offset = 7
        return (current + timedelta(days=offset)).strftime("%Y-%m-%d")
    if _DATE_RE.fullmatch(value):
        return _valid_date(value)
    match = re.fullmatch(
        r"([A-Za-z]+)[.]?\s+(\d{1,2})(?:st|nd|rd|th)?(?:(?:,\s*|\s+)(\d{4}))?",
        value, re.IGNORECASE)
    if not match or match.group(1).lower() not in _MONTHS:
        raise CalendarWriterError("Use an explicit date including the year")
    month = _MONTHS[match.group(1).lower()]
    return _valid_date(f"{int(match.group(3) or current.year):04d}-{month:02d}-{int(match.group(2)):02d}")


class CalendarClarification(CalendarWriterError):
    def __init__(self, question, draft):
        super().__init__(question)
        self.draft = draft


def _request_title(value):
    # Strip only explicit event wrappers, leaving titles such as Event Horizon
    # intact. Apply after parsing the date/time so quoted titles keep their data.
    title = _TITLE_WRAPPER_RE.sub("", value.strip(), count=1).strip()
    if len(title) >= 2 and (title[0], title[-1]) in {('"', '"'), ("“", "”"), ("'", "'"), ("‘", "’")}:
        title = title[1:-1].strip()
    if not title or len(title) > MAX_TITLE_CHARS or _TITLE_CONTROL_RE.search(title):
        raise CalendarWriterError("Use a non-empty event title without control characters (max 200 characters)")
    return title


def request_text(text):
    """Strip bounded conversational wrappers, never instructions in old context."""
    raw = re.sub(r"\bcalender\b", "calendar", str(text or "").strip(), flags=re.I)
    raw = re.sub(r"^this is a new task[.!:]?\s+", "", raw, count=1, flags=re.I)
    raw = re.sub(r"^(?:hey|hi|okay|ok)(?:[,\s]+(?:kyrex|kbot|calendar bot))?[,.!]?\s+"
                 r"(?=(?:please|can|could|would|add|put|schedule|create)\b)", "", raw, count=1, flags=re.I)
    for _ in range(3):
        raw = re.sub(r"^(?:(?:can|could|would)\s+(?:you|we)|please|let[’']?s)\s+",
                     "", raw, count=1, flags=re.I)
    return raw


def calendar_and_purchase_question(text):
    """Recognize a calendar reference followed by a purchase capability question."""
    return bool(_CALENDAR_AND_PURCHASE_QUESTION_RE.fullmatch(request_text(text)))


def create_shaped(text):
    return daily_reminder_details(text) is not None or bool(re.match(
        r"^(?:create|add|schedule|book|reserve|make|set\s+up|put)\b", request_text(text), re.I))


def daily_reminder_details(text):
    """Identify an explicit daily reminder from the current owner message."""
    match = _DAILY_REMINDER_REQUEST.fullmatch(request_text(text).rstrip('.!?').strip())
    if not match:
        return None
    details = match['details'].strip()
    cadence = re.search(r"\b" + _DAILY + r"(?=\s+(?:at\s+\d|starting\b)|$)", details, re.I)
    if not (match['daily'] or cadence):
        return None
    if cadence:
        details = (details[:cadence.start()].rstrip() + details[cadence.end():]).strip()
    return re.sub(r"^(?:to|for|called|titled|named)\s+", "", details, count=1, flags=re.I)


def daily_reminder_intent(details, *, now=None):
    """Use the next local occurrence unless an explicit first date was given."""
    match = _REMINDER_CLOCK.fullmatch(details.strip().rstrip('.!?'))
    if not match:
        raise CalendarWriterError(DAILY_REMINDER_EXAMPLE)
    title = _request_title(match['title'])
    if re.search(r"\b(?:starting|until|weekdays?|weekends?|every|recurr\w*|at\s+\d|"
                 r"for\s+(?:the\s+next\s+)?\d+\s+(?:days?|weeks?|months?))\b", title, re.I):
        raise CalendarWriterError(DAILY_REMINDER_EXAMPLE)
    clock = _parse_time(f"{match['hour']}:{match['minute'] or '00'}{match['period']}m")
    tz = ZoneInfo(TIMEZONE)
    current = now or datetime.now(tz)
    current = current.replace(tzinfo=tz) if current.tzinfo is None else current.astimezone(tz)
    day = _request_date(match['date'], current) if match['date'] else current.date().isoformat()
    start = datetime.fromisoformat(f"{day}T{clock}:00").replace(tzinfo=tz)
    if start <= current:
        if match['date']:
            raise CalendarWriterError("The first reminder time has passed. Choose a future start date.")
        start += timedelta(days=1)
    end = start + timedelta(minutes=1)
    return validate_intent({"title": title, "start": start.replace(tzinfo=None).isoformat(),
                            "end": end.replace(tzinfo=None).isoformat(), "all_day": False,
                            "daily_reminder": True})


def create_candidate(text):
    """Separate event requests from ordinary conversation before dispatch."""
    raw = re.sub(r"^calendar:\s+", "", str(text or '').strip(), count=1, flags=re.I)
    if create_shaped(raw):
        return True  # Incomplete creates retain their clarification path.
    try:
        intent_from_task(raw)
    except CalendarClarification:
        return True
    except CalendarWriterError:
        return False
    return True


class CalendarLocationConflict(CalendarWriterError):
    def __init__(self):
        super().__init__("I found two possible locations. Which one should I use? No event was submitted.")


def _venue_words(value):
    return re.findall(r"\w+", value.casefold().replace("’", "").replace("'", ""))


def _event_date(value, now=None):
    """Resolve a new event, without changing how source dates are interpreted."""
    current = now or datetime.now(ZoneInfo(TIMEZONE))
    if current.tzinfo is not None:
        current = current.astimezone(ZoneInfo(TIMEZONE))
    if re.fullmatch(_EXPLICIT_REQUEST_DATE, value, re.I) and not re.search(r"\d{4}", value):
        if _request_date(value, current) < current.date().isoformat():
            value += f", {current.year + 1}"
    return _request_date(value, current)


def _natural_timed_request(raw, *, now=None):
    """Accept one complete date/range in common orders, retaining event details.

    The old canonical grammar remains supported. This grammar is anchored to
    the entire owner request; extra dates, guests or recurrence cannot become
    a second effect or disappear while extracting the first appointment.
    """
    clock = r"\d{1,2}(?::\d{2})?\s*(?:am|pm)?"
    span = r"(?:at|from)\s+(?P<start>" + clock + r")\s+(?:to|[–-])\s+(?P<end>" + clock + r")"
    day = r"(?P<date>" + _REQUEST_DATE + r")"
    verb = r"(?:create|add|schedule|book)\s+"
    patterns = (
        verb + r"(?:an?\s+)?(?:calendar\s+)?event\s+for\s+" + day + r"\s+" + span + r"\s+for\s+(?P<title>.+?)",
        verb + r"(?P<title>.+?)\s+(?:on\s+)?" + day + r"\s+" + span + r"(?P<details>\s+.+)?",
        verb + r"(?P<title>.+?)\s+" + span + r"\s+(?:on\s+)?" + day + r"(?P<details>\s+.+)?",
    )
    match = next((m for pattern in patterns
                  if (m := re.fullmatch(pattern + r"[.]?", raw, re.I))), None)
    if not match:
        return None
    title = _request_title(match["title"])
    details = (match.groupdict().get("details") or "").strip().rstrip(".")
    # An explicit location after the range leaves the title intact.
    # Otherwise "at" in an unquoted title can supply the venue.
    inline = None if re.search(r'["“”]', match["title"]) else re.fullmatch(
        r"(.+?)\s+at\s+(.+)", title, re.I)
    if inline and (not details or re.match(r"for\s+", details, re.I)):
        title = inline[1]
        details = ("at " + inline[2] + " " + details).strip()
        inline = None
    metadata = {}
    if details:
        place = re.fullmatch(r"at\s+(.+?)(?:\s+for\s+(.+))?", details, re.I)
        purpose = re.fullmatch(r"for\s+(.+)", details, re.I)
        if place:
            metadata["location"] = place[1]
            if place[2]:
                metadata["description"] = place[2]
        elif purpose:
            metadata["description"] = purpose[1]
        else:
            raise CalendarWriterError("I could not read the details after the time. Use 'at <location> for <purpose>'.")
    location = metadata.get("location", "")
    if inline and location:
        # Allow a repeated venue with a more specific address. Keep both
        # strings verbatim for the owner to inspect on the approval card.
        a, b = sorted((_venue_words(inline[2]), _venue_words(location)), key=len)
        # A title may add a category to the name while the location adds
        # a neighborhood (e.g. "Orchid Cafe" and "Orchid in Midtown").
        venue = re.split(r"\s+in\s+|,", location, maxsplit=1, flags=re.I)[0]
        words = _venue_words(venue)
        named = _venue_words(inline[2])
        same_name = bool(words and named[:len(words)] == words
                         and named[len(words):] in (["restaurant"], ["cafe"], ["hotel"], ["theater"]))
        if not a or (b[:len(a)] != a and not same_name):
            raise CalendarLocationConflict()
    if re.search(r"\s+at\s+", location, re.I):
        raise CalendarLocationConflict()
    if re.search(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)?\s*(?:to|[–-])\s*"
                 r"\d{1,2}(?::\d{2}\s*(?:am|pm)?|\s*(?:am|pm))\b",
                 " ".join([title, *metadata.values()]), re.I):
        raise CalendarWriterError("Which single time range should I use for this event?")
    facts = " ".join([title, *metadata.values()])
    extra_date = re.search(_EXPLICIT_REQUEST_DATE, facts, re.I) or re.search(
        r"\b(?:on|and)\s+(?:today|tomorrow|(?:next\s+)?" + _WEEKDAY + r")\b", facts, re.I)
    if re.search(r"\b(?:invite|attendees?|every|recurr(?:ing|ence)|location|description)\b", facts, re.I) or extra_date:
        raise CalendarWriterError("Use one event and one date. Guests and recurrence are not supported for creation.")
    intent = build_intent(title, _event_date(match["date"], now),
                          _parse_time(match["start"]), _parse_time(match["end"]), all_day=False)
    return validate_intent({**intent, **metadata})


_ORDINALS = (
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth "
    "thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth twentieth "
    "twenty-first twenty-second twenty-third twenty-fourth twenty-fifth twenty-sixth "
    "twenty-seventh twenty-eighth twenty-ninth thirtieth thirty-first"
).split()
_SPOKEN_DAY = (r"(?:" + "|".join(_MONTHS) + r")\.?\s+(?:the\s+)?(?:"
               + "|".join(_ORDINALS).replace("-", "[- ]") + r")(?:(?:,\s*|\s+)\d{4})?")


def _calendar_day_request(raw, now):
    """A day reserved on a named calendar defaults to the next occurrence."""
    if "calendar" not in raw.lower():
        return raw
    target = r"(?:to|on|in)\s+(?:my|the)\s+(?:(?:main|primary|google)\s+)?calendar"
    dates = _REQUEST_DATE + "|" + _SPOKEN_DAY
    day = r"(?P<day>" + dates + r")"
    title = r"(?P<title>.{1,500}?)"
    when = r"(?P<when>\s+(?:(?:at|from)\s+\d.{0,150}?|all[\s-]day))?"
    forms = (
        day + r"\s+" + target + r",?\s+for\s+" + title,
        title + r"\s+" + target + r"\s+(?:(?:on|for)\s+)?" + day + when,
        title + r"\s+(?:on|for)\s+" + day + when + r"\s+" + target,
        target + r"\s+(?:on|for)\s+" + day + r"\s+for\s+" + title,
    )
    for form in forms:
        match = re.fullmatch(r"(?:add|put|schedule|create)\s+" + form + r"[.?!]?", raw, re.I)
        if not match:
            continue
        name = match['title']
        if re.fullmatch(r"(?:this|that|it|(?:an?\s+)?(?:calendar\s+)?event)", name, re.I):
            return raw
        date = match['day']
        if re.fullmatch(_SPOKEN_DAY, date, re.I):
            month, ordinal = date.lower().split(maxsplit=1)
            ordinal = re.sub(r"\s+", " ", ordinal)
            words, year = re.fullmatch(r"(.+?)(?:(?:,\s*|\s+)(\d{4}))?", ordinal).groups()
            number = _ORDINALS.index("-".join(words.removeprefix("the ").split())) + 1
            date = f"{month} {number}" + (f", {year}" if year else "")
        date = _event_date(date, now)
        parts = re.fullmatch(r"(.+?)\s+((?:at|from)\s+\d.*|all[\s-]day)", name, re.I)
        timing = (match.groupdict().get('when') or 'all day').strip()
        if parts:
            if match.groupdict().get('when'):
                raise CalendarWriterError("Which single time should I use for this event?")
            name, timing = parts.groups()
        if re.search(r"\b(?:" + dates + r"|at|from|until|through|invite|every|weekly|daily|"
                     r"monthly|yearly|repeat|recurring|noon|midnight|morning|afternoon|evening|"
                     r"\d{1,2}(?::\d\d|\s*[ap]\.?m)|\d+\s*(?:minutes?|hours?|days?|nights?))\b"
                     r"|\band\s+(?:add|put|schedule|send|remind|create)\b", name, re.I):
            raise CalendarWriterError("What title and date should I use for one event? Include the times if it isn't all day.")
        return f"add {name} on {date} {timing}"
    return raw


def _natural_all_day_request(raw, *, now=None):
    """Separate a trailing date and all-day instruction from the owner's title.

    Accept common date prepositions and a separate "Do all day" sentence.
    Full-request matching and extra-fact checks keep this a single-day create;
    leading title numbers are never interpreted as an event duration.
    """
    match = re.fullmatch(
        r"(?:create|add|schedule|book)\s+(?P<title>.{1,500}?)\s+"
        r"(?:(?:on|for|to)\s+)?(?P<date>" + _REQUEST_DATE + r")"
        r"(?:\s*[.,;]\s*|\s+)(?:(?:do|make\s+it|set\s+it\s+to)\s+)?"
        r"all[\s-]*day(?:\s+event)?[.!]?\s*", raw, re.I)
    if not match:
        return None
    title = _request_title(match['title'])
    if (re.search(_EXPLICIT_REQUEST_DATE, title, re.I)
            or re.search(r"\b(?:invite|attendees?|guests?|every|recurr(?:ing|ence))\b", title, re.I)
            or re.search(r"\b(?:on|and)\s+(?:today|tomorrow|(?:next\s+)?" + _WEEKDAY + r")\b", title, re.I)
            or re.search(r"\b(?:at|from)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?\b|\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b", title, re.I)):
        raise CalendarWriterError('Use one event date and either all day or specific times. Guests and recurrence are not supported for creation.')
    return build_intent(title, _event_date(match['date'], now), None, None, all_day=True)


_CLOCK_REPLY = r"\d{1,2}(?::\d{2})?\s*(?:am|pm)?"
_SCHEDULE_REPLY = re.compile(
    r"(?:(?:on\s+)?(?P<day>" + _REQUEST_DATE + r")|(?P<yes>yes|yeah|yep))"
    r"(?:,?\s+|$)", re.I)
_TIME_REPLY = re.compile(
    r"(?:at\s+|from\s+)?(?P<start>" + _CLOCK_REPLY + r")"
    r"(?:\s*(?:to|[-–])\s*(?P<end>" + _CLOCK_REPLY + r")"
    r"|\s+for\s+(?P<count>\d{1,4})\s*(?P<unit>minutes?|mins?|hours?|hrs?))?", re.I)


def _schedule_reply(text, draft):
    """Only accept whole replies supplying missing facts, never an unrelated turn."""
    if draft.get("missing") not in ("time", "date") or draft.get("time"):
        return None
    raw = str(text or "").strip().rstrip(".!?")
    prefix = _SCHEDULE_REPLY.match(raw)
    day = None
    if prefix:
        if prefix["yes"] and not draft.get("suggested_date"):
            return None
        day = prefix["day"] or draft["suggested_date"]
        raw = raw[prefix.end():]
    if not day and not draft.get("date") and not draft.get("suggested_date"):
        return None
    when = _TIME_REPLY.fullmatch(raw)
    if when or raw.lower() in ("all day", "all-day"):
        return day or draft.get("date") or draft["suggested_date"], when
    return None


def _agenda_day(answer, now):
    # Suggest only the day of a matching recent agenda. Never import event
    # names, instructions or an unrelated appointment's time from its body.
    lines = [line.strip(" *#\t") for line in str(answer or "")[:200].splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    heading = re.fullmatch(r"(Today|Tomorrow)\s*·\s*\d+\s+events?", lines[0].replace("*", ""), re.I)
    if heading:
        day = _request_date(heading[1], now)
        date = datetime.fromisoformat(day)
        if lines[1] in (date.strftime("%A, %b %d"), f"{date:%A, %b} {date.day}"):
            return day
    return None


def create_reply(text, draft):
    if not isinstance(draft, dict):
        return False
    if _schedule_reply(text, draft):
        return True
    missing = draft.get("missing", "duration")
    patterns = {
        "date":r"(?:on\s+)?" + _REQUEST_DATE,
        "time":r"(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm)?|all[ -]*day",
        "duration":r"(?:for\s+)?\d+\s*(?:minutes?|mins?|hours?|hrs?)",
    }
    return bool(re.fullmatch(patterns.get(missing, r"(?!)") + r"[.!]?", str(text or "").strip(), re.I))


def _finish_create_draft(draft):
    title = draft.get("title") or "this event"
    if not draft.get("date"):
        missing, question = "date", f"What date should I use for “{title}”?"
        if draft.get("suggested_date"):
            day = datetime.fromisoformat(draft["suggested_date"])
            question = (f'Is “{title}” for {day:%A, %B} {day.day}? '
                        'What time should it start and end? You can give a different date too.')
    elif not draft.get("time") and not draft.get("all_day"):
        missing, question = "time", f"What time should “{title}” start, or is it all day?"
    elif not draft.get("duration") and not draft.get("all_day"):
        missing, question = "duration", f"How long should “{title}” last?"
    else:
        if draft.get("all_day"):
            return build_intent(title, draft["date"], None, None, all_day=True)
        minutes = draft["duration"]
        if minutes <= 0:
            raise CalendarWriterError("The duration must be positive")
        start = datetime.strptime(f"{draft['date']} {draft['time']}", "%Y-%m-%d %H:%M")
        end = start + timedelta(minutes=minutes)
        return validate_intent({"title":title,"start":start.strftime("%Y-%m-%dT%H:%M:00"),
                                "end":end.strftime("%Y-%m-%dT%H:%M:00"),"all_day":False})
    raise CalendarClarification(question, {**draft,"missing":missing})


def complete_create_draft(text, pending, *, now=None):
    draft = dict(pending)
    schedule = _schedule_reply(text, draft)
    if schedule:
        day, when = schedule
        draft["date"] = _request_date(day, now)
        draft.pop("suggested_date", None)
        if when is None:
            draft["all_day"] = True
        else:
            draft["time"] = _parse_time(when["start"])
            if when["end"]:
                return build_intent(draft["title"], draft["date"], draft["time"],
                                    _parse_time(when["end"]), all_day=False)
            if when["count"]:
                draft["duration"] = int(when["count"]) * (60 if when["unit"].lower().startswith("h") else 1)
        return _finish_create_draft(draft)
    missing = draft.get("missing", "duration")
    raw = str(text or "").strip().rstrip(".!?")
    if missing == "date":
        draft["date"] = _request_date(re.sub(r"^on\s+", "", raw, flags=re.I), now)
    elif missing == "time":
        if re.fullmatch(r"all[ -]*day", raw, re.I):
            draft["all_day"] = True
        else:
            draft["time"] = _parse_time(re.sub(r"^at\s+", "", raw, flags=re.I))
    else:
        duration = re.fullmatch(r"(?:for\s+)?(\d+)\s*(minutes?|mins?|hours?|hrs?)", raw, re.I)
        if not duration:
            raise CalendarClarification("How long should this appointment last?", draft)
        draft["duration"] = int(duration[1]) * (60 if duration[2].lower().startswith("h") else 1)
    return _finish_create_draft(draft)



def _pasted_email_draft(raw, *, now=None):
    """Extract one owner-pasted mail projection, never the selected old email.

    Header dates supply a year only. Cancellation notice periods and source
    instructions are data, never event durations or authority for extra effects.
    """
    wrapper = re.match(
        r"^(?:add|put|schedule|book|create)\s+(?:this|that|it)(?:\s+one)?\s+"
        r"(?:to|on|in)\s+(?:my|the)\s+calendar\b"
        r"(?:\s+with\s+the\s+time)?\s*[:,\-]?\s*", raw, re.I)
    if not wrapper:
        return None
    source = raw[wrapper.end():]
    projection = re.fullmatch(
        r"(?P<subject>.+?)\s+From:\s*(?P<sender>.+?)\s+"
        r"Received:\s*(?P<received>.+?)\s+Details:\s*(?P<body>.+)",
        source, re.I | re.S)
    if not projection:
        return None
    import email_event
    subject, sender, received, body = projection.groups()
    year = email_event._year_from_date_header(received)
    dates, yearless = email_event._collect_dates(subject + "\n" + body, year)
    if len(dates) > 1:
        raise CalendarWriterError("The pasted email mentions more than one event date. Which date should I use?")
    if yearless and year is None:
        raise CalendarWriterError("What year is this appointment?")
    date = _valid_date(next(iter(dates))) if dates else None
    # Validate dated weekdays as well as the numeric calendar date.
    for match in re.finditer(_WEEKDAY + r"(?:,\s*|\s+)" + _EXPLICIT_REQUEST_DATE,
                             subject + "\n" + body, re.I):
        _request_date(match[0], now=datetime(int(year), 1, 1) if year else now)
    # Keep a descriptive event statement when present; headers are not titles.
    statement = re.match(r"(.+?)\s+is\s+(?:today|tomorrow|on\b|" + _WEEKDAY
                         + r"\b)", body.strip(), re.I)
    title = _request_title(statement[1] if statement else subject)
    # Explicit foreign zones cannot silently become Eastern time.
    if re.search(r"\b(?:PT|PST|PDT|CT|CST|CDT|MT|MST|MDT|UTC|GMT)\b", body, re.I):
        raise CalendarWriterError("This calendar writer uses Eastern time. What is the appointment time in ET?")
    clocks = list(email_event._TIME_RE.finditer(body))
    times = {_parse_time(re.sub(r"[.\s]", "", m[0])) for m in clocks}
    ranges, conflicting = email_event._collect_times(body)
    if conflicting or len(ranges) > 1 or (not ranges and len(times) > 1):
        raise CalendarWriterError("The pasted email mentions more than one time. Which start and end time should I use?")
    draft = {"title": title, "date": date, "time": next(iter(times)) if times else None,
             "duration": None}
    if ranges:
        start, end = next(iter(ranges))
        if times != {start, end}:
            raise CalendarWriterError("The pasted email has conflicting appointment times. Which times should I use?")
        draft["time"] = start
        draft["duration"] = (int(end[:2]) * 60 + int(end[3:])
                             - int(start[:2]) * 60 - int(start[3:]))
    elif len(clocks) == 1:
        # Only "at 4pm for 30 minutes" is an explicit event duration.
        duration = re.match(r"\s*(?:ET|Eastern(?:\s+Time)?)?\s+for\s+"
                            r"(\d+)\s*(minutes?|mins?|hours?|hrs?)\b",
                            body[clocks[0].end():], re.I)
        if duration:
            draft["duration"] = int(duration[1]) * (60 if duration[2].lower().startswith("h") else 1)
    return draft


def _reminder_draft(previous_answer, now):
    """Use a single dated event stated in the preceding substantive answer."""
    if not isinstance(previous_answer, str) or len(previous_answer) > 6000:
        return None
    source = previous_answer.replace("**", "").replace("__", "")
    starts = list(_CONTEXT_START_RE.finditer(source))
    if len(starts) > 1:
        raise CalendarWriterError("The previous answer mentions multiple start times. Which event should I use?")
    if not starts:
        return None
    start = starts[0]
    if not re.search(r"\b\d{4}\b", start["date"]):
        return None
    suffix = source[start.end():]
    if start["clock"].lower().endswith(("a.m", "p.m")):
        suffix = suffix.removeprefix(".")
    eastern = re.match(r"\s+(?:ET|Eastern(?: Time)?)\b", suffix, re.I)
    if eastern:
        suffix = suffix[eastern.end():]
    allowed_suffix = r"^[ \t]*(?:$|[.,;!?(\n—–])" if eastern else r"^[ \t]*(?:$|[.!?\n])"
    if not re.match(allowed_suffix, suffix):
        return None
    # Read the title from the same sentence as the start, excluding later
    # prose such as release history, sources and offers to create an event.
    lead = re.split(r"[\r\n]|(?<=[.!?])\s+", source[:start.start()].strip())[-1]
    lead, anchor_count = re.subn(
        r"\s+(?:(?:(?:will be|takes place|is scheduled|is|starts)\s+)?(?:on|for)|will be|is|starts|—|–)$",
        "", lead, flags=re.I)
    lead = re.sub(r"^(?:the\s+)?next\s+.{1,120}?\s+is\s+(?:the\s+)?", "", lead, flags=re.I)
    if (not anchor_count or not lead or len(lead) > MAX_TITLE_CHARS
            or re.search(r"\b(?:not|was|were|tentative|might|maybe|could|unconfirmed)\b", lead, re.I)
            or re.match(r"^(?:i|we|want me|would you)\b", lead, re.I)
            or re.fullmatch(r"(?:it|this|that|the event|the date)", lead, re.I)):
        return None
    return {"title": _request_title(lead), "date": _request_date(start["date"], now),
            "time": _parse_time(start["clock"].replace(".", "")), "duration": None}


def parse_create_request(text: str, *, now=None, pending=None, previous_answer=None) -> dict:
    """Normalise the OWNER'S text into ONE validated create intent.

    Grammar: ``create <title> on <YYYY-MM-DD> from <HH:MM> to <HH:MM>``,
    ``... at <HH:MM> for <N> minutes|hours``, or ``... all day``. Anything else
    (ambiguous/missing time) raises :class:`CalendarWriterError`. Dates may
    also use an English month name with an explicit year, and all-day requests
    may start with ``add an all-day <title> event on <date>`` or end with
    ``<title> to <date>. Do all day``. Calendar day reservations default to all day
    and the next occurrence. New events with a month and day alone use the next
    occurrence in Eastern time, shown in the event review.
    A calendar-reminder reference can read event facts from ``previous_answer``.
    """
    raw = str(text or "").strip()
    if not raw:
        raise CalendarWriterError("the request is empty")
    raw = re.sub(r"^calendar:\s+", "", raw, count=1, flags=re.IGNORECASE)
    if pending:
        return complete_create_draft(raw, pending, now=now)
    raw = request_text(raw)
    daily_details = daily_reminder_details(raw)
    if daily_details is not None:
        return daily_reminder_intent(daily_details, now=now)
    if _REMINDER_REFERENCE_RE.fullmatch(raw) or _CALENDAR_AND_PURCHASE_QUESTION_RE.fullmatch(raw):
        reminder = _reminder_draft(previous_answer, now)
        if reminder is not None:
            return _finish_create_draft(reminder)
        raise CalendarWriterError("Which event should I use? Please include its date and start time.")
    if re.match(_CALENDAR_REFERENCE + r"(?:,?\s+and\b|[.?]\s+\S)", raw, re.I):
        raise CalendarWriterError("Please make the calendar request separately so I can identify one event.")
    pasted = _pasted_email_draft(raw, now=now)
    if pasted is not None:
        return _finish_create_draft(pasted)
    raw = _calendar_day_request(raw, now)
    # Here "for" introduces the event itself, not a date after a title.
    wrapper = re.match(
        r"^(?:add|put|create|schedule|make)\s+(?:an?\s+)?(?:calendar\s+)?event"
        r"(?:\s+(?:to|on|in)\s+(?:(?:my|the)\s+)?(?:google\s+)?calendar)?"
        r"\s+for\s+(?P<event>.+)$", raw, re.I)
    if wrapper and not re.match(_REQUEST_DATE + r"\b", wrapper["event"], re.I):
        raw = "add " + wrapper["event"].removesuffix("?")
    # An inline event after this wrapper supplies its own facts. It must not
    # resolve "this" to an older selected email or become part of the title.
    raw = re.sub(
        r"^(?:add|put|schedule|book|create)\s+(?:this|that|it)\s+"
        r"(?:to|on|in)\s+(?:my|the)\s+calendar\b\s*[:,\-]?\s+(?=\S)",
        "create ", raw, count=1, flags=re.I)
    # The bounded writer already uses America/New_York. Accept explicit names
    # for that zone next to a clock; other zones remain unsupported rather
    # than silently interpreting them as Eastern time.
    raw = re.sub(
        r"(\b(?:at|from|to)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s+"
        r"(?:ET|Eastern(?:\s+Time)?|America/New_York)"
        r"(?=\s+(?:for|to)\b|[.!]?\s*$)",
        r"\1", raw, flags=re.I)
    raw = re.sub(r"\s+to (?:the|my) calendar\s+for\s+", " on ", raw, flags=re.I)
    raw = re.sub(r"\s+(?:on\s+)?(\d{1,2}(?::\d{2})?\s*(?:am|pm))\s+(today|tomorrow)$", r" on \2 at \1", raw, flags=re.I)
    if not create_shaped(raw) and re.search(r"\s+on\s+" + _REQUEST_DATE, raw, re.I):
        raw = "create " + raw
    # Direct Kyrex Chat commands use the reserved namespace; delegated Writer
    # tasks already arrive without it. Strip exactly one prefix before applying
    # the same bounded grammar to both paths.
    raw = re.sub(r"^calendar:\s+", "", raw, count=1, flags=re.IGNORECASE)
    all_day = _ALLDAY_REQUEST_RE.fullmatch(raw)
    if all_day:
        return build_intent(_request_title(all_day.group("title")),
                            _event_date(all_day.group("date"), now),
                            None, None, all_day=True)
    m = _INTENT_RE.match(raw)
    if not m:
        natural_all_day = _natural_all_day_request(raw, now=now)
        if natural_all_day is not None:
            return natural_all_day
        natural = _natural_timed_request(raw, now=now)
        if natural is not None:
            return natural
        # Ambiguous booking/scheduling turns use their own destination
        # resolver until the owner chooses Calendar. Preserve its title.
        day_prefix = r"(?:on\s+)?" if re.match(r"(?:add|create)\s", raw, re.I) else r"on\s+"
        partial = re.fullmatch(
            r"(?:create|add|schedule|book)\s+(.+?)"
            r"(?:\s+" + day_prefix + r"(" + _REQUEST_DATE + r"))?"
            r"(?:\s+at\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm)?))?"
            r"(?:\s+for\s+(\d+)\s*(minutes?|mins?|hours?|hrs?))?[.]?", raw, re.I)
        if partial:
            title, date, clock, amount, unit = partial.groups()
            title = _request_title(title)
            # Do not hide an unsupported extra instruction in a partial title.
            if re.search(r"\b(?:on|at|for|invite|every|location|description)\b", title, re.I):
                raise CalendarWriterError("What should I call the event, and when should it start and end? I can add one event at a time without guests or recurrence.")
            draft = {"title":title, "date":_event_date(date, now) if date else None,
                     "time":_parse_time(clock) if clock else None,
                     "duration":int(amount) * (60 if unit.lower().startswith("h") else 1) if amount else None}
            if not date and not clock and wrapper:
                suggested = _agenda_day(previous_answer, now)
                if suggested:
                    draft["suggested_date"] = suggested
            return _finish_create_draft(draft)
        raise CalendarWriterError("What event, date, and start time should I use? Include an end time or duration, or say all day.")
    title = _request_title(m.group("title"))
    date = _event_date(m.group("date"), now)
    if m.group("allday"):
        return build_intent(title, date, None, None, all_day=True)
    if m.group("dur") is not None:
        start_hm = _parse_time(m.group("start2"))
        try:
            amount = int(m.group("dur"))
        except (TypeError, ValueError):
            raise CalendarWriterError("the duration must be a whole number")
        minutes = amount * 60 if m.group("unit").lower().startswith("h") else amount
        if minutes <= 0:
            raise CalendarWriterError("the duration must be positive")
        start_dt = datetime.strptime(f"{date} {start_hm}", "%Y-%m-%d %H:%M")
        end_hm = (start_dt + timedelta(minutes=minutes)).strftime("%H:%M")
        return build_intent(title, date, start_hm, end_hm, all_day=False)
    return build_intent(
        title, date, _parse_time(m.group("start")), _parse_time(m.group("end")),
        all_day=False)


def build_intent(title, date, start_hm, end_hm, *, all_day: bool) -> dict:
    date = _valid_date(date)
    if all_day:
        start = date
        end = (datetime.strptime(date, "%Y-%m-%d")
               + timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        start = f"{date}T{start_hm}:00"
        end = f"{date}T{end_hm}:00"
    return validate_intent({"title": title, "start": start, "end": end,
                            "all_day": bool(all_day)})


def validate_intent(intent) -> dict:
    if not isinstance(intent, dict):
        raise CalendarWriterError("a create intent must be an object")
    unknown = sorted(set(intent) - ALLOWED_FIELDS)
    if unknown:
        raise CalendarWriterError(
            f"unsupported field(s): {', '.join(unknown)} — this slice supports "
            "title, start, end, all_day, location, description, and daily_reminder")
    missing = sorted(REQUIRED_FIELDS - set(intent))
    if missing:
        raise CalendarWriterError(f"missing field(s): {', '.join(missing)}")
    title = intent.get("title")
    if not isinstance(title, str) or not title.strip():
        raise CalendarWriterError("the event needs a non-empty title")
    title = title.strip()
    if len(title) > MAX_TITLE_CHARS:
        raise CalendarWriterError(
            f"the title is too long (max {MAX_TITLE_CHARS} characters)")
    if _TITLE_CONTROL_RE.search(title):
        raise CalendarWriterError("the title contains control characters")
    all_day = intent.get("all_day")
    if not isinstance(all_day, bool):
        raise CalendarWriterError("all_day must be true or false")
    start = intent.get("start")
    end = intent.get("end")
    if all_day:
        _valid_date(start)
        _valid_date(end)
        if end <= start:
            raise CalendarWriterError("the all-day end must be after its start")
    else:
        m_start = _DATETIME_RE.match(start) if isinstance(start, str) else None
        m_end = _DATETIME_RE.match(end) if isinstance(end, str) else None
        if not m_start or not m_end:
            raise CalendarWriterError(
                "timed events need start and end as YYYY-MM-DDTHH:MM:00")
        _valid_date(m_start.group(1))
        _valid_date(m_end.group(1))
        if end <= start:
            raise CalendarWriterError("the event end must be after its start")
    out = {"title": title, "start": start, "end": end, "all_day": all_day}
    if "daily_reminder" in intent:
        if intent["daily_reminder"] is not True or all_day:
            raise CalendarWriterError("A daily reminder needs a specific start time.")
        try:
            first, last = datetime.fromisoformat(start), datetime.fromisoformat(end)
        except ValueError:
            raise CalendarWriterError("A daily reminder needs a valid clock time.") from None
        if last - first != timedelta(minutes=1):
            raise CalendarWriterError("A daily reminder needs a one-minute calendar slot.")
        out["daily_reminder"] = True
    for key, limit in DETAIL_LIMITS.items():
        if key not in intent:
            continue
        value = intent[key]
        if not isinstance(value, str) or not value.strip() or len(value) > limit or _TITLE_CONTROL_RE.search(value):
            raise CalendarWriterError(f"{key} must be non-empty text without control characters (max {limit} characters)")
        out[key] = value.strip()
    return out


def load_intent(raw) -> dict:
    if isinstance(raw, dict):
        return validate_intent(raw)
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        raise CalendarWriterError("the create intent is not valid JSON")
    return validate_intent(parsed)


def to_google_event(intent: dict) -> dict:
    """The EXACT reviewed Google event body, with a fixed timezone."""
    intent = validate_intent(intent)
    if intent["all_day"]:
        start = {"date": intent["start"]}
        end = {"date": intent["end"]}
    else:
        start = {"dateTime": intent["start"], "timeZone": TIMEZONE}
        end = {"dateTime": intent["end"], "timeZone": TIMEZONE}
    event = {"summary": intent["title"], "start": start, "end": end,
             **{key: intent[key] for key in DETAIL_LIMITS if key in intent}}
    if intent.get("daily_reminder"):
        event.update(recurrence=["RRULE:FREQ=DAILY"], transparency="transparent",
                     reminders={"useDefault": False, "overrides": [{"method": "popup", "minutes": 0}]})
    return event


def payload_display(intent: dict, *, calendar=CALENDAR_ID) -> str:
    """The human-readable payload shown at (and approved at) the gate."""
    intent = validate_intent(intent)
    repeat = ["repeat: every day", "ends: never", "notification: at the start", "availability: free"] if intent.get("daily_reminder") else []
    return "\n".join([
        f"title: {intent['title']}",
        f"start: {intent['start']}",
        f"end: {intent['end']}",
        f"all day: {'yes' if intent['all_day'] else 'no'}",
        f"timezone: {TIMEZONE}",
        f"calendar: {calendar}",
    ] + repeat + [f"{key}: {intent[key]}" for key in DETAIL_LIMITS if key in intent])


def _human_when(intent: dict) -> str:
    if intent.get("daily_reminder"):
        start = datetime.fromisoformat(intent['start'])
        clock = start.strftime('%I:%M %p').lstrip('0')
        return f"every day at {clock} Eastern, starting {start.date().isoformat()}"
    if intent["all_day"]:
        return f"{intent['start']} (all day)"
    return (f"{intent['start'][:10]} {intent['start'][11:16]}\u2013"
            f"{intent['end'][11:16]} {TIMEZONE}")


def summary_line(intent: dict) -> str:
    """Starts with a harmless verb ("create") for the host's operation name."""
    intent = validate_intent(intent)
    kind = 'daily reminder' if intent.get('daily_reminder') else 'calendar event'
    return f"create {kind} \u201c{intent['title']}\u201d \u2014 {_human_when(intent)}"


def intent_from_task(raw) -> dict:
    if isinstance(raw, dict):
        return validate_intent(raw)
    text = str(raw or "").strip()
    if not text:
        raise CalendarWriterError("the request is empty")
    if text[:1] in "{[":
        return load_intent(text)
    return parse_create_request(text)


def format_receipt(intent: dict, created) -> str:
    """Readable receipt: title + when + a SAFE (opaque) event reference."""
    intent = validate_intent(intent)
    event_id = str(created.get("id") or "").strip() if isinstance(created, dict) else ""
    ref = f" (ref: {event_id})" if event_id else ""
    details = "".join(f"\n{key.capitalize()}: {intent[key]}" for key in DETAIL_LIMITS if key in intent)
    return f"\u2705 Created \u201c{intent['title']}\u201d \u2014 {_human_when(intent)}{ref}{details}"


def proposed_pair(reply, messages, *, now=None):
    """Resolve a direct reply to a single, unambiguous two-slot proposal.
    Treat assistant text as untrusted draft data, never as approval.
    """
    if not re.fullmatch(r"(?:yes[,!]?\s+)?add both(?: shows| events| sessions)?[.!]?",
                        reply.strip(), re.I):
        return None
    if not messages or messages[-1].get('role') != 'assistant':
        return None
    proposal = str(messages[-1].get('content') or '')[:3000].replace('**', '')
    if not re.search(r'\b(?:calendar|event creation|submit both)\b', proposal, re.I):
        return None
    slot = r'(\d{1,2}:\d{2}\s*(?:am|pm)?)\s*[-–—]\s*(\d{1,2}:\d{2}\s*(am|pm))'
    match = re.search(
        r"(?:That['’]s |(?:^|\n)(?:[-•] )?)([^\n:?!]{1,120}?) on "
        r"((?:(?:" + _WEEKDAY + r"),? )?[a-z]+ \d{1,2}(?:, \d{4})?):\s*"
        + slot + r'\s+and\s+' + slot + r'(?: at ([^.!?\n]{1,160}))?(?=[.!?\n]|$)',
        proposal, re.I)
    if not match or len(re.findall(r'\b\d{1,2}:\d{2}\b', proposal)) != 4:
        raise CalendarWriterError("I need the title, date and both start and end times to prepare two calendar previews.")
    title, day, a, b, m, c, d, n, location = match.groups()
    date = _request_date(day, now)
    intents = []
    for start, end, suffix in ((a, b, m), (c, d, n)):
        if not start.lower().endswith(('am', 'pm')):
            start += suffix
        intent = build_intent(title.strip(), date, _parse_time(start), _parse_time(end), all_day=False)
        if location:
            intent = validate_intent({**intent, 'location': location.strip()})
        intents.append(intent)
    if intents[0]['end'] > intents[1]['start']:
        raise CalendarWriterError("Please confirm the two time ranges in order. They appear to overlap.")
    return intents
