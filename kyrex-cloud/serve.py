#!/usr/bin/env python3
"""
serve.py — Core executor routing and repo alias resolution for Kyrex Cloud.

Constants and pure functions extracted from telegram_bot.py so they can be
imported by other modules (e.g., a future HTTP server) without pulling in
Telegram API dependencies.

This module has no Telegram imports and no dependency on telegram_bot.py.
"""
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import audit  # append-only audit log
import bots  # bot registry
import email_event  # the ONE deterministic source of "safe event facts"
import policy  # bot policy evaluation
from paths import DATA_DIR, data_dir
from git_workflow import is_allowlisted_external_repo, is_own_repo, scoped_token_for


# ---------------------------------------------------------------------------
# MCP configuration delivery — reads MCP_SERVERS_JSON from env and writes it
# to ~/.kyrex/mcp_servers.json before any executor runs. This is a startup
# operation so credentials stay in the platform's env, never in the image or
# in git. See KX_SERVE_DESIGN.md § MCP configuration.
# ---------------------------------------------------------------------------

MCP_SERVERS_DIR = DATA_DIR
MCP_SERVERS_FILE = MCP_SERVERS_DIR / "mcp_servers.json"

_MCP_WRITTEN = False


def write_mcp_config():
    """Read MCP_SERVERS_JSON from the environment and write it to disk.

    - If the variable is absent, print a line to stderr saying MCP is
      unconfigured and return without writing anything.
    - If the variable is present but not valid JSON, print the parse error
      to stderr and do not write — a malformed config must not produce a
      partially written file.
    - If valid JSON, create ~/.kyrex if needed and write the file.
    """
    global _MCP_WRITTEN
    if _MCP_WRITTEN:
        return
    _MCP_WRITTEN = True

    raw = os.environ.get("MCP_SERVERS_JSON")
    if raw is None or raw.strip() == "":
        print("MCP unconfigured — MCP_SERVERS_JSON not set, zero servers loaded.",
              file=sys.stderr)
        return
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"MCP config parse error: {e}", file=sys.stderr)
        return

    MCP_SERVERS_DIR.mkdir(parents=True, exist_ok=True)
    MCP_SERVERS_FILE.write_text(json.dumps(parsed, indent=2))
    print(f"MCP config written to {MCP_SERVERS_FILE}", file=sys.stderr)


# Executor routing — maps a message prefix to a script path relative to SCRIPT_DIR.
# The default executor handles messages with no recognized prefix.
EXECUTORS = {
    "repo": "git_workflow.py",
    # Developer conversations reuse the durable worker and coding engine,
    # without the automatic fresh-base/commit/push/PR workflow.
    "developer": "git_workflow.py",
    "fitness": None,  # target-Bot read-only Chat executor; never a repo script
    "vision": None,  # uploaded-image read; target's own provider, no tools
    "fs": "fs_executor.py",
    "cal": "cal_executor.py",
    # The DISTINCT Calendar WRITER (cal:create): its own executor, its own
    # mandatory confirmation gate, and the owner's own event-write
    # authorization. A separate prefix so it never reuses the Reader's script.
    "cal_write": "calendar_writer_executor.py",
    # The DISTINCT Calendar EDITOR (cal:delete): destructive, delete-only, and
    # gated by an explicit T2 approval BEFORE the sole provider call.
    "cal_edit": "calendar_editor_executor.py",
    "browser": "browser_operator.py",
}
DEFAULT_EXECUTOR = "repo"

# Matches a single-word prefix at the very start of a message followed by ": ".
EXECUTOR_PREFIX_RE = re.compile(r"^(\w+):\s+(.*)")

# Matches a leading @<botid> prefix followed by whitespace.
# The bot id is alphanumeric plus underscore and hyphen.
BOT_PREFIX_RE = re.compile(r"^@([A-Za-z0-9_-]+):?\s+(.*)")


def resolve_bot_prefix(text: str):
    """Parse a leading ``@<botid>`` from *text*.

    Returns ``(bot_id, rest_text)`` if a valid bot prefix is found,
    or ``(None, text)`` if there is no such prefix.

    The bot id must match ``[A-Za-z0-9_-]+`` and be followed by whitespace.
    An ``@`` that appears mid-text or is not followed by a valid bot id
    and whitespace is not treated as a prefix — e.g. ``user@host do something``
    returns ``(None, text)``.
    """
    m = BOT_PREFIX_RE.match(text)
    if m:
        return m.group(1), m.group(2)
    return None, text

try:
    REPO_ALIASES = json.loads(os.environ.get("KYREX_REPO_ALIASES", "{}"))
except json.JSONDecodeError:
    REPO_ALIASES = {}


#: The ONE supported Glofox task: a fixed, structured schedule request.
#: The prefix routes without an executor script — run_task executes the
#: connector IN-PROCESS under its own fail-closed guard (no spawn, no
#: caller-controlled URL/branch/method/body/filter/date).
GLOFOX_TASK_TEXT = "glofox: schedule"
GLOFOX_SCHEDULE_REQUEST = "schedule"

#: The ONE supported Level 6 weekly MVP command. Like the Glofox task, the
#: prefix routes without an executor script — run_task executes it IN-PROCESS
#: under its own fail-closed guard (no spawn, no caller-controlled URL,
#: branch, filter, or date). The only inputs are fixed inside
#: ``level6_weekly``: the Level 6 Facebook page, the persistent
#: ``browser-bot`` profile, and the pinned Glofox schedule read.
LEVEL6_TASK_TEXT = "level6: weekly"
LEVEL6_WEEKLY_REQUEST = "weekly"

#: The SECOND supported Level 6 command: the deterministic Calendar-week
#: read (level6_calendar.py). Like ``level6: weekly`` the prefix routes
#: without an executor script — run_task executes it IN-PROCESS under its
#: own fail-closed guard. The only inputs are fixed inside
#: ``level6_calendar``: the America/New_York Monday-Saturday workout week,
#: the OWNER's primary Google Calendar (owner-scoped encrypted connector
#: store), and the pinned Glofox trusted-date read.
LEVEL6_CALENDAR_TASK_TEXT = "level6: calendar"
LEVEL6_CALENDAR_REQUEST = "calendar"
LEVEL6_MESSAGE_TASK_TEXT = "#L6Workout"
LEVEL6_MESSAGE_REQUEST = "send-facebook-weekly"
LEVEL6_MESSAGE_PREVIEW_TASK_TEXT = "#L6Workout preview"
LEVEL6_MESSAGE_PREVIEW_REQUEST = "preview-facebook-weekly"
LEVEL6_MESSAGE_TEST_TASK_TEXT = "#L6Workout test"
LEVEL6_MESSAGE_TEST_REQUEST = "test-facebook-delivery"
LEVEL6_CALENDAR_BATCH_TASK_TEXT = "#L6Workout calendar"
LEVEL6_CALENDAR_BATCH_REQUEST = "create-facebook-weekly-calendar"
# Host-local paired Chrome profile; never a Bot grant or a caller-supplied id.
LEVEL6_MESSAGES_PROFILE_ID = "google-messages"

#: The bounded, byte-exact Calendar Reader commands. Like glofox and
#: level6 the prefix routes WITHOUT an executor script -- run_task executes the
#: read IN-PROCESS under its own fail-closed guard, using the OWNER-SCOPED
#: encrypted connector store (connectors.py) rather than any global refresh
#: token. There is NO caller-controlled calendar id, scope, or provider.
CALENDAR_TASK_TODAY = "calendar: today"
CALENDAR_TASK_TOMORROW = "calendar: tomorrow"
CALENDAR_TASK_WEEK = "calendar: week"
CALENDAR_TASK_THIS_WEEK = "calendar: this-week"
CALENDAR_TASK_NEXT_WEEK = "calendar: next-week"
CALENDAR_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
CALENDAR_TASK_TEXTS = frozenset({
    CALENDAR_TASK_TODAY, CALENDAR_TASK_TOMORROW, CALENDAR_TASK_WEEK,
    CALENDAR_TASK_THIS_WEEK, CALENDAR_TASK_NEXT_WEEK,
    *(f"calendar: {day}" for day in CALENDAR_WEEKDAYS),
})
#: command text -> window key understood by calendar_windows.
CALENDAR_WINDOW_FOR_TASK = {
    CALENDAR_TASK_TODAY: "today",
    CALENDAR_TASK_TOMORROW: "tomorrow",
    CALENDAR_TASK_WEEK: "week",
    CALENDAR_TASK_THIS_WEEK: "this-week",
    CALENDAR_TASK_NEXT_WEEK: "next-week",
    **{f"calendar: {day}": day for day in CALENDAR_WEEKDAYS},
}


def calendar_window_for_task(text: str) -> str | None:
    """Resolve a fixed read alias or one validated ISO date to a day window."""
    raw = str(text or "").strip()
    if raw in CALENDAR_WINDOW_FOR_TASK:
        return CALENDAR_WINDOW_FOR_TASK[raw]
    import calendar_windows
    match = re.fullmatch(r"calendar: (\d{4}-\d{2}-\d{2})", raw)
    if match and calendar_windows.valid_date_key(match.group(1)):
        return match.group(1)
    range_match = re.fullmatch(r"calendar: (\d{4}-\d{2}-\d{2}\.\.\d{4}-\d{2}-\d{2})", raw)
    if range_match and calendar_windows.valid_range_key(range_match.group(1)):
        return range_match.group(1)
    return None


def calendar_search_query_for_task(text: str) -> str | None:
    """Return one bounded plain-text event-search query from a task command."""
    raw = str(text or "").strip()
    match = re.fullmatch(r"calendar: search (.{3,120})", raw, re.IGNORECASE)
    if not match:
        return None
    query = re.sub(r"\s+", " ", match.group(1)).strip(" \t\r\n?.!,;")
    if (len(query) < 3 or len(query) > 120
            or any(ord(ch) < 32 for ch in query)):
        return None
    return query


def calendar_task_supported(text: str) -> bool:
    return (calendar_window_for_task(text) is not None
            or calendar_search_query_for_task(text) is not None)


def calendar_search_query_variants(query: str) -> tuple[str, ...]:
    """Return spelling variants for common joined/split heartworm wording."""
    query = re.sub(r"\s+", " ", str(query or "")).strip()
    variants = [query] if query else []
    if re.search(r"\bheart\s+warm\b", query, re.IGNORECASE):
        variants.append(re.sub(r"\bheart\s+warm\b", "heartworm", query,
                               flags=re.IGNORECASE))
    elif re.search(r"\bheartworm\b", query, re.IGNORECASE):
        variants.append(re.sub(r"\bheartworm\b", "heart warm", query,
                               flags=re.IGNORECASE))
    return tuple(dict.fromkeys(variants))


_CALENDAR_MED_WORDS = frozenset({"med", "meds", "medication", "medications",
                                 "medicine", "medicines", "pill", "pills"})


def _calendar_search_tokens(text):
    text = re.sub(r"\bheart\s+(?:warm|worm)\b", "heartworm",
                  str(text or "").lower())
    text = re.sub(r"['’]s\b", "", text)
    return ["medication" if word in _CALENDAR_MED_WORDS else word
            for word in re.findall(r"[^\W_]+", text)]


def calendar_search_fallback_query(query):
    """One narrower subject query when medication wording yields no hits."""
    tokens = _calendar_search_tokens(query)
    if "medication" not in tokens:
        return None
    subject = [word for word in tokens if word not in {
        "medication", "for", "the", "a", "an"}]
    return " ".join(subject) if subject else None


def calendar_search_fallback_matches(query, event):
    """Keep subject and medication intent; never equate flea and heartworm."""
    wanted = set(_calendar_search_tokens(query)) - {"for", "the", "a", "an"}
    found = set(_calendar_search_tokens(event.get("summary")))
    return wanted.issubset(found)


def resolve_executor(text: str):
    """Parse a leading '<prefix>: ' from task text for executor routing.

    Returns (executor_prefix, task_text, error_word) where:
      - executor_prefix is a key in EXECUTORS, or DEFAULT_EXECUTOR on no match
      - task_text is the text with prefix stripped (or whole text on no match)
      - error_word is None unless an unknown prefix was detected, in which
        case it holds the unknown word and executor_prefix is None

    Known executor prefixes (EXECUTORS) are routed to their script.
    Repo aliases (REPO_ALIASES) are NOT consumed here — they fall through to
    DEFAULT_EXECUTOR so the alias prefix is preserved for resolve_repo inside
    the repo executor's command builder.
    Unknown prefixes that aren't aliases either are rejected.
    Text with no prefix match at all routes to DEFAULT_EXECUTOR."""
    m = EXECUTOR_PREFIX_RE.match(text)
    if m:
        prefix = m.group(1).lower()
        rest = m.group(2)
        if prefix == "glofox":
            # The exact structured Glofox request only; anything else with
            # the glofox prefix is an unknown task and is rejected.
            if rest.strip() == GLOFOX_SCHEDULE_REQUEST:
                return "glofox", GLOFOX_SCHEDULE_REQUEST, None
            return None, None, "glofox"
        if prefix == "level6":
            # The TWO structured Level 6 commands — ``weekly`` (the pinned
            # Facebook capture) and ``calendar`` (the deterministic calendar
            # week read). Any other level6 task is unknown and rejected
            # (never routed to a default executor, which would run it
            # against the repo).
            if rest.strip() == LEVEL6_WEEKLY_REQUEST:
                return "level6", LEVEL6_WEEKLY_REQUEST, None
            if rest.strip() == LEVEL6_CALENDAR_REQUEST:
                return "level6", LEVEL6_CALENDAR_REQUEST, None
            return None, None, "level6"
        if prefix == "calendar":
            # Fixed ranges, a validated ISO date, or one bounded text search;
            # every other request is rejected rather than running in a repo.
            candidate = f"calendar: {rest.strip().lower()}"
            if calendar_task_supported(candidate):
                return "calendar", candidate, None
            return None, None, "calendar"
        if prefix in EXECUTORS:
            return prefix, rest, None
        # Repo aliases pass through to default executor with full text intact
        # so resolve_repo can strip the alias inside build_command.
        if prefix in REPO_ALIASES:
            return DEFAULT_EXECUTOR, text, None
        return None, None, prefix  # unknown prefix → rejection
    return DEFAULT_EXECUTOR, text, None


# Natural-language aliases are deliberately narrow and deterministic. They
# only apply to a bound Calendar Bot; explicit command namespaces continue to
# use the byte-exact parser above. Creation verbs are excluded so a request
# like "add dentist tomorrow" can never become a read.
_NATURAL_CREATE_RE = re.compile(
    r"^\s*(?:create|add|schedule|book|reserve|make|set\s+up|put)\b",
    re.IGNORECASE,
)

#: Destructive / editing verbs. A request that STARTS with one of these is an
#: intent to CHANGE the calendar, never a request to READ the schedule, so it
#: must never be routed to a Level 6 read handler.
_NATURAL_MUTATE_RE = re.compile(
    r"^\s*(?:create|add|schedule|book|reserve|make|set\s+up|put|"
    r"remove|delete|cancel|drop|clear|erase|edit|update|move|rename|"
    r"reschedule|change)\b",
    re.IGNORECASE,
)

#: A Level 6 EVENT TITLE (``Level 6 Workout: ...``) names ONE calendar event.
#: Quoting such a title is never a request for the weekly schedule, so it may
#: never invoke the Level 6 handler.
_LEVEL6_EVENT_TITLE_RE = re.compile(r"level\s*6\s+workout\s*:", re.IGNORECASE)


def natural_calendar_command(text: str) -> str | None:
    """Map an unprefixed calendar question to a bounded read window."""
    raw = str(text or "").strip()
    low = re.sub(r"\s+", " ", raw.lower().replace("’", "'"))
    low = re.sub(r"\bcalender\b", "calendar", low)
    import cal_writer, cal_editor
    if not low or _NATURAL_MUTATE_RE.match(cal_writer.request_text(low)) or cal_writer.create_shaped(low) or cal_editor.update_shaped(low):
        return None
    if re.match(r"^(?:calendar|level6)\s*:", low):
        return None
    # A public event search is not evidence of personal calendar intent.
    # Require a calendar reference or owned schedule/events; leave broad
    # location/event discovery to the coordinator's reasoning/tools.
    calendarish = bool(re.search(
        r"\b(?:(?:my|our|your|their|the|owner(?:'s)?)\s+(?:calendar|schedule)|"
        r"(?:my|our|your|their|owner(?:'s)?)\s+(?:events?|appointments?|plans?))\b", low
    ))
    if re.search(r"\b(?:level\s*6|level6)\b", low) and not calendarish:
        return None
    direct_today = bool(re.search(
        r"\b(?:what(?:'s| is)?|show|read|list|check|tell me|do i have)"
        r"\s+(?:on\s+)?(?:my\s+)?today\b", low
    ))
    direct_tomorrow = bool(re.search(
        r"\b(?:what(?:'s| is)?|show|read|list|check|tell me|do i have)"
        r"\s+(?:on\s+)?(?:my\s+)?tomorrow\b", low
    ))
    if direct_today or (calendarish and re.search(r"\btoday\b", low)):
        return CALENDAR_TASK_TODAY
    if direct_tomorrow or (calendarish and re.search(r"\btomorrow\b", low)):
        return CALENDAR_TASK_TOMORROW
    # A complete date-shaped read uses exactly one day. Do not extract a
    # date from arbitrary prose or accept multiple dates/trailing instructions.
    dated = re.fullmatch(
        r"(?:what(?:'s| is|s)? on (?:my|the) calendar|"
        r"(?:show|read|list|check) (?:me )?(?:my|the) calendar) "
        r"(?:(?:on|for) )?(?P<date>.+?)[?.]?", low)
    if dated:
        import calendar_windows
        key = (calendar_windows.named_range_key(dated.group("date"))
               or calendar_windows.named_date_key(dated.group("date")))
        if key:
            return f"calendar: {key}"
    # A named weekday means the next occurrence within seven days. Require a
    # read-shaped request and a calendar noun; do not infer dates from prose.
    if calendarish and re.match(r"^(?:what(?:'s|s)?|show|read|list|check|tell|do i have)\b", low):
        for day in CALENDAR_WEEKDAYS:
            bare_day_read = re.fullmatch(
                r"(?:what(?:'s| is|s)? on (?:my|the) calendar|"
                r"(?:show|read|list|check) (?:me )?(?:my|the) calendar) "
                + day + r"[?.]?", low)
            if bare_day_read or re.search(r"\b(?:on|for|this|next)\s+" + day + r"\b", low):
                return f"calendar: {day}"
    if re.search(r"\b(?:this|current|upcoming|next)\s+week\b|\bthis week\b", low):
        if calendarish or re.fullmatch(
                r"what do i have (?:(?:this|current|upcoming|next) )?week[?.]?", low):
            if re.search(r"\bnext\s+week\b", low):
                return CALENDAR_TASK_NEXT_WEEK
            if re.search(r"\b(?:this|current)\s+week\b", low):
                return CALENDAR_TASK_THIS_WEEK
            return CALENDAR_TASK_WEEK
    # An unqualified lookup means the next seven days. Keep the whole phrase
    # bounded so a request for an unsupported date/month cannot silently be
    # answered with a different window.
    if calendarish and re.fullmatch(
            r"(?:what(?:'s| is|s)? on my calendar|"
            r"what (?:events? )?(?:are|is) on my calendar|"
            r"(?:show|read|list|check) (?:me )?my calendar"
            r"(?: and (?:return|show|list|tell me) .*)?)"
            r"[?.]?", low):
        return CALENDAR_TASK_WEEK
    return None


_CALENDAR_SEARCH_PATTERNS = (
    re.compile(
        r"^(?:(?:can|could) you )?(?:please )?"
        r"(?:look over|look through|search|check) (?:my |the )?calendar "
        r"for (?:any mention of |mentions of |anything about )?(?P<query>.+)$",
        re.IGNORECASE),
    re.compile(
        r"^(?:(?:can|could) you )?(?:please )?"
        r"(?:look up|search|find|check) "
        r"(?:anything|(?:any )?(?:calendar )?(?:events?|appointments?)) "
        r"(?:on|in) (?:the |my )?calendar "
        r"(?:for|about|matching) (?P<query>.+)$",
        re.IGNORECASE),
    re.compile(
        r"^(?:look up|search|find|check) (?:my )?calendar "
        r"(?:events?|appointments?) (?:for|about|matching) (?P<query>.+)$",
        re.IGNORECASE),
    re.compile(
        r"^(?:look up|search|find|check) (?:my )?"
        r"(?:events?|appointments?) (?:for|about|matching) (?P<query>.+)$",
        re.IGNORECASE),
    re.compile(r"^(?:when is|when are) (?P<query>.+)$", re.IGNORECASE),
)


def natural_calendar_search_command(text: str) -> str | None:
    """Normalize an explicit event lookup to one bounded Calendar Reader task."""
    raw = re.sub(r"\s+", " ", str(text or "").strip())
    import cal_writer
    if (not raw or _NATURAL_MUTATE_RE.match(cal_writer.request_text(raw))
            or raw.lower().startswith(("calendar:", "level6:"))):
        return None
    status = re.fullmatch(
        r"(?:i\s+thought|i\s+though|didn't|haven't|have|did)\s+(?:we|you)\s+"
        r"(?:already\s+)?(?:added|add|scheduled|schedule|created|create)\s+"
        r"(?:my\s+|the\s+)?(?P<query>[\w '’-]+?)\s+(?:to|on|in)\s+my\s+calend[ae]r[?.!]?",
        raw, re.I)
    if status:
        query = status['query'].strip()
        if query.lower() in {'events', 'appointments', 'them', 'those', 'these'}:
            return CALENDAR_TASK_WEEK
        if query.lower() == 'workouts':
            query = 'workout'
        if 3 <= len(query) <= 120:
            return f"calendar: search {query}"
    for pattern in _CALENDAR_SEARCH_PATTERNS:
        match = pattern.fullmatch(raw.rstrip("?.!"))
        if not match:
            continue
        query = re.sub(r"\s+", " ", match.group("query")).strip(" \t\r\n?.!,;")
        query = re.sub(
            r"\s+and\s+(?:tell|show|list|give) me\b.*$", "", query,
            flags=re.IGNORECASE).strip()
        if (len(query) < 3 or len(query) > 120
                or any(ord(ch) < 32 for ch in query)):
            return None
        return f"calendar: search {query}"
    return None


def natural_level6_preview_command(text: str) -> str | None:
    """Recognize a current-week workout draft; never authorize delivery."""
    low = re.sub(r"\s+", " ", str(text or "").strip().lower().replace("’", "'"))
    low = re.sub(r"#l6 workout\b", "#l6workout", low)
    if low in (LEVEL6_MESSAGE_PREVIEW_TASK_TEXT.lower(),
               "#" + LEVEL6_MESSAGE_PREVIEW_TASK_TEXT.lower()):
        return LEVEL6_MESSAGE_PREVIEW_TASK_TEXT
    if not re.match(
            r"(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
            r"(?:preview|draft|prepare|show|give|#l6workout)\b", low):
        return None
    if not re.search(r"#l6workout\b|\blevel\s*6\b", low):
        return None
    if not re.search(r"#l6workout\b|\bworkouts?\b", low):
        return None
    if not re.search(r"\b(?:preview|draft|prepare)\b", low):
        return None
    if re.search(r"\b(?:don't|do not|never|without)\s+(?:a\s+)?(?:preview|draft|prepare)\b", low):
        return None
    # The executor owns the current week. Do not silently discard a request
    # for another week or a caller-supplied date.
    if re.search(r"\b(?:next|last|previous|following)\s+week\b|\b\d{4}-\d{2}-\d{2}\b", low):
        return None
    if not re.search(r"\b(?:preview|draft)\b", low):
        # Preparing is a draft only when delivery is not requested.
        delivery = re.sub(r"\b(?:don't|do not|never)\s+send\b", "", low)
        if re.search(r"\b(?:send|sending|deliver|post)\b", delivery):
            return None
    return LEVEL6_MESSAGE_PREVIEW_TASK_TEXT


def natural_level6_calendar_command(text: str) -> str | None:
    """Map an explicit Level 6 WORKOUT/SCHEDULE request to its fixed read.

    STRICT: only a request to SEE the Level 6 schedule/week routes here. A
    destructive/editing request (starting with remove/delete/cancel/...), or
    text that merely QUOTES a Level 6 event title (``Level 6 Workout: ...``),
    is not a schedule request and fails closed -- so e.g. "Remove this from
    calendar Level 6 Workout: Lower Body Pyramid Sets" can never invoke the
    Level 6 handler.
    """
    raw = str(text or "").strip()
    low = re.sub(r"\s+", " ", raw.lower())
    import cal_writer, cal_editor
    if not low or _NATURAL_MUTATE_RE.match(low) or cal_writer.create_shaped(low) or cal_editor.update_shaped(low):
        return None
    if _LEVEL6_EVENT_TITLE_RE.search(low):
        return None
    if re.search(r"\b(?:level\s*6|level6)\b", low) and re.search(
            r"\b(?:workout|workouts|schedule|week|calendar)\b", low):
        return LEVEL6_CALENDAR_TASK_TEXT
    return None


# ---------------------------------------------------------------------------
# Gmail read namespace — the smallest, bounded, natural-language route into
# the read-only Gmail connector (connectors.GmailRead). Two canonical forms
# ONLY:
#
#   * ``gmail: search [<query>]``  — a bounded mail search (query optional)
#   * ``gmail: message <id>``      — ONE message's safe headers, by exact id
#
# There is NO send, delete, archive, label, or modify form: a mail ACTION
# never becomes a read (fail closed). The query and id are derived
# deterministically from the user's text and strictly bounded; nothing is
# guessed, compiled, or forwarded to the provider.
# ---------------------------------------------------------------------------
GMAIL_TASK_SEARCH = "gmail: search"
GMAIL_TASK_MESSAGE = "gmail: message"
#: The bounded continuation form ``gmail: more <page_token> [<query>]`` — the
#: next page of the SAME bounded search, keyed by Gmail's opaque
#: ``nextPageToken``. The token leads (whitespace-free) so the bounded query
#: that follows is unambiguous; nothing is guessed or forwarded.
GMAIL_TASK_MORE = "gmail: more"
#: Full-message READ: ONE message's bounded, readable BODY, by exact id
#: (``gmail: read id <id>``) or resolved from a bounded SEARCH that must match
#: EXACTLY ONE message (``gmail: read <query>``). An ambiguous multi-match
#: search fails closed (the numbered candidates are returned to pick from);
#: there is no "guess the newest" behaviour here.
GMAIL_TASK_READ = "gmail: read"
#: The "latest match" READ: the newest message for an optional bounded query
#: (``gmail: latest [<query>]``). DETERMINISTIC -- it always takes the first
#: (newest) hit, so it never has to disambiguate.
GMAIL_TASK_LATEST = "gmail: latest"

#: The bounded query ceiling (characters).
_GMAIL_QUERY_MAX = 200
#: The bounded message-id ceiling (characters); the connector re-validates.
_GMAIL_MESSAGE_ID_MAX = 512
#: The bounded opaque page-token ceiling (characters); the connector re-validates.
_GMAIL_PAGE_TOKEN_MAX = 1024

#: Mail WRITE / ACTION verbs. A request that STARTS with one of these is an
#: intent to CHANGE mail (or an implicit send), never a request to READ it —
#: and there is no write surface to reach, so it fails closed.
_GMAIL_MUTATE_RE = re.compile(
    r"^\s*(?:please\s+)?(?:can\s+you\s+|could\s+you\s+|would\s+you\s+)?"
    r"(?:send|sent|reply|respond|forward|fwd|compose|draft|write|"
    r"delete|remove|trash|archive|label|unlabel|mark|mute|star|unstar|"
    r"move|file|filter|block|unsubscribe|report|spam)\b",
    re.IGNORECASE,
)

#: A mail noun must be present — a request with no mail object is not a Gmail
#: read (so a stray "find the config" never routes here).
_GMAIL_NOUN_RE = re.compile(
    r"\b(?:gmail|e-?mails?|mails?|messages?|inbox|mailbox)\b", re.IGNORECASE)

# A mail noun alone is not a read intent: planning/code feedback can discuss
# message text, senders and email without asking to open the owner's mailbox.
# Explicit gmail: commands are handled before this natural-language gate.
_GMAIL_LOOKUP_RE = re.compile(
    r"^\s*(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+)?"
    r"(?:find|search|look\s+(?:up|for|through|at)|lookup|locate|fetch|retrieve|"
    r"read|open|view|display|show|see|list|check|get|tell\s+me|give\s+me|"
    r"what(?:['’]s|s)?|when|where|who|how|do\s+I\s+have|"
    r"did\s+I\s+(?:receive|get)|have\s+I\s+received|use)\b",
    re.IGNORECASE,
)

#: An explicit "message id <x>" / "id <x>" reference. The captured value is
#: taken from the ORIGINAL text (ids are case-sensitive) and must contain a
#: digit so an ordinary word is never mistaken for an id.
_GMAIL_MESSAGE_ID_RE = re.compile(
    r"\b(?:message|e-?mail|mail)\s+id\s+([A-Za-z0-9_-]{8,%d})\b"
    % _GMAIL_MESSAGE_ID_MAX, re.IGNORECASE)
_GMAIL_ID_RE = re.compile(
    r"\bid\s+([A-Za-z0-9_-]{8,%d})\b" % _GMAIL_MESSAGE_ID_MAX, re.IGNORECASE)

#: A "show 5 more" CONTINUATION of the last search — a verb or a number must
#: accompany "more", so a bare "more" is never hijacked. This is deliberately
#: NOT a fresh search: it can only resolve against the conversation's stored
#: next page (and fails closed when there is none).
_GMAIL_MORE_RE = re.compile(
    r"^(?:please\s+)?(?:(?:can|could)\s+you\s+)?"
    r"(?:(?:show|see|get|list|read|display|give)\s+(?:me\s+)?(?:the\s+)?"
    r"(?:next\s+)?(?:\d+\s+)?|(?:next\s+)?(?:\d+\s+))"
    r"more(?:\s+(?:emails?|e-?mails?|mails?|messages?|results?))?\s*$",
    re.IGNORECASE)

#: A full-message READ request: it LEADS with a read/open/view/display verb.
#: Used only to route a body-shaped request; a header-only
#: ("subject"/"header"/"sender") request is excluded below so it keeps
#: resolving to a bounded search, and "show ..." stays a header/search request.
_GMAIL_READ_RE = re.compile(
    r"^\s*(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?"
    r"(?:read|open|view|display)\b", re.IGNORECASE)

#: A "find/get/locate the email|<message>" ONE-message request: "find the email
#: from Wake Christian about the 4th grade field trip". Distinct from a plural
#: "find emails ..." search: it names a SINGLE "the email"/"the message", so it
#: is body-shaped (reads the resolved message). "show ..." is deliberately
#: excluded so a header/search ("show the subject/...") keeps its old routing.
_GMAIL_FIND_ONE_RE = re.compile(
    r"^\s*(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?"
    r"(?:find|locate|fetch|get|retrieve)\s+(?:me\s+)?(?:the\s+)"
    r"(?:e-?mail|message)\b", re.IGNORECASE)

#: A "newest match" cue. When present, the read is DETERMINISTIC (the first/
#: newest hit) and needs no disambiguation.
_GMAIL_LATEST_RE = re.compile(
    r"\b(?:latest|newest|most\s+recent|recent|last)\b", re.IGNORECASE)

# A quantity next to a recency cue is a read limit, not a search term.
# Keep ordinary numbers in subjects, senders and explicit provider queries.
_GMAIL_COUNT_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_GMAIL_COUNT_RE = re.compile(
    r"\b(?:(?P<before>\d+|one|two|three|four|five)\s+"
    r"(?:latest|newest|most\s+recent|recent|last)|"
    r"(?:latest|newest|most\s+recent|recent|last)\s+"
    r"(?P<after>\d+|one|two|three|four|five))\s+"
    r"(?:e-?mails?|messages?|mails?)\b", re.IGNORECASE)


def _gmail_latest_args(text):
    """Parse the optional bounded --limit option; old queries stay literal."""
    query = text[len(GMAIL_TASK_LATEST):].strip()
    limit = 1
    if query.startswith('--limit'):
        match = re.fullmatch(r'--limit ([1-5])(?: (.+))?', query)
        if not match:
            return None
        limit, query = int(match[1]), match[2] or ''
    if len(query) > _GMAIL_QUERY_MAX or '\n' in query or '\r' in query:
        return None
    return limit, query

