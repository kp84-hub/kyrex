"""Spoken updates derived from known execution stages, independent of tool output."""
import re
import time

_DETAIL = re.compile(
    r"\b(?:compare|research|in[ -]depth|pros and cons|step by step|trade[ -]?offs|"
    r"cross[ -]?check|multiple sources|detailed breakdown)\b", re.I)
_GREETING = re.compile(
    r"(?:hi|hey|hello|good (?:morning|afternoon|evening)|thanks|thank you)(?:[, ]+kyrex)?[.!?]*",
    re.I)

# Speak copy from this table only. Progress labels not in it are visual-only.
_MILESTONES = {
    "Searching the web…": "I’m looking up relevant sources.",
    "Checking the source page…": "I’m checking the source directly.",
    "Reading connected fitness data…": "I’m checking your connected fitness data.",
    "Checking the Glofox class schedule used for booking…": "I’m checking the gym’s live schedule.",
    "Finding the official booking page…": "I’m finding the official booking page.",
    "Checking the booking site for open appointment times…": "I’m checking the available times.",
    "Checking the Level 6 class and your Glofox member portal…": "I’m checking the schedule and your member portal.",
}


def is_greeting(text):
    return _GREETING.fullmatch(str(text or "").strip()) is not None


def requests_detail(text):
    return _DETAIL.search(str(text or "")) is not None


class VoiceProgress:
    def __init__(self, text):
        self.detailed = requests_detail(text)
        self.spoken = set()
        self.last_update = float("-inf")

    def presentation(self, payload):
        message = _MILESTONES.get(payload.get("stage")) if isinstance(payload.get("stage"), str) else None
        if not self.detailed or not message or message in self.spoken or len(self.spoken) >= 2:
            return None
        current = time.monotonic()
        if current - self.last_update < 4:
            return None
        self.spoken.add(message)
        self.last_update = current
        return message
