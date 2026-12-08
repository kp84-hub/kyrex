"""Set up a Resy text alert from an explicit Chat request."""
import asyncio
import re
from datetime import date, datetime, timedelta, timezone

import email_event
import resy_notify
import resy_notify_sms

_REQUEST = re.compile(
    r"^\s*(?:please\s+|can you\s+|could you\s+|help me\s+|i want you to\s+)*"
    r"(?:watch|monitor|set up|create|enable|alert me|notify me)\b"
    r"[^.!?\n]{0,180}\bresy\s+(?:notify\b|(?:texts?|sms)\b)", re.I)
_STOP = re.compile(r"\s*(?:stop|cancel)\s+(?:my\s+|this\s+|the\s+)?resy\s+(?:notify\s+)?(?:text|sms)\s+(?:watch|alerts?)[.!]?\s*", re.I)
_EMAIL_ONLY = re.compile(r"\bresy\s+notify\s+emails?\b", re.I)
_VENUE = re.compile(
    r"\bresy\s+(?:notify(?:\s+(?:texts?|sms|alerts?))?|texts?|sms)\s+(?:for|about|from)\s+(.+?)"
    r"(?=\s*(?:[,;\n]|https://)|\s+(?:on\s+|for\s+|from\s+)?"
    r"(?:\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/|(?:"
    + email_event._MONTH_ALT + r")\.?\s+\d)|\s+for\s+(?:a party|\d)|$)", re.I)
_MONTH_DAYS = re.compile(
    r"\b(" + email_event._MONTH_ALT + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?"
    r"((?:\s*(?:[-–—]|\bto\b|\bthrough\b|,\s*(?:and\s+)?|\band\b)"
    r"\s*\d{1,2}(?:st|nd|rd|th)?\b)*)"
    r"\s*,?\s+(\d{4})\b", re.I)
_NUMERIC_DATE = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/(?:\d{4}|\d{2}))\b")
_MERIDIEM = r"[ap]\.?\s*m\.?"
_TIME_RANGE = re.compile(
    r"(?<![\d/])(\d{1,2}(?::\d{2})?)\s*(" + _MERIDIEM + r")?"
    r"\s*(?:[-–—]|\bto\b|\bthrough\b|\band\b)\s*"
    r"(\d{1,2}(?::\d{2})?)\s*(" + _MERIDIEM + r")?(?![\d/:])", re.I)
_TIME_ZONES = {"ET": "America/New_York", "CT": "America/Chicago",
               "MT": "America/Denver", "PT": "America/Los_Angeles"}
_ZONE = re.compile(r"\b(?:[A-Za-z]+/[A-Za-z0-9_+/-]+|[ECMP]T)\b", re.I)
_LINK = re.compile(r"https://resy\.com/cities/[^\s<>]+", re.I)
_SENDER = re.compile(
    r"\b(?:sender(?:\s+number)?|short[ -]?code|from)\s*(?:is\s+|[:#]\s*)?"
    r"(\+?[\d(][\d(). -]{3,23}\d)(?![\w/])", re.I)
_KEEP = re.compile(r"(?:[.!?]\s+|;\s*|\n)(?:please\s+)?(?:keep|leave|do not change|don't change)\b", re.I)
_FIELDS = {
    "venue": "the restaurant name as shown on Resy",
    "url": "the public Resy restaurant link",
    "sender": "the sender number or short code shown on the Resy text",
    "date_from": "one date or a consecutive date range with the year",
    "time_from": "the earliest and latest time",
    "party_size": "the party size",
    "timezone": "the restaurant time zone",
}


def _dates(text):
    dates = set()
    month = list(_MONTH_DAYS.finditer(text))
    numbers = list(_NUMERIC_DATE.finditer(text))
    # Do not silently narrow an explicit range if one endpoint has no year
    # or isn't in the same-month range format.
    if any(not any(m.start() <= part.start() < m.end() for m in month)
           for part in email_event._MONTH_DATE_RE.finditer(text)):
        return {}
    try:
        for match in month:
            number = email_event._MONTHS[match[1].lower()]
            days = [int(match[2]), *map(int, re.findall(r"\d+", match[3]))]
            first, last = date(int(match[4]), number, days[0]), date(int(match[4]), number, days[-1])
            if re.fullmatch(r"\s*(?:[-–—]|to|through)\s*\d{1,2}(?:st|nd|rd|th)?\s*", match[3], re.I):
                if last < first:
                    return {}
                days = range(first.day, last.day + 1)
            dates.update(date(first.year, number, day) for day in days)
        numeric_days = []
        for value in numbers:
            if "/" in value[0]:
                mon, day, year = map(int, value[0].split("/"))
                numeric_days.append(date(2000 + year if len(value[0].rsplit("/", 1)[1]) == 2 else year, mon, day))
            else:
                numeric_days.append(date.fromisoformat(value[0]))
        dates.update(numeric_days)
    except ValueError:
        return {}
    if not dates:
        return {}
    start, end = min(dates), max(dates)
    explicit_range = (len(numbers) == 2 and len(dates) == 2 and numeric_days == [start, end]
                      and re.fullmatch(r"\s*(?:[-–—]|to|through)\s*", text[numbers[0].end():numbers[1].start()], re.I))
    if len(dates) != (end - start) // timedelta(days=1) + 1 and not explicit_range:
        return {}
    return {"date_from": start.isoformat(), "date_to": end.isoformat()}