#: A header-only request ("subject"/"header"/"sender"): it is a bounded search,
#: never a body read, so the read-verb route leaves it to the search path.
_GMAIL_METADATA_RE = re.compile(
    r"\b(?:subject|headers?|sender)\b", re.IGNORECASE)

#: A numbered SELECTION of the conversation's last search ("read number 2",
#: "open #2", "show email 3"). Resolved against the stored hit ids, and a
#: missing/out-of-range selection fails closed.
_GMAIL_SELECT_RE = re.compile(
    r"^\s*(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?"
    r"(?:read|open|view|display|show|see|get)\s+"
    r"(?:me\s+)?(?:the\s+)?"
    r"(?:number|no\.?|#|item|message|e-?mail|email|mail)?\s*"
    r"(\d{1,3})\s*$", re.IGNORECASE)

#: Filler that is never part of a search query. Stripped token-by-token from a
#: free-form request so only the meaningful terms survive.
_GMAIL_QUERY_STOPWORDS = frozenset({
    "the", "my", "me", "all", "any", "some", "this", "that", "these",
    "those", "of", "and", "or", "in", "on", "to", "with", "for", "from",
    "about", "please", "can", "could", "would", "you", "show", "find",
    "search", "look", "looking", "get", "list", "read", "display", "check",
    "see", "view", "open", "emails", "email", "e-mail", "mails",
    "mail", "messages", "message", "inbox", "mailbox", "gmail", "subject",
    "sender", "date", "dates", "header", "headers", "sent", "who", "what",
    "which", "is", "are", "was", "were", "do", "does", "did", "i", "have",
    "send", "give", "latest", "newest", "recent", "last",
})


def _bound_gmail_query(query: str) -> str:
    """Collapse, trim, and bound a derived search query."""
    q = re.sub(r"\s+", " ", str(query or "")).strip()
    q = q.strip("?.!,;:")
    # Unwrap prose quotes only when they enclose the whole query. Preserve
    # internal operator quotes such as subject:"Field Trip reminders".
    if len(q) >= 2 and (q[0], q[-1]) in {('"', '"'), ("'", "'"), ('‘', '’'), ('“', '”')}:
        q = q[1:-1].strip()
    if len(q) > _GMAIL_QUERY_MAX:
        q = q[:_GMAIL_QUERY_MAX].strip()
    return q


#: The bounded FOCUS-ANCHOR operator: an optional ``focus "<topic>"`` suffix on
#: a ``gmail: read ...`` form. The term RETAINS the search intent that produced
#: a result set so that a NUMBERED SELECTION ("read number 1") can return the
#: bounded RELEVANT SECTION around the original topic instead of the whole
#: newsletter. The anchor is a bounded, quoted TOPICAL phrase: it names NO new
#: provider call, NO recipient, and NO scope -- it only guides a deterministic
#: section extraction over a body the connector already redacted and bounded.
GMAIL_FOCUS_OP = "focus"
#: The bounded focus-anchor ceiling (characters); the anchor re-validates.
_GMAIL_FOCUS_MAX = _GMAIL_QUERY_MAX

#: The bounded ENRICHMENT operator: an optional ``siblings "<id>,<id>"`` suffix
#: on a ``gmail: read id`` form. It names the OTHER already-matching hits of the
#: SAME bounded search that produced a numbered selection, so a focused,
#: event-like read can fill a missing time/location from another matching
#: newsletter WITHOUT a second search. Every id re-validates and the count is
#: capped, so it widens NO result-set, body, or provider bound.
GMAIL_SIBLINGS_OP = "siblings"

#: A bounded relevant-section extractor's tuning (all pure character counts over
#: the already-bounded, tag-free body -- nothing here widens any body bound).
_GMAIL_FOCUS_MIN_BODY = 600       # a short message is shown whole (no extract)
_GMAIL_FOCUS_EXCERPT_MAX = 1500   # the ceiling on a focused excerpt
_GMAIL_FOCUS_MAX_CANDIDATES = 6   # the most blocks scored for one selection
#: The relevance floor: a section is trustworthy only when the anchor carries at
#: least two topical terms AND the whole phrase appears intact, so neither a
#: stray single-word overlap nor a scattered multi-term coincidence in a long
#: newsletter ever collapses the read onto unrelated prose.
_GMAIL_FOCUS_MIN_TERMS = 2
_GMAIL_COVERAGE_BONUS = 4.0
_GMAIL_FOCUS_MIN_SCORE = 4.5      # below this no section is trustworthy
_GMAIL_FOCUS_MAX_BLOCK = 700      # a single block is split past this

#: Tokens that never anchor a topical focus. Kernt from the search stopwords,
#: plus the SENDER-relative filler a "from <name>" clause contributes: a sender
#: is preserved as a Gmail operator, NEVER as a topical anchor term, so a focus
#: narrows on "4th grade field trip", not on "Wake Christian".
_GMAIL_FOCUS_STOPWORDS = frozenset(_GMAIL_QUERY_STOPWORDS) | frozenset({
    "wake", "christian", "school", "academy", "org", "com", "edu",
})

#: A monthly/relative TAIL that is prose filler, not a topical anchor. A month
#: NAME or a 4-digit year is kept (it is a real topical term: "Oct" disambiguates
#: newsletters); only generic connectives are dropped.
_GMAIL_FOCUS_GENERIC = frozenset({
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
    "sunday", "week", "weekly", "month", "monthly", "daily", "today",
    "tomorrow", "yesterday", "ahead", "upcoming", "reminder", "reminders",
    "news", "newsletter", "bulletin", "update", "updates", "edition",
})

#: Gmail operators / search qualifiers that are never a topical term. Stripped
#: (with their value) before the topical terms are derived.
_GMAIL_OPERATOR_RE = re.compile(
    r"\b(?:from|to|cc|bcc|subject|label|category|older|newer|after|before|"
    r"has|is|in|filename|list|deliveredto|size|larger|smaller)\s*:"
    r"(\"[^\"]*\"|\S+)?", re.IGNORECASE)


def _gmail_topical_terms(query) -> list[str]:
    """The distinct TOPICAL terms of a search query (operators/senders dropped).

    Deterministic, bounded, and conservative: Gmail operators (``from:`` ...
    and their value), quoted phrases' quote marks, and a small stopword set
    (plus generic prose filler) are removed, so "from:\\"Wake Christian\\" \\"4th
    grade field trip Oct\\"" yields ``["4th", "grade", "field", "trip",
    "oct"]`` -- the sender is NEVER a topical anchor. Order is preserved and
    duplicates are dropped; the result is bounded to a safe term count.
    """
    raw = re.sub(r"\s+", " ", str(query or "")).strip()
    if not raw:
        return []
    raw = _GMAIL_OPERATOR_RE.sub(" ", raw)
    terms: list[str] = []
    seen: set[str] = set()
    for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9'&./-]*", raw):
        t = tok.strip(".'&-/")
        low = t.lower()
        if not t:
            continue
        if low in _GMAIL_FOCUS_STOPWORDS or low in _GMAIL_FOCUS_GENERIC:
            continue
        if low in seen:
            continue
        seen.add(low)
        terms.append(t)
        if len(terms) >= 8:
            break
    return terms


def _gmail_focus_anchor(query) -> str:
    """A bounded, quote-free focus phrase derived from a search query, or "".

    The anchor is the SPACE-JOINED topical terms of *query* (operators and
    sender text removed) so a numbered selection carries the TOPIC that found
    the message without re-sending a provider operator or a sender name. An
    empty result means there is no trustworthy topical intent to anchor on
    (the caller then keeps the full-message behavior).
    """
    terms = _gmail_topical_terms(query)
    anchor = " ".join(terms).strip()
    anchor = anchor.replace('"', "").replace("\n", " ").strip()
    if len(anchor) > _GMAIL_FOCUS_MAX:
        anchor = anchor[:_GMAIL_FOCUS_MAX].strip()
    return anchor


def _gmail_focus_suffix(anchor) -> str:
    """`` focus "<anchor>"`` for a bounded read form, or "" (nothing to anchor)."""
    a = str(anchor or "").replace('"', "").replace("\n", " ").strip()
    if not a or len(a) > _GMAIL_FOCUS_MAX:
        return ""
    return f' {GMAIL_FOCUS_OP} "{a}"'


def _gmail_siblings_suffix(ids) -> str:
    """`` siblings "<id>,<id>"`` for a bounded read form, or "" (nothing valid).

    Every id re-validates (bounded, single-token, comma-free), duplicates and
    invalid ids are dropped, and the list is capped at
    :data:`_GMAIL_ENRICH_MAX_SIBLINGS` -- so the clause can never widen the
    result set it names.
    """
    parts: list[str] = []
    for raw in (ids or []):
        s = str(raw or "").strip()
        if (not s or len(s) > _GMAIL_MESSAGE_ID_MAX
                or any(ch.isspace() for ch in s) or "," in s or '"' in s):
            continue
        if s not in parts:
            parts.append(s)
        if len(parts) >= _GMAIL_ENRICH_MAX_SIBLINGS:
            break
    if not parts:
        return ""
    return f' {GMAIL_SIBLINGS_OP} "' + ",".join(parts) + '"'


def _split_gmail_read_suffix(rest: str):
    """Split a read form's *rest* into ``(payload, anchor, siblings, ok)``.

    *rest* is the text after ``gmail: read [id]``. Two OPTIONAL, trailing,
    bounded, quote-delimited suffixes may follow it: ``focus "<anchor>"`` (the
    topical intent that produced a selection) and ``siblings "<id>,<id>"`` (the
    OTHER already-matching hits, for a bounded enrichment pass). Both are
    validated here so neither can be confused with the payload. *ok* is False on
    a malformed/over-bounded suffix (a fail-closed signal the caller maps to
    ``None``); ``anchor`` is ``""`` and ``siblings`` ``[]`` when absent.
    """
    text = str(rest or "").strip()
    siblings: list[str] = []
    m = re.search(r"\s+" + re.escape(GMAIL_SIBLINGS_OP) + r"\s+(.+)$", text)
    if m:
        text = text[:m.start()].strip()
        raw = m.group(1).strip()
        if not (len(raw) >= 2 and raw.startswith('"') and raw.endswith('"')):
            return text, "", [], False
        csv = raw[1:-1]
        if not csv or "\n" in csv or '"' in csv:
            return text, "", [], False
        parts = [p.strip() for p in csv.split(",") if p.strip()]
        if (not parts or len(parts) > _GMAIL_ENRICH_MAX_SIBLINGS
                or any(len(p) > _GMAIL_MESSAGE_ID_MAX
                       or any(ch.isspace() for ch in p) for p in parts)):
            return text, "", [], False
        seen: set[str] = set()
        for p in parts:
            if p not in seen:
                seen.add(p)
                siblings.append(p)
    anchor = ""
    m = re.search(r"\s+" + re.escape(GMAIL_FOCUS_OP) + r"\s+(.+)$", text)
    if m:
        raw = m.group(1).strip()
        payload = text[:m.start()].strip()
        if not (len(raw) >= 2 and raw.startswith('"') and raw.endswith('"')):
            return payload, "", [], False
        anchor = raw[1:-1]
        if (not anchor or len(anchor) > _GMAIL_FOCUS_MAX
                or "\n" in anchor or '"' in anchor):
            return payload, "", [], False
        text = payload
    return text, anchor, siblings, True


def _split_gmail_focus(rest: str):
    """Compat wrapper: ``(payload, anchor, ok)`` (see _split_gmail_read_suffix)."""
    payload, anchor, _siblings, ok = _split_gmail_read_suffix(rest)
    return payload, anchor, ok


#: Where a multi-word SENDER phrase ends: an explicit topic introducer, or a
#: Gmail operator token ("has:attachment"), or a bare connective. Deliberately
#: conservative so a sender is never conflated with the topic.
_SENDER_CUT_RE = re.compile(
    r"\s+(?:about|regarding|concerning|re|subject|containing|matching|"
    r"has|is|was|for|with)\b",
    re.IGNORECASE)

#: An explicit topic introducer for the topic HALF of a request.
_GMAIL_TOPIC_RE = re.compile(
    r"\b(?:subject|about|regarding|containing|matching|concerning)\s+(.+)$",
    re.IGNORECASE)


def _gmail_sender_phrase(text: str):
    """The bounded sender/organization phrase after "from", or None.

    Multi-word senders are preserved ("from Wake Christian" -> ``Wake
    Christian``); a header-only "from of this message" (whose first real token
    is a stopword) yields None so it is never mistaken for a sender. Bounded to
    at most four name tokens, and cut at an explicit topic introducer or a
    Gmail operator token.
    """
    m = re.search(r"\bfrom\s+(.+)$", text, re.IGNORECASE)
    if not m:
        return None
    rest = m.group(1).strip()
    cut = _SENDER_CUT_RE.search(rest)
    if cut:
        rest = rest[:cut.start()]
    rest = re.sub(r"^(?:the|a|an)\s+", "", rest, flags=re.IGNORECASE)
    tokens = [t for t in re.findall(r"[A-Za-z0-9_.@\-]+", rest) if ":" not in t]
    tokens = tokens[:4]
    if not tokens or tokens[0].lower() in _GMAIL_QUERY_STOPWORDS:
        return None
    return " ".join(tokens)


def _gmail_topic_phrase(text: str):
    """The bounded explicit topic phrase (subject/about/regarding/...), or None."""
    m = _GMAIL_TOPIC_RE.search(text)
    if not m:
        return None
    topic = _bound_gmail_query(m.group(1))
    return topic or None


def _gmail_from_term(sender: str) -> str:
    """``from:<sender>`` as a Gmail operator (quoted when multi-word)."""
    sender = str(sender or "").replace('"', "").strip()
    if re.search(r"\s", sender):
        return f'from:"{sender}"'
    return f"from:{sender}"


def _gmail_quote_phrase(topic: str) -> str:
    """A topic phrase, quoted when it is multi-word (a Gmail phrase search)."""
    topic = str(topic or "").replace('"', "").strip()
    return f'"{topic}"' if " " in topic else topic


def _gmail_query_from(text: str) -> str:
    """Derive a bounded Gmail search query from *text* (may be empty).

    Deterministic and conservative. When BOTH a sender/organization ("from
    Wake Christian") and an explicit topic ("about the 4th grade field trip")
    are present, the TWO are combined so neither intent is dropped. Otherwise:
    Gmail's ``from:`` operator for a lone sender, the topic phrase alone, then a
    "for <x>" clause, then a stopword-stripped remainder. Returns "" for a
    header-only request (nothing meaningful to search for) — the caller maps
    that to a bounded read of the most recent mail.
    """
    sender = _gmail_sender_phrase(text)
    topic = _gmail_topic_phrase(text)
    # 1. sender + topic ("find/read the email from Wake Christian about ...").
    if sender and topic:
        # Bound by length ONLY: _bound_gmail_query strips enclosing quotes,
        # which would corrupt the constructed phrase search's closing quote.
        combined = f"{_gmail_from_term(sender)} {_gmail_quote_phrase(topic)}"
        if len(combined) > _GMAIL_QUERY_MAX:
            combined = combined[:_GMAIL_QUERY_MAX].strip()
        return combined
    # 2. a lone sender -> Gmail's from: operator.
    if sender:
        return _bound_gmail_query(_gmail_from_term(sender))
    # 3. a lone topic phrase (about/subject/regarding/containing/matching).
    if topic:
        return _bound_gmail_query(topic)
    # 4. "search my email for Tesla".
    m = re.search(r"\bfor\s+(.+)$", text, re.IGNORECASE)
    if m:
        return _bound_gmail_query(m.group(1))
    # 5. Whatever meaningful tokens remain (a header-only request yields "").
    # A question contraction is filler, not the leftover search token "s".
    # Normalize only the leading question here; explicit sender/topic/for
    # queries above retain their literal text (including a real query for s).
    remainder = re.sub(r"^\s*what(?:['’]s|s)\b", "what is", text,
                       flags=re.IGNORECASE)
    tokens = re.findall(r"[A-Za-z0-9_.@\-]+", remainder)
    kept = [t for t in tokens if t.lower() not in _GMAIL_QUERY_STOPWORDS]
    return _bound_gmail_query(" ".join(kept))


def natural_gmail_more(text: str) -> bool:
    """True when *text* is a bounded "show 5 more" CONTINUATION request.

    A continuation is never a fresh search and never a mail action: it can
    only resolve against the conversation's stored next page. A mail WRITE
    verb ("send more emails") is rejected here too.
    """
    low = re.sub(r"\s+", " ", str(text or "").strip())
    if not low:
        return False
    if _GMAIL_MUTATE_RE.match(low):
        return False
    return bool(_GMAIL_MORE_RE.match(low))


def natural_gmail_select(text: str) -> int | None:
    """Return the 1-based index of a numbered mail selection, or None.

    A selection names a hit of the conversation's LAST search ("read number
    2", "open #2", "show email 3"). It is resolved against the stored hit ids
    by the caller; an out-of-range or absent selection fails closed there.
    """
    m = _GMAIL_SELECT_RE.match(str(text or ""))
    if not m:
        return None
    try:
        n = int(m.group(1))
    except (TypeError, ValueError):
        return None
    return n if n >= 1 else None


def natural_mailbox_command(text: str) -> str | None:
    """Recognize a direct inbox check without treating its name as a topic.

    This only narrows the selected readers. The executor resolves the provider
    or exact address against the owner's current selection; it never enables a
    different account. Sender/topic requests keep the ordinary mail grammar.
    """
    match = re.fullmatch(
        r"\s*(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?"
        r"(?P<verb>check|read|open|show|list|search)\s+(?:my\s+|the\s+)?"
        r"(?P<mailbox>zoho(?:\s+mail)?|gmail|agentmail|"
        r"[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
        r"(?:\s+(?:inbox|mailbox|e-?mails?|messages?))?"
        r"(?:\s+again)?\s*[.!?]?\s*", str(text or ""), re.IGNORECASE)
    if not match:
        return None
    mailbox = re.sub(r'\s+', ' ', match['mailbox']).lower()
    if mailbox == 'zoho mail':
        mailbox = 'zoho'
    command = GMAIL_TASK_LATEST if match['verb'].lower() in {'read', 'open'} else GMAIL_TASK_SEARCH
    return f'{command} mailbox:{mailbox}'


def natural_gmail_command(text: str) -> str | None:
    """Map an unambiguous, read-shaped mail request to ONE Gmail read command.

    STRICT and fail closed:
      * an EXPLICIT canonical command (``gmail: search ...`` / ``gmail:
        message <id>`` / ``gmail: more ...`` / ``gmail: read ...`` / ``gmail:
        latest ...``) is already the bounded form and is passed through
        UNCHANGED — never re-derived or re-normalised;
      * a mail ACTION (send/reply/delete/archive/label/...) is NEVER a read;
      * a "show 5 more" continuation is not a fresh search (returns None);
      * a numbered selection ("read number 2") is resolved by the caller
        against the conversation's last search (returns None here);
      * the request must ask for a lookup and name a mail object
        (mail/email/message/inbox/...); incidental mentions are not reads;
      * a BODY-shaped request (a leading read/open/view/display/show verb that
        is NOT a header-only request) maps to ``gmail: read <query>`` -- an
        AMBIGUOUS multi-match fails closed at read time -- or to ``gmail:
        latest [<query>]`` when a "newest" cue is present; an exact id maps to
        ``gmail: read id <id>``;
      * an explicit "message id <x>" or "id <x>" (containing a digit) maps to
        ``gmail: message <x>``;
      * otherwise a bounded query is derived and maps to
        ``gmail: search [<query>]`` (an empty query is the header-only request,
        e.g. "show the subject/from/date of this message").
    Anything ambiguous, mutating, or without a mail object returns None.
    """
    raw = str(text or "").strip()
    # An EXPLICIT canonical command is a fixed point: honour it verbatim.
    canonical = canonical_gmail_task(raw)
    if canonical is not None:
        return canonical
    named_mailbox = natural_mailbox_command(raw)
    if named_mailbox is not None:
        return named_mailbox
    low = re.sub(r"\s+", " ", raw.lower())
    if not low:
        return None
    # The reserved ``gmail:`` namespace is CANONICAL-ONLY: a non-canonical
    # ``gmail: ...`` request (a mail write, a malformed command) is NEVER
    # normalised into a search -- it fails closed so the caller can answer
    # with usage. Nothing under ``gmail:`` is guessed or re-derived.
    if low.startswith("gmail:"):
        return None
    if _GMAIL_MUTATE_RE.match(low):
        return None                         # a mail action is never a read
    if natural_gmail_more(raw):
        return None                         # a continuation, not a search
    if natural_gmail_select(raw) is not None:
        return None                         # resolved against the stored hits
    if not _GMAIL_LOOKUP_RE.match(raw):
        return None                         # talking about mail is not a read
    if not _GMAIL_NOUN_RE.search(low):
        return None                         # no mail object -> not a Gmail read
    # SMS/text messages are not Gmail messages. A separate explicit email
    # request can still search mail *about* text messages.
    if re.search(r"\b(?:text|sms)\s+messages?\b", low) and not re.search(
            r"\b(?:gmail|e-?mails?|inbox|mailbox)\b", low):
        return None
    # A single message, by EXACT id only (case-sensitive; must contain a digit).
    m = _GMAIL_MESSAGE_ID_RE.search(raw) or _GMAIL_ID_RE.search(raw)
    mid = (m.group(1) if m and any(ch.isdigit() for ch in m.group(1)) else "")
    # A full-message BODY read: a leading read/open/view/display/show verb that
    # is NOT a header-only request. An explicit id reads that message's body;
    # a "newest" cue reads the first hit; otherwise the query must match ONE.
    if ((_GMAIL_READ_RE.match(raw) or _GMAIL_FIND_ONE_RE.match(raw))
            and not _GMAIL_METADATA_RE.search(raw)):
        if mid:
            return f"{GMAIL_TASK_READ} id {mid}"
        count_match = _GMAIL_COUNT_RE.search(raw)
        if count_match and (_GMAIL_NOUN_RE.search(raw[:count_match.start()])
                            or re.search(r'\b(?:about|subject|regarding|containing|matching|concerning|from|for)\b',
                                         raw[:count_match.start()], re.I)):
            count_match = None  # Quantities inside a sender/topic stay literal.
        limit = 1
        query_text = raw
        if count_match:
            quantity = (count_match['before'] or count_match['after']).lower()
            limit = _GMAIL_COUNT_WORDS.get(quantity) or int(quantity)
            if not 1 <= limit <= _GMAIL_MAX_SEARCH_RESULTS:
                return None
            # Remove only the matched quantity/recency/mail phrase. Preserve
            # sender/topic numbers such as "about invoice 2".
            query_text = raw[:count_match.start()] + ' email ' + raw[count_match.end():]
        query = _gmail_query_from(query_text)
        if _GMAIL_LATEST_RE.search(raw):
            command = GMAIL_TASK_LATEST + (f' --limit {limit}' if limit > 1 else '')
            return command + (f' {query}' if query else '')
        return f"{GMAIL_TASK_READ} {query}" if query else GMAIL_TASK_LATEST
    if mid:
        return f"{GMAIL_TASK_MESSAGE} {mid}"
    query = _gmail_query_from(raw)
    if not query:
        # A header-only request: bounded to the most recent mail's headers.
        return GMAIL_TASK_SEARCH
    return f"{GMAIL_TASK_SEARCH} {query}"


def canonical_gmail_task(text: str) -> str | None:
    """Return the canonical Gmail read task for *text*, or None (fail closed).

    Accepts ONLY the bounded canonical forms the route produces: ``gmail:
    search [<query>]``, ``gmail: message <id>``, the continuation ``gmail: more
    <page_token> [<query>]``, the full-message read ``gmail: read <query>`` /
    ``gmail: read id <id>``, and the newest-match read ``gmail: latest
    [<query>]``. Anything else — a mail write, an unbounded/newline-bearing
    query, a malformed id or page token — is rejected so the submission path
    can never forward a caller value.
    """
    t = str(text or "").strip()
    if t == GMAIL_TASK_SEARCH:
        return t
    if t.startswith(GMAIL_TASK_SEARCH + " "):
        q = t[len(GMAIL_TASK_SEARCH) + 1:].strip()
        if q and len(q) <= _GMAIL_QUERY_MAX and "\n" not in q:
            return f"{GMAIL_TASK_SEARCH} {q}"
        return None
    if t == GMAIL_TASK_LATEST:
        return t
    if t.startswith(GMAIL_TASK_LATEST + " "):
        return t if _gmail_latest_args(t) is not None else None
    if t.startswith(GMAIL_TASK_READ + " id "):
        rest = t[len(GMAIL_TASK_READ) + len(" id "):]
        mid, anchor, siblings, ok = _split_gmail_read_suffix(rest)
        if (ok and mid and len(mid) <= _GMAIL_MESSAGE_ID_MAX
                and not any(ch.isspace() for ch in mid)):
            return (f"{GMAIL_TASK_READ} id {mid}{_gmail_focus_suffix(anchor)}"
                    + _gmail_siblings_suffix(siblings))
        return None
    if t.startswith(GMAIL_TASK_READ + " "):
        rest = t[len(GMAIL_TASK_READ) + 1:]
        q, anchor, _siblings, ok = _split_gmail_read_suffix(rest)
        if (ok and q and len(q) <= _GMAIL_QUERY_MAX and "\n" not in q):
            return f"{GMAIL_TASK_READ} {q}{_gmail_focus_suffix(anchor)}"
        return None
    if t.startswith(GMAIL_TASK_MORE + " "):
        rest = t[len(GMAIL_TASK_MORE) + 1:].strip()
        # The whitespace-free token leads; the bounded query (if any) follows.
        page_token, _, query = rest.partition(" ")
        page_token, query = page_token.strip(), query.strip()
        if (not page_token or len(page_token) > _GMAIL_PAGE_TOKEN_MAX
                or any(ch.isspace() for ch in page_token)):
            return None
        if query and (len(query) > _GMAIL_QUERY_MAX or "\n" in query):
            return None
        return (f"{GMAIL_TASK_MORE} {page_token}"
                + (f" {query}" if query else ""))
    if t.startswith(GMAIL_TASK_MESSAGE + " "):
        mid = t[len(GMAIL_TASK_MESSAGE) + 1:].strip()
        if (mid and len(mid) <= _GMAIL_MESSAGE_ID_MAX
                and not any(ch.isspace() for ch in mid)):
            return f"{GMAIL_TASK_MESSAGE} {mid}"
    return None


# ---------------------------------------------------------------------------
# Tier derivation — the host derives the operation's tier from the operation
# itself per the executor contract. The executor's self-declared tier is a
# hint the host may raise, but never a value the host acts on unverified.
# ---------------------------------------------------------------------------

# Operations the host recognises. An operation outside this set is denied
# before policy is consulted: "no rule matched" and "I do not know what this
# is" are different failures, and only the second should be immune to a
# permissive wildcard. Executors gain entries here as they gain operations.
# Host source of truth: an operation's tier is a property of the
# operation, keyed in colon form (K_BOT_DESIGN.md). The executor never
# supplies this; the host looks it up. Unknown ops are denied upstream.
OPERATION_TIERS: dict[str, int] = {
    "mail:trash": 1,
    "mail:forward": 1,
    "budget:read": 0,
    "maps:read": 0,
    "web:search": 0,
    "mcp:read": 0,
    "fitness:read": 0,
    "vision:read": 0,
    "fs:read": 0,
    "cal:list": 0,
    "mail:read": 0,
    "repo:read": 0,
    # Glofox schedule connector: pinned-branch, fail-closed read-only
    # surface (glofox_api.py).  Tier 0 = no approval needed; the connector
    # itself pins the branch, method, URL, and body — nothing to escalate.
    "glofox:read": 0,
    "browser:booking": 0,
    "browser:navigate": 0,
    "browser:read": 0,
    "browser:click": 0,
    "browser:screenshot": 0,
    "browser:download": 1,
    "browser:type": 1,
    "browser:upload": 1,
    "browser:submit": 2,
    "browser:delete": 2,
    # Fixed-destination, host-local Google Messages send. Only the exact
    # #L6Workout route can construct this operation; it exposes no generic
    # recipient, text, click, type, or submit capability.
    "messages:send_level6": 0,
    "fs:write": 1,
    # Calendar Writer: creating an event on the OWNER's primary calendar. Tier 0
    # because the MANDATORY confirmation gate lives in the writer executor: it
    # shows the exact payload and blocks on the owner's explicit approval
    # BEFORE the sole provider call. The Calendar Reader's ``cal:list`` is
    # untouched and every other calendar operation stays absent.
    "cal:create": 0,
    # Calendar Editor: DELETING an event on the OWNER primary calendar. Tier 2
    # because a deletion is destructive: the editor executor shows the exact
    # event preview and blocks on the owner explicit T2 approval BEFORE the
    # sole provider call. SEPARATE from cal:create and cal:list.
    "cal:delete": 2,
    "cal:update": 1,
    "repo:pr": 1,
    "fs:delete": 2,
    "repo:remove_tracked": 2,
    "mail:send": 2,
    "repo:push": 2,
    # Coordination: delegating work to another Bot. This is a HOST operation,
    # never an executor op — no executor emits "bot.delegate", and it is not in
    # EXECUTORS. Tier 0 = a coordinator may delegate without an approval; the
    # TARGET's own restricted operations still gate through their own policy and
    # approval flow. Granting it is what makes a Bot a coordinator.
    "bot:delegate": 0,
}

# Recognised ops in dotted form (the wire format), derived from the
# tier table so the two never drift apart.
# Write-class ops that escalate to T2 when the target repo is external.
_EXTERNAL_WRITE_OPS = frozenset({"repo:pr", "repo:push", "fs:write", "fs:delete"})

KNOWN_OPERATIONS = frozenset(
    k.replace(":", ".", 1) for k in OPERATION_TIERS
)

# A target under any of these is K-Bot's own code/config; a bad self-
# edit there removes the channel used to send the fix, so it is always
# T2 regardless of the operation's base tier (K_BOT_DESIGN.md).
SCOPE_SENSITIVE = ("kyrex-cloud/", ".kyrex/", ".px/")

# A single unbound/operator session is not a Bot and carries no Bot
# policy. Rather than an empty policy (which default-denies even a
# harmless read) or a blanket deny-bypass, it gets an explicit,
# auditable grant of safe reads only. Everything else still
# default-denies.
UNBOUND_POLICY: dict[str, int] = {
    "fs:read": 0,
    "cal:list": 0,
}


# ---------------------------------------------------------------------------
# Writable-Bot gate — the single decision for "is this Bot a developer Bot?".
# It lives here, next to OPERATION_TIERS and the policy engine, so BOTH
# serve.run_task (the executor path) and dev_bot.submit_bot_task (the Chat
# entry point) apply the SAME rule instead of drifting apart.
# ---------------------------------------------------------------------------

# The single write-class operation that marks a Bot as a developer Bot: the
# ability to write files (edit_file / write_file_with_gate). Deletion
# (fs:delete), git push/PR (repo:push / repo:pr), and shell (run_command)
# remain governed by their own host tiers / engine gates and are NOT what
# makes a Bot "writable" here — a Bot that can write files is a coding Bot;
# one that can only list calendars or read mail is not. This is intentionally
# narrower than "any write-class operation" so calendar/mail-only Bots are
# never misrouted to the coding executor path.
DEVELOPER_WRITE_OPS: frozenset[str] = frozenset({"fs:write"})


# The named Developer preset — the ONE explicit, auditable convenience grant
# for making a Bot a writable coding Bot. It grants exactly the two write-
# class operations a coding Bot needs (edit files, open a PR) and NOTHING
# else: ``fs:delete`` and ``repo:push`` are deliberately absent, so they stay
# deny-by-default and continue to require an explicit owner decision. Reads
# remain at tier 0. The preset is defined here, next to the writable-Bot gate
# and the host tier table, so it can never drift from what the gate considers
# writable. Consumers (the Chat API, the UI) read it through the accessors
# below instead of re-declaring it.
DEVELOPER_PRESET_ID = "developer"
DEVELOPER_PRESET_LABEL = "Developer Bot"
DEVELOPER_PRESET: dict[str, int] = {
    "fs:read": 0,
    "repo:read": 0,
    "fs:write": 1,
    "repo:pr": 1,
}


def developer_preset_policy() -> dict:
    """Return a fresh copy of the named Developer preset policy."""
    return dict(DEVELOPER_PRESET)


def developer_repository_granted(bot_policy) -> bool:
    """Repository controls follow effective coding grants, not preset identity.

    Older coding Bots can include wildcard rules or additional grants.
    Require every operation in the Developer preset, evaluated by the same
    policy engine as execution; a display name or filesystem grant alone is
    insufficient.
    """
    permissions = effective_permissions(bot_policy)
    return all(
        isinstance(permissions.get(op), int)
        and permissions[op] >= tier
        for op, tier in DEVELOPER_PRESET.items()
    )


def effective_permissions(bot_policy) -> dict:
    """Per-operation effective tier for every host-known operation.

    Returns ``{operation: tier}`` where *tier* is ``0``/``1``/``2`` or the
    string ``"deny"``. Derived with the SAME policy engine the executor
    enforces with (:func:`policy.evaluate` + the host tier table), so the
    values shown to an operator in a confirmation step are exactly the ones
    the host will act on. A malformed policy fails closed (every operation
    denied).
    """
    operations = sorted(OPERATION_TIERS)
    if not _valid_policy(bot_policy):
        return {op: "deny" for op in operations}
    out: dict[str, object] = {}
    for op in operations:
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        out[op] = decision.get("effective_tier", "deny")
    return out


def validate_bot_policy(bot_policy) -> None:
    """Fail closed on a policy whose shape ``policy.evaluate`` cannot trust.

    Valid policies map string rules to ``0``/``1``/``2`` or ``"deny"`` — the
    exact value space the evaluator understands. An empty dict is valid (the
    most restrictive policy). Raises ``ValueError`` otherwise.
    """
    if not _valid_policy(bot_policy):
        raise ValueError(
            "bot policy must be a dict mapping string rules to 0, 1, 2, or 'deny'"
        )


def _valid_policy(bot_policy) -> bool:
    """True when *bot_policy* has the exact shape ``policy.evaluate`` understands."""
    if not isinstance(bot_policy, dict):
        return False
    for key, value in bot_policy.items():
        if not isinstance(key, str):
            return False
        if value == "deny":
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        if value not in (0, 1, 2):
            return False
    return True


def is_writable_bot_policy(bot_policy) -> bool:
    """Return True iff *bot_policy* explicitly grants the developer write op.

    "Grants" means the EXISTING policy evaluator returns a numeric effective
    tier >= 1 for ``fs:write`` given its host-derived tier. Because numeric
    policy rules may only RAISE the host tier, a matching numeric rule for
    ``fs:write`` (host tier already 1) is a write grant. ``deny``, no matching
    rule, and malformed policies are read-only (fail closed).
    """
    if not _valid_policy(bot_policy):
        return False
    for op in sorted(DEVELOPER_WRITE_OPS):
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        effective = decision.get("effective_tier")
        if isinstance(effective, int) and effective >= 1:
            return True
    return False


def developer_removal_review_allowed(ctx) -> bool:
    """Permit a one-time owner review in the live, writable Bot checkout."""
    if not ctx.rift_path or not ctx.bot_owner:
        return False
    try:
        live = bots.get_bot(ctx.bot_id)
    except KeyError:
        return False
    grants = live.get('policy')
    if (live.get('owner') != ctx.bot_owner
            or str(live.get('rift')) != str(ctx.rift_path) or not bots.is_running(live)
            or not is_writable_bot_policy(grants)):
        return False
    for operation in ('fs:delete', 'repo:remove_tracked'):
        decision = policy.evaluate(grants, operation, 2)
        if decision.get('matched_rule') is not None and decision['effective_tier'] == 'deny':
            return False
    return True


def scope_escalates(target: str) -> bool:
    """True if *target* touches K-Bot's own code or config."""
    t = target or ""
    return any(marker in t for marker in SCOPE_SENSITIVE)


# ---------------------------------------------------------------------------
# Coordinator-Bot gate — the single decision for "is this Bot a coordinator?".
# It lives here, next to the writable-Bot gate and the host tier table, so the
# Chat routing layer, the delegation module, and the engine capability mapping
# all apply the SAME rule instead of drifting apart. A coordinator is a Bot
# whose OWNER explicitly granted it the host coordination operation
# ``bot:delegate`` (tier 0). Nothing about the grant is cross-owner: it is a
# policy on a Bot the owner owns, and only the owner may configure a Bot.
# ---------------------------------------------------------------------------

# The only operation that makes a Bot a coordinator. It is a HOST operation:
# no executor implements it, and it never reaches ``serve.run_task``.
COORDINATOR_GRANT_OPS: frozenset[str] = frozenset({"bot:delegate"})

# The named Coordinator preset — the ONE explicit, auditable convenience grant
# for making a Bot the owner's coordinator ("The Overwatcher"). It grants
# exactly the coordination operation plus the safe reads a coordinator needs to
# describe work; it deliberately grants NO write, delete, push, or shell
# capability, so a coordinator can only observe and delegate — the delegated
# TARGET remains authoritative for any consequential action (and its
# approvals).
COORDINATOR_PRESET_ID = "coordinator"
COORDINATOR_PRESET_LABEL = "The Overwatcher (coordinator)"
COORDINATOR_PRESET: dict[str, int] = {
    "fs:read": 0,
    "repo:read": 0,
    "bot:delegate": 0,
}


def coordinator_preset_policy() -> dict:
    """Return a fresh copy of the named Coordinator preset policy."""
    return dict(COORDINATOR_PRESET)


def is_coordinator_policy(bot_policy) -> bool:
    """Return True iff *bot_policy* explicitly grants the coordination op.

    "Grants" means the EXISTING policy evaluator returns effective tier ``0``
    for ``bot:delegate`` given its host-derived tier. Because numeric rules may
    only RAISE the host tier and ``bot:delegate`` is host tier 0, only an
    explicit ``bot:delegate`` (or a covering wildcard) at tier 0 grants it.
    ``deny``, no matching rule, a raised tier, and malformed policies are all
    NOT coordinator grants (fail closed).
    """
    if not _valid_policy(bot_policy):
        return False
    for op in sorted(COORDINATOR_GRANT_OPS):
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        effective = decision.get("effective_tier")
        if isinstance(effective, int) and effective == 0:
            return True
    return False


def coordinator_granted(bot) -> bool:
    """Convenience: is *bot* (a registry record) a coordinator?"""
    return is_coordinator_policy((bot or {}).get("policy"))


# ---------------------------------------------------------------------------
# Browser-Bot gate — the single decision for "is this Bot a read-only Browser
# Bot?". It lives here, next to the host tier table, so the Chat API, the UI
# badge, and the browser-route readiness check all read ONE definition.
#
# The two operations a Browser Bot is granted are exactly the ones the
# established read-only browser flow performs: navigation (``browser:navigate``)
# and page reading (``browser:read``), both at their host-derived tier 0.
# Every interaction/write browser op — click, screenshot, type, upload,
# download, submit, delete — is deliberately ABSENT from the preset, so it
# stays deny-by-default; so are ``fs:write``/``fs:delete``, ``repo:pr``/
# ``repo:push``, ``mail:send``, ``cal:create``, and the coordination op
# ``bot:delegate``. A Browser Bot observes pages; it never actuates or writes.
# ---------------------------------------------------------------------------
BROWSER_PRESET_ID = "browser"
BROWSER_PRESET_LABEL = "Browser Bot"
BROWSER_PRESET: dict[str, int] = {
    "browser:navigate": 0,
    "browser:read": 0,
    # The ONE server-controlled schedule read grant. Browsers cannot click,
    # type, submit, screenshot, download, upload, or delete; this adds
    # exactly the pinned Level 6 schedule read (glofox:read, tier 0) and
    # nothing else. EXISTING configured Bots keep their stored policies —
    # they do NOT gain this silently; they must be explicitly
    # reconfigured THROUGH the preset after deployment.
    "glofox:read": 0,
}

# The exact browser operations the preset grants (tier 0). Everything else the
# host knows stays denied; the preset policy and this set never drift because
# the set is derived from the policy.
BROWSER_GRANT_OPS: frozenset[str] = frozenset(BROWSER_PRESET)

# Operations that take a Bot OFF the read-only browser path. A policy that
# grants ANY of these is never reported as a Browser Bot, even if it also
# grants navigate/read — the badge is a least-privilege claim, so it must be
# false the moment a write/interaction/coordination capability is present.
BROWSER_DENIED_OPS: frozenset[str] = frozenset({
    "browser:booking",
    "browser:click", "browser:screenshot", "browser:type",
    "browser:upload", "browser:download", "browser:submit",
    "browser:delete", "fs:write", "fs:delete", "repo:pr", "repo:push",
    "mail:send", "cal:create", "cal:update", "bot:delegate",
})


def browser_preset_policy() -> dict:
    """Return a fresh copy of the named Browser preset policy."""
    return dict(BROWSER_PRESET)


def glofox_read_granted(bot_policy) -> bool:
    """EXACT ``glofox:read`` read-tier grant test — shared by the executor
    path, the Chat submission path, and the Routine submission path.

    The policy must map the EXACT rule ``glofox:read`` to tier 0 and must
    not be denied: a prefix wildcard (``glofox:*``), the ``*`` catch-all,
    or any other key NEVER grants Glofox schedule reads. Mirrors the
    singularity check the executor path applies inline.
    """
    if not _valid_policy(bot_policy):
        return False
    derived = derive_host_tier("glofox:read")
    decision = policy.evaluate(bot_policy, "glofox:read", derived)
    tier = policy.enforce(decision)
    return (
        decision.get("matched_rule") == "glofox:read"
        and tier == 0
        and decision.get("effective_tier") != "deny"
    )


def is_browser_bot_policy(bot_policy) -> bool:
    """Return True iff *bot_policy* is EXACTLY a read-only Browser grant.

    A Browser-Bot policy must grant EVERY operation in the CURRENT Browser
    Bot preset — ``browser:navigate``, ``browser:read`` and the pinned
    ``glofox:read`` schedule read — at their host tier 0, and grant NONE
    of the interaction/write/coordination operations in
    :data:`BROWSER_DENIED_OPS`. Anything else — a missing grant, a deny, a
    raised tier, a malformed policy, or any extra capability — is NOT a
    Browser Bot (fail closed). This is the single predicate behind the
    Browser Bot badge, so the badge can only ever under-claim, never
    over-claim. LOCKSTEP with the preset: Bot policies stored BEFORE the
    ``glofox:read`` grant no longer match and must be explicitly
    reconfigured THROUGH the preset; they never silently gain the new
    grant (their stored policies still map only navigate/read — nothing
    is injected at classification time).
    """
    if not _valid_policy(bot_policy):
        return False
    for op in sorted(BROWSER_GRANT_OPS):
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        effective = decision.get("effective_tier")
        if not (isinstance(effective, int) and effective == 0):
            return False
    for op in sorted(BROWSER_DENIED_OPS):
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        if isinstance(decision.get("effective_tier"), int):
            return False
    return True


def browser_bot_granted(bot) -> bool:
    """Convenience: is *bot* (a registry record) a least-privilege Browser Bot?

    This is the POLICY half only — it says the capability grant is exactly the
    read-only browser grant. Whether the Bot can actually RUN still requires a
    non-empty allowlist and an explicit Browser Host binding; the Chat API
    composes that for the UI badge.
    """
    return is_browser_bot_policy((bot or {}).get("policy"))


# ---------------------------------------------------------------------------
# Glofox-Reader gate — the single decision for "is this Bot a Glofox Reader?".
# It lives here, next to the host tier table and the shared ``glofox:read``
# grant test, so the Chat API, the UI badge, and the routing layer read ONE
# definition instead of re-declaring the grant.
#
# A Glofox Reader is the SMALLEST read-only Bot that can serve the one pinned
# owner-facing command ``glofox: schedule``: it holds EXACTLY the server-defined
# ``glofox:read`` read-tier grant and NOTHING else. Every browser operation,
# every write/delete/push, mail, calendar, and the coordination op
# ``bot:delegate`` are deliberately ABSENT, so they stay deny-by-default. This
# is DISTINCT from the Browser preset (which also grants ``browser:navigate`` /
# ``browser:read`` and therefore is never a Glofox Reader): a Glofox Reader has
# no browser surface at all — no allowlist and no Browser Host binding.
# ---------------------------------------------------------------------------
GLOFOX_READER_PRESET_ID = "glofox-reader"
GLOFOX_READER_PRESET_LABEL = "Glofox Reader"
GLOFOX_READER_PRESET: dict[str, int] = {
    # The ONE server-controlled schedule read grant. Browsers cannot click,
    # type, submit, screenshot, download, upload, or delete, and a Glofox
    # Reader cannot browse at all; this adds exactly the pinned Level 6
    # schedule read (glofox:read, tier 0) and nothing else.
    "glofox:read": 0,
}


def glofox_reader_preset_policy() -> dict:
    """Return a fresh copy of the named Glofox Reader preset policy."""
    return dict(GLOFOX_READER_PRESET)


def is_glofox_reader_policy(bot_policy) -> bool:
    """Return True iff *bot_policy* is EXACTLY the read-only Glofox Reader grant.

    The policy must grant the EXACT ``glofox:read`` read-tier grant (via
    :func:`glofox_read_granted` — a prefix wildcard ``glofox:*`` or the ``*``
    catch-all never counts) AND grant NO other host-known operation. Anything
    else — a missing grant, a raised tier, a malformed policy, or ANY extra
    capability (browser, write, delete, push, mail, calendar, coordination) —
    is NOT a Glofox Reader (fail closed). This is the single predicate behind
    the Glofox Reader badge, so the badge can only ever under-claim.

    It is intentionally STRICTER than :func:`glofox_read_granted`: a Bot with
    the schedule grant plus any other capability is not the least-privilege
    Glofox Reader, even though the executor/route gates may still accept it.
    """
    if not _valid_policy(bot_policy):
        return False
    if not glofox_read_granted(bot_policy):
        return False
    for op in sorted(OPERATION_TIERS):
        if op == "glofox:read":
            continue
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        if isinstance(decision.get("effective_tier"), int):
            return False
    return True


def glofox_reader_granted(bot) -> bool:
    """Convenience: is *bot* (a registry record) exactly a Glofox Reader?

    The POLICY half only — the least-privilege ``glofox:read`` grant. Whether
    the Bot can actually serve the pinned command still requires it to be
    lifecycle-``running`` and to hold a resolvable provider profile; the Chat
    routing layer applies those separately.
    """
    return is_glofox_reader_policy((bot or {}).get("policy"))


# ---------------------------------------------------------------------------
# Calendar-Reader gate -- the single decision for "is this Bot a Calendar
# Reader?". It lives here, next to the host tier table and the shared
# ``cal:list`` grant test, so the Chat API, the UI badge, and the routing
# layer read ONE definition.
#
# A Calendar Reader is the SMALLEST read-only Bot that can serve the three
# pinned owner-facing commands ``calendar: today|tomorrow|week``: it holds
# EXACTLY the host ``cal:list`` read-tier grant and NOTHING else. Every
# browser op, every write/delete/push, mail, ``cal:create``, and the
# coordination op ``bot:delegate`` are deliberately ABSENT, so they stay
# deny-by-default. It is DISTINCT from every other preset: none is widened.
# ---------------------------------------------------------------------------
CALENDAR_READER_PRESET_ID = "calendar-reader"
CALENDAR_READER_PRESET_LABEL = "Calendar Reader"
CALENDAR_READER_PRESET: dict[str, int] = {
    # The ONE server-controlled, read-only calendar grant. No create, no
    # mail, no browser, no filesystem/repo, no Glofox, no coordination.
    "cal:list": 0,
}

#: Bounded relay for a Calendar Reader response.
_CALENDAR_RESULT_CHAR_LIMIT = 4000


def calendar_reader_preset_policy() -> dict:
    """Return a fresh copy of the named Calendar Reader preset policy."""
    return dict(CALENDAR_READER_PRESET)


def cal_list_granted(bot_policy) -> bool:
    """EXACT ``cal:list`` read-tier grant test -- shared by the executor path,
    the Chat submission path, and the route-readiness check.

    The policy must map the EXACT rule ``cal:list`` to tier 0 and must not be
    denied: a prefix wildcard (``cal:*``), the ``*`` catch-all, or any other
    key NEVER grants a calendar read.
    """
    if not _valid_policy(bot_policy):
        return False
    derived = derive_host_tier("cal:list")
    decision = policy.evaluate(bot_policy, "cal:list", derived)
    tier = policy.enforce(decision)
    return (
        decision.get("matched_rule") == "cal:list"
        and tier == 0
        and decision.get("effective_tier") != "deny"
    )


def is_calendar_reader_policy(bot_policy) -> bool:
    """Return True iff *bot_policy* is EXACTLY the read-only Calendar Reader
    grant (``cal:list`` tier 0 and NOTHING else).

    Anything else -- a missing grant, a raised tier, a wildcard, a malformed
    policy, or ANY extra capability -- is NOT a Calendar Reader (fail closed).
    """
    if not _valid_policy(bot_policy):
        return False
    if not cal_list_granted(bot_policy):
        return False
    for op in sorted(OPERATION_TIERS):
        if op == "cal:list":
            continue
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        if isinstance(decision.get("effective_tier"), int):
            return False
    return True


def calendar_reader_granted(bot) -> bool:
    """Convenience: is *bot* (a registry record) exactly a Calendar Reader?"""
    return is_calendar_reader_policy((bot or {}).get("policy"))


# ---------------------------------------------------------------------------
# Gmail-Reader gate -- the single decision for "is this Bot a Gmail Reader?".
# It lives here, next to the host tier table and the shared ``mail:read``
# grant test, so the routing layer reads ONE definition instead of
# re-declaring the grant.
#
# A Gmail Reader is the SMALLEST read-only Bot that can serve the bounded
# Gmail read surface: it holds EXACTLY the host ``mail:read`` read-tier grant
# and NOTHING else. Every mail WRITE (``mail:send``), every browser op, every
# filesystem/repo write/delete/push, every calendar op, and the coordination op
# ``bot:delegate`` are deliberately ABSENT, so they stay deny-by-default. It is
# intentionally NOT the Calendar Reader: it reads mail, never a calendar, and
# neither widens the other. The connector half (connectors.GmailRead) re-checks
# the granted Gmail ``gmail.readonly`` scope and fails closed without it.
# ---------------------------------------------------------------------------
GMAIL_READER_PRESET_ID = "gmail-reader"
GMAIL_READER_PRESET_LABEL = "Gmail Reader"
GMAIL_READER_PRESET: dict[str, int] = {
    # The ONE server-controlled mail READ grant. A Gmail Reader cannot send,
    # delete, archive, or (un)label mail; this adds exactly the host
    # ``mail:read`` read-tier grant and nothing else.
    "mail:read": 0,
}


def gmail_reader_preset_policy() -> dict:
    """Return a fresh copy of the named Gmail Reader preset policy."""
    return dict(GMAIL_READER_PRESET)


def mail_read_granted(bot_policy) -> bool:
    """EXACT ``mail:read`` read-tier grant test -- shared by the executor path,
    the Chat submission path, and the route-readiness check.

    The policy must map the EXACT rule ``mail:read`` to tier 0 and must not be
    denied: a prefix wildcard (``mail:*``), the ``*`` catch-all, or any other
    key NEVER grants a mail read.
    """
    if not _valid_policy(bot_policy):
        return False
    derived = derive_host_tier("mail:read")
    decision = policy.evaluate(bot_policy, "mail:read", derived)
    tier = policy.enforce(decision)
    return (
        decision.get("matched_rule") == "mail:read"
        and tier == 0
        and decision.get("effective_tier") != "deny"
    )


def is_gmail_reader_policy(bot_policy) -> bool:
    """Return True iff *bot_policy* is EXACTLY the read-only Gmail Reader
    grant (``mail:read`` tier 0 and NOTHING else).

    Anything else -- a missing grant, a raised tier, a wildcard, a malformed
    policy, or ANY extra capability (mail send, browser, write, calendar,
    coordination) -- is NOT a Gmail Reader (fail closed).
    """
    if not _valid_policy(bot_policy):
        return False
    if not mail_read_granted(bot_policy):
        return False
    for op in sorted(OPERATION_TIERS):
        if op == "mail:read":
            continue
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        if isinstance(decision.get("effective_tier"), int):
            return False
    return True


def gmail_reader_granted(bot) -> bool:
    """Convenience: is *bot* (a registry record) exactly a Gmail Reader?"""
    return is_gmail_reader_policy((bot or {}).get("policy"))


# ---------------------------------------------------------------------------
# Calendar-Writer gate -- the single decision for "is this Bot a Calendar
# Writer?". It lives here, next to the host tier table and the shared
# ``cal:create`` grant test, so the Chat API, the UI badge, and the routing
# layer read ONE definition.
#
# A Calendar Writer is a distinct WRITE capability, SEPARATE from the read-only
# Calendar Reader (``cal:list``): it holds EXACTLY the ``cal:create``
# event-create grant at tier 0 and NOTHING else. Every browser op, every
# filesystem/repo write/delete/push, mail, the calendar READ surface, Glofox,
# and the coordination op ``bot:delegate`` are deliberately ABSENT, so they stay
# deny-by-default. It is intentionally NOT the Reader: a Writer writes, a Reader
# reads, and neither widens the other. Writes are never automatic -- the
# executor's mandatory confirmation gate (exact payload + explicit owner
# approval) runs before every provider call.
# ---------------------------------------------------------------------------
CALENDAR_WRITER_PRESET_ID = "calendar-writer"
CALENDAR_WRITER_PRESET_LABEL = "Calendar Writer"
CALENDAR_WRITER_PRESET: dict[str, int] = {
    # The ONE event-create grant, at its host tier 0. The Calendar Reader
    # (``cal:list``) is NOT included, and nothing else is.
    "cal:create": 0,
}


def calendar_writer_preset_policy() -> dict:
    """Return a fresh copy of the named Calendar Writer preset policy."""
    return dict(CALENDAR_WRITER_PRESET)


def calendar_writer_granted(bot_policy) -> bool:
    """EXACT ``cal:create`` grant test -- shared by the executor path, the Chat
    submission path, and the route-readiness check.

    The policy must map the EXACT rule ``cal:create`` to tier 0 and must not be
    denied: a prefix wildcard (``cal:*``), the ``*`` catch-all, or any other key
    NEVER grants a calendar write.
    """
    if not _valid_policy(bot_policy):
        return False
    derived = derive_host_tier("cal:create")
    decision = policy.evaluate(bot_policy, "cal:create", derived)
    tier = policy.enforce(decision)
    return (
        decision.get("matched_rule") == "cal:create"
        and tier == 0
        and decision.get("effective_tier") != "deny"
    )


def is_calendar_writer_policy(bot_policy) -> bool:
    """Return True iff *bot_policy* is EXACTLY the Calendar Writer grant
    (``cal:create`` tier 0 and NOTHING else).

    Anything else -- a missing grant, a raised tier, a wildcard, a malformed
    policy, or ANY extra capability (browser, write, mail, calendar READ,
    coordination) -- is NOT a Calendar Writer (fail closed).
    """
    if not _valid_policy(bot_policy):
        return False
    if not calendar_writer_granted(bot_policy):
        return False
    for op in sorted(OPERATION_TIERS):
        if op == "cal:create":
            continue
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        if isinstance(decision.get("effective_tier"), int):
            return False
    return True


def calendar_writer_granted_bot(bot) -> bool:
    """Convenience: is *bot* (a registry record) exactly a Calendar Writer?"""
    return is_calendar_writer_policy((bot or {}).get("policy"))


# ---------------------------------------------------------------------------
# Calendar EDITOR ("cal:delete"): the SEPARATE destructive capability. A
# Calendar Editor is a distinct grant holding EXACTLY cal:delete at its host
# tier 2 and NOTHING else -- never the Reader cal:list and never the Writer
# cal:create. Because a deletion is destructive the host tier is 2, and the
# editor executor shows a user-visible preview of the EXACT event and blocks on
# the owner's explicit approval before the sole provider call.
# ---------------------------------------------------------------------------
CALENDAR_EDITOR_PRESET_ID = "calendar-editor"
CALENDAR_EDITOR_PRESET_LABEL = "Calendar Editor"
CALENDAR_EDITOR_PRESET: dict[str, int] = {
    # Delete at T2 and notes/location update at T1. No reading or creation.
    "cal:delete": 2,
    "cal:update": 1,
}


def calendar_editor_preset_policy() -> dict:
    """Return a fresh copy of the named Calendar Editor preset policy."""
    return dict(CALENDAR_EDITOR_PRESET)


def calendar_editor_granted(bot_policy) -> bool:
    """EXACT cal:delete grant test (tier 2) -- shared by the executor path, the
    Chat submission path, and the route-readiness check.

    The policy must map the EXACT rule cal:delete to tier 2 and must not be
    denied: a prefix wildcard (cal:*), the * catch-all, or any other key NEVER
    grants a calendar delete.
    """
    if not _valid_policy(bot_policy):
        return False
    derived = derive_host_tier("cal:delete")
    decision = policy.evaluate(bot_policy, "cal:delete", derived)
    tier = policy.enforce(decision)
    return (
        decision.get("matched_rule") == "cal:delete"
        and tier == 2
        and decision.get("effective_tier") != "deny"
    )


def calendar_update_granted(bot_policy) -> bool:
    if not _valid_policy(bot_policy) or type(bot_policy.get("cal:update")) is not int or bot_policy["cal:update"] != 1:
        return False
    decision = policy.evaluate(bot_policy, "cal:update", derive_host_tier("cal:update"))
    return decision.get("matched_rule") == "cal:update" and policy.enforce(decision) == 1


def is_calendar_editor_policy(bot_policy) -> bool:
    """Return True iff *bot_policy* is EXACTLY the Calendar Editor grant
    (cal:delete tier 2, optionally cal:update tier 1 for newer presets).

    Anything else -- a missing grant, a lowered tier, a wildcard, a malformed
    policy, or ANY extra capability (browser, write, mail, calendar READ,
    calendar CREATE, coordination) -- is NOT a Calendar Editor (fail closed).
    """
    if not _valid_policy(bot_policy):
        return False
    if not calendar_editor_granted(bot_policy):
        return False
    if "cal:update" in bot_policy and not calendar_update_granted(bot_policy):
        return False
    for op in sorted(OPERATION_TIERS):
        if op in {"cal:delete", "cal:update"}:
            continue
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        if isinstance(decision.get("effective_tier"), int):
            return False
    return True


def calendar_editor_granted_bot(bot) -> bool:
    """Convenience: is *bot* (a registry record) exactly a Calendar Editor?"""
    return is_calendar_editor_policy((bot or {}).get("policy"))


def _calendar_fail_closed(ctx, op_code, reason, chat_id, send) -> None:
    """Audit + report a terminal Calendar Reader failure. Never raises."""
    try:
        send(chat_id, f"\u26a0\ufe0f Calendar task failed closed: {reason}")
    except Exception:  # noqa: BLE001
        pass
    try:
        audit.log(
            bot_id=getattr(ctx, "bot_id", ""), operation=op_code, tier="n/a",
            decision="deny", outcome="fail_closed", detail={"reason": reason})
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)


def _run_calendar_read_task(ctx, chat_id, task_text, task_id, send,
                            on_progress=None, on_result=None) -> None:
    """Execute a bounded Calendar Reader range or event-search command.

    Identity: a bound Bot (explicit owner + id). Policy: an EXACT ``cal:list``
    tier-0 rule. Credentials: the OWNER-SCOPED encrypted connector store --
    NEVER a global ``GOOGLE_REFRESH_TOKEN``. Lifecycle: the durable task must
    be running and uncancelled. On success the readable lines are delivered
    via BOTH ``on_result`` (durable terminal result) and the friendly relay.
    """
    window = calendar_window_for_task(task_text)
    query = calendar_search_query_for_task(task_text)
    if window is None and query is None:
        _calendar_fail_closed(
            ctx, "cal.list", f"unsupported calendar request {task_text!r}",
            chat_id, send)
        return
    bot_id = str(getattr(ctx, "bot_id", "") or "").strip()
    owner = str(getattr(ctx, "bot_owner", "") or "").strip()
    if not owner or not bot_id:
        _calendar_fail_closed(
            ctx, "cal.list",
            "calendar reads run only for a bound Bot with an owner",
            chat_id, send)
        return
    if not cal_list_granted(ctx.policy):
        try:
            audit.log(
                bot_id=ctx.bot_id, operation="cal.list", tier="n/a",
                decision="deny", outcome="blocked",
                detail={"reason": "no exact cal:list grant"})
        except Exception as exc:
            print(f"[serve] audit log failure: {exc}", file=sys.stderr)
        send(chat_id, "\u26a0\ufe0f Calendar read denied: no exact cal:list grant")
        return
    if not task_id:
        _calendar_fail_closed(
            ctx, "cal.list",
            "calendar reads require a durable task (worker path only)",
            chat_id, send)
        return
    from task_store import CloudTaskStore, STATUS_RUNNING  # local: cycle-safe
    store = CloudTaskStore()
    rec = store.get(task_id)
    if rec is None or rec.get("status") != STATUS_RUNNING:
        _calendar_fail_closed(
            ctx, "cal.list", f"task {task_id} is not running", chat_id, send)
        return
    if rec.get("cancel_requested"):
        _calendar_fail_closed(
            ctx, "cal.list", f"task {task_id} was cancelled", chat_id, send)
        return
    try:
        import calendar_windows as _cw
        import connectors as _connectors
    except Exception as exc:  # noqa: BLE001
        _calendar_fail_closed(
            ctx, "cal.list", f"reader unavailable: {exc}", chat_id, send)
        return
    try:
        connector = _connectors.default_store()
        calendar = connector.calendar(owner)
        calendar_id = connector.preferred_calendar(owner)
        if query is not None:
            label, time_min, time_max = _cw.search_window_bounds()
            events_by_key = {}
            for search_query in calendar_search_query_variants(query):
                matches = calendar.events(
                    time_min=time_min, time_max=time_max, max_results=100,
                    calendar_id=calendar_id, query=search_query,
                    require_complete=True)
                for event in matches:
                    start = event.get("start") if isinstance(event, dict) else None
                    start_value = ((start.get("dateTime") or start.get("date"))
                                   if isinstance(start, dict) else "")
                    parsed_start, _ = _cw.parse_event_time(start_value)
                    identity = (event.get("id") or (
                        event.get("summary"), start_value,
                        (event.get("end") or {}).get("dateTime")
                        if isinstance(event.get("end"), dict) else ""))
                    events_by_key.setdefault(identity, (parsed_start, event))
            fallback_query = calendar_search_fallback_query(query)
            if not events_by_key and fallback_query:
                matches = calendar.events(
                    time_min=time_min, time_max=time_max, max_results=100,
                    calendar_id=calendar_id, query=fallback_query,
                    require_complete=True)
                for event in matches:
                    if not calendar_search_fallback_matches(query, event):
                        continue
                    start = event.get("start") or {}
                    start_value = start.get("dateTime") or start.get("date") or ""
                    parsed_start, _ = _cw.parse_event_time(start_value)
                    identity = event.get("id") or (event.get("summary"), start_value)
                    events_by_key.setdefault(identity, (parsed_start, event))
            events = [item[1] for item in sorted(
                events_by_key.values(), key=lambda item: (
                    item[0].timestamp() if item[0] is not None else float("inf")))]
            import datetime as _dt
            search_scope = (
                f"Searched your selected calendar from {time_min[:10]} "
                f"through {(_dt.date.fromisoformat(time_max[:10]) - _dt.timedelta(days=1)).isoformat()}. "
                "Other calendars were not checked.")
            label = "Matching calendar events"
        else:
            label, time_min, time_max = _cw.window_bounds(window)
            events = calendar.events(
                time_min=time_min, time_max=time_max,
                max_results=_cw.MAX_EVENTS, calendar_id=calendar_id)
        text = _cw.render_events(label, events)
        if query is not None:
            text += "\n" + search_scope
        if query is not None and not events:
            text = text.replace("No events scheduled.",
                                "No matching calendar events found.")
    except _connectors.ConnectorConfigError:
        _calendar_fail_closed(
            ctx, "cal.list",
            "Google Calendar is not configured on this host", chat_id, send)
        return
    except _connectors.ConnectorUnavailable:
        hint = "Connect Google Calendar in Settings, then try again."
        try:
            audit.log(bot_id=ctx.bot_id, operation="cal.list", tier="tier0",
                      decision="allow", outcome="unavailable",
                      detail={"reason": "connector not connected or expired"})
        except Exception as exc:
            print(f"[serve] audit log failure: {exc}", file=sys.stderr)
        if on_result is not None:
            try:
                on_result({"status": "no_changes", "count": 0,
                           "mode": "calendar", "outcome": "unavailable",
                           "final_response": f"Calendar read unavailable. {hint}"})
            except Exception as exc:
                print(f"[serve] calendar on_result failure: {exc}",
                      file=sys.stderr)
        send(chat_id, f"\u26a0\ufe0f Calendar read unavailable. {hint}")
        return
    except Exception as exc:  # noqa: BLE001 -- every failure fails closed
        _calendar_fail_closed(
            ctx, "cal.list", f"{type(exc).__name__}: {exc}", chat_id, send)
        return
    if len(text) > _CALENDAR_RESULT_CHAR_LIMIT:
        text = text[:_CALENDAR_RESULT_CHAR_LIMIT] + " ... [truncated]"
    try:
        audit.log(bot_id=ctx.bot_id, operation="cal.list", tier="tier0",
                  decision="allow", outcome="auto",
                  detail={"window": "search" if query is not None else window,
                          "events": len(events)})
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)
    if on_result is not None:
        try:
            on_result({"status": "no_changes", "final_response": text,
                       "count": len(events),
                       "window": "search" if query is not None else window,
                       "mode": "calendar"})
        except Exception as exc:
            print(f"[serve] calendar on_result failure: {exc}", file=sys.stderr)
    send(chat_id, text)