def _times(text):
    options = set()
    for match in _TIME_RANGE.finditer(text):
        left, left_meridiem, right, right_meridiem = match.groups()
        meridiem = right_meridiem or left_meridiem
        if meridiem:
            if any(not 1 <= int(value.split(":")[0]) <= 12 for value in (left, right)):
                continue
            clocks = tuple(email_event._parse_time(f"{value} {suffix or meridiem}")[0]
                           for value, suffix in ((left, left_meridiem), (right, right_meridiem)))
        elif re.fullmatch(r"\d{1,2}:\d{2}", left) and re.fullmatch(r"\d{1,2}:\d{2}", right):
            clocks = tuple(value.zfill(5) for value in (left, right))
        else:
            continue
        if all(clocks):
            options.add(clocks)
    if len(options) == 1:
        first, last = options.pop()
        return {"time_from": first, "time_to": last}
    return {}


def _details(text):
    scoped = _KEEP.split(text, maxsplit=1)[0]
    links = {link.rstrip(".,;)>]") for link in _LINK.findall(scoped)}
    outside_links = _LINK.sub("", scoped)
    senders = {number for match in _SENDER.finditer(outside_links)
               if (number := resy_notify_sms.sender_number(match[1]))}
    outside_links = _SENDER.sub(lambda m: " " if resy_notify_sms.sender_number(m[1]) else m[0], outside_links)
    venue = _VENUE.search(outside_links)
    parties = {int(a or b) for a, b in resy_notify._PARTY.findall(outside_links)}
    zones = {_TIME_ZONES.get(zone.upper(), zone) for zone in _ZONE.findall(_NUMERIC_DATE.sub(" ", outside_links))}
    watch = {**_dates(outside_links), **_times(outside_links)}
    if venue:
        watch["venue"] = venue[1].strip()
    for key, values in (("url", links), ("party_size", parties), ("timezone", zones)):
        if len(values) == 1:
            watch[key] = values.pop()
    return watch, senders.pop() if len(senders) == 1 else ""


def request(text, conv, request_id):
    """Return the original owner request and any immediately solicited details."""
    messages = conv.get("messages", [])
    if request_id:
        saved = next((m for m in messages if m.get("id") == f"turn-{request_id}-assistant"
                      and m.get("resy_notify_setup")), None)
        if saved:
            return None, saved["content"]
    if _STOP.fullmatch(text):
        return text, None
    if _REQUEST.match(text) and not _EMAIL_ONLY.search(text):
        return _KEEP.split(text, maxsplit=1)[0], None
    bare_number = resy_notify_sms.sender_number(text.strip())
    if not (_LINK.search(text) or _SENDER.search(text) or bare_number):
        return None
    recent = [message for message in messages if not message.get("coordinator_notification")][-2:]
    if (len(recent) != 2 or recent[0].get("role") != "user"
            or recent[1].get("resy_notify_setup") != "details"):
        return None
    try:
        asked = datetime.fromisoformat(recent[1]["created_at"])
        if not timedelta(0) <= datetime.now(timezone.utc) - asked <= timedelta(minutes=30):
            return None
    except (KeyError, ValueError, TypeError):
        return None
    if bare_number:
        text = f"Sender {bare_number}"
    remaining = _SENDER.sub("", _LINK.sub("", text))
    if not re.fullmatch(r"[\s,.;:()\[\]-]*(?:(?:here are|here is|the|resy|link|sender|number|short code|text|and|thanks)\b[\s,.;:()\[\]-]*)*",
                        remaining, re.I):
        return None
    return recent[0].get("resy_notify_source", recent[0]["content"]) + "\n" + text, None


async def stream(chat, user, conv, text, request_id, pending, cancel, workspace_id):
    if workspace_id not in (chat._WORKSPACE_UNSET, None, "") or conv.get("workspace_id"):
        raise chat.ChatUnavailable("Set up Resy text alerts in your Overwatcher chat without a workspace.")
    if cancel is not None and cancel.is_set():
        yield {"type": "status", "status": "cancelled", "content": ""}
        return
    cid = conv["conversation_id"]
    yield {"type": "conversation", "conversation_id": cid}
    source, replay = pending
    if replay is not None:
        yield {"type": "status", "status": "complete", "content": replay}
        return
    state = "complete"
    if _STOP.fullmatch(source):
        stopped = await asyncio.to_thread(resy_notify_sms.stop, user, cid, conv["bot_id"])
        answer = "Stopped this Resy text alert." if stopped else "This chat has no active Resy text alert."
    else:
        watch, sender = _details(source)
        missing = [label for key, label in _FIELDS.items()
                   if not (sender if key == "sender" else watch.get(key))]
        if missing:
            answer = "For the Resy text alert, send " + ", ".join(missing) + "."
            if set(missing) <= {_FIELDS["url"], _FIELDS["sender"]}:
                state = "details"
            else:
                answer += " Include the other alert details in the same message."
        else:
            try:
                watch = resy_notify.validate(watch)
                await asyncio.to_thread(resy_notify_sms.save, user, cid, conv["bot_id"], sender, watch)
                answer = (f"Saved the Resy text alert for {watch['venue']}, party of {watch['party_size']}, "
                          f"{watch['date_from']} through {watch['date_to']}, "
                          f"{watch['time_from']}–{watch['time_to']} ({watch['timezone']}). "
                          "When your phone syncs, I’ll alert you here if the text shows an opening with matching details. "
                          "Say ‘Stop Resy text alerts’ in this chat to turn it off.")
            except ValueError as exc:
                answer = str(exc)
            except Exception:
                answer = "Kyrex couldn’t save the Resy text alert. Try again or check Messages in Connections."
    user_message = chat._append_message(user, conv, "user", text,
                                        identity=f"turn-{request_id}-user" if request_id else None)
    if state == "details":
        user_message["resy_notify_source"] = source
    reply = chat._append_message(user, conv, "assistant", answer,
                                  identity=f"turn-{request_id}-assistant" if request_id else None)
    reply["resy_notify_setup"] = state
    chat._write(user, conv)
    yield {"type": "status", "status": "complete", "content": answer}