#: Bounded relay for a Gmail read response.
_GMAIL_RESULT_CHAR_LIMIT = 4000
#: The bounded number of search hits whose safe headers are fetched/relayed.
_GMAIL_MAX_SEARCH_RESULTS = 5
#: The most sibling hits ever read for ONE bounded enrichment pass (one short of
#: the bounded result set) -- so a read can never widen its own result set.
_GMAIL_ENRICH_MAX_SIBLINGS = _GMAIL_MAX_SEARCH_RESULTS - 1


def _gmail_fail_closed(ctx, op_code, reason, chat_id, send) -> None:
    """Audit + report a terminal Gmail read failure. Never raises."""
    try:
        send(chat_id, f"\u26a0\ufe0f Gmail task failed closed: {reason}")
    except Exception:  # noqa: BLE001
        pass
    try:
        audit.log(
            bot_id=getattr(ctx, "bot_id", ""), operation=op_code, tier="n/a",
            decision="deny", outcome="fail_closed", detail={"reason": reason})
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)


def _render_gmail_message(message: dict) -> str:
    """Render ONE message's SAFE headers (Subject/From/Date) plus its snippet.

    Only the connector's already-redacted projection is used — never a body,
    attachment, token, or arbitrary header.
    """
    headers = message.get("headers") or {}
    lines = [
        f"Subject: {headers.get('Subject') or '(no subject)'}",
        f"From: {headers.get('From') or '(unknown sender)'}",
        f"Date: {headers.get('Date') or '(no date)'}",
    ]
    snippet = str(message.get("snippet") or "").strip()
    if message.get('mailbox'):
        lines.insert(0, 'Mailbox: ' + str(message['mailbox']))
    if snippet:
        lines.append(f"Preview: {snippet}")
    return "\n".join(lines)


def _render_gmail_read(message: dict) -> str:
    """Render ONE message's SAFE headers plus its bounded readable body.

    Only the connector's already-redacted projection is used — Subject/From/Date
    and the tag-free ``body`` (never an attachment, token, or arbitrary
    header). An empty body falls back to the snippet, and a body that hit the
    connector's ceiling is marked truncated.
    """
    headers = message.get("headers") or {}
    lines = [
        f"Subject: {headers.get('Subject') or '(no subject)'}",
        f"From: {headers.get('From') or '(unknown sender)'}",
        f"Date: {headers.get('Date') or '(no date)'}",
        "",
    ]
    if message.get('mailbox'):
        lines.insert(0, 'Mailbox: ' + str(message['mailbox']))
    body = str(message.get("body") or "").strip()
    if body:
        lines.append(body)
        if message.get("truncated"):
            lines.append("")
            lines.append("[message truncated]")
    else:
        snippet = str(message.get("snippet") or "").strip()
        lines.append("[No readable email body; preview only. This is not a complete read.]")
        from connectors import _gmail_safe_read_diagnostics
        checks = _gmail_safe_read_diagnostics(message.get("body_read_diagnostics"))
        if checks:
            # A short receipt of actual attempts lets support distinguish a
            # provider refusal, read limit, or empty MIME without dumping mail.
            stages = []
            for check in checks:
                detail = check.get("reason") or check["outcome"]
                if check.get("http_status"):
                    detail += f" (HTTP {check['http_status']})"
                stages.append(f"{check['stage']}: {detail}")
            lines.append("[Body read checks: " + "; ".join(stages) + "]")
        lines.append(snippet or "(no preview available)")
    return "\n".join(lines)


#: Newsletter/prose BOILERPLATE a topical excerpt must never be built from: an
#: unsubscribe/opt-out footer, a "you received this because" list-blast line, a
#: copyright/rights footer, a "view in browser" line, a bare address block, or a
#: social/legal footer. The extractor treats these blocks as non-candidates, so
#: a focused section never collapses onto the Bulldog Bulletin's footer.
_GMAIL_BOILERPLATE_RES = (
    re.compile(r"\bunsubscrib\w*\b", re.IGNORECASE),
    re.compile(r"\bopt[\s-]*out\b", re.IGNORECASE),
    re.compile(r"\bmanage\s+(?:your\s+)?(?:preferences|subscription)\b",
               re.IGNORECASE),
    re.compile(r"\byou\s+(?:are\s+)?receiv\w+\s+this\b", re.IGNORECASE),
    re.compile(r"\bthis\s+(?:e-?mail|message|newsletter)\s+was\s+sent\b",
               re.IGNORECASE),
    re.compile(r"\bview\s+(?:this\s+)?(?:e-?mail|message|newsletter)\s+in\b"
               r"|\bview\s+in\s+(?:your\s+)?browser\b", re.IGNORECASE),
    re.compile(r"\u00a9|\(c\)\s*\d{4}\b|\ball\s+rights\s+reserved\b",
               re.IGNORECASE),
    re.compile(r"\bprivacy\s+policy\b|\bterms\s+of\s+service\b",
               re.IGNORECASE),
    re.compile(r"\bfollow\s+us\b|\bconnect\s+with\s+us\b|\bsocial\s+media\b",
               re.IGNORECASE),
    re.compile(r"\bforward\s+this\s+(?:e-?mail|message|newsletter)\b",
               re.IGNORECASE),
)


def _gmail_block_is_boilerplate(block: str) -> bool:
    """True when *block* looks like a newsletter footer/boilerplate block."""
    blk = str(block or "").strip()
    if not blk:
        return True
    if any(rx.search(blk) for rx in _GMAIL_BOILERPLATE_RES):
        return True
    # A bare contact/address block ("123 Main St, Raleigh, NC 27601") with no
    # sentence punctuation and no topical term is footer material.
    if (re.fullmatch(r"[\s\S]{0,200}?\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b",
                     blk) is not None and not re.search(r"[.!?]", blk)):
        return True
    return False


def _gmail_split_blocks(body: str) -> list:
    """Split a bounded, tag-free *body* into logical, ordered blocks.

    Blank lines are the primary separator; a long block is further split on
    single newlines so a newsletter with one paragraph per line splits cleanly.
    A block still over :data:`_GMAIL_FOCUS_MAX_BLOCK` is hard-split on sentence
    boundaries (never mid-character). Blocking is purely lexical -- no model,
    no network -- so the result is deterministic.
    """
    text = str(body or "")
    blocks: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        sub = [s for s in para.split("\n") if s.strip()]
        blocks.extend(sub if len(sub) > 1 else ([para] if para.strip() else []))
    out: list[str] = []
    for b in blocks:
        if len(b) <= _GMAIL_FOCUS_MAX_BLOCK:
            out.append(b)
            continue
        parts = re.split(r"(?<=[.!?])\s+", b)
        buf = ""
        for part in parts:
            if buf and len(buf) + 1 + len(part) > _GMAIL_FOCUS_MAX_BLOCK:
                out.append(buf)
                buf = part
            else:
                buf = (buf + " " + part).strip() if buf else part
        if buf:
            out.append(buf)
    return out


def _gmail_block_score(block: str, terms) -> float:
    """A deterministic relevance score for *block* against the focus terms.

    The number of distinct topical terms present is dominant (and full coverage
    earns an extra bonus), plus a mild density bonus rewarding a block whose
    topic terms are concentrated rather than sprinkled through long prose. Pure
    and model-free, so the same body + anchor always yields the same score.
    """
    if not block:
        return 0.0
    low = block.lower()
    words = len(re.findall(r"[A-Za-z0-9']+", block)) or 1
    score = 0.0
    matched = [t for t in terms if t in low]
    score += float(len(matched))
    coverage = len(matched) / len(terms)
    if coverage >= 1.0:
        score += _GMAIL_COVERAGE_BONUS     # every topic term present
    else:
        score += _GMAIL_COVERAGE_BONUS * coverage
    if matched:
        score += min(2.0, len(matched) / words * 12.0)   # concentration
    return score


def _gmail_extract_focus_section(body: str, anchor) -> str:
    """A bounded, relevant SECTION of an already-bounded body, or "".

    Deterministic and model-free: the anchor's TOPICAL terms + phrase are scored
    against the body's logical blocks, boilerplate/footer blocks are excluded,
    and the single best block (with its immediate neighbours, bounded) is
    returned ONLY when it clears a trust threshold. An empty return means no
    trustworthy section was found and the caller keeps the full-message body --
    so an off-topic anchor or a boilerplate-only match never
    yields a misleading excerpt.
    Short direct messages retain their full bounded body.
    """
    text = str(body or "").strip()
    anchor = str(anchor or "").strip()
    if not text or not anchor or len(text) < _GMAIL_FOCUS_MIN_BODY:
        return ""
    terms = [t.lower() for t in _gmail_topical_terms(anchor)]
    # A one-word anchor is too generic to trust (a lone "concert" must never
    # collapse a whole newsletter onto one paragraph): fall back to full body.
    if len(terms) < _GMAIL_FOCUS_MIN_TERMS:
        return ""
    blocks = _gmail_split_blocks(text)
    # A candidate block must carry EVERY topical term (so the topic lives in ONE
    # place, not scattered across unrelated sections) AND clear the relevance
    # floor -- a partial overlap never decides the excerpt.
    scored = [(_gmail_block_score(b, terms), i)
              for i, b in enumerate(blocks)
              if not _gmail_block_is_boilerplate(b)
              and all(t in b.lower() for t in terms)]
    scored = [(s, i) for (s, i) in scored if s >= _GMAIL_FOCUS_MIN_SCORE]
    if not scored:
        return ""
    scored.sort(key=lambda si: (-si[0], si[1]))
    best_score, best_i = scored[0]
    selected = {best_i}
    total = len(blocks[best_i])
    for j in (best_i - 1, best_i + 1):
        if 0 <= j < len(blocks) and not _gmail_block_is_boilerplate(blocks[j]):
            if total + len(blocks[j]) + 1 > _GMAIL_FOCUS_EXCERPT_MAX:
                continue
            selected.add(j)
            total += len(blocks[j]) + 1
    excerpt = "\n\n".join(blocks[i] for i in sorted(selected)).strip()
    if len(excerpt) > _GMAIL_FOCUS_EXCERPT_MAX:
        excerpt = excerpt[:_GMAIL_FOCUS_EXCERPT_MAX].rstrip()
    return excerpt


def _render_gmail_read_focused(message: dict, anchor, event_block="") -> str:
    """Render ONE message's headers plus a FOCUSED, bounded body section.

    When an *anchor* produces a trustworthy relevant section, the headers are
    followed by that section (with a bounded ellipsis noting omitted text) --
    so a numbered selection reads the field-trip paragraph, not the whole
    Bulldog Bulletin. When the read is CLEARLY EVENT-LIKE a compact, deterministic
    *event_block* (Title -- Date, Time, Location, Details) is shown FIRST, then
    the focused section -- so a reader gets the useful event facts without
    dumping newsletter boilerplate. With NO anchor AND no event block this is
    the EXACT full-message rendering (:func:`_render_gmail_read`).
    """
    section = _gmail_extract_focus_section(
        str(message.get("body") or ""), anchor) if anchor else ""
    if not section and event_block and anchor:
        # Reuse the event parser's bounded target window for presentation only.
        # Fact extraction keeps its original source and cannot lose sibling facts.
        localized = email_event.localize_target_event(message.get("body"), anchor)
        if localized.get("status") == "matched":
            section = localized.get("text") or ""
    if not section and not event_block:
        return _render_gmail_read(message)
    headers = message.get("headers") or {}
    lines = [
        f"Subject: {headers.get('Subject') or '(no subject)'}",
        f"From: {headers.get('From') or '(unknown sender)'}",
        f"Date: {headers.get('Date') or '(no date)'}",
        "",
    ]
    if event_block:
        lines.append(event_block)
        lines.append("")
    if section:
        lines.extend([
            "Most relevant section:",
            section,
            "",
            "[excerpt focused on your request]",
        ])
    else:
        # A short direct message can contain useful details even when the
        # deterministic event parser misses them. Show its already-redacted,
        # connector-bounded text so Kyrex can reason from the source itself.
        # Long newsletters still need a trustworthy focused section.
        body = str(message.get("body") or "").strip()
        if body and len(body) < _GMAIL_FOCUS_MIN_BODY:
            lines.extend(["Message text:", body])
        else:
            lines.append("[no single matching section was found in this message]")
    return "\n".join(lines)


def _gmail_selected_facts(message: dict, focus_section: str,
                          event_facts=None) -> dict:
    """The bounded ``selected`` projection carried on a read's durable result.

    Only the connector's already-redacted projection is copied (id + the safe
    headers + snippet + bounded body). When the read was FOCUSED, the SAME
    extracted section is attached as ``focus_section`` so the Chat layer both
    renders and derives event facts from the field-trip paragraph -- never the
    whole Bulldog Bulletin. When the read was event-like, the DETERMINISTICALLY
    extracted (and, if needed, same-event ENRICHED) ``event_facts`` ride along
    so "add that to my calendar" uses the very facts the reply showed. No
    attachment, token, or extra header is added.
    """
    out = dict(message or {})
    if focus_section:
        out["focus_section"] = str(focus_section)[:_GMAIL_FOCUS_EXCERPT_MAX]
    if isinstance(event_facts, dict) and event_facts:
        out["event_facts"] = dict(event_facts)
    return out


def _gmail_names_topic(text, anchor) -> bool:
    """True when *text* contains EVERY topical term of *anchor* (topic guard).

    Used only to admit a SHORT sibling (one shown whole, not section-extracted)
    into the enrichment pass -- so a coincidental same-date message that never
    names the topic can never fill the target's facts.
    """
    terms = [t.lower() for t in _gmail_topical_terms(anchor)]
    if not terms:
        return False
    low = str(text or "").lower()
    return all(term in low for term in terms)


def _gmail_event_context(text, anchor):
    """The bounded target-event context for *anchor*, or "" to fail closed.

    Returns ``(context, ok, title)``. A DENSE schedule is first localized to the
    ONE entry the anchor names: the exact target phrase's nearest attached date
    (so "Oct 2 First Look Friday / Oct 5-9 Spirit Week" never makes the target
    ambiguous), giving just that entry's context plus the phrase as the title.
    With NO strong target entry the whole *text* is used unchanged; when two
    same-strength entries remain plausible ``("", False, "")`` is returned so NO
    event is offered -- nothing is guessed.
    """
    loc = email_event.localize_target_event(text, anchor)
    status = loc.get("status")
    if status == "ambiguous":
        return "", False, ""
    if status == "matched" and loc.get("text"):
        return loc["text"], True, (loc.get("title") or "")
    return text, True, ""


def _gmail_needs_enrichment(facts) -> bool:
    """True when an event-like read still lacks a presentable time or location.

    Only a MISSING (or conflicting -> None) time/location triggers the ONE
    bounded enrichment pass; a complete event is answered from the selected
    message alone.
    """
    if facts.get("all_day"):
        return not facts.get("location")
    has_time = bool(facts.get("start") and facts.get("end"))
    return (not has_time) or (not facts.get("location"))


def _gmail_event_enrichment(gmail, message, anchor, sibling_ids):
    """Extract event facts for a focused read; enrich once if something is missing.

    Deterministic and fail-soft: it NEVER raises. The SELECTED message is
    authoritative and is extracted from its own relevant section; when a
    presentable time/location is still missing it makes ONE bounded pass over
    the already-matching siblings, reading each (bounded count, connector-bounded
    body) and folding in ONLY facts that provably name the SAME event (same
    explicit date) and are unambiguous. A conflicting value stays ambiguous. A
    sibling that cannot be read, has no relevant section, or names another event
    is skipped -- nothing is invented. Returns ``(facts_or_None, block, reads)``.
    """
    if not anchor:
        return None, "", 0
    headers = message.get("headers") or {}
    body = str(message.get("body") or "")
    section = _gmail_extract_focus_section(body, anchor) or body
    context, ok, title = _gmail_event_context(section, anchor)
    if not ok:
        return None, "", 0                   # ambiguous target -> fail closed
    facts = email_event.extract_event_facts(
        subject=headers.get("Subject"), sender=headers.get("From"),
        date=headers.get("Date"), body=context, title=(title or None))
    if not email_event.event_like(facts):
        return None, "", 0
    reads = 0
    if _gmail_needs_enrichment(facts) and sibling_ids:
        secondaries = []
        for sid in list(sibling_ids)[:_GMAIL_ENRICH_MAX_SIBLINGS]:
            try:
                sibling = gmail.read_message(sid)
            except Exception:  # noqa: BLE001 -- a failed sibling is skipped
                continue
            reads += 1
            sib_body = str(sibling.get("body") or "")
            # Same topic in the sibling's OWN relevant section, else skip. A
            # SHORT sibling is shown whole (like the read), but ONLY when it
            # actually names the topic -- never a coincidental same-date event.
            sib_section = _gmail_extract_focus_section(sib_body, anchor)
            if not sib_section:
                if (len(sib_body) < _GMAIL_FOCUS_MIN_BODY
                        and _gmail_names_topic(sib_body, anchor)):
                    sib_section = sib_body
                else:
                    continue
            # Localize the SAME target event inside the sibling too, so only its
            # target entry (never a neighbouring event) can fill a fact.
            sib_context, sib_ok, sib_title = _gmail_event_context(
                sib_section, anchor)
            if not sib_ok:
                continue
            sib_headers = sibling.get("headers") or {}
            secondaries.append(email_event.extract_event_facts(
                subject=sib_headers.get("Subject"),
                sender=sib_headers.get("From"),
                date=sib_headers.get("Date"), body=sib_context,
                title=(sib_title or None)))
        facts = email_event.merge_event_facts(facts, secondaries)
    return facts, email_event.render_event_answer(facts), reads


def _render_gmail_search_line(index: int, message: dict) -> str:
    """Render one search hit as a compact ``n. <subject> — <date>`` line.

    Subject + date only (the sender already heads the response), still drawn
    ONLY from the connector's already-redacted projection — never a body.
    """
    headers = message.get("headers") or {}
    return (f"{index}. {headers.get('Subject') or '(no subject)'}"
            f" — {headers.get('Date') or '(no date)'}"
            + (f" · {message['mailbox']}" if message.get('mailbox') else ''))


def _gmail_query_label(query: str) -> str:
    """A short natural-language suffix for the search header, from the query."""
    q = str(query or "").strip()
    if not q:
        return ""
    m = re.match(r"^from:(.+)$", q, re.IGNORECASE)
    if m:
        return f" from {m.group(1).strip()}"
    return f' matching "{q}"'


def _render_gmail_search(messages, *, query, next_page_token) -> str:
    """Render a page of search hits as a natural, compact Chat response.

    e.g. ``I found 5 recent emails from Randy:`` followed by compact
    ``subject — date`` entries, and a "show 5 more" hint when the provider
    returned a continuation token. Nothing but the connector's redacted
    projection is used; no body, token, or extra header ever surfaces.
    """
    n = len(messages)
    label = _gmail_query_label(query)
    if n == 0:
        head = (f"No matching emails on this page{label}; more pages remain to check."
                if next_page_token else f"I found no recent emails{label}.")
    else:
        head = f"I found {n} recent email{'s' if n != 1 else ''}{label}:"
    lines = [head]
    if any(message.get('mailbox') for message in messages):
        lines.append('Mailbox labels identify the source; combined pages are not sorted across accounts by date.')
    for i, message in enumerate(messages, 1):
        lines.append(_render_gmail_search_line(i, message))
    if next_page_token:
        lines.append("")
        lines.append('Reply "show 5 more" for the next 5.')
    return "\n".join(lines)


def _run_gmail_read_task(ctx, chat_id, task_text, task_id, send,
                         on_progress=None, on_result=None) -> None:
    """Execute ONE bounded Gmail read task, fail closed.

    Identity: a bound Bot (explicit owner + id). NO Bot policy grant is
    required: Gmail read is an OWNER-scoped CONNECTED TOOL shared across every
    Bot the owner owns, so a Developer, Calendar, Browser, or Overwatcher
    Bot (or a policy-less Bot) all read the SAME mailbox. Credentials: the
    OWNER-SCOPED encrypted connector store, whose Gmail reader is authoritative
    and re-checks the granted ``gmail.readonly`` scope -- a Calendar-only token
    fails closed. Lifecycle: the durable task must be running and uncancelled.
    READ-ONLY: the canonical forms are a bounded search (whose hits are
    enriched with safe headers), a single message's safe headers by exact id,
    the bounded ``gmail: more`` continuation of the last search, and a bounded
    full-message BODY read (``gmail: read <query>`` / ``gmail: read id <id>`` /
    ``gmail: latest [<query>]``). A multi-match ``gmail: read <query>`` fails
    closed with the numbered candidates so a later "read number N" resolves
    against the SAME ids; a read may carry a bounded ``focus "<topic>"`` anchor
    (the topical intent of the search that produced a selection) so the read
    returns the RELEVANT section of a long newsletter rather than the whole
    body -- a direct ``read id`` with no anchor keeps the full body; no
    send/delete/archive/label path exists. On success
    the readable text is delivered via BOTH ``on_result`` (durable terminal
    result, carrying the next-page token for a continuation and the ordered
    hit ids for a numbered selection) and the friendly relay.
    """
    text = str(task_text or "").strip()
    page_token, next_page_token = "", ""
    message_ids: list[str] = []
    #: The ONE message's SAFE projection when the task read a single message's
    #: body (``read`` / ``latest`` / a single-match ``read_query``). Carried on
    #: the durable result so the Chat layer can persist it as the conversation's
    #: "selected email" for a later "add that to my calendar". Never a body
    #: beyond the connector's already-redacted, bounded projection.
    selected = None
    read_messages = []
    read_limit = 1
    #: The OPTIONAL focus anchor that produced this read (a numbered selection
    #: carries the topic of the search that found it). Bounded here so a body
    #: section is only ever extracted against a short, quoted TOPICAL phrase --
    #: never an operator, a sender, or a caller-supplied blob.
    read_focus = ""
    #: The OTHER already-matching hits of the same search (bounded). Used ONLY
    #: for the ONE bounded enrichment pass of an event-like read that still
    #: lacks a presentable time/location; never a search, never a new scope.
    read_siblings: list[str] = []
    if text == GMAIL_TASK_SEARCH:
        mode, query, message_id = "search", "", ""
    elif text.startswith(GMAIL_TASK_SEARCH + " "):
        mode, query, message_id = "search", text[len(GMAIL_TASK_SEARCH):].strip(), ""
    elif text.startswith(GMAIL_TASK_MORE + " "):
        # ``gmail: more <page_token> [<query>]`` — the token leads.
        rest = text[len(GMAIL_TASK_MORE) + 1:].strip()
        page_token, _, query = rest.partition(" ")
        mode, message_id = "search", ""
        page_token, query = page_token.strip(), query.strip()
    elif text == GMAIL_TASK_LATEST:
        mode, query, message_id = "latest", "", ""
    elif text.startswith(GMAIL_TASK_LATEST + " "):
        args = _gmail_latest_args(text)
        if args is None:
            _gmail_fail_closed(ctx, 'mail.read', 'invalid latest-email limit or query', chat_id, send)
            return
        read_limit, query = args
        mode, message_id = 'latest', ''
    elif text.startswith(GMAIL_TASK_READ + " id "):
        _mid, read_focus, read_siblings, _ok = _split_gmail_read_suffix(
            text[len(GMAIL_TASK_READ) + len(" id "):])
        mode, query, message_id = "read", "", _mid.strip()
    elif text.startswith(GMAIL_TASK_READ + " "):
        _q, read_focus, _sib, _ok = _split_gmail_read_suffix(
            text[len(GMAIL_TASK_READ):])
        mode, query, message_id = "read_query", _q.strip(), ""
    elif text.startswith(GMAIL_TASK_MESSAGE + " "):
        mode, query, message_id = "message", "", text[len(GMAIL_TASK_MESSAGE):].strip()
    else:
        _gmail_fail_closed(
            ctx, "mail.read", f"unsupported gmail request {task_text!r}",
            chat_id, send)
        return
    bot_id = str(getattr(ctx, "bot_id", "") or "").strip()
    owner = str(getattr(ctx, "bot_owner", "") or "").strip()
    if not owner or not bot_id:
        _gmail_fail_closed(
            ctx, "mail.read",
            "gmail reads run only for a bound Bot with an owner",
            chat_id, send)
        return
    if not task_id:
        _gmail_fail_closed(
            ctx, "mail.read",
            "gmail reads require a durable task (worker path only)",
            chat_id, send)
        return
    from task_store import CloudTaskStore, STATUS_RUNNING  # local: cycle-safe
    store = CloudTaskStore()
    rec = store.get(task_id)
    if rec is None or rec.get("status") != STATUS_RUNNING:
        _gmail_fail_closed(
            ctx, "mail.read", f"task {task_id} is not running", chat_id, send)
        return
    if rec.get("cancel_requested"):
        _gmail_fail_closed(
            ctx, "mail.read", f"task {task_id} was cancelled", chat_id, send)
        return
    try:
        import connectors as _connectors
    except Exception as exc:  # noqa: BLE001
        _gmail_fail_closed(
            ctx, "mail.read", f"reader unavailable: {exc}", chat_id, send)
        return
    mail_source = 'gmail'
    unavailable_mailboxes = []
    def failed_result(message):
        # A caught provider/parser error still needs a durable readable result.
        # Otherwise the worker can finish with no evidence for the coordinator.
        if on_result is not None:
            on_result({'status': 'error', 'mode': mode, 'count': 0,
                       'outcome': 'unavailable', 'query': query,
                       'message_ids': [], 'final_response': message})

    try:
        import agent_inbox
        mail_source = agent_inbox.default_store().record(owner)['source']
        import email_accounts
        contract = rec.get('job_contract') or {}
        if isinstance(contract, str):
            contract = json.loads(contract)
        legacy_binding = isinstance(contract.get('mailbox_binding'), dict) and contract['mailbox_binding'].get('scope') == 'legacy'
        if legacy_binding:
            if contract['mailbox_binding'].get('epoch') != list(agent_inbox.default_store().epoch(owner)):
                raise _connectors.ConnectorUnavailable('The automation inbox changed after this read was queued.')
        elif contract.get('mailbox_binding'):
            accounts = email_accounts.default_store()
            if contract['mailbox_binding'] != accounts.binding(owner):
                raise _connectors.ConnectorUnavailable('Email account settings changed after this read was queued. Search again.')
        legacy_job = legacy_binding or not contract.get('mailbox_binding')
        query = email_accounts.selected_query(owner, query, legacy=legacy_job)
        if not legacy_job:
            mail_source = 'mailboxes'
        gmail = (_connectors.default_store().gmail(owner, legacy=True) if legacy_job
                 else _connectors.default_store().gmail(owner))
        if mode == "message":
            message = gmail.message(message_id)
            bound = _render_gmail_message(message)
            count = 1
        elif mode == "read":
            message = gmail.read_message(message_id)
            _focus = _gmail_extract_focus_section(
                str(message.get("body") or ""), read_focus)
            # Event-like focused read: present the extracted facts and, when a
            # time/location is still missing, enrich ONCE over the siblings.
            _facts, _block, _reads = _gmail_event_enrichment(
                gmail, message, read_focus, read_siblings)
            bound = _render_gmail_read_focused(message, read_focus, _block)
            selected = _gmail_selected_facts(message, _focus, _facts)
            message_ids = [str(message.get("id") or "")]
            count = 1
        elif mode in ("latest", "read_query"):
            # Resolve the exact target through the SAME bounded search, then
            # read ONE message's body. "latest" always takes the newest hit;
            # "read_query" fails closed on a multi-match (listing the numbered
            # candidates so a later "read number N" can resolve).
            search = gmail.latest if mode == "latest" and callable(getattr(gmail, "latest", None)) else gmail.search
            page = search(query=(query or None), max_results=_GMAIL_MAX_SEARCH_RESULTS)
            unavailable_mailboxes = page.get('unavailable_mailboxes') or []
            ids = [str(h.get("id") or "")
                   for h in (page.get("messages") or [])
                   if str(h.get("id") or "")]
            if not ids:
                bound = ("I couldn't find a matching email in the inboxes I checked."
                         if unavailable_mailboxes else "I couldn't find a matching email.")
                count = 0
            elif mode == 'latest' and read_limit > 1:
                # Resolve once, then read exactly these first N references.
                # No additional search, cross-mailbox fallback or implicit
                # single-email calendar/reply selection is introduced.
                for identity in ids[:read_limit]:
                    message = gmail.read_message(identity)
                    anchor = _gmail_focus_anchor(query)
                    focus = _gmail_extract_focus_section(str(message.get('body') or ''), anchor)
                    read_messages.append(_gmail_selected_facts(message, focus, {}))
                message_ids = ids[:read_limit]
                count = len(read_messages)
                # Give each message a share so a long first body cannot hide
                # all subsequent subjects/bodies at the final result limit.
                budget = (_GMAIL_RESULT_CHAR_LIMIT - 250) // count
                sections = []
                for index, message in enumerate(read_messages, 1):
                    rendered = _render_gmail_read_focused(message, _gmail_focus_anchor(query))
                    if len(rendered) > budget:
                        rendered = rendered[:budget - 30] + '\n[Email excerpt truncated.]'
                    sections.append(f'{index}. {rendered}')
                bound = f'Read {count} of {read_limit} requested newest emails.\n\n' + '\n\n'.join(sections)
            elif mode == "latest" or (len(ids) == 1 and not unavailable_mailboxes):
                message = gmail.read_message(ids[0])
                # Focus the section on the ORIGINAL topical query when one is
                # present; otherwise keep the exact full-message rendering.
                _focus_anchor = read_focus or _gmail_focus_anchor(query)
                _focus = _gmail_extract_focus_section(
                    str(message.get("body") or ""), _focus_anchor)
                # The SAME bounded search already returned the matching set:
                # the other hits are the enrichment siblings (still bounded).
                _facts, _block, _reads = _gmail_event_enrichment(
                    gmail, message, _focus_anchor, ids[1:])
                bound = _render_gmail_read_focused(
                    message, _focus_anchor, _block)
                message_ids = ids[:1]
                selected = _gmail_selected_facts(message, _focus, _facts)
                count = 1
            else:
                messages = [gmail.message(i) for i in ids]
                bound = (_render_gmail_search(
                    messages, query=query, next_page_token="")
                    + "\n\nWhich one? Reply \"read number N\".")
                message_ids = ids
                count = len(messages)
        else:
            page = gmail.search(
                query=(query or None), max_results=_GMAIL_MAX_SEARCH_RESULTS,
                page_token=(page_token or None))
            unavailable_mailboxes = page.get('unavailable_mailboxes') or []
            hits = list(page.get("messages") or [])
            next_page_token = str(page.get("next_page_token") or "")
            messages = []
            message_ids = []
            for hit in hits:
                hid = str(hit.get("id") or "")
                message_ids.append(hid)
                messages.append(gmail.message(hid))
            bound = _render_gmail_search(
                messages, query=query, next_page_token=next_page_token)
            count = len(messages)
    except _connectors.ConnectorConfigError:
        failed_result('Email connection encryption or provider settings are not configured on this host.')
        _gmail_fail_closed(
            ctx, "mail.read",
            "Email connection encryption or provider settings are not configured on this host", chat_id, send)
        return
    except _connectors.ConnectorUnavailable as exc:
        reason = _connectors.redact_text(str(exc))[:400].rstrip('.')
        if mail_source == 'mailboxes':
            hint = reason + '. Check the selected inbox in Connections → Email accounts.'
        elif mail_source != 'gmail':
            hint = reason + '. Check Email inbox in Connections. Personal Gmail was not used.'
        elif isinstance(exc, _connectors.ConnectorReconnectRequired) or getattr(exc, 'http_status', None) == 401:
            hint = 'Google rejected the authorization for the existing Gmail reader. Reconnect its shared Google grant in Connections → Google Calendar.'
        elif isinstance(exc, _connectors.ConnectorRefreshTemporaryUnavailable):
            hint = 'Gmail authorization could not be checked right now. Try again shortly.'
        else:
            hint = reason + '. Use Check connection under Gmail in Connections.'
        label = 'Gmail' if mail_source == 'gmail' else 'Email inbox'
        try:
            audit.log(bot_id=ctx.bot_id, operation="mail.read", tier="tier0",
                      decision="allow", outcome="unavailable",
                      detail={"reason": "connector not connected, scope "
                                         "missing, or expired"})
        except Exception as exc:
            print(f"[serve] audit log failure: {exc}", file=sys.stderr)
        if on_result is not None:
            try:
                on_result({"status": "no_changes", "count": 0,
                           "mode": mode, "outcome": "unavailable",
                           "final_response": f"{label} read unavailable. {hint} No fresh email results were returned."})
            except Exception as exc:
                print(f"[serve] gmail on_result failure: {exc}",
                      file=sys.stderr)
        send(chat_id, f"\u26a0\ufe0f {label} read unavailable. {hint} No fresh email results were returned.")
        return
    except Exception as exc:  # noqa: BLE001 -- every failure fails closed
        message = (_connectors.redact_text(str(exc))[:400]
                   if isinstance(exc, _connectors.ConnectorError) else
                   'Email lookup failed before readable results were returned. Try again; if it persists, check Email accounts in Connections.')
        failed_result(message)
        _gmail_fail_closed(
            ctx, "mail.read", message, chat_id, send)
        return
    if unavailable_mailboxes:
        names = ', '.join(_connectors.redact_text(name) for name in unavailable_mailboxes)
        bound = f'Partial email search. Could not check {names}.\n\n' + bound
    if len(bound) > _GMAIL_RESULT_CHAR_LIMIT:
        bound = bound[:_GMAIL_RESULT_CHAR_LIMIT] + " ... [truncated]"
    try:
        audit.log(bot_id=ctx.bot_id, operation="mail.read", tier="tier0",
                  decision="allow", outcome="auto",
                  detail={"mode": mode, "count": count})
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)
    if on_result is not None:
        try:
            on_result({"status": "no_changes", "final_response": bound,
                       "count": count, "mode": mode, "query": query,
                       "next_page_token": next_page_token,
                       "read_focus": read_focus,
                       "message_ids": list(message_ids),
                       "read_messages": read_messages,
                       "selected": selected})
        except Exception as exc:
            print(f"[serve] gmail on_result failure: {exc}", file=sys.stderr)
    send(chat_id, bound)


#: Bounded relay for an email -> calendar create receipt.
_EMAIL_CALENDAR_RESULT_CHAR_LIMIT = 2000


def _email_calendar_fail_closed(ctx, reason, chat_id, send) -> None:
    """Audit + report a terminal email -> calendar failure. Never raises."""
    try:
        send(chat_id, f"\u26a0\ufe0f Calendar create failed closed: {reason}")
    except Exception:  # noqa: BLE001
        pass
    try:
        audit.log(
            bot_id=getattr(ctx, "bot_id", ""), operation="cal.create",
            tier="n/a", decision="deny", outcome="fail_closed",
            detail={"reason": reason})
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)


def _request_in_process_approval(ctx, chat_id, send, *, tier, summary, detail,
                                 on_approval=None, on_approval_resolved=None):
    """Raise ONE confirmation and block until the owner answers.

    Mirrors the spawned-executor approval gate on the SAME in-memory
    ``pending_approvals`` registry every other approval funnels through, so a
    reply resolves it identically (``handle_approval_reply``). Returns True only
    on an explicit approval; a deny, a timeout, or an unreachable operator is
    False (fail closed). Never raises.
    """
    skey = str(getattr(ctx, "session_id", "") or chat_id)
    token = secrets.token_urlsafe(12) if tier == 2 else ""
    if tier == 2:
        prompt = (f"\u26a0\ufe0f  T2: {summary}"
                  + (f"\n{detail}" if detail else "")
                  + f"\n\nReply exactly:  {token}"
                  f"\n(timeout: {APPROVAL_TIMEOUT // 60} min)")
    else:
        prompt = (f"\u26a0\ufe0f  T1: {summary}"
                  + (f"\n{detail}" if detail else "")
                  + "\n\nReply with y (approve) or n (deny)"
                  f"\n(timeout: {APPROVAL_TIMEOUT // 60} min)")
    msg_id = send(chat_id, prompt)
    if msg_id is None:
        return False
    evt = threading.Event()
    pending_approvals[(skey, msg_id)] = {
        "event": evt, "chat_id": chat_id, "tier": tier, "token": token,
        "result": None,
    }
    if on_approval is not None:
        try:
            on_approval(msg_id, tier, token, summary, detail)
        except Exception:  # noqa: BLE001
            pass
    got_reply = evt.wait(timeout=APPROVAL_TIMEOUT)
    entry = pending_approvals.pop((skey, msg_id), None)
    approved = bool(got_reply and entry and entry.get("result") == "APPROVED")
    if on_approval_resolved is not None:
        try:
            on_approval_resolved(msg_id, "APPROVED" if approved else "DENIED")
        except Exception:  # noqa: BLE001
            pass
    return approved


def _run_email_calendar_task(ctx, chat_id, task_text, task_id, send,
                             on_progress=None, on_result=None,
                             on_approval=None, on_approval_resolved=None) -> None:
    """Execute ONE email -> calendar create, fail closed.

    Deterministic payload: the task text is a validated create-intent JSON
    (built from the selected email's extracted facts), never model output.
    Identity: a bound Bot (explicit owner + id). Authorization: the OWNER
    -SCOPED encrypted connector store, whose Calendar WRITE interface re-checks
    the granted write scope -- so NO Bot policy grant is required. Safety: a
    mandatory confirmation gate shows the EXACT event payload and blocks BEFORE
    any provider call. Lifecycle: the durable task must be running and
    uncancelled. On success the receipt is delivered via BOTH ``on_result``
    (durable terminal result) and the friendly relay.
    """
    import cal_writer  # local: the ONE create-intent validator
    try:
        intent = cal_writer.intent_from_task(task_text)
        if intent.get("daily_reminder"):
            raise cal_writer.CalendarWriterError("Daily reminders require the Calendar Writer.")
    except cal_writer.CalendarWriterError:
        _email_calendar_fail_closed(
            ctx, f"unsupported calendar create request {task_text!r}",
            chat_id, send)
        return
    except Exception as exc:  # noqa: BLE001 -- every fault fails closed
        _email_calendar_fail_closed(
            ctx, f"{type(exc).__name__}: {exc}", chat_id, send)
        return
    bot_id = str(getattr(ctx, "bot_id", "") or "").strip()
    owner = str(getattr(ctx, "bot_owner", "") or "").strip()
    if not owner or not bot_id:
        _email_calendar_fail_closed(
            ctx, "calendar creates run only for a bound Bot with an owner",
            chat_id, send)
        return
    if not task_id:
        _email_calendar_fail_closed(
            ctx, "calendar creates require a durable task (worker path only)",
            chat_id, send)
        return
    from task_store import CloudTaskStore, STATUS_RUNNING  # local: cycle-safe
    store = CloudTaskStore()
    rec = store.get(task_id)
    if rec is None or rec.get("status") != STATUS_RUNNING:
        _email_calendar_fail_closed(
            ctx, f"task {task_id} is not running", chat_id, send)
        return
    if rec.get("cancel_requested"):
        _email_calendar_fail_closed(
            ctx, f"task {task_id} was cancelled", chat_id, send)
        return
    if on_progress is not None:
        try:
            on_progress({"cal_create": intent["title"]})
        except Exception:  # noqa: BLE001
            pass
    summary = cal_writer.summary_line(intent)
    detail = cal_writer.payload_display(intent)
    approved = _request_in_process_approval(
        ctx, chat_id, send, tier=1, summary=summary, detail=detail,
        on_approval=on_approval, on_approval_resolved=on_approval_resolved)
    if not approved:
        _email_calendar_fail_closed(
            ctx, "calendar create not approved \u2014 nothing was created",
            chat_id, send)
        return
    try:
        import connectors as _connectors
    except Exception as exc:  # noqa: BLE001
        _email_calendar_fail_closed(
            ctx, f"writer unavailable: {exc}", chat_id, send)
        return
    try:
        created = _connectors.default_store().calendar_writer(
            owner).create_event(cal_writer.to_google_event(intent))
    except _connectors.ConnectorConfigError:
        _email_calendar_fail_closed(
            ctx, "Google Calendar is not configured on this host",
            chat_id, send)
        return
    except _connectors.ConnectorUnavailable:
        hint = ("Enable Google Calendar write access in Settings, then try "
                "again.")
        try:
            audit.log(bot_id=ctx.bot_id, operation="cal.create", tier="tier1",
                      decision="allow", outcome="unavailable",
                      detail={"reason": "write scope missing, or expired"})
        except Exception as exc:
            print(f"[serve] audit log failure: {exc}", file=sys.stderr)
        if on_result is not None:
            try:
                on_result({"status": "no_changes", "count": 0,
                           "final_response": f"Calendar create unavailable. {hint}"})
            except Exception as exc:
                print(f"[serve] email-calendar on_result failure: {exc}",
                      file=sys.stderr)
        send(chat_id, f"\u26a0\ufe0f Calendar create unavailable. {hint}")
        return
    except Exception as exc:  # noqa: BLE001 -- every failure fails closed
        _email_calendar_fail_closed(
            ctx, f"{type(exc).__name__}: {exc}", chat_id, send)
        return
    receipt = cal_writer.format_receipt(intent, created)
    if len(receipt) > _EMAIL_CALENDAR_RESULT_CHAR_LIMIT:
        receipt = receipt[:_EMAIL_CALENDAR_RESULT_CHAR_LIMIT] + " ... [truncated]"
    try:
        audit.log(bot_id=ctx.bot_id, operation="cal.create", tier="tier1",
                  decision="allow", outcome="approved",
                  detail={"title": intent["title"]})
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)
    if on_result is not None:
        try:
            on_result({"status": "no_changes", "final_response": receipt,
                       "count": 1})
        except Exception as exc:
            print(f"[serve] email-calendar on_result failure: {exc}",
                  file=sys.stderr)
    send(chat_id, receipt)


# ---------------------------------------------------------------------------
# Level 6 Weekly gate — the single decision for "may this Bot run the one
# pinned `level6: weekly` command?". It lives here, next to the host tier
# table and the shared exact-grant helpers, so the executor path and any
# future Chat/UI surface read ONE definition.
#
# The command needs EXACTLY four read-only operations and nothing else: the
# browser capture (``browser:navigate`` + ``browser:read`` +
# ``browser:screenshot``) and the pinned Level 6 schedule read
# (``glofox:read``). Navigation is limited by code to the pinned page and a
# sanitized Facebook photo-viewer link extracted from its selected image.
# All four operations are host tier 0. Every interaction/write browser op
# (click, type, upload, download, submit, delete), filesystem/repo writes,
# mail, calendar, and the coordination op ``bot:delegate`` are deliberately
# ABSENT, so they stay deny-by-default.
#
# This is its OWN dedicated preset. It is NOT the Browser preset (which has
# only navigate/read/glofox:read) and NOT the Glofox Reader preset (which has
# no browser surface at all): neither existing preset is widened, and this one
# grants nothing beyond the four operations the command performs.
# ---------------------------------------------------------------------------
LEVEL6_WEEKLY_PRESET_ID = "level6-weekly"
LEVEL6_WEEKLY_PRESET_LABEL = "Level 6 Weekly"
LEVEL6_WEEKLY_PRESET: dict[str, int] = {
    "browser:navigate": 0,
    "browser:read": 0,
    "browser:screenshot": 0,
    "glofox:read": 0,
}

# The exact operations the preset grants (tier 0). Derived from the policy so
# the two can never drift.
LEVEL6_WEEKLY_GRANT_OPS: frozenset[str] = frozenset(LEVEL6_WEEKLY_PRESET)


def level6_weekly_preset_policy() -> dict:
    """Return a fresh copy of the dedicated Level 6 Weekly preset policy."""
    return dict(LEVEL6_WEEKLY_PRESET)


#: The ONE browser domain the Level 6 weekly capture may open — the host of the
#: pinned Level 6 Facebook page. FIXED by the preset (the capture itself is
#: pinned to that page); a caller never supplies it, and the Chat surface stores
#: exactly this list. `facebook.com` (the bare hostname the Browser Operator's
#: allowlist uses) is the only entry.
LEVEL6_WEEKLY_ALLOWLIST: tuple[str, ...] = ("facebook.com",)


def level6_weekly_preset_allowlist() -> list[str]:
    """Return a fresh copy of the preset's fixed browser domain allowlist."""
    return list(LEVEL6_WEEKLY_ALLOWLIST)


def level6_browser_bot_id() -> str:
    """The persistent Browser-Host profile id the weekly capture runs under.

    A Level 6 Weekly Bot does NOT carry its own Browser Host binding: the
    capture reuses the owner's EXISTING persistent ``browser-bot`` profile
    through the already-implemented dispatch path
    (``_level6_browser_dispatch`` swaps only the bot id). The single source of
    truth is ``level6_weekly.BROWSER_BOT_ID``; the Chat surface reads THIS
    accessor so it never re-declares the id.
    """
    import level6_weekly as _level6
    return str(_level6.BROWSER_BOT_ID)


def _exact_zero_grant(bot_policy, op: str) -> bool:
    """True iff *bot_policy* maps the EXACT rule *op* to tier 0.

    A prefix wildcard (``browser:*``), the ``*`` catch-all, or any other key
    NEVER grants the operation — mirrors the singularity check the Glofox
    executor path applies to ``glofox:read``.
    """
    if not _valid_policy(bot_policy):
        return False
    decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
    tier = policy.enforce(decision)
    return (
        decision.get("matched_rule") == op
        and tier == 0
        and decision.get("effective_tier") != "deny"
    )


def level6_weekly_granted(bot_policy) -> bool:
    """Return True iff *bot_policy* is EXACTLY the Level 6 Weekly grant.

    Fail closed: the policy must grant EVERY operation in the dedicated preset
    (``browser:navigate``, ``browser:read``, ``browser:screenshot``, and the
    pinned ``glofox:read``) via its EXACT rule at host tier 0, AND grant NONE
    of the other host-known operations. A missing grant, a deny, a raised
    tier, a malformed policy, a wildcard in place of an exact rule, or ANY
    extra capability is NOT a Level 6 Weekly grant — the command then refuses
    to run rather than borrowing a broader capability.
    """
    if not _valid_policy(bot_policy):
        return False
    for op in sorted(LEVEL6_WEEKLY_GRANT_OPS):
        if not _exact_zero_grant(bot_policy, op):
            return False
    for op in sorted(OPERATION_TIERS):
        if op in LEVEL6_WEEKLY_GRANT_OPS:
            continue
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        if isinstance(decision.get("effective_tier"), int):
            return False
    return True


# ---------------------------------------------------------------------------
# Level 6 Calendar gate — the single decision for "may this Bot run the one
# pinned ``level6: calendar`` command?". It lives here, next to the Level 6
# Weekly gate and the shared exact-grant helpers, so the executor path and
# the Chat/UI surface read ONE definition.
#
# The command needs EXACTLY two read-only operations and nothing else: the
# owner's calendar read (``cal:list``) and the pinned Glofox schedule read
# (``glofox:read``). Both are host tier 0. Every browser op, every
# write/delete/push, mail, ``cal:create``, and the coordination op
# ``bot:delegate`` are deliberately ABSENT, so they stay deny-by-default.
#
# This is its OWN dedicated preset. It is NOT the Calendar Reader preset
# (``cal:list`` only) and NOT the Glofox Reader preset (``glofox:read``
# only): neither existing preset is widened, this one grants nothing beyond
# the two operations the command performs, and it carries NO browser surface
# (no allowlist, no Browser Host binding).
# ---------------------------------------------------------------------------
LEVEL6_CALENDAR_PRESET_ID = "level6-calendar"
LEVEL6_CALENDAR_PRESET_LABEL = "Level 6 Calendar"
LEVEL6_CALENDAR_PRESET: dict[str, int] = {
    "cal:list": 0,
    "glofox:read": 0,
}

# The exact operations the preset grants (tier 0). Derived from the policy so
# the two can never drift.
LEVEL6_CALENDAR_GRANT_OPS: frozenset[str] = frozenset(LEVEL6_CALENDAR_PRESET)


def level6_calendar_preset_policy() -> dict:
    """Return a fresh copy of the dedicated Level 6 Calendar preset policy."""
    return dict(LEVEL6_CALENDAR_PRESET)


def level6_calendar_granted(bot_policy) -> bool:
    """Return True iff *bot_policy* is EXACTLY the Level 6 Calendar grant.

    Fail closed: the policy must grant EVERY operation in the dedicated
    preset (``cal:list`` and the pinned ``glofox:read``) via its EXACT rule
    at host tier 0, AND grant NONE of the other host-known operations. A
    missing grant, a deny, a raised tier, a malformed policy, a wildcard in
    place of an exact rule, or ANY extra capability is NOT a Level 6 Calendar
    grant — the command then refuses to run rather than borrowing a broader
    capability. Neither the Calendar Reader preset nor the Glofox Reader
    preset qualifies (each lacks the other's operation).
    """
    if not _valid_policy(bot_policy):
        return False
    for op in sorted(LEVEL6_CALENDAR_GRANT_OPS):
        if not _exact_zero_grant(bot_policy, op):
            return False
    for op in sorted(OPERATION_TIERS):
        if op in LEVEL6_CALENDAR_GRANT_OPS:
            continue
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        if isinstance(decision.get("effective_tier"), int):
            return False
    return True


# ---------------------------------------------------------------------------
# Unified Calendar gate — the single decision for "is this Bot a Calendar
# Bot?". It lives here, next to the host tier table and the shared exact-grant
# helpers, so the Chat API, the UI, the routing layer, and the executor path
# read ONE definition.
#
# A Calendar Bot is the user-facing consolidation of the separate legacy
# Calendar Reader / Calendar Writer / Level 6 Calendar / Glofox Reader
# presets: it grants EXACTLY the three tier-0 operations the user-facing
# Calendar role needs and NOTHING else —
#     cal:list      — calendar READS (calendar: today/tomorrow/week and the
#                     level6: calendar workout-week read),
#     cal:create    — natural-language event CREATES (every create still goes
#                     through the existing exact-payload owner approval gate
#                     in the writer executor; the grant is capability, never
#                     approval), and
#     glofox:read   — the pinned Level 6 schedule read (glofox: schedule).
# Every browser op, every filesystem/repo write/delete/push, mail, and the
# coordination op ``bot:delegate`` are deliberately ABSENT, so they stay
# deny-by-default. It is its OWN preset: the Calendar Reader, Calendar
# Writer, Glofox Reader, Level 6 Weekly, and Level 6 Calendar presets are
# unchanged and are NOT widened.
# ---------------------------------------------------------------------------
CALENDAR_PRESET_ID = "calendar"
CALENDAR_PRESET_LABEL = "Calendar Bot"
CALENDAR_PRESET: dict[str, int] = {
    "cal:update": 1,
    "cal:list": 0,
    "cal:create": 0,
    "glofox:read": 0,
    "messages:send_level6": 0,
}

#: The exact operations the unified Calendar preset grants (tier 0). Derived
#: from the policy so the two can never drift.
CALENDAR_GRANT_OPS: frozenset[str] = frozenset(CALENDAR_PRESET)


def calendar_preset_policy() -> dict:
    """Return a fresh copy of the unified Calendar preset policy."""
    return dict(CALENDAR_PRESET)


def is_calendar_bot_policy(bot_policy) -> bool:
    """Return True iff *bot_policy* is EXACTLY the unified Calendar grant.

    Fail closed: the policy must grant EVERY operation in the unified
    preset (``cal:list``, ``cal:create``, the pinned ``glofox:read``) via
    its EXACT rule at host tier 0, AND grant NONE of the other host-known
    operations. A missing grant, a deny, a raised tier, a malformed policy,
    a wildcard in place of an exact rule, or ANY extra capability is NOT a
    Calendar Bot grant — its routes then refuse to run rather than borrowing
    a broader capability. None of the legacy presets (Calendar Reader,
    Calendar Writer, Level 6 Calendar, Glofox Reader) qualifies, because
    each lacks at least one of the three operations.
    """
    if not _valid_policy(bot_policy):
        return False
    for op in sorted(CALENDAR_GRANT_OPS):
        if op == "cal:update":
            if op in bot_policy and not calendar_update_granted(bot_policy):
                return False
            continue
        if not _exact_zero_grant(bot_policy, op):
            return False
    for op in sorted(OPERATION_TIERS):
        if op in CALENDAR_GRANT_OPS:
            continue
        decision = policy.evaluate(bot_policy, op, OPERATION_TIERS[op])
        if isinstance(decision.get("effective_tier"), int):
            return False
    return True


def calendar_bot_granted(bot) -> bool:
    """Convenience: is *bot* (a registry record) exactly a Calendar Bot?"""
    return is_calendar_bot_policy((bot or {}).get("policy"))


def level6_calendar_read_authorized(bot_policy) -> bool:
    """True when *bot_policy* may run the pinned ``level6: calendar`` READ.

    The command performs exactly two operations — the owner's calendar read
    (``cal:list``) and the pinned ``glofox:read`` — so the EITHER the
    dedicated Level 6 Calendar grant (exactly those two ops) OR the unified
    Calendar grant (those two plus ``cal:create``, whose write surface stays
    behind its own confirmation gate) authorizes it. Write-capable and
    browser-carrying policies never qualify (the dedicated preset has no
    such ops; the unified preset refuses them as extras).
    """
    if level6_calendar_granted(bot_policy):
        return True
    return is_calendar_bot_policy(bot_policy)


def derive_host_tier(colon_op: str, target: str = "",
                     declared=None, count=None, is_external: bool = False):
    """Derive the tier the host will act on, from the operation itself.

    Returns an int tier, or ``None`` if *colon_op* is not a recognised
    operation (the caller denies unknown ops before policy).

    Rules (K_BOT_DESIGN.md / K_BOT_AUTONOMY.md):
      * base tier comes from OPERATION_TIERS, never the executor;
      * scope escalation forces T2 for self-directed ops;
      * volume escalation forces T2 when a structured count > 50;
      * a valid executor-declared tier is a hint that can only RAISE.
    """
    base = OPERATION_TIERS.get(colon_op)
    if base is None:
        return None
    if scope_escalates(target):
        base = 2
    # External-repo writes escalate to T2: pushing/PR-ing to a repo that
    # is not our own is the highest-consequence action. Host-decided
    # (is_external), never from the executor's target field.
    if is_external and colon_op in _EXTERNAL_WRITE_OPS:
        base = 2
    if isinstance(count, int) and count > 50:
        base = 2
    if isinstance(declared, int):
        # Hint may only raise, and never above T2 — an executor cannot
        # invent a tier, so an out-of-range value is clamped, not trusted.
        base = max(base, min(declared, 2))
    return base


DESTRUCTIVE_VERBS = frozenset({
    "delete", "remove", "trash", "send", "push", "force", "revoke", "drop",
})


def derive_tier(executor_prefix: str, approval: dict) -> int:
    """Derive an approval's tier host-side.

    Prefers a structured ``op`` when the executor supplies one, so the
    tier comes from OPERATION_TIERS. Absent a recognised op the tier is
    ambiguous, so it escalates to at least T1 (never T0), and to T2 on
    a destructive verb or a scope-sensitive target. A valid declared
    tier may only raise the result.
    """
    op = approval.get("op") or ""
    colon = op.replace(".", ":", 1) if "." in op else op
    target = approval.get("target", "")
    declared = approval.get("tier")
    count = approval.get("count")

    base = derive_host_tier(colon, target, declared=declared, count=count)
    if base is not None:
        return base

    # No recognised structured op: ambiguity escalates.
    summary = approval.get("summary", "")
    first_word = summary.split()[0].lower() if summary.strip() else ""
    base = 2 if first_word in DESTRUCTIVE_VERBS else 1
    if scope_escalates(target):
        base = 2
    if isinstance(count, int) and count > 50:
        base = 2
    if isinstance(declared, int):
        base = max(base, min(declared, 2))
    return base


# ---------------------------------------------------------------------------
# Bot resolution — maps a session key to the Bot bound to that session.
# ---------------------------------------------------------------------------


def resolve_bot(session_key: str) -> dict | None:
    """Look up a Bot whose id matches *session_key* in the Bot registry.

    Returns the Bot dict if a Bot with that id exists, or ``None`` if no
    Bot is bound to that session key.  Never falls back to a default Bot
    or to another Bot's record.

    If the registry cannot be loaded (corrupt file, I/O error, etc.), a
    message is printed to stderr and ``None`` is returned — a registry
    failure must not block the caller from proceeding unbound.
    """
    try:
        registry = bots.load_bots()
    except Exception as exc:
        print(f"[serve] bot registry load failed: {exc}", file=sys.stderr)
        return None
    return registry.get(session_key)


# ---------------------------------------------------------------------------
# ExecutionContext — carries all resolved state for a single task run.
# ---------------------------------------------------------------------------


@dataclass
class ExecutionContext:
    """Resolved execution context for one task invocation.

    Populated by :func:`build_context` from either a bound Bot or the
    fallback unbound state.  Executors must never read this object — they
    receive only ``rift_path`` as an environment variable.
    """

    session_id: str
    rift_path: str | None = None
    policy: dict = field(default_factory=dict)
    capabilities: dict = field(default_factory=dict)
    bot_id: str = ""
    bot_owner: str = ""
    browser_allowlist: list = field(default_factory=list)
    model: str = ""
    system_prompt: str = ""
    # Per-Bot LLM configuration resolved from the Bot's encrypted provider
    # profile. Populated ONLY for a Bot that references a resolvable profile;
    # these are the secrets (API key + header values) the executor must run
    # with, and they take priority over every KYREX_* global. Empty when the
    # Bot has no profile reference (legacy behaviour preserved).
    llm_provider: str = ""
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_headers: dict = field(default_factory=dict)
    llm_profile_id: str = ""
    # Set when the Bot DOES reference a profile that cannot be resolved: the
    # run must fail closed rather than silently fall back to the globals.
    llm_error: str = ""


def bot_browser_allowlist(bot: dict) -> list[str]:
    """Return a Bot's browser site/domain allowlist (always a clean list).

    Fail closed: a missing, non-list, or malformed field yields an empty
    list, which the Browser Operator treats as "deny every navigation". This
    is the single reader of the ``browser_allowlist`` registry field; the
    executor receives the result through ``KYREX_BROWSER_ALLOWLIST``.
    """
    raw = (bot or {}).get("browser_allowlist")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            continue
        host = entry.strip().lower()
        if host and host not in out:
            out.append(host)
    return out


def browser_preflight_block(ctx: "ExecutionContext", task_text: str) -> str | None:
    """Return a block reason if a browser task must not run, else ``None``.

    Runs the Browser Operator's own preflight against the Bot's allowlist so a
    blocked navigation never spawns a process. The operator is imported lazily
    (only browser tasks pay for it) and a failure to import fails closed —
    the task is blocked, never run unguarded.
    """
    try:
        import browser_operator as _browser
    except Exception as exc:
        return f"browser operator unavailable: {exc}"
    allowed, reason = _browser.preflight(
        task_text, getattr(ctx, "browser_allowlist", None)
    )
    return None if allowed else reason


#: Bounded result relay: formatted output above this many characters is
#: truncated with an explicit marker rather than streamed unbounded.
_GLOFOX_RESULT_CHAR_LIMIT = 4000


def _glofox_fail_closed(
    ctx: ExecutionContext,
    op_code: str,
    reason: str,
    chat_id: int,
    send,
) -> None:
    """Audit + report a terminal Glofox task failure. Never raises."""
    try:
        send(chat_id, f"⚠️ Glofox task failed closed: {reason}")
    except Exception:  # noqa: BLE001 — transport failure must not mask audit
        pass
    try:
        audit.log(
            bot_id=ctx.bot_id,
            operation=op_code,
            tier="deny" if op_code == "glofox.read" else "n/a",
            decision="deny",
            outcome="fail_closed",
            detail={"reason": reason},
        )
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)


def _run_glofox_schedule_task(
    ctx: "ExecutionContext",
    chat_id,
    task_text: str,
    task_id,
    send,
    on_progress=None,
    on_result=None,
) -> None:
    """Execute the ONE supported Glofox request, fail closed.

    Identity: a bound Bot (explicit owner + id) whose ALLOWLISTED identity
    is the connector's only production entry point.  Policy: an EXACT
    ``glofox:read`` rule granting tier 0 — prefix wildcards and ``*`` never
    count.  Lifecycle: the durable task must be in ``running`` and
    uncancelled immediately before and after the network work.  On
    success the validated rows are delivered via BOTH ``on_result``
    (durable terminal result; the worker only marks the task ``done``
    when this callback captured a result) and the friendly relay.
    """
    # 1. Exact structured request — no caller-controlled surface.
    if task_text != GLOFOX_TASK_TEXT:
        _glofox_fail_closed(
            ctx, "glofox.schedule",
            f"unsupported Glofox request {task_text!r}", chat_id, send
        )
        return

    # 2. Owner-scoped bound Bot identity (same bar as browser sessions).
    bot_id = str(getattr(ctx, "bot_id", "") or "").strip()
    owner = str(getattr(ctx, "bot_owner", "") or "").strip()
    # The UNBOUND context is built with bot_id = executor_prefix, so a
    # bound Bot's id always differs from "glofox".
    if not owner or not bot_id or bot_id == "glofox":
        _glofox_fail_closed(
            ctx, "glofox.schedule",
            "Glofox tasks run only for a bound Bot with an owner", chat_id, send
        )
        return

    # 3. EXACT glofox:read grant at tier 0 — prefix wildcards and "*"
    # NEVER count (shared predicate: dev_bot/routines submissions apply
    # the SAME gate).  Policy is evaluated BEFORE any task-state probe,
    # so an ungrantable identity is refused without touching task
    # internals.
    if not glofox_read_granted(ctx.policy):
        try:
            audit.log(
                bot_id=ctx.bot_id,
                operation="glofox.read",
                tier="n/a",
                decision="deny",
                outcome="blocked",
                detail={"reason": "no exact glofox:read grant",
                        "matched_rule": policy.evaluate(
                            ctx.policy, "glofox:read", 0).get("matched_rule")},
            )
        except Exception as exc:
            print(f"[serve] audit log failure: {exc}", file=sys.stderr)
        send(chat_id, "⚠️ Glofox task denied: no exact glofox:read grant")
        return

    # 4b. Durable task lifecycle: must exist, be RUNNING, and uncancelled
    # immediately BEFORE the network work (the worker owns the lifecycle;
    # this is the in-process double-check + cancellation probe).
    if not task_id:
        _glofox_fail_closed(
            ctx, "glofox.schedule",
            "Glofox tasks require a durable task (worker path only)",
            chat_id, send
        )
        return
    from task_store import CloudTaskStore, STATUS_RUNNING  # local import: cycle-safe
    store = CloudTaskStore()
    rec = store.get(task_id)
    if rec is None or rec.get("status") != STATUS_RUNNING:
        _glofox_fail_closed(
            ctx, "glofox.schedule",
            f"task {task_id} is not running", chat_id, send
        )
        return
    if rec.get("cancel_requested"):
        _glofox_fail_closed(
            ctx, "glofox.schedule", f"task {task_id} was cancelled",
            chat_id, send
        )
        return

    # 5. Run the connector in-process. It is read-only and pinned; the only
    # failure modes are GlofoxError subclasses, which fail closed. Lazy
    # import: an import failure is a terminal failure, never a fallback.
    try:
        import glofox_api as _glofox
    except Exception as exc:  # noqa: BLE001
        _glofox_fail_closed(
            ctx, "glofox.schedule", f"connector unavailable: {exc}", chat_id, send
        )
        return
    try:
        rows = _glofox.week_0830_classes()
    except Exception as exc:  # noqa: BLE001 — every failure fails closed
        _glofox_fail_closed(
            ctx, "glofox.read", f"{type(exc).__name__}: {exc}", chat_id, send
        )
        return

    if store.is_cancel_requested(task_id):
        # Cancelled mid-flight: relay nothing, no result, fail closed.
        _glofox_fail_closed(
            ctx, "glofox.read", f"task {task_id} was cancelled", chat_id, send
        )
        return

    if not rows:
        _glofox_fail_closed(
            ctx, "glofox.read", "no validated 8:30 AM classes in the window",
            chat_id, send
        )
        return

    lines = [
        f"{row['date']} {row['class_name']}"
        f" — {row['trainer_name']} ({row['trainer_id']}) [{row['event_id']}]"
        for row in rows
    ]
    relay = "\n".join(lines)
    if len(relay) > _GLOFOX_RESULT_CHAR_LIMIT:
        relay = relay[:_GLOFOX_RESULT_CHAR_LIMIT] + " … [truncated]"
    message = "📅 Glofox 8:30 AM classes (next Mon-Sat):\n" + relay
    try:
        audit.log(
            bot_id=ctx.bot_id,
            operation="glofox.read",
            tier="tier0",
            decision="allow",
            outcome="auto",
            detail={"rows": len(rows), "dates": [r["date"] for r in rows]},
        )
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)
    # The worker finalizes the durable task from the on_result capture
    # (state["result_captured"]); without it execute_task marks the task
    # FAILED ("no result produced by executor") even on success.
    if on_result is not None:
        try:
            # The durable terminal result carries the READ itself (validated
            # rows) plus the same human-facing text the relay used, so a Chat
            # viewer of this turn renders the schedule as the assistant reply
            # (status "no_changes" ⇒ format_result echoes final_response).
            on_result({
                "status": "no_changes",
                "final_response": message,
                "rows": rows,
                "count": len(rows),
                "dates": [r["date"] for r in rows],
            })
        except Exception as exc:
            print(f"[serve] glofox on_result failure: {exc}", file=sys.stderr)
    send(chat_id, message)


def _level6_fail_closed(
    ctx: ExecutionContext,
    op_code: str,
    reason: str,
    chat_id,
    send,
) -> None:
    """Audit + report a terminal Level 6 weekly failure. Never raises."""
    try:
        send(chat_id, f"⚠️ Level 6 weekly failed closed: {reason}")
    except Exception:  # noqa: BLE001 — transport failure must not mask audit
        pass
    try:
        audit.log(
            bot_id=ctx.bot_id,
            operation=op_code,
            tier="deny" if op_code == "level6.weekly" else "n/a",
            decision="deny",
            outcome="fail_closed",
            detail={"reason": reason},
        )
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)


def _level6_browser_dispatch(ctx: "ExecutionContext", task_text: str, *,
                             on_progress=None, task_id=None):
    """Dispatch the pinned capture to the persistent ``browser-bot`` profile.

    The capture runs on the SAME existing Browser Host path every browser
    task uses, but selects the dedicated persistent ``browser-bot`` profile:
    the ``(owner, browser-bot)`` profile directory on the host is what keeps
    the Facebook session alive across runs. The Level 6 Bot remains the
    authorization identity; only the server-derived profile/binding id differs.
    The channel revalidates that split against the byte-exact task and exact
    Level 6 grant before any operation reaches the host.
    """
    try:
        import level6_weekly as _level6
    except Exception as exc:  # noqa: BLE001 — fail closed, never a fallback
        return None, f"level6 weekly module unavailable: {exc}"
    return browser_host_dispatch(
        ctx, task_text, on_progress=on_progress,
        task_id=task_id,
        profile_bot_id=_level6.BROWSER_BOT_ID,
    )


def _run_level6_weekly_task(
    ctx: "ExecutionContext",
    chat_id,
    task_text: str,
    send,
    on_progress=None,
    on_result=None,
    task_id=None,
) -> None:
    """Execute the ONE supported ``level6: weekly`` command, fail closed.

    Identity: a bound Bot (explicit owner + id). Policy: the dedicated
    Level 6 Weekly grant — the four EXACT tier-0 operations and nothing else.
    Capture: the EXISTING Browser Host path against the persistent
    ``browser-bot`` profile. Join: the EXISTING pinned Glofox schedule read,
    joined by exact ``America/New_York`` calendar date. Every missing or
    ambiguous step is a terminal failure.
    """
    # 1. Exact structured request — no caller-controlled surface.
    if task_text != LEVEL6_WEEKLY_REQUEST:
        _level6_fail_closed(
            ctx, "level6.weekly",
            f"unsupported level6 request {task_text!r}", chat_id, send
        )
        return

    # 2. Owner-scoped bound Bot identity (same bar as the Glofox task).
    bot_id = str(getattr(ctx, "bot_id", "") or "").strip()
    owner = str(getattr(ctx, "bot_owner", "") or "").strip()
    if not owner or not bot_id or bot_id == "level6":
        _level6_fail_closed(
            ctx, "level6.weekly",
            "Level 6 weekly runs only for a bound Bot with an owner",
            chat_id, send
        )
        return

    # 3. The dedicated fail-closed policy grant. Evaluated BEFORE any browser
    # work, so an ungrantable identity never reaches the host.
    if not level6_weekly_granted(ctx.policy):
        try:
            audit.log(
                bot_id=ctx.bot_id,
                operation="level6.weekly",
                tier="n/a",
                decision="deny",
                outcome="blocked",
                detail={"reason": "no exact Level 6 Weekly grant"},
            )
        except Exception as exc:
            print(f"[serve] audit log failure: {exc}", file=sys.stderr)
        send(chat_id, "⚠️ Level 6 weekly denied: no exact Level 6 Weekly grant")
        return

    # 4. Run the command in-process: capture on the bound Browser Host with
    # the persistent browser-bot profile, parse, and join with the pinned
    # Glofox read. The connector is read-only and pinned; every failure mode
    # is a Level6Error/GlofoxError, which fails closed. Lazy imports: an
    # import failure is terminal, never a fallback.
    try:
        import level6_weekly as _level6
    except Exception as exc:  # noqa: BLE001
        _level6_fail_closed(
            ctx, "level6.weekly", f"command unavailable: {exc}", chat_id, send
        )
        return
    try:
        import glofox_api as _glofox
    except Exception as exc:  # noqa: BLE001
        _level6_fail_closed(
            ctx, "level6.weekly", f"connector unavailable: {exc}", chat_id, send
        )
        return

    try:
        lines = _level6.run_weekly(
            dispatch=lambda text: _level6_browser_dispatch(
                ctx, text, on_progress=on_progress, task_id=task_id
            ),
            # Read the EXACT six dates parsed from the validated post — never
            # the connector's own clock-driven "next week" window. The dates
            # come only from the post; nothing caller-supplied reaches here.
            glofox_read=_glofox._week_0830_classes_for_dates,
        )
    except Exception as exc:  # noqa: BLE001 — every failure fails closed
        _level6_fail_closed(
            ctx, "level6.weekly", f"{type(exc).__name__}: {exc}", chat_id, send
        )
        return

    if not lines:
        _level6_fail_closed(
            ctx, "level6.weekly", "the command produced no weekly lines",
            chat_id, send
        )
        return

    relay = "\n".join(lines)
    if len(relay) > _GLOFOX_RESULT_CHAR_LIMIT:
        relay = relay[:_GLOFOX_RESULT_CHAR_LIMIT] + " … [truncated]"
    message = "🏋️ Level 6 — THE WEEKLY SIX:\n" + relay
    try:
        audit.log(
            bot_id=ctx.bot_id,
            operation="level6.weekly",
            tier="tier0",
            decision="allow",
            outcome="auto",
            detail={"lines": len(lines)},
        )
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)
    if on_result is not None:
        try:
            on_result({
                "status": "no_changes",
                "final_response": message,
                "mode": "level6_weekly",
                "lines": lines,
                "count": len(lines),
            })
        except Exception as exc:
            print(f"[serve] level6 on_result failure: {exc}", file=sys.stderr)
    send(chat_id, message)


def _level6_calendar_fail_closed(
    ctx: ExecutionContext,
    op_code: str,
    reason: str,
    chat_id,
    send,
) -> None:
    """Audit + report a terminal Level 6 calendar failure. Never raises."""
    try:
        stale = re.search(r"stale weekly post: the newest post is for the week of (\d{4}-\d{2}-\d{2}), before the current week \((\d{4}-\d{2}-\d{2})\)", reason)
        if stale:
            message = (f"The workout source returned the week of {stale[1]}, but the current week starts {stale[2]}. "
                       "I couldn't verify this week's workouts, so no new preview or calendar events were prepared. "
                       "Refresh the weekly post capture and retry. Previously saved calendar events are separate from this preview.")
        else:
            message = f"⚠️ Level 6 calendar failed closed: {reason}"
        send(chat_id, message)
    except Exception:  # noqa: BLE001 — transport failure must not mask audit
        pass
    try:
        audit.log(
            bot_id=ctx.bot_id,
            operation=op_code,
            tier="deny" if op_code == "level6.calendar" else "n/a",
            decision="deny",
            outcome="fail_closed",
            detail={"reason": reason},
        )
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)


def _level6_calendar_read_events(owner: str, time_min: str, time_max: str):
    """Read the owner's preferred calendar for the exact workout window.

    Uses the SAME owner-scoped encrypted connector store the Calendar Reader
    path uses (``connectors.default_store().calendar(owner)``) — never a
    global refresh token, never a caller-supplied calendar id, scope,
    provider, filter, or date. The window comes ONLY from the validated
    workout week; the calendar id comes ONLY from the owner's stored
    non-secret preference (default ``primary``).
    """
    import calendar_windows as _cw
    import connectors as _connectors

    return _connectors.default_store().calendar(owner).events(
        time_min=time_min,
        time_max=time_max,
        max_results=_cw.MAX_EVENTS,
        calendar_id=_connectors.default_store().preferred_calendar(owner),
    )


def _run_level6_calendar_task(
    ctx: "ExecutionContext",
    chat_id,
    task_text: str,
    send,
    on_progress=None,
    on_result=None,
) -> None:
    """Execute the ONE supported ``level6: calendar`` command, fail closed.

    Identity: a bound Bot (explicit owner + id). Policy: the dedicated
    Level 6 Calendar grant — EXACTLY ``cal:list`` + ``glofox:read`` at tier 0
    and nothing else. Week: the trusted America/New_York Monday-Saturday
    workout week (the NEXT Monday-Saturday on a Sunday). Read: the OWNER's
    primary calendar through the OWNER-SCOPED encrypted connector store —
    exactly one all-day ``Level 6 Workout: <name>`` event per date; missing,
    duplicate, timed, empty, out-of-window and malformed events fail closed
    BEFORE any join. Join: the EXISTING pinned Glofox 8:30 trusted-date read
    for exactly those six calendar-derived dates, with exact equality.

    The owner can create the six tagged all-day events through the one-approval
    Level 6 calendar batch, or separately through Calendar Writer. This
    command only READS them.
    """
    # 1. Exact structured request — no caller-controlled surface.
    if task_text != LEVEL6_CALENDAR_REQUEST:
        _level6_calendar_fail_closed(
            ctx, "level6.calendar",
            f"unsupported level6 request {task_text!r}", chat_id, send
        )
        return

    # 2. Owner-scoped bound Bot identity (same bar as the weekly task).
    bot_id = str(getattr(ctx, "bot_id", "") or "").strip()
    owner = str(getattr(ctx, "bot_owner", "") or "").strip()
    if not owner or not bot_id or bot_id == "level6":
        _level6_calendar_fail_closed(
            ctx, "level6.calendar",
            "Level 6 calendar runs only for a bound Bot with an owner",
            chat_id, send
        )
        return

    # 3. The dedicated fail-closed policy grant. Evaluated BEFORE any
    # calendar/Glofox work, so an ungrantable identity never reaches a
    # connector. Both the EXACT dedicated Level 6 Calendar grant (cal:list +
    # glofox:read, nothing else) and the unified Calendar grant (the same two
    # reads plus cal:create, whose write surface keeps its own confirmation
    # gate) authorize this READ command.
    if not level6_calendar_read_authorized(ctx.policy):
        try:
            audit.log(
                bot_id=ctx.bot_id,
                operation="level6.calendar",
                tier="n/a",
                decision="deny",
                outcome="blocked",
                detail={"reason": "no exact Level 6 Calendar grant"},
            )
        except Exception as exc:
            print(f"[serve] audit log failure: {exc}", file=sys.stderr)
        send(chat_id, "⚠️ Level 6 calendar denied: no exact Level 6 Calendar grant")
        return

    # 4. Run the command in-process: select the week, read the owner's
    # calendar through the owner-scoped connector, validate the event
    # contract, and join with the pinned Glofox trusted-date read. Lazy
    # imports: an import failure is terminal, never a fallback.
    try:
        import level6_calendar as _l6cal
    except Exception as exc:  # noqa: BLE001
        _level6_calendar_fail_closed(
            ctx, "level6.calendar", f"command unavailable: {exc}", chat_id, send
        )
        return
    try:
        import glofox_api as _glofox
    except Exception as exc:  # noqa: BLE001
        _level6_calendar_fail_closed(
            ctx, "level6.calendar", f"connector unavailable: {exc}", chat_id, send
        )
        return
    try:
        import connectors as _connectors

        lines, markdown = _l6cal.run_calendar_week_rendered(
            # Read EXACTLY the selected Monday-Saturday window from the
            # OWNER's primary calendar — never a caller-supplied id,
            # scope, provider, or date.
            calendar_events=lambda time_min, time_max: _level6_calendar_read_events(
                owner, time_min, time_max
            ),
            # Read the EXACT six calendar-derived dates — never the
            # connector's own clock-driven "next week" window. The dates
            # come only from the validated workout week; nothing
            # caller-supplied reaches here.
            glofox_read=_glofox._week_0830_classes_for_dates,
        )
    except _connectors.ConnectorConfigError:
        _level6_calendar_fail_closed(
            ctx, "level6.calendar",
            "Google Calendar is not configured on this host", chat_id, send
        )
        return
    except _connectors.ConnectorUnavailable:
        hint = "Connect Google Calendar in Settings, then try again."
        try:
            audit.log(bot_id=ctx.bot_id, operation="level6.calendar",
                      tier="tier0", decision="allow", outcome="unavailable",
                      detail={"reason": "connector not connected or expired"})
        except Exception as exc:
            print(f"[serve] audit log failure: {exc}", file=sys.stderr)
        if on_result is not None:
            try:
                on_result({"status": "no_changes", "count": 0,
                           "mode": "level6_calendar", "outcome": "unavailable",
                           "final_response":
                           f"Level 6 calendar read unavailable. {hint}"})
            except Exception as exc:
                print(f"[serve] level6 on_result failure: {exc}",
                      file=sys.stderr)
        send(chat_id, f"⚠️ Level 6 calendar read unavailable. {hint}")
        return
    except Exception as exc:  # noqa: BLE001 — every failure fails closed
        _level6_calendar_fail_closed(
            ctx, "level6.calendar", f"{type(exc).__name__}: {exc}",
            chat_id, send
        )
        return

    if not lines:
        _level6_calendar_fail_closed(
            ctx, "level6.calendar", "the command produced no weekly lines",
            chat_id, send
        )
        return

    # Kyrex Chat renders assistant text as Markdown (react-markdown +
    # remark-gfm), which collapses bare single-newline lines into ONE
    # paragraph. The level6_calendar renderer therefore emits a compact
    # heading + six bullets (bold weekday/date, workout, a second Trainer
    # line) instead of the run-on line list. The durable `lines` and `count`
    # result fields stay the legacy structured list, unchanged.
    message = markdown
    if len(message) > _GLOFOX_RESULT_CHAR_LIMIT:
        message = message[:_GLOFOX_RESULT_CHAR_LIMIT] + " … [truncated]"
    try:
        audit.log(
            bot_id=ctx.bot_id,
            operation="level6.calendar",
            tier="tier0",
            decision="allow",
            outcome="auto",
            detail={"lines": len(lines)},
        )
    except Exception as exc:
        print(f"[serve] audit log failure: {exc}", file=sys.stderr)
    if on_result is not None:
        try:
            on_result({
                "status": "no_changes",
                "final_response": message,
                "mode": "level6_calendar",
                "lines": lines,
                "count": len(lines),
            })
        except Exception as exc:
            print(f"[serve] level6 on_result failure: {exc}", file=sys.stderr)
    send(chat_id, message)


def _run_level6_facebook_message_task(ctx, chat_id, task_text, send,
                                      on_progress=None, on_result=None,
                                      task_id=None):
    """Read the validated Facebook weekly post, then send to the fixed group.

    The existing Browser Bot authorizes the pinned Facebook capture. The
    Calendar Bot authorizes the Glofox join and fixed Messages send. No Level
    6 Bot, calendar workout events, or LLM-generated text are used.
    """
    def unavailable(reason):
        def report(cid, text):
            if task_text == LEVEL6_MESSAGE_PREVIEW_REQUEST and on_result is not None:
                on_result({"status": "error", "mode": "level6_preview", "count": 0,
                           "lines": [], "final_response": text, "errors": [text]})
            send(cid, text)
        _level6_calendar_fail_closed(ctx, "messages.send_level6", reason, chat_id, report)

    if (task_text not in {LEVEL6_MESSAGE_REQUEST, LEVEL6_MESSAGE_PREVIEW_REQUEST,
                          LEVEL6_MESSAGE_TEST_REQUEST}
            or not ctx.bot_owner or not is_calendar_bot_policy(ctx.policy)):
        unavailable("Calendar Bot grant unavailable")
        return
    if (task_text in {LEVEL6_MESSAGE_REQUEST, LEVEL6_MESSAGE_TEST_REQUEST}
            and os.environ.get("KYREX_LEVEL6_SEND_ENABLED") != "1"):
        unavailable("sending is disabled until the preview is reviewed")
        return
    try:
        import bots
        import browser_hosts as hosts
        import level6_weekly as weekly
        import glofox_api as glofox

        owner = ctx.bot_owner
        calendar_bot = bots.get_bot(ctx.bot_id) or {}
        if (str(calendar_bot.get("owner") or "").strip() != owner
                or str(calendar_bot.get("status") or "").strip() != "running"
                or not is_calendar_bot_policy(calendar_bot.get("policy"))):
            raise weekly.Level6Error("Calendar Bot is unavailable")
        message_host = hosts.binding_for(owner, ctx.bot_id)
        browser_host = hosts.binding_for(owner, weekly.BROWSER_BOT_ID)
        browser_bot = bots.get_bot(weekly.BROWSER_BOT_ID)
        if (not message_host or browser_host != message_host
                or not browser_bot
                or str(browser_bot.get("owner") or "").strip() != owner
                or str(browser_bot.get("status") or "").strip() != "running"
                or not is_browser_bot_policy(browser_bot.get("policy"))):
            raise weekly.Level6Error("Browser Bot and Calendar Bot need the same Browser Host")
        weekly_ctx = build_context(weekly.BROWSER_BOT_ID, "level6")
        if (weekly_ctx.bot_owner != owner
                or not is_browser_bot_policy(weekly_ctx.policy)):
            raise weekly.Level6Error("Browser Bot is unavailable")
        lines = []
        title_conflicts = []
        visual_draft = None
        preview = task_text == LEVEL6_MESSAGE_PREVIEW_REQUEST
        if task_text == LEVEL6_MESSAGE_TEST_REQUEST:
            # Exact short test payload; the host's normal fixed-destination
            # send, receipt, and policy checks still apply.
            import browser_operator
            outgoing = browser_operator.GOOGLE_MESSAGES_DELIVERY_TEST
        else:
            def capture(text):
                return _level6_browser_dispatch(
                    weekly_ctx, text, on_progress=on_progress, task_id=task_id)

            if preview:
                import level6_message_schedule
                scheduled_week = level6_message_schedule.expected_week(task_id, owner)
                try:
                    lines, title_conflicts = weekly.run_weekly_preview(
                        dispatch=capture, glofox_read=glofox._week_0830_classes_for_dates)
                except weekly.IncompleteWeeklyPost as incomplete:
                    visual = isinstance(incomplete, weekly.VisualPreview)
                    date_unverified = isinstance(incomplete, weekly.UnverifiedWeekLabel)
                    try:
                        lines, readable_names, visual_draft = weekly.review_glofox_schedule(
                            glofox_read=glofox._week_0830_classes_for_dates, week=scheduled_week,
                            incomplete_post=incomplete)
                    except (weekly.Level6Error, glofox.GlofoxError):
                        reason = ("The recovered image or schedule could not be matched" if visual else
                                  "The Facebook week date was unclear" if date_unverified
                                  else "The Facebook workout list was incomplete")
                        unavailable(f"{reason}, and the Glofox schedule could not be verified.")
                        return
                    if visual_draft:
                        lines = visual_draft
                    else:
                        explanation = (
                            "Recovered six rows from the image. Check special hours and source differences before relying on it."
                            if visual else
                            "Kyrex couldn't verify the week on the Facebook image, so no Facebook workouts are shown."
                            if date_unverified else
                            f"Kyrex matched {readable_names} of 6 workout titles to their dates in the Facebook image.")
                        if not readable_names and not visual and not date_unverified:
                            explanation += " " + incomplete.missing_titles_reason()
                        heading = "#L6Workout visual preview · Review required." if visual else "#L6Workout preview is incomplete."
                        message = (f"{heading} {explanation} "
                                   "The 8:30 AM schedule is from Glofox. "
                                   "A group message draft requires a consistent read of the full workout week.\n\n"
                                   + ("```text\nLevel 6 — Visual workout preview\n\n" if visual else
                                      "```text\nLevel 6 — Incomplete workout preview\n\n")
                                   + "\n".join(lines) + "\n```")
                        if on_result is not None:
                            on_result({"status": "no_changes", "mode": "level6_preview",
                                       "preview_state": "source_incomplete", "message_text": "",
                                       "lines": lines, "count": len(lines), "final_response": message})
                        send(chat_id, message)
                        return
            else:
                lines = weekly.run_weekly(
                    dispatch=capture, glofox_read=glofox._week_0830_classes_for_dates,
                    allow_unverified_trainers=False)
            if len(lines) != 6:
                raise weekly.Level6Error("the weekly post did not yield six workout days")
            if preview:
                if scheduled_week:
                    from datetime import date, timedelta
                    expected_dates = [(date.fromisoformat(scheduled_week) + timedelta(days=i)).isoformat()
                                      for i in range(6)]
                    actual_dates = [re.search(r"\b\d{4}-\d{2}-\d{2}\b", line) for line in lines]
                    if [match.group(0) if match else None for match in actual_dates] != expected_dates:
                        raise weekly.Level6Error(
                            f"The upcoming workout week ({scheduled_week}) is not available yet. "
                            "No message was prepared or sent.")
            plain = ["#L6Workout", "", "🏋️ Level 6 — Workout Week"]
            for line in lines:
                summary, _, trainer = line.rpartition(" — trainer: ")
                if trainer and summary:
                    plain.extend([summary, f"Trainer: {trainer}"])
                else:
                    plain.append(line)
            outgoing = "\n".join(plain)
        if title_conflicts:
            message = ("#L6Workout preview\n\n"
                       "The draft uses Glofox’s title for each class flagged below. "
                       "Review the exact message and recipients before sending.\n\n"
                       "```text\n" + outgoing + "\n```\n\n"
                       "**Source differences**\n\n```text\n"
                       + "\n".join(title_conflicts) + "\n```")
        elif preview and visual_draft:
            message = ("#L6Workout visual draft · Nothing sent. Review the recovered workout names, "
                       "special hours and recipients before sending.\n\n```text\n" + outgoing + "\n```")
        elif preview:
            message = "Preview only — nothing sent.\n\n```text\n" + outgoing + "\n```"
        else:
            spec = json.dumps({
                "google_messages_level6": True,
                "url": "https://messages.google.com/web/",
                "message": outgoing,
            }, ensure_ascii=False, separators=(",", ":"))
            result, error = browser_host_dispatch(
                ctx, spec, on_progress=on_progress,
                task_id=task_id,
                profile_bot_id=LEVEL6_MESSAGES_PROFILE_ID)
            if error or not isinstance(result, dict) or result.get("status") not in {"ok", "no_changes"}:
                raise weekly.Level6Error(error or "Google Messages host rejected the send")
            message = str(result.get("final_response") or (
                "✅ Sent Kyrex delivery test to the group."
                if task_text == LEVEL6_MESSAGE_TEST_REQUEST else
                "✅ Sent #L6Workout to the group."))
    except Exception as exc:
        unavailable(f"{type(exc).__name__}: {exc}")
        return
    if on_result is not None:
        result = {"status": "no_changes", "final_response": message,
                  "mode": "level6_preview" if preview else "level6_delivery",
                  "lines": lines, "count": len(lines),
                  "message_text": outgoing if preview else ""}
        if preview:
            result["preview_state"] = "title_conflict" if title_conflicts else "ready"
        on_result(result)
    send(chat_id, message)


def _run_level6_calendar_batch_task(
        ctx, chat_id, task_text, task_id, send, *, on_progress=None,
        on_result=None, on_approval=None, on_approval_resolved=None):
    """Create missing tagged all-day workouts with one explicit approval.

    The existing verified source path or a validated six-row owner-pasted list
    supplies dates/titles. Pasted data is labelled as unverified in the review.
    The owner's preferred calendar is read before and after confirmation.
    """
    def reply(message, *, count=0, failed=False, stage=None):
        if on_result is not None:
            try:
                on_result({"status": "error" if failed else "no_changes",
                           "final_response": message, "count": count,
                           "stage": stage})
            except Exception:  # noqa: BLE001 — keep the owner informed
                pass
        send(chat_id, message)

    import level6_calendar_batch as batch
    pasted = isinstance(task_text, str) and task_text.startswith(batch.PASTED_TASK_PREFIX)
    if ((task_text != LEVEL6_CALENDAR_BATCH_REQUEST and not pasted) or not ctx.bot_owner
            or not is_calendar_bot_policy(ctx.policy) or not task_id):
        reply("⚠️ Level 6 calendar batch unavailable for this Calendar Bot.", failed=True)
        return

    weekly = None
    stage = "setup"
    try:
        import bots
        import browser_hosts as hosts
        import cal_writer
        import connectors
        import glofox_api as glofox
        import level6_calendar_batch as batch
        import level6_weekly as weekly
        from task_store import CloudTaskStore, STATUS_RUNNING

        owner = ctx.bot_owner
        bot = bots.get_bot(ctx.bot_id)
        if (not bot or bot.get("owner") != owner
                or bot.get("status") != "running"
                or not is_calendar_bot_policy(bot.get("policy"))):
            raise batch.CalendarBatchError('Your running Calendar Bot is required.')
        if not pasted:
            browser = bots.get_bot(weekly.BROWSER_BOT_ID)
            host = hosts.binding_for(owner, ctx.bot_id)
            if (not browser or browser.get('owner') != owner or browser.get('status') != 'running'
                    or not is_browser_bot_policy(browser.get('policy')) or not host
                    or hosts.binding_for(owner, weekly.BROWSER_BOT_ID) != host):
                raise batch.CalendarBatchError('Browser Bot and Calendar Bot need the same Browser Host')
            weekly_ctx = build_context(weekly.BROWSER_BOT_ID, 'level6')
            if weekly_ctx.bot_owner != owner or not is_browser_bot_policy(weekly_ctx.policy):
                raise batch.CalendarBatchError('Browser Bot is unavailable')

        accepted = CloudTaskStore().get(task_id) if pasted else None
        claim = (accepted.get('run_id'), accepted.get('claimed_by')) if accepted else None

        def still_running():
            record = CloudTaskStore().get(task_id)
            if pasted:
                current = bots.get_bot(ctx.bot_id) or {}
                if (current.get('owner') != owner or current.get('status') != 'running'
                        or not is_calendar_bot_policy(current.get('policy')) or not claim or not all(claim)
                        or not record or (record.get('run_id'), record.get('claimed_by')) != claim):
                    return False
            return (record is not None and record.get("status") == STATUS_RUNNING
                    and not record.get("cancel_requested")
                    and (not pasted or (record.get('chat_id') == owner and record.get('bot_id') == ctx.bot_id
                         and record.get('executor_prefix') == 'level6' and record.get('task_text') == task_text)))

        if not still_running():
            raise batch.CalendarBatchError("calendar task is not running")
        stage = "pasted workout validation" if pasted else "workout source read"
        if pasted:
            intents = batch.pasted_intents_from_task(task_text)
        else:
            lines = weekly.run_weekly(
                dispatch=lambda text: _level6_browser_dispatch(
                    weekly_ctx, text, on_progress=on_progress, task_id=task_id),
                glofox_read=glofox._week_0830_classes_for_dates)
            intents = batch.intents_from_week(lines)
        time_min, time_max = batch.week_bounds(intents)
        stage = "calendar duplicate check"
        store = connectors.default_store()
        reader = store.calendar(owner)
        destination = store.preferred_calendar(owner)
        binding = ({'calendar': destination, 'connected_at': store.status(owner, 'google').get('connected_at')}
                   if pasted else None)

        def missing():
            if store.preferred_calendar(owner) != destination:
                raise batch.CalendarBatchError('The selected calendar changed; request a new review.')
            if binding and store.status(owner, 'google').get('connected_at') != binding['connected_at']:
                raise batch.CalendarBatchError('The Calendar account changed; request a new review.')
            events = reader.events(
                time_min=time_min, time_max=time_max,
                max_results=100, calendar_id=destination,
                require_complete=True)
            return batch.missing_intents(intents, events)

        pending = missing()
        if not pending:
            count = "six" if len(intents) == 6 else str(len(intents))
            reply(f"All {count} Level 6 workouts are already on your calendar.")
            return
        if not still_running():
            raise batch.CalendarBatchError("calendar task was cancelled")
        stage = "calendar approval"
        detail = batch.approval_detail(pending)
        if pasted:
            detail = 'Source: your pasted workout list, not independently verified.\nCalendar: ' + str(destination) + '\n' + detail
        approved = _request_in_process_approval(
            ctx, chat_id, send, tier=1,
            summary=f"Add {len(pending)} Level 6 workout(s) to your calendar",
            detail=detail, on_approval=on_approval,
            on_approval_resolved=on_approval_resolved)
        if not approved:
            reply("Calendar approval declined or expired. No workouts were added.")
            return
        if not still_running() or missing() != pending:
            raise batch.CalendarBatchError(
                "calendar changed during approval; request again to review it")

        stage = "calendar create"
        created = []
        writer = store.calendar_writer(owner)
        for intent in pending:
            if not still_running():
                reply("⚠️ Calendar task stopped after creating "
                      f"{len(created)} event(s): " + ", ".join(created),
                      count=len(created), failed=True, stage=stage)
                return
            try:
                if pasted:
                    writer.create_event(cal_writer.to_google_event(intent), expected_binding=binding)
                else:
                    writer.create_event(cal_writer.to_google_event(intent))
            except Exception as exc:
                # Provider failures may occur after a create was committed.
                # The next request re-reads the calendar and skips matches.
                reply("⚠️ Calendar create stopped after "
                      f"{len(created)} confirmed event(s). Check your calendar "
                      "before retrying; exact matches will be skipped. "
                      f"({type(exc).__name__})", count=len(created),
                      failed=True, stage=stage)
                return
            created.append(intent["start"])
        reply(f"✅ Added {len(created)} Level 6 workout(s) to your calendar: "
              + ", ".join(created), count=len(created))
    except Exception as exc:
        # No host/provider detail (which might contain a URL or token) reaches
        # Chat; the batch's own controlled, non-sensitive errors are safe.
        if batch is not None and isinstance(exc, batch.CalendarBatchError):
            detail = str(exc)
        elif weekly is not None and isinstance(exc, weekly.Level6Error):
            detail = exc.public_message
        else:
            detail = type(exc).__name__
        reply(f"⚠️ Level 6 calendar batch stopped during {stage}: {detail}",
              failed=True, stage=stage)


def browser_session_for(ctx: "ExecutionContext"):
    """Reuse/create the managed browser session for a bound Bot.

    Returns ``(session, reused)`` or ``(None, False)`` when no session may
    exist for this context. A session requires BOTH an owner and a bot id
    (the isolation key); an unbound or ownerless context gets none, and the
    executor then falls back to its per-run directory. Every failure — a
    missing module, an unconfigured encryption secret, a registry fault —
    degrades to "no managed session" rather than failing the task: lifecycle
    is an enhancement, never a precondition for running an operation.
    """
    if ctx is None or getattr(ctx, "rift_path", None) is None:
        return None, False
    owner = str(getattr(ctx, "bot_owner", "") or "").strip()
    bot_id = str(getattr(ctx, "bot_id", "") or "").strip()
    if not owner or not bot_id:
        return None, False
    try:
        import browser_sessions as _sessions
        return _sessions.get_or_create(owner, bot_id)
    except Exception as exc:  # noqa: BLE001 — never fail a task on lifecycle
        print(f"[serve] browser session unavailable: {exc}", file=sys.stderr)
        return None, False


def browser_session_detach(ctx: "ExecutionContext") -> None:
    """Mark a bound Bot's session ``disconnected`` after its task finishes.

    Detaching — never ending — is what makes reconnect work: the browser
    record and any parked approval survive the UI going away.
    """
    owner = str(getattr(ctx, "bot_owner", "") or "").strip()
    bot_id = str(getattr(ctx, "bot_id", "") or "").strip()
    if not owner or not bot_id:
        return
    try:
        import browser_sessions as _sessions
        _sessions.mark_disconnected(owner, bot_id)
    except Exception:
        pass


def browser_host_dispatch(ctx: "ExecutionContext", task_text: str, *,
                          session_id: str = "", on_progress=None,
                          profile_bot_id=None, task_id=None):
    """Dispatch a browser task to the Bot's EXPLICITLY bound Browser Host.

    Returns ``(result, error)``. ``error`` is ``None`` ONLY on success; EVERY
    other outcome is a FAIL-CLOSED error string, because a production browser
    task has NO local executor:

      * the context carries no owner/bot id (a fault),
      * the Browser Host registry cannot be imported or read (a fault),
      * the Bot has NO explicit binding, or its binding is revoked/invalid,
      * the bound host is offline/unavailable, or the Cloud's own allowlist
        preflight rejects the task.

    There is deliberately NO implicit single-host fallback and NO local
    fallback. Dispatch happens only when an EXPLICIT binding exists
    (``browser_hosts.binding_for``), and the channel resolves the host with
    ``host_for(owner, bot_id)`` — which returns ``None`` for an unbound Bot
    rather than guessing an owner's only host. Cloud policy, the Bot allowlist,
    host-side intersection, managed sessions, approvals, and audit are all
    preserved because the task flows through the SAME channel the host uses.
    ``profile_bot_id`` defaults to the authorization Bot id. Its sole split
    use is the fixed Level 6 route, and the channel independently rejects any
    other split identity before host dispatch.
    """
    owner = str(getattr(ctx, "bot_owner", "") or "").strip()
    bot_id = str(getattr(ctx, "bot_id", "") or "").strip()
    profile_bot_id = str(profile_bot_id or bot_id).strip()
    if not owner or not bot_id:
        return None, ("a browser task requires an owner-scoped Browser Bot "
                      "binding (no Bot owner/id in context)")
    try:
        import browser_hosts as _hosts
    except Exception as exc:  # noqa: BLE001 — fail closed, never local
        return None, f"browser host registry unavailable: {exc}"
    try:
        # The dedicated Messages profile is host-local state owned by the
        # authorized Calendar Bot, not a second owner-controlled Bot. Bind
        # the task to that Calendar Bot's explicit host.
        fixed_messages_profile = False
        if profile_bot_id == LEVEL6_MESSAGES_PROFILE_ID:
            try:
                import browser_operator as _bo
                parsed = _bo.parse_spec(task_text)
                fixed_messages_profile = (
                    len(parsed) == 1
                    and parsed[0].get("action") == _bo.GOOGLE_MESSAGES_LEVEL6_ACTION
                    and is_calendar_bot_policy(ctx.policy))
            except Exception:
                pass
        bound_host = _hosts.binding_for(
            owner, bot_id if fixed_messages_profile else profile_bot_id)
    except Exception as exc:  # noqa: BLE001 — fail closed, never local
        return None, f"browser host registry fault: {exc}"
    if not bound_host:
        return None, (f"no Browser Host is bound to Bot {profile_bot_id!r} — bind one "
                      "before running a browser task")
    try:
        import browser_host_channel as _channel
        import browser_host_bridge as _bridge
        result, error = _bridge.request_browser_dispatch(
            owner=owner, bot_id=bot_id, host_id=bound_host,
            task_text=task_text, session_id=session_id,
            task_id=str(task_id or ""), on_progress=on_progress,
            profile_bot_id=profile_bot_id,
        )
        # The bridge owns the topology decision: when THIS process owns a
        # live channel it dispatches synchronously through the SAME
        # HostManager path; the worker process (no channels) creates the
        # durable request and waits for the socket-owning process's terminal
        # result. ``error`` is None only on success; every other outcome is a
        # fail-closed string (accurate HostUnavailable, or the explicit
        # BrowserChannelUnavailable topology error). No local fallback.
        return result, error
    except Exception as exc:  # noqa: BLE001 — fail closed, never local
        return None, f"{type(exc).__name__}: {exc}"


def build_context(
    session_key: str,
    executor_prefix: str = "repo",
    allow_bot_resolution: bool = True,
) -> ExecutionContext:
    """Build an :class:`ExecutionContext` for a task.

    When a Bot is bound to *session_key*, the context is populated from that
    Bot's registry entry (rift, policy, id).  When the session is unbound
    (no Bot matches, or the registry is corrupt/unloadable), the context
    carries ``rift_path=None``, an empty policy, and ``bot_id`` set to
    *executor_prefix* so the audit trail is still populated with a meaningful
    identifier.

    ``allow_bot_resolution=False`` skips the Bot registry entirely and always
    yields the unbound context.  Web-submitted tasks use this: a web task's
    ``session_key`` is the operator's GitHub username, and merely matching a
    registered Bot's id must never bind a web task to that Bot's Rift,
    policy, or identity.  Telegram/bot sessions keep the default (registry
    lookup) so bound-Bot behaviour is unchanged.

    Never raises.  A registry load failure is handled inside ``resolve_bot``
    and produces an unbound context.
    """
    bot = resolve_bot(session_key) if allow_bot_resolution else None
    if bot is not None:
        ctx = ExecutionContext(
            session_id=session_key,
            rift_path=bot.get("rift"),
            policy=bot.get("policy", {}),
            bot_id=bot.get("id", executor_prefix),
            bot_owner=str(bot.get("owner") or "").strip(),
            browser_allowlist=bot_browser_allowlist(bot),
            model=str(bot.get("model") or "").strip(),
            system_prompt=str(bot.get("system_prompt") or "").strip(),
        )
        # Per-Bot LLM configuration. A Bot that references a provider profile
        # is served ONLY with that profile's provider/base URL/key/headers —
        # never the host's global provider. A reference that cannot be
        # resolved records llm_error so the executor fails closed instead of
        # silently running on the globals.
        try:
            llm = _bot_llm_config(bot)
        except Exception as exc:  # noqa: BLE001 — any resolution fault fails closed
            ctx.llm_error = str(exc)
        else:
            if llm:
                ctx.llm_provider = str(llm.get("provider") or "")
                ctx.llm_base_url = str(llm.get("base_url") or "")
                ctx.llm_api_key = str(llm.get("api_key") or "")
                ctx.llm_headers = dict(llm.get("headers") or {})
                ctx.llm_profile_id = str(llm.get("profile_id") or "")
        return ctx
    return ExecutionContext(
        session_id=session_key,
        rift_path=None,
        policy=dict(UNBOUND_POLICY),
        bot_id=executor_prefix,
    )


def _bot_llm_config(bot: dict):
    """Resolve a bound Bot's provider-profile config, or ``None``.

    Returns ``{provider, base_url, api_key, headers, model, profile_id}`` when
    the Bot references a resolvable provider profile (owner-scoped), or
    ``None`` when the Bot has NO profile reference — a legacy/unconfigured
    Bot keeps the executor's existing environment behaviour. Raises for a Bot
    that DOES reference a profile which cannot be resolved (missing, another
    owner's, model not in the profile, or no key) so the caller can fail
    closed.

    Lazy import: the web backend owns the encrypted profile store and the
    resolver; it is added to sys.path on demand so serve.py stays importable
    in deployments without the web backend present.
    """
    profile_id = str((bot or {}).get("provider_profile_id") or "").strip()
    if not profile_id:
        return None
    owner = str((bot or {}).get("owner") or "").strip()
    backend_dir = SCRIPT_DIR / "web" / "backend"
    if str(backend_dir) not in sys.path:
        sys.path.insert(0, str(backend_dir))
    import bot_provider  # noqa: E402 — lazy: web-backend-only dependency
    return bot_provider.resolve_bot_provider(owner, bot)


def apply_bot_identity_env(env: dict, ctx: "ExecutionContext") -> None:
    """Propagate a bound Bot's model and system prompt to the executor env.

    The repo executor (git_workflow -> headless_agent -> core_bridge.py)
    resolves its provider/model from KYREX_PROVIDER / KYREX_MODEL and injects
    the Bot system prompt from KYREX_CHAT_SYSTEM_PROMPT — the same env keys
    the read-only Chat engine path already uses. This keeps a Bot's identity
    (model + prompt) authoritative on the executor path too. Only called for
    a bound Bot (``ctx.rift_path`` set), so unbound/web tasks keep the
    process environment untouched.
    """
    env["KYREX_BOT_ID"] = str(ctx.bot_id or "")
    # Session isolation needs the owner too, so two Bots' browser sessions
    # (or one Bot serving two owners) never share a user-data directory.
    env["KYREX_BOT_OWNER"] = str(getattr(ctx, "bot_owner", "") or "")
    # The Browser Operator enforces this allowlist server-side on every
    # navigation and action. An empty list is delivered as an empty list —
    # the executor, not the env, decides that empty means "deny all".
    allowlist = getattr(ctx, "browser_allowlist", None)
    if allowlist:
        env["KYREX_BROWSER_ALLOWLIST"] = json.dumps(list(allowlist))
    # Per-Bot LLM configuration takes absolute priority. A Bot that references
    # a provider profile runs ONLY with that profile's provider/base URL/key/
    # headers — the KYREX_* globals (and the legacy model-prefix provider) are
    # never consulted for it.
    llm_error = str(getattr(ctx, "llm_error", "") or "").strip()
    llm_key = str(getattr(ctx, "llm_api_key", "") or "").strip()
    model = (ctx.model or "").strip()
    if llm_error:
        # A Bot that references a profile which cannot be resolved must fail
        # closed: strip the global credentials/model so the run reports a
        # clear provider error instead of silently borrowing the host's key.
        env["KYREX_PROVIDER_ERROR"] = llm_error
        env["KYREX_API_KEY"] = ""
        env["KYREX_MODEL"] = ""
        env.pop("KYREX_BASE_URL", None)
        env.pop("OPENAI_BASE_URL", None)
        env.pop("ANTHROPIC_BASE_URL", None)
    elif llm_key:
        llm_provider = (
            str(getattr(ctx, "llm_provider", "") or "").strip().lower() or "openai"
        )
        env["KYREX_PROVIDER"] = llm_provider
        env["KYREX_API_KEY"] = llm_key
        base_url = str(getattr(ctx, "llm_base_url", "") or "").strip()
        if llm_provider == "anthropic":
            if base_url:
                env["ANTHROPIC_BASE_URL"] = base_url
        elif base_url:
            env["KYREX_BASE_URL"] = base_url
            env["OPENAI_BASE_URL"] = base_url
        headers = getattr(ctx, "llm_headers", None) or {}
        if headers:
            env["KYREX_PROVIDER_HEADERS"] = json.dumps(headers)
        if model:
            # The exact configured model is authoritative; a "provider:model"
            # prefix is tolerated but the model name is what runs.
            env["KYREX_MODEL"] = (
                model.partition(":")[2].strip() if ":" in model else model
            )
    elif model:
        if ":" in model:
            provider, _, name = model.partition(":")
            provider = provider.strip().lower()
            name = name.strip()
            if provider:
                env["KYREX_PROVIDER"] = provider
            if name:
                env["KYREX_MODEL"] = name
        else:
            env["KYREX_MODEL"] = model
    system_prompt = (ctx.system_prompt or "").strip()
    if str(getattr(ctx, "bot_owner", "") or "").strip():
        import email_identity

        system_prompt += "\n\n" + email_identity.context(ctx.bot_owner)
    if system_prompt:
        env["KYREX_CHAT_SYSTEM_PROMPT"] = system_prompt


# ---------------------------------------------------------------------------
# Engine session isolation — per-conversation durable history.
# ---------------------------------------------------------------------------

def _safe_segment(value, fallback: str = "unknown") -> str:
    """Filesystem-safe single path segment (never '.', '..', or empty)."""
    raw = str(value or "").strip()
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in raw)
    safe = safe.strip(".") or ""
    return safe[:128] or fallback


def conversation_session_dir(owner, bot_id, conversation_id) -> str:
    """Absolute engine-session directory for one conversation.

    The single isolation key for a conversation's durable engine history:
    ``(owner, bot_id, conversation_id)``. Two conversations bound to the SAME
    Bot resolve to DIFFERENT directories, so a new conversation can never load
    another conversation's messages, files, task state, or loop state — while
    the Bot's shared policy, Rift, provider, and model are untouched.

    The directory lives under the Cloud data root (NOT the Rift), so session
    and audit files never appear as uncommitted files in the Bot's workspace,
    and one workspace never leaks into another conversation's session path.

    The result is deterministic for a given key (stable across worker
    retries/resumes), so a resumed task reloads exactly its own history.
    """
    base = data_dir() / "engine_sessions"
    path = (base
            / _safe_segment(owner, "owner")
            / _safe_segment(bot_id, "bot")
            / _safe_segment(conversation_id, "conversation"))
    return str(path)


# ---------------------------------------------------------------------------
# Host loop — moved from telegram_bot.py. Transport-neutral: nothing here
# imports or knows about Telegram. The adapter injects send/edit callables.
# ---------------------------------------------------------------------------

BASE_BRANCH = os.environ.get("KYREX_TARGET_BASE", "main")
SCRIPT_DIR = Path(__file__).resolve().parent

TASK_TIMEOUT = int(os.environ.get("KYREX_TASK_TIMEOUT", "1800"))

APPROVAL_TIMEOUT = int(os.environ.get("KYREX_APPROVAL_TIMEOUT", "600"))

# Per-session locking. The transport chooses the session key and this module
# treats it as opaque — it is a chat id today, but a forum topic or an HTTP
# session tomorrow, and nothing here should assume otherwise.
#
# One lock per session rather than one globally is an approval-model
# constraint before it is a throughput one: handle_approval_reply resolves a
# bare "y" by finding the single pending approval for a session, and two
# concurrent tasks in one session make that reply ambiguous with no safe
# default.
_session_locks: dict[str, threading.Lock] = {}
_session_locks_guard = threading.Lock()


def session_lock(session_key) -> threading.Lock:
    """The lock for one session, created on first use.

    The dict is never pruned. A lock is a few dozen bytes and the key space is
    the set of sessions that have ever run a task, so this is bounded in
    practice — but it is unbounded in principle, and worth revisiting if K-Bot
    ever serves many short-lived sessions.
    """
    key = str(session_key)
    with _session_locks_guard:
        lock = _session_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _session_locks[key] = lock
        return lock


def session_busy(session_key) -> bool:
    return session_lock(session_key).locked()


def any_session_busy() -> bool:
    with _session_locks_guard:
        return any(lock.locked() for lock in _session_locks.values())


# Keyed by (session_key, message_id). The session component is what stops a
# reply in one session from resolving an approval in another — a message_id
# alone is only unique within a chat.
pending_approvals: dict[tuple, dict] = {}

STATUS_LABELS = {
    "pr_opened": "✅ PR opened",
    "pushed_pr_skipped": "✅ Pushed (no PR — see reason below)",
    "pushed_no_pr": "✅ Pushed (PR skipped by request)",
    "no_changes": "ℹ️ No changes were needed",
    "review_flagged": "⚠️ Self-review flagged a mismatch — branch pushed, PR held back",
    "agent_failed": "❌ Agent did not complete",
    "git_failed": "❌ Git operation failed",
    "error": "❌ Unexpected error",
}


def format_result(result: dict) -> str:
    if result.get("mode") == "gmail_forwarding":
        return str(result.get("final_response") or "")
    if result.get("mode") == "browser_read" and result.get("status") == "no_changes":
        # Keep the beginning of a read (often the requested address/time) and
        # the actual post-redirect source supplied by the host. No screenshot
        # paths or browser session metadata belong in the answer.
        from urllib.parse import urlsplit
        sources = []
        for url in (result.get("browser_sources") or [])[:10]:
            if not isinstance(url, str):
                continue
            try:
                parsed = urlsplit(url)
                if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
                    sources.append("Source: " + url[:2000])
            except ValueError:
                continue
        return "\n".join(sources + [str(result.get("final_response") or "")[:12000]]).strip() or "No readable page text returned."
    if result.get("mode") == "developer" and result.get("status") in ("completed", "no_changes"):
        return '\n\n'.join(str(result[key]).strip() for key in ('workspace_notice', 'final_response')
                           if result.get(key))[:12000]
    status = result.get("status", "unknown")
    final_response = result.get("final_response", "").strip()

    # Nothing changed on disk means there's no git/review/PR outcome to
    # report at all — this was just a question. Read like a normal chatbot
    # answer, not a task-status label with nothing behind it.
    if status == "no_changes":
        # Bounded Gmail and Calendar reads are self-contained answers. Their
        # first lines identify the selected message or calendar day, so tail
        # truncation would silently remove relevant results (including today).
        # Other conversational answers keep the existing bounded-tail behavior.
        if result.get("mode") in ("search", "message", "read", "read_query",
                                  "latest", "calendar", "level6_preview", "fitness", "vision"):
            return final_response or "(no response)"
        return final_response[-600:] if final_response else "(no response)"

    lines = [STATUS_LABELS.get(status, f"Status: {status}")]

    review = result.get("review")
    if review and review.get("available"):
        verdict = "matches task" if review.get("matches_task") else "possible mismatch"
        lines.append(f"🔍 Self-review: {verdict} — {review.get('reasoning', '')}")

    pr = result.get("pull_request")
    if pr and pr.get("url"):
        lines.append(f"🔗 {pr['url']}")
    elif pr and pr.get("skipped"):
        lines.append(f"(PR not opened: {pr.get('reason', 'unknown reason')})")

    final_response = result.get("final_response", "").strip()
    if final_response:
        lines.append("")
        lines.append(final_response[-800:])

    errors = result.get("errors") or []
    if errors and status in ("agent_failed", "git_failed", "error"):
        lines.append("")
        lines.append(f"Error: {errors[-1][:500]}")

    return "\n".join(lines)


def handle_approval_reply(chat_id, reply_text, reply_to_id=None,
                          session_key=None) -> bool:
    """Route a Telegram reply to its pending approval, if any.

    Returns True if the message was consumed as an approval reply, False
    otherwise so handle_message proceeds normally.

    A message is consumed as an approval reply only if its text plausibly
    answers the pending approval:
      - Tier 1: exactly y, yes, n, or no (case-insensitive).
      - Tier 2: the exact token (case-sensitive, after strip).

    Matching strategies:
      1. reply_to_message matches a known pending approval AND text plausibly
         answers → consume.
      2. reply_to_message matches nothing in pending_approvals AND text looks
         like a tier-1 answer (y/yes/n/no) → stale reply, consume.
      3. bare message (no reply_to) with exactly one pending approval for this
         chat AND text plausibly answers → consume.
      Every other message → fall through (return False) so it can be handled
      as a normal task, including messages carrying a reply_to_message.
    """
    skey = str(session_key if session_key is not None else chat_id)
    # The Telegram adapter knows the chat but not which Bot a task was
    # bound to, so a reply to a bot-bound approval arrives with no session
    # key and would otherwise miss. Recover the session from the approval
    # this reply points at - but only among approvals raised in this chat,
    # because a message id is unique within a chat and not across them.
    if reply_to_id is not None and session_key is None:
        for (_sk, _mid), _pending in pending_approvals.items():
            if _mid == reply_to_id and _pending.get("chat_id") == chat_id:
                skey = str(_sk)
                break
    reply_to = reply_to_id is not None
    reply_text = (reply_text or "").strip()

    if reply_to:
        pending = pending_approvals.get((skey, reply_to_id))
        if not pending:
            # reply_to doesn't match any pending approval.
            # If the text looks like a tier-1 answer (y/yes/n/no), treat as
            # stale reply and consume.  Anything else falls through so it
            # can be launched as a normal task.
            if reply_text.lower() in ("y", "yes", "n", "no"):
                return True
            return False
        if chat_id != pending["chat_id"]:
            return False  # reply from wrong chat — ignore
    else:
        # Bare message, no reply_to.  Accept it as an approval reply only if
        # exactly one approval is pending for this chat.
        # Scope to this session only. Scanning every pending approval would
        # let a bare "y" here resolve an approval that belongs elsewhere,
        # which is the exact confusion the session component of the key
        # exists to prevent.
        # With an explicit session key, scope to that session. Without one,
        # the caller is a transport that knows the chat but not which Bot the
        # task was bound to - so scope to the chat instead. Both are narrower
        # than "any pending approval anywhere", which is what must not happen.
        _scope_for_bare_reply = session_key is not None
        pending_for_session = {
            k: v for k, v in pending_approvals.items()
            if (k[0] == skey if _scope_for_bare_reply
                else v.get("chat_id") == chat_id)
        }
        if len(pending_for_session) != 1:
            return False
        pending = next(iter(pending_for_session.values()))

    tier = pending["tier"]

    # Plausibility gate: the text must plausibly answer this pending approval.
    if tier == 1:
        if reply_text.lower() not in ("y", "yes", "n", "no"):
            return False  # not a plausible approval answer — fall through
    elif tier == 2:
        if reply_text != (pending["token"] or ""):
            return False  # not a plausible approval answer — fall through

    approved = False
    if tier == 1:
        approved = reply_text.lower() in ("y", "yes")
    elif tier == 2:
        approved = reply_text == (pending["token"] or "")

    decision = "APPROVED" if approved else "DENIED"
    pending["result"] = decision
    pending["event"].set()
    return True


def _developer_github_read(ctx, executor_prefix, frame):
    """Serve a child request with parent-owned identity and current read grant."""
    if not isinstance(frame, dict):
        frame = {}
    response = {'type': 'confirm_response', 'id': frame.get('id'), 'approved': False,
                'result': {'error': 'GitHub repository reads are not granted to this developer task.'}}
    try:
        owner = str(getattr(ctx, 'bot_owner', '') or '').strip()
        bot = bots.load_bots().get(ctx.bot_id) or {}
        if (executor_prefix != 'developer' or frame.get('value') != 'github_read'
                or not owner or bot.get('owner') != owner or not bots.is_running(bot)
                or effective_permissions(ctx.policy).get('repo:read') != 0
                or effective_permissions(bot.get('policy')).get('repo:read') != 0):
            return response
        from github_connection import GitHubConnection, GitHubError
        args = {key: frame.get(key, '') for key in ('repository', 'path', 'ref')}
        if any(not isinstance(value, str) for value in args.values()):
            raise GitHubError('GitHub read arguments must be text.')
        args.update({key: frame[key] for key in ('offset', 'limit', 'expected_sha') if key in frame})
        result = GitHubConnection().read(owner, frame.get('action', 'status'), **args)
        if not isinstance(result, dict) or not result:
            raise GitHubError('GitHub host returned no repository data.')
        response.update(approved=True, result=result)
    except Exception as exc:
        from github_connection import GitHubError
        response['result'] = {'error': str(exc) if isinstance(exc, GitHubError)
                              else 'GitHub connection storage is unavailable.'}
    return response


def run_task(chat_id, repo_url, task_text, executor_prefix="repo",
             send=None, edit=None, session_key=None, task_id=None,
             on_approval=None, on_approval_resolved=None,
             on_result=None, on_progress=None, resolve_bot=True,
             conversation_id=None):
    """Host-side task runner. `send(chat_id, text) -> message_id | None` and
    `edit(chat_id, message_id, text)` are injected by the transport, so this
    module stays free of any Telegram dependency."""
    _skey = str(session_key if session_key is not None else chat_id)
    # Build the execution context once.  When a Bot is bound to this session
    # the context carries its rift, policy, and id.  When unbound the context
    # carries rift_path=None, empty policy, and bot_id set to executor_prefix.
    # resolve_bot=False (web-submitted sessions) skips the Bot registry so a
    # GitHub username that merely equals a Bot id can never bind that Bot.
    ctx = build_context(_skey, executor_prefix, allow_bot_resolution=resolve_bot)
    status_msg_id = None
    progress_lines = []
    last_edit = 0.0
    # Managed browser session for this task (bound Bot browser tasks only).
    # Declared before the try so the finally block can always detach it.
    _browser_session = None
    _browser_session_reused = False

    def maybe_edit():
        nonlocal last_edit
        now = time.monotonic()
        if status_msg_id and now - last_edit > 2.5:  # throttle: Telegram edit rate limits
            last_edit = now
            body = "\n".join(f"  → {p}" for p in progress_lines[-6:])
            edit(chat_id, status_msg_id, f"⏳ Working: {task_text}\n{body}")

    try:
        if executor_prefix == 'home_assistant':
            from home_assistant import run_task as run_home_assistant
            run_home_assistant(ctx, str(chat_id), task_text, task_id, conversation_id, on_result)
            return
        if executor_prefix == 'rift_sandbox':
            from rift_sandbox import run_task as run_sandbox_test
            run_sandbox_test(ctx, str(chat_id), task_text, task_id, conversation_id,
                             on_progress, on_result)
            return
        if executor_prefix == 'gmail_forwarding':
            from gmail_forwarding import run as run_forwarding
            run_forwarding(ctx, str(chat_id), task_text, task_id, send, on_result=on_result,
                           on_approval=on_approval, on_approval_resolved=on_approval_resolved)
            return
        if executor_prefix == 'gmail_cleanup':
            from gmail_cleanup import run as run_cleanup
            run_cleanup(ctx,str(chat_id),task_text,task_id,send,on_result=on_result,
                        on_approval=on_approval,on_approval_resolved=on_approval_resolved,on_progress=on_progress)
            return
        if executor_prefix == 'calendar_briefing':
            from calendar_briefing import run_scan as run_briefing
            result = run_briefing(ctx, str(chat_id), task_text, task_id)
            if on_result:
                on_result(result)
            return
        if executor_prefix == 'calendar_watch':
            from calendar_watch import run_scan
            run_scan(ctx, str(chat_id), task_text, task_id, send,
                     on_result=on_result, on_progress=on_progress)
            return
        if executor_prefix == 'budget_watch':
            from budget_scan import run_scan
            run_scan(ctx, str(chat_id), task_text, task_id, send,
                     on_result=on_result, on_progress=on_progress)
            return
        if executor_prefix == 'event_calendar':
            from calendar_watch import run_review
            run_review(ctx, str(chat_id), task_text, task_id, conversation_id, send,
                       on_result=on_result, on_progress=on_progress,
                       on_approval=on_approval, on_approval_resolved=on_approval_resolved)
            return
        if executor_prefix == 'member_bookings':
            from member_bookings import run_task as run_member_bookings
            run_member_bookings(ctx, str(chat_id), task_text, task_id, conversation_id, send,
                on_progress=on_progress, on_result=on_result,
                on_approval=on_approval, on_approval_resolved=on_approval_resolved)
            return
        if executor_prefix == "vision":
            from vision import run_task as run_vision
            run_vision(ctx, str(chat_id), task_text, task_id, conversation_id, send,
                       on_progress=on_progress, on_result=on_result)
            return
        if executor_prefix == "fitness":
            from fitness_delegation import run_task as run_fitness
            run_fitness(ctx, str(chat_id), task_text, task_id, conversation_id, send,
                        on_progress=on_progress, on_result=on_result)
            return
        # Glofox schedule connector — the smallest exact Bot task path. Runs
        # IN-PROCESS (no process spawn): a fixed, structured request with NO
        # caller-controlled URL, branch, method, body, filter, or date.
        # Guards, in order: exact task text; owner-scoped bound Bot identity;
        # an EXACT "glofox:read" policy grant (wildcards never match); live
        # durable-task lifecycle (running/cancelled re-checked before and
        # after the network work); bounded result relay; audit + "⚠️" real
        # terminal errors. Any fault above fails closed.
        if executor_prefix == "glofox":
            _run_glofox_schedule_task(
                ctx, chat_id, task_text, task_id, send,
                on_progress=on_progress,
                on_result=on_result,
            )
            return

        # Level 6 weekly MVP command — the pinned "THE WEEKLY SIX" capture and
        # Glofox join. Runs IN-PROCESS (no process spawn) on the SAME Browser
        # Host path (persistent ``browser-bot`` profile) and the SAME pinned
        # Glofox reader, under its own dedicated fail-closed policy grant.
        if executor_prefix == "level6":
            if task_text == LEVEL6_WEEKLY_REQUEST:
                _run_level6_weekly_task(
                    ctx, chat_id, task_text, send,
                    on_progress=on_progress,
                    on_result=on_result,
                    task_id=task_id,
                )
            elif task_text == LEVEL6_CALENDAR_REQUEST:
                # Level 6 calendar — the deterministic Monday-Saturday week
                # from the OWNER's primary calendar joined with the pinned
                # Glofox trusted-date read. Runs IN-PROCESS (no spawn, no
                # browser) under its own dedicated fail-closed grant.
                _run_level6_calendar_task(
                    ctx, chat_id, task_text, send,
                    on_progress=on_progress,
                    on_result=on_result,
                )
            elif task_text in {LEVEL6_MESSAGE_REQUEST, LEVEL6_MESSAGE_PREVIEW_REQUEST,
                               LEVEL6_MESSAGE_TEST_REQUEST}:
                _run_level6_facebook_message_task(
                    ctx, chat_id, task_text, send,
                    on_progress=on_progress,
                    on_result=on_result,
                    task_id=task_id,
                )
            elif (task_text == LEVEL6_CALENDAR_BATCH_REQUEST or
                  str(task_text).startswith('create-pasted-weekly-calendar ')):
                _run_level6_calendar_batch_task(
                    ctx, chat_id, task_text, task_id, send,
                    on_progress=on_progress, on_result=on_result,
                    on_approval=on_approval,
                    on_approval_resolved=on_approval_resolved,
                )
            else:
                _level6_fail_closed(
                    ctx, "level6.weekly",
                    f"unsupported level6 request {task_text!r}", chat_id, send
                )
            return

        # Calendar Reader -- the three pinned owner-facing commands. Runs
        # IN-PROCESS against the OWNER-SCOPED encrypted connector store (no
        # spawn, no global refresh token): a fixed, read-only window with NO
        # caller-controlled calendar id, scope, provider, or date.
        if executor_prefix == "calendar":
            _run_calendar_read_task(
                ctx, chat_id, task_text, task_id, send,
                on_progress=on_progress,
                on_result=on_result,
            )
            return

        # Gmail Reader -- the bounded read-only mail surface (a bounded search
        # plus ONE message's safe headers, by exact id). Runs IN-PROCESS against
        # the OWNER-SCOPED encrypted connector store (no spawn, no global
        # refresh token): no caller-controlled scope, provider, or body, and
        # the reader re-checks the granted gmail.readonly scope. There is no
        # send/delete/archive/label path.
        if executor_prefix == "gmail":
            _run_gmail_read_task(
                ctx, chat_id, task_text, task_id, send,
                on_progress=on_progress,
                on_result=on_result,
            )
            return

        # Email -> Calendar handoff -- a create intent built DETERMINISTICALLY
        # from the SELECTED email's extracted event facts. Runs IN-PROCESS
        # against the OWNER-SCOPED encrypted connector store (no spawn, no
        # global refresh token): authorized by the OWNER's own Calendar WRITE
        # connection and gated by the SAME mandatory confirmation every
        # calendar write uses, BEFORE any provider call. NO Bot policy grant is
        # required -- this is an owner-scoped connected tool, so an ordinary
        # Bot the owner owns can hand an email to the calendar, and the
        # connector re-checks the granted write scope.
        if executor_prefix == "email_calendar":
            _run_email_calendar_task(
                ctx, chat_id, task_text, task_id, send,
                on_progress=on_progress,
                on_result=on_result,
                on_approval=on_approval,
                on_approval_resolved=on_approval_resolved,
            )
            return

        # Browser Operator preflight — enforce the Bot's site/domain allowlist
        # host-side before any process is spawned. The executor re-checks the
        # allowlist on every navigation and action; this outer layer guarantees
        # a blocked task is reported and never starts, rather than silently
        # reaching the browser.
        if executor_prefix == "browser":
            _blocked = browser_preflight_block(ctx, task_text)
            if _blocked:
                # Terminal browser failure. Reported with the SAME "⚠️"
                # convention every other run_task failure uses so task_store
                # captures it as the durable task's final error — a bare status
                # message would leave the task reporting the generic
                # "no result produced by executor".
                send(chat_id, f"⚠️ Browser task blocked: {_blocked}")
                try:
                    audit.log(
                        bot_id=ctx.bot_id,
                        operation="browser.navigate",
                        tier="deny",
                        decision="deny",
                        outcome="blocked",
                        detail={"reason": _blocked},
                    )
                except Exception as exc:
                    print(f"[serve] audit log failure: {exc}", file=sys.stderr)
                return

        # Managed browser session: reuse a live one or start a fresh one for
        # this (owner, bot). The executor receives its directory via env, so
        # the browser profile persists across runs — that persistence IS the
        # reconnect. Nothing here is a secret: the session token never leaves
        # the sealed metadata blob.
        if executor_prefix == "browser":
            _browser_session, _browser_session_reused = browser_session_for(ctx)
            if _browser_session is not None:
                try:
                    audit.log(
                        bot_id=ctx.bot_id,
                        operation="browser.session",
                        tier="n/a",
                        decision="allow",
                        outcome=("reused" if _browser_session_reused
                                 else "created"),
                        detail={"ref": _browser_session.session_id,
                                "state": _browser_session.state},
                    )
                except Exception as exc:
                    print(f"[serve] audit log failure: {exc}", file=sys.stderr)
                if on_progress is not None:
                    try:
                        on_progress({"browser": "managed",
                                     "ref": _browser_session.session_id,
                                     "state": _browser_session.state})
                    except Exception:
                        pass

        # Hosted browser execution: a browser task MUST run on the Bot's
        # explicitly bound Browser Host, through the EXISTING host channel
        # (browser_host_channel.dispatch_browser_task), reusing the Cloud's
        # policy/allowlist/approval authority, the host-side allowlist
        # intersection, managed sessions, and audit. There is NO local browser
        # executor: an unbound Bot, a revoked/invalid binding, a registry fault,
        # or an offline host FAILS CLOSED below and is never run locally. This
        # routes to the one existing browser path; it is not a parallel one.
        if executor_prefix == "browser":
            _host_result, _host_err = browser_host_dispatch(
                ctx, task_text,
                session_id=(_browser_session.session_id
                            if _browser_session is not None else ""),
                on_progress=on_progress,
                task_id=task_id,
            )
            status_msg_id = send(chat_id, f"⏳ Starting: {task_text}")
            if _host_err is not None:
                # FAIL CLOSED. There is no local browser executor: an unbound
                # Bot, a revoked/invalid binding, a registry fault, or an
                # offline host is reported and never run locally.
                try:
                    audit.log(
                        bot_id=ctx.bot_id,
                        operation="browser.navigate",
                        tier="deny",
                        decision="deny",
                        outcome="fail_closed",
                        detail={"reason": _host_err},
                    )
                except Exception as exc:
                    print(f"[serve] audit log failure: {exc}", file=sys.stderr)
                # Terminal browser failure → the durable task's final error.
                # "⚠️" is the convention task_store.send_cb captures, so the
                # REAL fail-closed reason is preserved instead of being
                # overwritten by "no result produced by executor".
                send(chat_id, f"⚠️ Browser task failed closed: {_host_err}")
                return
            try:
                if on_result is not None:
                    on_result(_host_result)
            except Exception:
                pass
            send(chat_id, format_result(_host_result))
            return

        # Defense in depth: a production browser task is dispatched or failed
        # closed ABOVE and can never reach a local spawn. This guard makes that
        # structural — Kyrex Cloud retains no local browser executor.
        if executor_prefix == "browser":
            send(chat_id, "⚠️ Browser task failed closed: no local browser "
                          "executor exists")
            return

        status_msg_id = send(chat_id, f"⏳ Starting: {task_text}")

        if executor_prefix == "developer" and not (
                ctx.rift_path is not None
                and is_writable_bot_policy(ctx.policy)):
            message = "Developer workspace tasks require a bound, write-authorized Bot."
            send(chat_id, message)
            if on_result is not None:
                on_result({"status": "error", "errors": [message]})
            return

        connected_repository = None
        if executor_prefix in ("developer", "repo") and ctx.rift_path:
            import connectors
            if (connectors.data_dir() / 'developer_repositories.sqlite3').exists():
                from developer_repositories import RepositoryWorkspaces
                connected_repository = RepositoryWorkspaces().validate_execution(ctx.bot_owner, ctx.bot_id)
                if connected_repository and executor_prefix == "repo":
                    raise RuntimeError("Use a normal Developer Bot request for this repository, then Repository > Review changes to publish.")

        if executor_prefix == 'developer' and task_text.startswith('{'):
            from vision import developer_screenshot_request, describe_developer_screenshot
            screenshot = developer_screenshot_request(ctx, str(chat_id), task_text, conversation_id, task_id)
            if screenshot:
                if on_progress:
                    on_progress({'stage': 'Reading the screenshot for the repository task…', 'category': 'developer'})
                task_text = describe_developer_screenshot(str(chat_id), *screenshot, task_id)
                if task_text is None:
                    return
                live_bot = bots.load_bots().get(ctx.bot_id) or {}
                if (live_bot.get('owner') != ctx.bot_owner or live_bot.get('rift') != ctx.rift_path
                        or not bots.is_running(live_bot) or not is_writable_bot_policy(live_bot.get('policy'))):
                    raise RuntimeError('Developer Bot permission or workspace changed while reading the screenshot.')

        executor_script = EXECUTORS[executor_prefix]
        # Executors must not know about Bots — they receive an authorised
        # filesystem root or nothing.  When the context has a rift_path
        # it is delivered as KYREX_FS_ROOT, overriding any inherited value.
        # When there is no rift_path the inherited environment is untouched
        # so today's behaviour is unchanged.
        # Fail closed: writable ONLY for our own/default repo, OR for a Bot
        # explicitly authorised to write. Everything else -- allowlisted
        # external, unknown, or unparseable -- is read-only.
        # A Bot-bound rift alone does NOT grant write capability: writable Bot
        # execution requires the explicit fs:write developer grant. A Bot with
        # a rift but no such grant keeps its previous behaviour (writable only
        # for its own repo; external remains read-only). When the Bot IS
        # authorised, its rift is the writable workspace regardless of
        # repo_url -- repo_url may seed an empty rift but must never force it
        # read-only or substitute the user's connected repo for the Bot's own
        # workspace.
        bot_bound_writable = (
            ctx.rift_path is not None
            and is_writable_bot_policy(ctx.policy)
        )
        writable_own = executor_prefix in ("repo", "developer") and (
            bot_bound_writable or (bool(repo_url) and is_own_repo(repo_url))
        )
        read_only_repo = executor_prefix == "repo" and (
            (ctx.rift_path is not None and not bot_bound_writable)
            or (bool(repo_url) and not writable_own)
        )
        # Bot identity is independent of workspace identity. Fixed-capability
        # Bots (for example Calendar Writer) intentionally have no Rift, but
        # their executors still require the registry-derived owner to select
        # the correct owner-scoped encrypted connector. Never derive this from
        # task text or chat input.
        bound_bot = bool(str(getattr(ctx, "bot_owner", "") or "").strip())
        # Connector credentials belong to their host adapter, including when
        # an unbound/operator subprocess would otherwise inherit the full env.
        host_only = ('KYREX_PLAID_', 'KYREX_RIFT_SANDBOX_', 'KYREX_HOME_ASSISTANT_')
        proc_env = ({k: v for k, v in os.environ.items() if not k.startswith(host_only)}
                    if any(k.startswith(host_only) for k in os.environ) else None)
        if ctx.rift_path is not None or read_only_repo or bound_bot:
            proc_env = {k: v for k, v in os.environ.items() if not k.startswith(host_only)}
            proc_env.pop('KYREX_GITHUB_HOST_BRIDGE', None)
            proc_env.pop('KYREX_CONNECTED_REPOSITORY', None)
            proc_env.pop('KYREX_WORKSPACE_FRESHNESS', None)
            proc_env.pop('KYREX_DEVELOPER_DELETE_BRIDGE', None)
            if executor_prefix == 'developer' and bound_bot:
                proc_env['KYREX_GITHUB_HOST_BRIDGE'] = '1'
                proc_env.pop('GITHUB_TOKEN', None)
                proc_env.pop('GH_TOKEN', None)
                if developer_removal_review_allowed(ctx):
                    proc_env['KYREX_DEVELOPER_DELETE_BRIDGE'] = '1'
                if connected_repository:
                    proc_env['KYREX_CONNECTED_REPOSITORY'] = connected_repository['repository']
                    proc_env['KYREX_WORKSPACE_FRESHNESS'] = json.dumps(connected_repository['freshness'])
            if ctx.rift_path is not None:
                proc_env["KYREX_FS_ROOT"] = ctx.rift_path
            else:
                # A no-workspace Bot must not inherit a filesystem capability
                # from the service environment.
                proc_env.pop("KYREX_FS_ROOT", None)
            if read_only_repo:
                proc_env.pop("GITHUB_TOKEN", None)
                proc_env["KYREX_READ_ONLY_REPO"] = "1"
            elif executor_prefix == "developer":
                proc_env.pop("KYREX_READ_ONLY_REPO", None)
            # Per-conversation engine session isolation. The executor
            # (git_workflow -> headless_agent -> core_bridge) inherits this
            # env, so the engine persists/loads its session and reasoning
            # audit under THIS conversation's directory — never the shared
            # Rift. Keyed by (owner, bot_id, conversation_id); when no Chat
            # conversation is supplied (e.g. a Telegram task) the session key
            # is the stable per-session key, so retries still resume exactly
            # their own history and two sessions never share one.
            sess_key = str(conversation_id or _skey)
            proc_env["KYREX_SESSION_DIR"] = conversation_session_dir(
                ctx.bot_owner or chat_id, ctx.bot_id or executor_prefix, sess_key)
            # A bound Bot's identity (owner/id/model/prompt) travels with it
            # even when the Bot deliberately has no workspace.
            if bound_bot:
                apply_bot_identity_env(proc_env, ctx)
            # Host-owned managed-session directory. Supplied only to the
            # browser executor for a session that actually exists, so every
            # other executor's environment is untouched.
            if _browser_session is not None and executor_prefix == "browser":
                try:
                    import browser_sessions as _sessions
                    proc_env.update(_sessions.session_env(_browser_session))
                except Exception as exc:  # noqa: BLE001
                    print(f"[serve] browser session env unavailable: {exc}",
                          file=sys.stderr)
        # stderr gets its own pipe. Merging it into stdout let an unbuffered
        # stderr write land mid-line and corrupt the KYREX_RESULT_JSON line —
        # same rule as the engine: nothing but protocol on a protocol channel.
        executor_cmd = [
            sys.executable, str(SCRIPT_DIR / executor_script),
            "--base", BASE_BRANCH,
            "--task", task_text,
        ]
        # repo_url is optional: tasks that do not target a repository (e.g. a
        # plain question) omit it, and the executor is run without --repo-url.
        # When present it is passed through unchanged, preserving existing
        # behaviour for the Bot / web paths.
        if repo_url:
            executor_cmd += ["--repo-url", repo_url]
        # A Bot bound to a persistent Rift hands that Rift to the repo
        # executor explicitly (--rift) so the workspace is reused and never
        # wiped. Repo and Developer workspace executors use this; others keep their
        # existing unbound behaviour and still receive KYREX_FS_ROOT when bound.
        if executor_prefix in ("repo", "developer") and ctx.rift_path is not None:
            executor_cmd += ["--rift", ctx.rift_path]
        if executor_prefix == "developer":
            executor_cmd += ["--agent-workspace"]
        if read_only_repo:
            executor_cmd += ["--read-only"]
        proc = subprocess.Popen(
            executor_cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1,
            env=proc_env,
        )

        # Drained in a thread so a chatty child can't fill the stderr pipe
        # buffer and deadlock against our stdout read.
        stderr_buf = []

        def drain_stderr():
            for line in proc.stderr:
                stderr_buf.append(line)

        stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
        stderr_thread.start()

        # Real deadline. The old proc.wait(timeout=30) only ran *after* stdout
        # hit EOF, so it could never fire — a hung agent hung the bot forever.
        timed_out = threading.Event()

        def on_timeout():
            timed_out.set()
            proc.kill()

        watchdog = threading.Timer(TASK_TIMEOUT, on_timeout)
        watchdog.start()

        result_json = None
        parse_errors = 0
        _last_op_info = None  # carries op_id, op, target, decision, tier from operation to approval
        _operation_count = 0
        try:
            for line in proc.stdout:
                line = line.rstrip("\n")
                if line.startswith('KYREX_HOST_READ:'):
                    try:
                        raw = line[len('KYREX_HOST_READ:'):]
                        request = json.loads(raw) if len(raw) <= 6000 else {}
                    except ValueError:
                        request = {}
                    response = _developer_github_read(ctx, executor_prefix, request)
                    try:
                        proc.stdin.write(json.dumps(response) + '\n')
                        proc.stdin.flush()
                    except BrokenPipeError:
                        pass
                elif line.startswith("KYREX_PROGRESS:"):
                    try:
                        note = json.loads(line[len("KYREX_PROGRESS:"):])
                        progress_lines.append(", ".join(f"{k}: {v}" for k, v in note.items()))
                        maybe_edit()
                        if on_progress is not None:
                            on_progress(note)
                    except json.JSONDecodeError:
                        parse_errors += 1
                elif line.startswith("KYREX_OPERATION:"):
                    try:
                        op_data = json.loads(line[len("KYREX_OPERATION:"):])
                    except json.JSONDecodeError:
                        parse_errors += 1
                        try:
                            proc.stdin.write("DENY\n")
                            proc.stdin.flush()
                        except BrokenPipeError:
                            pass
                        continue

                    # Strip any tier the executor sent — the host alone
                    # derives the tier from the operation description.
                    executor_tier = op_data.pop("tier", None)
                    op = op_data.get("op", "")
                    target = op_data.get("target", "")
                    summary = op_data.get("summary", "")
                    detail = op_data.get("detail")

                    # Generate a short correlation id so this operation's audit
                    # entry and any subsequent approval share an op_id.
                    _op_id = uuid.uuid4().hex[:8]
                    _last_op_info = {"op_id": _op_id, "op": op, "target": target}

                    # Convert dotted op to colon form for policy matching.
                    # e.g. "fs.read" -> "fs:read".  An op with no dot is
                    # treated as-is (bare word).
                    if "." in op:
                        colon_op = op.replace(".", ":", 1)
                        operation_prefix = op.split(".")[0]
                    else:
                        colon_op = op
                        operation_prefix = op

                    # Host derives the tier purely from the operation
                    # itself (OPERATION_TIERS) plus scope and volume
                    # escalation. The executor-declared tier was stripped
                    # above and is NOT fed back in here — on this path the
                    # host derives alone; the stripped value is only
                    # logged. Unknown ops are denied just below.
                    _is_external_repo = (
                        operation_prefix == "repo" and bool(repo_url)
                        and not is_own_repo(repo_url)
                    )
                    derived_tier = derive_host_tier(
                        colon_op, target,
                        count=op_data.get("count"),
                        is_external=_is_external_repo,
                    )
                    if derived_tier is None:
                        derived_tier = 2  # unrecognised → most cautious

                    # An operation the host cannot classify is denied here,
                    # before policy: a permissive wildcard must not be able
                    # to authorise something we do not recognise.
                    if op not in KNOWN_OPERATIONS:
                        try:
                            proc.stdin.write("DENY\n")
                            proc.stdin.flush()
                        except BrokenPipeError:
                            pass
                        try:
                            audit.log(
                                bot_id=ctx.bot_id,
                                operation=op or "(missing)",
                                tier="unknown",
                                decision="deny",
                                outcome="blocked",
                                detail={"target": target,
                                        "reason": "unrecognised operation"},
                                op_id=_op_id,
                            )
                        except Exception as exc:
                            print(f"[serve] audit log failure: {exc}",
                                  file=sys.stderr)
                        continue

                    # Evaluate policy.
                    policy_info = None
                    try:
                        pol_decision = policy.evaluate(
                            ctx.policy, colon_op, derived_tier,
                        )
                        tier = policy.enforce(pol_decision)
                        policy_info = {
                            "matched_rule": pol_decision.get("matched_rule"),
                            "reason": pol_decision.get("reason"),
                        }
                    except Exception as exc:
                        print(
                            f"[serve] policy evaluation failed: {exc}",
                            file=sys.stderr,
                        )
                        tier = derived_tier

                    # Determine host decision from the effective tier.
                    if isinstance(tier, str) and tier == "deny":
                        host_decision = "DENY"
                        audit_decision = "deny"
                        audit_outcome = "blocked"
                    elif tier == 0:
                        host_decision = "ALLOW"
                        audit_decision = "allow"
                        audit_outcome = "auto"
                    else:
                        # tier 1 or 2 — needs human approval.
                        host_decision = "APPROVE"
                        audit_decision = "approval_required"
                        audit_outcome = "auto"

                    # Record the decision against this operation so that, when
                    # the executor's KYREX_RESULT_JSON arrives, the follow-up
                    # entry can reuse the same op/ op_id/ decision as the
                    # operation's own audit entry.
                    _operation_count += 1
                    _last_op_info = {
                        "op_id": _op_id,
                        "op": op,
                        "target": target,
                        "decision": audit_decision,
                        "tier": f"tier{tier if isinstance(tier, int) else 'deny'}",
                    }

                    # Write exactly one audit entry before the decision
                    # reaches the executor.  Never blocks the decision.
                    try:
                        audit_bot_id = ctx.bot_id
                        audit_detail: dict = {
                            "target": target,
                            "policy_rule": (
                                policy_info.get("matched_rule")
                                if policy_info
                                else None
                            ),
                        }
                        if policy_info:
                            audit_detail["reason"] = policy_info.get("reason")
                        if executor_tier is not None:
                            audit_detail["ignored_executor_tier"] = executor_tier
                        if ctx.rift_path is None:
                            audit_detail["note"] = "session unbound"
                        audit.log(
                            bot_id=audit_bot_id,
                            operation=op,  # dotted form e.g. "fs.read"
                            tier=f"tier{tier if isinstance(tier, int) else 'deny'}",
                            decision=audit_decision,
                            outcome=audit_outcome,
                            detail=audit_detail,
                            op_id=_op_id,
                        )
                    except Exception as exc:
                        print(
                            f"[serve] audit log failure: {exc}",
                            file=sys.stderr,
                        )

                    # Write the decision to the executor's stdin (one line).
                    # For an approved external repo write, append a per-repo
                    # scoped token so the executor can push. Fail closed: no
                    # scoped credential -> plain APPROVE, which the executor's
                    # push-verdict reader refuses (cannot push without a token).
                    _decision_line = host_decision
                    if (host_decision == "APPROVE"
                            and colon_op in ("repo:push", "repo:pr")
                            and _is_external_repo):
                        _scoped = scoped_token_for(repo_url)
                        if _scoped:
                            _decision_line = f"APPROVE {_scoped}"
                    try:
                        proc.stdin.write(f"{_decision_line}\n")
                        proc.stdin.flush()
                    except BrokenPipeError:
                        # Executor already exited — nothing to write.
                        pass

                elif line.startswith("KYREX_APPROVAL:"):
                    try:
                        approval = json.loads(line[len("KYREX_APPROVAL:"):])
                    except json.JSONDecodeError:
                        parse_errors += 1
                        continue
                    derived_tier = derive_tier(executor_prefix, approval)
                    summary = approval.get("summary", "")
                    token = approval.get("token", "")
                    detail = approval.get("detail", "")
                    tracked_removal = approval.get('op') == 'repo.remove_tracked'
                    if tracked_removal and (executor_prefix != 'developer'
                            or (proc_env or {}).get('KYREX_DEVELOPER_DELETE_BRIDGE') != '1'
                            or not developer_removal_review_allowed(ctx)):
                        try:
                            proc.stdin.write('DENIED\n')
                            proc.stdin.flush()
                        except BrokenPipeError:
                            pass
                        continue
                    approval_timeout = min(APPROVAL_TIMEOUT, 90) if tracked_removal else APPROVAL_TIMEOUT

                    # Policy evaluation — never blocks the approval.
                    # The context carries the Bot's policy when bound, or
                    # an empty dict when unbound.
                    bot_policy = ctx.policy
                    first_word = summary.split()[0].lower() if summary.strip() else ""
                    operation = f"{executor_prefix}:{first_word}"
                    if executor_prefix == "cal_write" and approval.get("op") == "cal.create":
                        # The Calendar writer's task-local grant is cal:create.
                        # Use it for this review as well as the operation frame.
                        operation = "cal:create"
                    policy_info = None
                    try:
                        pol_decision = policy.evaluate(bot_policy, operation, derived_tier)
                        tier = policy.enforce(pol_decision)
                        policy_info = {
                            "matched_rule": pol_decision.get("matched_rule"),
                            "reason": pol_decision.get("reason"),
                        }
                    except Exception as exc:
                        print(f"[serve] policy evaluation failed: {exc}", file=sys.stderr)
                        tier = derived_tier

                    # A policy *deny* on an approval means the host has no rule
                    # permitting the operation, but the executor still raised an
                    # approval for the operator to decide.  For an *unbound*
                    # session (no Bot / no policy — e.g. the persistent Cloud
                    # task worker running a web-submitted task) the approval must
                    # remain operator-resolvable: a deny-locked approval that can
                    # never be accepted is worse than letting the human decide.
                    # Bound sessions keep their policy-derived tier untouched.
                    # No unbound deny-bypass: an unbound session carries
                    # UNBOUND_POLICY (explicit safe reads), so a bare deny here
                    # means the op is genuinely unauthorised when no human is
                    # being asked.  But the executor raised KYREX_APPROVAL and
                    # the operator IS being asked: a string tier ("deny") would
                    # make every reply (even an unrelated message) resolve the
                    # approval as a blanket DENIED and the operator's "y" could
                    # never approve.  For unbound sessions revert to the
                    # host-derived tier so the pending approval stays
                    # operator-resolvable; bound sessions are untouched.
                    if tracked_removal:
                        effective_tier = 2
                    elif ctx.rift_path is None and not isinstance(tier, int):
                        effective_tier = derived_tier
                    else:
                        effective_tier = tier
                    # A T2 gate must be confirmed with a real, unguessable
                    # secret. Some executors (e.g. the Calendar Editor) raise a
                    # T2 approval WITHOUT a token. Generate one HERE -- the
                    # single host-side approval gate every executor funnels
                    # through -- so the LIVE in-memory entry, the operator
                    # prompt, and the durable approval record all carry the SAME
                    # token. It is written only to the approval record (and the
                    # operator prompt, exactly like any executor-supplied T2
                    # token); it is never returned to the frontend/model and is
                    # never logged. ``handle_approval_reply``'s exact-token
                    # validation is unchanged.
                    if effective_tier == 2 and not token:
                        token = secrets.token_urlsafe(12)
                    if effective_tier == 2:
                        prompt = (
                            f"⚠️  T2: {summary}"
                            + (f"\n{detail}" if detail else "")
                            + f"\n\nReply exactly:  {token}"
                            + (f'\n(timeout: {approval_timeout}s)' if tracked_removal
                               else f'\n(timeout: {approval_timeout // 60} min)')
                        )
                    else:
                        prompt = (
                            f"⚠️  T1: {summary}"
                            + (f"\n{detail}" if detail else "")
                            + "\n\nReply with y (approve) or n (deny)"
                            f"\n(timeout: {APPROVAL_TIMEOUT // 60} min)"
                        )

                    approval_msg_id = send(chat_id, prompt)
                    if approval_msg_id is None:
                        # Can't reach the operator — deny the operation so the
                        # executor doesn't hang forever waiting on stdin.
                        try:
                            proc.stdin.write("DENIED\n")
                            proc.stdin.flush()
                        except BrokenPipeError:
                            pass
                        continue

                    evt = threading.Event()
                    pending_approvals[(_skey, approval_msg_id)] = {
                        "event": evt,
                        "chat_id": chat_id,
                        "tier": effective_tier,
                        "token": token,
                        "result": None,
                    }
                    # Surface the approval in the persistent task store when a
                    # store-backed caller supplied the hooks.  This runs after
                    # the in-memory pending entry exists so the cancel-at-
                    # approval path can resolve it immediately.  Report the
                    # EFFECTIVE tier (the one the operator actually faces, and
                    # the one stored in the pending entry): for unbound
                    # sessions the raw policy tier is the string "deny", which
                    # would make the cancel-at-approval deny text empty and
                    # the immediate cancellation unresolvable.
                    if on_approval is not None:
                        on_approval(approval_msg_id, effective_tier, token,
                                    summary, detail)
                    # Pause the task watchdog while waiting for operator
                    # approval so human think-time doesn't consume the task
                    # budget.
                    watchdog.cancel()
                    got_reply = evt.wait(timeout=approval_timeout)
                    if not timed_out.is_set():
                        watchdog = threading.Timer(TASK_TIMEOUT, on_timeout)
                        watchdog.start()
                    entry = pending_approvals.pop((_skey, approval_msg_id), None)
                    decision = "APPROVED" if got_reply and entry and entry["result"] == "APPROVED" else "DENIED"
                    if tracked_removal and decision == 'APPROVED' and not developer_removal_review_allowed(ctx):
                        decision = 'DENIED'

                    # Record every approval decision to the audit log.
                    # A failure to write must never block the decision from
                    # reaching the executor.
                    if not got_reply:
                        audit_decision = "timeout"
                    else:
                        audit_decision = "approved" if decision == "APPROVED" else "denied"
                    try:
                        audit_bot_id = ctx.bot_id
                        # Carry forward the operation correlation id and the
                        # original op/ target so both audit entries name the
                        # same operation the same way.
                        # An executor that has not migrated to the operation
                        # protocol raises an approval with nothing preceding it.
                        # Fall back to the approval's own summary rather than
                        # recording an entry with no operation name.
                        _op_id = _last_op_info["op_id"] if _last_op_info else ""
                        _op = _last_op_info["op"] if _last_op_info else summary
                        _target = _last_op_info["target"] if _last_op_info else ""
                        audit_detail: dict = {}
                        if policy_info is not None:
                            audit_detail["policy"] = policy_info
                        if ctx.rift_path is None:
                            audit_detail["note"] = "session unbound"
                        audit_detail["target"] = _target
                        audit.log(
                            bot_id=audit_bot_id,
                            operation=_op,  # original op e.g. "fs.read"
                            tier=f"tier{tier}",
                            decision=audit_decision,
                            outcome=result_json.get("status", "pending") if result_json else "pending",
                            detail=audit_detail,
                            op_id=_op_id,
                        )
                    except Exception as exc:
                        print(f"[serve] audit log failure: {exc}", file=sys.stderr)

                    # Update tracking so the follow-up entry (written when
                    # KYREX_RESULT_JSON arrives) uses the approval decision.
                    if _last_op_info is not None:
                        _last_op_info["decision"] = audit_decision

                    if not got_reply:
                        # Update the approval message to show it timed out
                        edit(chat_id, approval_msg_id, prompt + "\n\n⏰ Timed out — denied.")
                    else:
                        edit(chat_id, approval_msg_id,
                                     prompt + f"\n\n→ {decision}")

                    # Persist the approval resolution to the store (if hooked).
                    if on_approval_resolved is not None:
                        on_approval_resolved(approval_msg_id, decision)

                    try:
                        proc.stdin.write(f"{decision}\n")
                        proc.stdin.flush()
                    except BrokenPipeError:
                        # Executor already exited — nothing to write.
                        pass

                elif line.startswith("KYREX_RESULT_JSON:"):
                    try:
                        result_json = json.loads(line[len("KYREX_RESULT_JSON:"):])
                        if on_result is not None:
                            on_result(result_json)
                    except json.JSONDecodeError as e:
                        parse_errors += 1
                        print(f"[serve] result JSON undecodable: {e}\n{line[:800]}",
                              file=sys.stderr)
                        continue

                    # Follow-up audit entry recording the executor's actual
                    # outcome.  Written only for operations that were approved
                    # by human decision ("approved"), not auto-allowed or
                    # denied.  Failure to write this entry must never affect
                    # the task's own result reporting.
                    # Any operation that actually ran gets an outcome, not
                    # just the ones a human approved. A denied operation
                    # never ran, so there is nothing to report about it.
                    if (_last_op_info is not None
                            and _last_op_info["decision"] in ("approved", "allow")):
                        try:
                            _outcome_detail = {"target": _last_op_info.get("target", "")}
                            if _operation_count > 1:
                                _outcome_detail["note"] = "result attributed to the last operation"
                            audit.log(
                                bot_id=ctx.bot_id,
                                operation=_last_op_info.get("op", ""),
                                tier=_last_op_info.get("tier", ""),
                                decision=_last_op_info["decision"],
                                outcome=result_json.get("status", "unknown"),
                                detail=_outcome_detail,
                                op_id=_last_op_info["op_id"],
                            )
                        except Exception as exc:
                            print(f"[serve] audit outcome log failure: {exc}", file=sys.stderr)
            proc.wait()
        finally:
            watchdog.cancel()

        stderr_thread.join(timeout=5)
        stderr_tail = "".join(stderr_buf).strip()[-600:]

        if timed_out.is_set():
            send(chat_id,
                         f"⚠️ Task exceeded {TASK_TIMEOUT // 60} min and was killed."
                         + (f"\n\nstderr:\n{stderr_tail}" if stderr_tail else ""))
        elif result_json:
            send(chat_id, format_result(result_json))
        else:
            detail = f" ({parse_errors} undecodable protocol line(s))" if parse_errors else ""
            send(chat_id,
                         f"⚠️ Task finished with exit code {proc.returncode} but emitted no "
                         f"parseable result{detail}."
                         + (f"\n\nstderr:\n{stderr_tail}" if stderr_tail else ""))
    except Exception as e:
        print(f"[serve] task failed: {type(e).__name__}: {e}", file=sys.stderr)
        try:
            send(chat_id, f"⚠️ Bot error: {type(e).__name__}: {e}")
        except Exception:
            pass  # the notifier must never be the thing that kills the task
    finally:
        # Detach (never end) the managed browser session: the record and any
        # parked approval must outlive this task so a reconnect finds them.
        if _browser_session is not None:
            browser_session_detach(ctx)
        # Release the per-session lock only if it is actually held.  When
        # run_task is invoked directly by the persistent CloudTaskStore
        # worker (rather than via launch(), which acquires the lock in the
        # caller's thread), no one holds this lock, and an unconditional
        # release would raise RuntimeError.  When launch() did acquire it,
        # the lock is held and this releases it as before.
        _slock = session_lock(_skey)
        if _slock.locked():
            _slock.release()


def launch(chat_id, repo_url, task_text, executor_prefix="repo",
           send=None, edit=None, session_key=None):
    """Acquire this session's lock and spawn a run_task thread. Returns True
    if launched, False if that session is already busy."""
    skey = str(session_key if session_key is not None else chat_id)
    if not session_lock(skey).acquire(blocking=False):
        send(chat_id, "Still working on the previous task — one at a time for now.")
        return False
    threading.Thread(target=run_task, args=(chat_id, repo_url, task_text, executor_prefix),
                     kwargs={"send": send, "edit": edit, "session_key": skey},
                     daemon=True).start()
    return True


# Workout specialization: owner-scoped wearable reads and existing calendar reads.
WORKOUT_PRESET_ID = "workout"
WORKOUT_PRESET_LABEL = "Workout Bot"
WORKOUT_PRESET = {"fitness:read": 0, "cal:list": 0, "glofox:read": 0}

VISION_PRESET = {"vision:read": 0}


def vision_preset_policy():
    return dict(VISION_PRESET)

def workout_preset_policy():
    return dict(WORKOUT_PRESET)
