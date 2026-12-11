"""delegation.py — owner-scoped, single-level Bot-to-Bot delegation.

This is the FIRST safe coordination layer for Kyrex Chat. A coordinator Bot
(the owner's "The Overwatcher") can delegate a task to another Bot the SAME
owner owns; the delegated task is an ORDINARY target-Bot task created through
the EXISTING durable path (``CloudTaskStore`` -> ``TaskWorker`` ->
``serve.run_task``). Nothing here executes a target inline, and nothing here
starts a second registry, a second policy engine, a second task store, a
second event stream, or a new polling bus.

Two non-negotiable invariants:

  1. **The target Bot is authoritative.** The delegation carries only a text
     instruction and identities. The target's own provider profile, model,
     Rift, policy, browser allowlist, lifecycle, and approvals are resolved by
     the existing executor path from the target's own registry entry — never
     from the coordinator, and never shared between them.
  2. **One level only.** A delegation may not itself delegate. ``depth`` is
     capped at 1 and a record carrying a ``parent_delegation_id`` is refused,
     so no recursive chain, no autonomous scheduling, and no cross-owner work
     can be created here.

Safety of what is recorded and returned: a delegation row holds identities,
the (owner-typed) task text, a lifecycle status, timestamps, and a SANITIZED
final result summary. Provider keys, headers, tokens, Rift paths, system
prompts, raw approval secrets, and browser-session metadata are NEVER stored
or returned by this module.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

# delegation.py sits inside kyrex-cloud/ — resolve the Cloud package the same
# way chat_service.py / dev_bot.py do so the EXISTING registry, store, tier
# table, and gates are reused rather than re-implemented.
_CLOUD_DIR = Path(__file__).resolve().parent
if str(_CLOUD_DIR) not in sys.path:
    sys.path.insert(0, str(_CLOUD_DIR))

import bots as _bots            # noqa: E402 — authoritative registry + lifecycle
import serve as _serve          # noqa: E402 — host tier table + coordinator gate
import cal_writer as _cal_writer  # noqa: E402 — bounded create grammar
import cal_editor as _cal_editor  # noqa: E402 — bounded delete grammar
# NOTE: the writable-Bot gate is read from ``serve`` (its single source of
# truth) rather than importing dev_bot, so this module stays importable outside
# the web backend (no cross-directory dependency).
from task_store import (        # noqa: E402 — the EXISTING durable store
    CloudTaskStore,
    STATUS_QUEUED,
    STATUS_DELEGATION_REJECTED,
    DELEGATION_TERMINAL_STATUSES,
)

# The maximum delegation depth for this slice. A delegation is level 1; a
# request that would create level 2 (delegation-from-a-delegation) is refused.
MAX_DEPTH = 1


class DelegationError(Exception):
    """The delegation request is refused (fail closed, with a clear reason).

    Raised for every un-eligible case: a coordinator that is not coordinator-
    capable, a foreign-owner target, a stopped/paused target, a target with no
    provider configuration, an unresolvable Rift, a nesting attempt, or an
    invalid executor prefix. The message is user-facing.
    """


def chat_reply_context(owner, coordinator, conversation_id, *, user_message_id=None, request_text=None):
    """Capture a Chat request identity, never credentials or a permission grant."""
    if not conversation_id:
        return None
    try:
        backend = str(Path(__file__).parent / 'web' / 'backend')
        if backend not in sys.path:
            sys.path.insert(0, backend)
        import chat_service
        conv = chat_service.get_conversation(owner, conversation_id)
        anchor = next((m for m in reversed((conv or {}).get('messages', []))
                       if m.get('role') == 'user'
                       and (user_message_id is None or m.get('id') == user_message_id)), None)
        if (not conv or conv.get('bot_id') != coordinator.get('id')
                or coordinator.get('owner') != owner or not _serve.coordinator_granted(coordinator)
                or not anchor or not anchor.get('id')
                or (request_text is not None and str(anchor.get('content') or '').strip() != request_text)):
            return None
        return {'user_message': anchor['id'], 'profile': coordinator.get('provider_profile_id') or '',
                'model': coordinator.get('model') or ''}
    except Exception:
        return None


def present_result(store, task, result):
    """Use the existing Chat presentation adapter without affecting execution."""
    rec = store.get_delegation(task.get('parent_delegation_id')) or {}
    if not isinstance(rec.get('reply_context'), dict):
        return result  # legacy/non-Chat delegations retain their result contract
    try:
        backend = str(Path(__file__).parent / 'web' / 'backend')
        if backend not in sys.path:
            sys.path.insert(0, backend)
        import chat_service
        import research_completion
        return research_completion.present_delegation(chat_service, store, task, rec, result)
    except Exception:
        # Never fail or replay a successful external effect because a summary
        # provider/storage is down. Its verified original result remains intact.
        return {**result, 'coordinator_reply': "I've received the task result, but couldn't finish my summary. Open the task details to review it."}


# ── Target eligibility ─────────────────────────────────────────────────

def _bot_rift_resolves(bot: dict) -> bool:
    """Absolute path to an existing directory (mirrors chat_service)."""
    raw = str((bot or {}).get("rift") or "").strip()
    p = Path(raw)
    if not p.is_absolute():
        return False
    try:
        return p.resolve().is_dir()
    except OSError:
        return False


def resolve_connected_tool_target(owner: str, target_bot_id: str) -> dict:
    """Resolve a same-owner RUNNING target without repo/Rift requirements.

    Connected tools such as Gmail are owner-scoped and execute in-process; a
    Bot's Rift/provider are therefore not permissions for those operations.
    This helper proves only identity + lifecycle. The selected connected-tool
    executor remains authoritative for connector scope and operation policy.
    """
    owner = str(owner or "").strip()
    target_bot_id = str(target_bot_id or "").strip()
    if not owner:
        raise DelegationError("delegation requires an owner")
    if not target_bot_id:
        raise DelegationError("a target Bot id is required")
    try:
        registry = _bots.load_bots()
    except Exception as exc:
        raise DelegationError(f"bot registry unavailable: {exc}")
    target = registry.get(target_bot_id)
    if target is None:
        raise DelegationError(f"unknown target Bot {target_bot_id!r}")
    if str(target.get("owner") or "").strip() != owner:
        raise DelegationError(f"target Bot {target_bot_id!r} is not owned by you")
    status = str(target.get("status") or "").strip() or _bots.STATUS_STOPPED
    if not _bots.is_running(target):
        raise DelegationError(
            f"target Bot {target_bot_id!r} is {status} — start it before delegating")
    return target


def resolve_delegation_target(owner: str, target_bot_id: str) -> dict:
    """Resolve *target_bot_id* for repo/workspace-style delegation.

    Identity/lifecycle are shared with connected-tool routing, then the stronger
    repo requirements (Rift + provider) are applied. Connected-tool callers use
    :func:`resolve_connected_tool_target` instead.
    """
    target = resolve_connected_tool_target(owner, target_bot_id)
    target_bot_id = str(target_bot_id or "").strip()

    if not _bot_rift_resolves(target):
        raise DelegationError(
            f"target Bot {target_bot_id!r} Rift is unavailable"
        )

    # Provider configuration. Reuse the SAME resolver the executor and the
    # Bot-bound Chat path use, so "configured" means exactly what it means
    # everywhere else. ``None`` (no profile reference) and a raised resolution
    # fault are both "unconfigured" for delegation.
    try:
        llm = _serve._bot_llm_config(target)
    except Exception as exc:
        raise DelegationError(
            f"target Bot {target_bot_id!r} has no usable provider configuration: {exc}"
        )
    if not llm:
        raise DelegationError(
            f"target Bot {target_bot_id!r} has no provider configuration"
        )

    return target


# ── Safe metadata / capability labels ──────────────────────────────────

# Human-readable labels for host operations. These describe WHAT a Bot is
# permitted to do; they never reveal policy rules, secrets, or paths.
_OP_LABELS: dict[str, str] = {
    "fitness:read": "read fitness data",
    "vision:read": "analyze uploaded images",
    "fs:read": "read files",
    "repo:read": "read repos",
    "fs:write": "write files",
    "repo:pr": "open pull requests",
    "repo:push": "push",
    "fs:delete": "delete files",
    "cal:list": "read calendar",
    "cal:create": "create events",
    "glofox:read": "read the Level 6 schedule",
    "mail:read": "read mail",
    "mail:send": "send mail",
    "browser:navigate": "browse",
    "browser:read": "read pages",
    "browser:click": "click",
    "browser:type": "type",
    "browser:upload": "upload",
    "browser:download": "download",
    "browser:screenshot": "screenshot",
    "browser:submit": "submit forms",
    "browser:delete": "delete remote items",
    "bot:delegate": "coordinate Bots",
}


def capability_labels(policy) -> list[str]:
    """Safe capability labels derived from a policy via the host tier table.

    A label is included for each host operation whose effective tier is not
    ``"deny"`` — i.e. the Bot is allowed it (possibly subject to approval).
    Labels are descriptive only; no rule, tier, secret, or path is exposed.
    """
    try:
        perms = _serve.effective_permissions(policy)
    except Exception:
        return []
    labels: list[str] = []
    for op, tier in perms.items():
        if tier == "deny":
            continue
        label = _OP_LABELS.get(op)
        if label and label not in labels:
            labels.append(label)
    return sorted(labels)


def role_label(bot: dict) -> str:
    """A safe role label from the existing gates (never from free text).

    The deterministic user-facing role view (bot_roles) wins when it can name
    the policy — a unified Calendar Bot is reported as ``calendar``, a
    Developer Bot as ``developer``, a Browser Bot as ``browser``, and a
    coordinator as ``chief-of-staff`` — so the The Overwatcher's roster reports
    exactly the same role the Chat settings surface shows. A policy no
    preset names falls back to the coarse existing gates (coordinator /
    developer / worker).
    """
    import web.backend.bot_roles as _roles  # resolved via the Cloud path
    try:
        role_id = _roles.role_for_policy((bot or {}).get("policy"))
        if role_id != "custom":
            return role_id
    except Exception:
        pass
    if _serve.coordinator_granted(bot):
        return "coordinator"
    try:
        if _serve.is_writable_bot_policy((bot or {}).get("policy")):
            return "developer"
    except Exception:
        pass
    return "worker"


def _browser_delegation_available(bot: dict) -> bool:
    """Browser availability uses its host binding, never a repo workspace."""
    try:
        import browser_hosts
        allowlist = bot.get("browser_allowlist")
        return bool(
            _bots.is_running(bot)
            and isinstance(allowlist, list)
            and any(isinstance(host, str) and host.strip() for host in allowlist)
            and browser_hosts.binding_for(bot.get("owner"), bot.get("id")))
    except Exception:
        return False


def safe_bot_metadata(bot: dict) -> dict:
    """The ONLY Bot shape a coordinator may see: id, name, status, role,
    capabilities, model, availability.

    Deliberately excludes every sensitive field: Rift path, policy rules,
    system prompt, provider profile id, credentials, tokens, and browser
    allowlist contents. Derived from the same helpers the Chat surfaces use, so
    nothing here can drift from what the UI already shows.
    """
    bot = bot or {}
    return {
        "id": bot.get("id"),
        "name": bot.get("name"),
        "status": bot.get("status"),
        "role": role_label(bot),
        "capabilities": capability_labels(bot.get("policy")),
        "model": bot.get("model") or "",
        "available": (_browser_delegation_available(bot)
                      if _serve.is_browser_bot_policy(bot.get("policy")) else
                      (_bot_rift_resolves(bot) or
                       (_bots.is_running(bot) and _is_unified_calendar_bot(bot)))),
    }


def visible_targets(owner: str, *, exclude_bot_id: str | None = None) -> list[dict]:
    """Safe metadata for every Bot the owner owns (never another owner's).

    Excludes the coordinator itself by default so a coordinator can only see
    the peers it may delegate to.
    """
    owner = str(owner or "").strip()
    try:
        registry = _bots.load_bots()
    except Exception as exc:
        raise DelegationError(f"bot registry unavailable: {exc}")
    out: list[dict] = []
    for bot in registry.values():
        if str(bot.get("owner") or "").strip() != owner:
            continue
        if exclude_bot_id and str(bot.get("id")) == str(exclude_bot_id):
            continue
        out.append(safe_bot_metadata(bot))
    return sorted(out, key=lambda b: str(b.get("id") or ""))


# ── Public delegation view ─────────────────────────────────────────────

def public_view(rec: dict) -> dict:
    """The NON-SECRET view of a delegation row (safe for any owner-facing UI).

    Includes only identities, lifecycle, timestamps, the owner-typed task text,
    and the sanitized result summary. Provider config, Rift paths, prompts,
    approval secrets, and browser-session metadata are never present on the
    stored row and so can never appear here.
    """
    rec = rec or {}
    text = rec.get('task_text') or ''
    if rec.get('executor_prefix') == 'vision':
        from vision import display_text
        text = display_text(text)
    return {
        "delegation_id": rec.get("delegation_id"),
        "coordinator_bot_id": rec.get("coordinator_bot_id"),
        "target_bot_id": rec.get("target_bot_id"),
        "parent_conversation_id": rec.get("parent_conversation_id"),
        "parent_delegation_id": rec.get("parent_delegation_id"),
        "task_id": rec.get("task_id"),
        "executor_prefix": rec.get("executor_prefix"),
        "depth": rec.get("depth", 1),
        "text": text,
        "status": rec.get("status"),
        "result_summary": rec.get("result_summary") or "",
        "error": rec.get("error") or "",
        "created_at": rec.get("created_at"),
        "updated_at": rec.get("updated_at"),
        "finished_at": rec.get("finished_at"),
        # Whether the terminal result has already been announced once to the
        # parent coordinator conversation. Lets the card show a result without
        # the coordinator re-announcing it on every subsequent turn.
        "relayed": bool(rec.get("relayed_at")),
    }


# ── Submission ─────────────────────────────────────────────────────────

def _validate_executor_prefix(executor_prefix: str) -> str:
    prefix = str(executor_prefix or "repo").strip().lower() or "repo"
    if prefix not in _serve.EXECUTORS:
        raise DelegationError(f"unknown executor prefix {prefix!r}")
    return prefix


_MAIL_LOOKUP_RE = re.compile(
    r"^\s*(?:please\s+)?(?:can\s+you\s+|could\s+you\s+|would\s+you\s+)?"
    r"(?:find|search|look\s+up|lookup|read|open|show|view|check|get|"
    r"tell\s+me|what|when|where|who)\b",
    re.IGNORECASE,
)


def _is_mail_specialist(bot: dict) -> bool:
    """Routing-only mail specialization from safe Bot metadata/preset."""
    try:
        if _serve.gmail_reader_granted(bot or {}):
            return True
    except Exception:
        pass
    haystack = " ".join((
        str((bot or {}).get("id") or ""),
        str((bot or {}).get("name") or ""),
    )).lower()
    return bool(re.search(r"\b(?:email|gmail|mailbox|mail)\b", haystack))


def _delegated_gmail_command(target: dict, text: str) -> str | None:
    """Classify a delegated Gmail READ before repo/Rift eligibility.

    Explicit canonical/natural mail requests use the existing deterministic
    Gmail grammar. A noun-less information lookup may use that same grammar
    only when the selected target is clearly the mail specialist. Mail writes
    are never converted to reads.
    """
    stripped = str(text or "").strip()
    if not stripped:
        return None
    # The mail-specialist fallback below prepends "Read my email" to noun-less
    # lookups. Never reinterpret an SMS request as a Gmail search that way.
    if re.search(r"\b(?:text|sms)\s+messages?\b", stripped, re.IGNORECASE) and not re.search(
            r"\b(?:gmail|e-?mails?|inbox|mailbox)\b", stripped, re.IGNORECASE):
        return None
    canonical = _serve.canonical_gmail_task(stripped)
    if canonical:
        return canonical
    natural = _serve.natural_gmail_command(stripped)
    if natural:
        return natural
    if not _is_mail_specialist(target) or not _MAIL_LOOKUP_RE.match(stripped):
        return None
    mutate_re = getattr(_serve, "_GMAIL_MUTATE_RE", None)
    try:
        if mutate_re is not None and mutate_re.match(stripped):
            return None
    except Exception:
        return None
    return _serve.natural_gmail_command(f"Read my email and {stripped}")


# ── Delegated-intent routing for fixed read-only capabilities ──────────
#
# A Calendar Reader is a FIXED read-only capability, not a repository executor.
# Its only vocabulary is the three pinned commands, and its read runs IN-PROCESS
# (serve.run_task(executor_prefix="calendar")) -- never the generic repo
# executor, which would demand a repo URL and a Rift. A delegated calendar
# intent is therefore normalized to the ONE exact command and routed to that
# in-process branch; anything unsupported or ambiguous fails closed BEFORE any
# record is written. A non-calendar intent is returned UNCHANGED so ordinary
# and developer delegation behaviour is byte-identical.

def _has_read_only_calendar_access(bot: dict) -> bool:
    """Calendar access without repository writes, including mixed read Bots.

    This guard keeps unsupported tasks out of the repository executor. It is
    broader than the fixed Calendar Reader preset: a Workout Bot also has
    calendar access, alongside its fitness and booking reads.
    """
    try:
        if _serve.is_writable_bot_policy((bot or {}).get("policy")):
            return False
        return bool(_serve.cal_list_granted((bot or {}).get("policy")))
    except Exception:
        return False


def _is_calendar_writer(bot: dict) -> bool:
    """True iff *bot* holds EXACTLY the distinct write ``cal:create`` grant.

    Mirrors ``serve.calendar_writer_granted`` together with the writable-check,
    so a Calendar Writer can never be confused with a repository executor. Any
    fault is "not a writer" (fail closed).
    """
    try:
        if _serve.is_writable_bot_policy((bot or {}).get("policy")):
            return False
        return bool(_serve.calendar_writer_granted((bot or {}).get("policy")))
    except Exception:
        return False


#: Delete-shaped verbs. A delegated delete must reach the approval-gated
#: calendar executor, never the repo executor.
_CALENDAR_DELETE_RE = re.compile(
    r"^\s*(?:remove|delete|cancel|drop|clear|erase)\b", re.IGNORECASE)


_DELEGATED_EDITOR_TITLE_RE = re.compile(
    r'^\s*(?:remove|delete)\s+the\s+calendar\s+event\s+titled\s+'
    r'["“](?P<title>[^"”]+)["”]\s+from\s+(?:the\s+)?owner[’\']?s\s+'
    r'calendar(?:\.\s*.*)?$',
    re.IGNORECASE,
)


def _canonical_calendar_delete(text: str) -> str:
    """Normalize bounded Overwatcher delete wording for Calendar Editor."""
    stripped = str(text or "").strip()

    # A descriptive Overwatcher sentence -- 'Remove the calendar event titled
    # "X" from the owner's calendar. ...' -- names the event TITLE explicitly.
    # Extract it FIRST: the permissive delete grammar below would otherwise
    # accept the WHOLE sentence as the "title", which can never match an event.
    match = _DELEGATED_EDITOR_TITLE_RE.match(stripped)
    if match:
        title = match.group("title").strip()
        if not title:
            raise DelegationError(
                "a calendar delete delegation requires an event title")
        canonical = f"remove this from calendar {title}"
        try:
            _cal_editor.normalize_delete_request(canonical)
        except _cal_editor.CalendarEditorError as exc:
            raise DelegationError(str(exc))
        return canonical

    try:
        _cal_editor.normalize_delete_request(stripped)
        return stripped
    except _cal_editor.CalendarEditorError:
        pass

    raise DelegationError(
        "a Calendar Editor delegation must identify one event using "
        "'delete calendar event id <event-id>' or "
        "'remove this from calendar <event title>'")


def _resolve_delegated_calendar_delete(owner: str, target: dict, canonical: str) -> str:
    """Resolve a delegated delete to the EXACT payload the executor takes.

    Reuses the SAME owner-scoped, non-destructive title -> event preflight the
    direct Chat ``calendar_delete`` route uses (:mod:`cal_delete_preflight`), so
    a delegated delete resolves against the OWNER's preferred calendar to
    EXACTLY ONE event BEFORE any delegation record or task is created.

    Returns the JSON payload the executor expects -- ``{"event": {...}}`` for a
    resolved TITLE, or ``{"id": <exact id>}`` for an already-exact request --
    matching the direct route's payload shape. Zero or MULTIPLE exact matches
    fail closed with a :class:`DelegationError` (no record, no task); the
    executor's exact-ID boundary and its mandatory T2 approval are unchanged.
    """
    try:
        intent = _cal_editor.normalize_delete_request(canonical)
    except _cal_editor.CalendarEditorError as exc:
        raise DelegationError(str(exc))
    if intent["event_id"]:
        return json.dumps({"id": intent["event_id"]})
    try:
        import cal_delete_preflight
        event = cal_delete_preflight.resolve_owner_event(owner, intent, target)
    except _cal_editor.CalendarEditorError as exc:
        raise DelegationError(str(exc))
    return json.dumps({"event": event})


def _is_calendar_editor(bot: dict) -> bool:
    """True iff *bot* holds EXACTLY the distinct destructive ``cal:delete`` grant.

    Mirrors ``serve.calendar_editor_granted`` together with the writable-check,
    so a Calendar Editor can never be confused with a repository executor or
    with the Reader/Writer. Any fault is "not an editor" (fail closed).
    """
    try:
        if _serve.is_writable_bot_policy((bot or {}).get("policy")):
            return False
        return bool(_serve.calendar_editor_granted((bot or {}).get("policy")) or _serve.calendar_update_granted((bot or {}).get("policy")))
    except Exception:
        return False


def _is_level6_calendar_bot(bot: dict) -> bool:
    """True iff *bot* holds EXACTLY the Level 6 Calendar grant.

    Mirrors the host's own exact-grant predicate
    (``serve.level6_calendar_granted`` — EXACTLY ``cal:list`` +
    ``glofox:read`` at tier 0 and no other capability) together with the
    writable-check, so a Level 6 Calendar Bot can never be confused with a
    repository executor. Any fault is "not a Level 6 Calendar Bot" (fail
    closed).
    """
    try:
        if _serve.is_writable_bot_policy((bot or {}).get("policy")):
            return False
        return bool(_serve.level6_calendar_granted((bot or {}).get("policy")))
    except Exception:
        return False


def _is_unified_calendar_bot(bot: dict) -> bool:
    """True iff *bot* is the consolidated owner-facing Calendar Bot."""
    try:
        return (not _serve.is_writable_bot_policy((bot or {}).get("policy"))
                and _serve.calendar_bot_granted(bot))
    except Exception:
        return False


_LEVEL6_MESSAGE_COMMANDS = {
    _serve.LEVEL6_MESSAGE_TASK_TEXT: _serve.LEVEL6_MESSAGE_REQUEST,
    _serve.LEVEL6_MESSAGE_PREVIEW_TASK_TEXT: _serve.LEVEL6_MESSAGE_PREVIEW_REQUEST,
    _serve.LEVEL6_MESSAGE_TEST_TASK_TEXT: _serve.LEVEL6_MESSAGE_TEST_REQUEST,
    _serve.LEVEL6_CALENDAR_BATCH_TASK_TEXT: _serve.LEVEL6_CALENDAR_BATCH_REQUEST,
}


def _delegated_level6_message(target: dict, text: str) -> str | None:
    """Resolve fixed Level 6 commands, including natural preview requests."""
    stripped = str(text or "").strip()
    stripped = _serve.natural_level6_preview_command(stripped) or stripped
    if not stripped.lower().startswith("#l6workout"):
        return None
    request = _LEVEL6_MESSAGE_COMMANDS.get(stripped)
    if request is None:
        raise DelegationError("unsupported #L6Workout delegation command")
    if not _is_unified_calendar_bot(target):
        raise DelegationError(
            "#L6Workout requires a running Calendar Bot with the current Calendar preset")
    if (request in {_serve.LEVEL6_MESSAGE_REQUEST, _serve.LEVEL6_MESSAGE_TEST_REQUEST}
            and os.environ.get("KYREX_LEVEL6_SEND_ENABLED") != "1"):
        raise DelegationError("Level 6 sending is disabled until the preview is reviewed")
    return request


def _resolve_delegated_route(caller_prefix: str, target: dict, text: str):
    """Resolve ``(executor_prefix, task_text)`` for a delegated task, fail closed.

    Reuses the SAME executor resolution the direct path uses
    (``serve.resolve_executor``): the reserved ``calendar:`` namespace is the
    Calendar Reader's ONLY vocabulary, and a supported request is normalized to
    the exact command (case/whitespace). Any other ``calendar:`` text is
    unsupported/ambiguous and is refused -- never routed to the repo executor
    or the engine/LLM.
    """
    stripped = str(text or "").strip()
    booking_text = _cal_writer.request_text(stripped)
    if (re.match(r"(?:book|reserve|register|sign\s+\w+\s+up)\b", booking_text, re.I)
            and re.search(r"\b(?:level[\s-]*(?:6|six)|l6|glofox)\b", booking_text, re.I)
            and not re.search(r"\bcalendar\b", booking_text, re.I)):
        raise DelegationError(
            "Level 6 studio signup uses the native Glofox review in the owner's conversation. "
            "No delegated booking task was created.")

    # The unified Calendar Bot accepts normal-language reads and still uses
    # the same fixed in-process executors. Creation-shaped requests remain on
    # the approval-gated writer path; anything ambiguous fails closed.
    if _is_unified_calendar_bot(target):
        if _cal_editor.update_shaped(stripped) or stripped.startswith('{"op": "update"'):
            if not _serve.calendar_update_granted(target.get("policy")):
                raise DelegationError("Enable the Calendar Bot's notes/location update grant by applying the current Calendar preset.")
            return "cal_edit", stripped
        if _CALENDAR_DELETE_RE.match(stripped):
            from connected_tool_context import calendar_delete_denied, calendar_write_available
            if calendar_delete_denied(target["policy"]):
                raise DelegationError("This Calendar Bot's policy denies event deletion.")
            if not calendar_write_available(target.get("owner")):
                raise DelegationError("Connect Google Calendar write access before deleting an event.")
            return "cal_edit", _canonical_calendar_delete(stripped)
        if _cal_writer.create_candidate(stripped):
            return "cal_write", stripped
        read_prefix, read_command, _ = _serve.resolve_executor(stripped)
        if read_prefix == "calendar":
            return "calendar", read_command
        natural_l6 = _serve.natural_level6_calendar_command(stripped)
        if natural_l6:
            return "level6", _serve.LEVEL6_CALENDAR_REQUEST
        natural_calendar = _serve.natural_calendar_command(stripped)
        if natural_calendar:
            return "calendar", natural_calendar
        natural_calendar_search = _serve.natural_calendar_search_command(stripped)
        if natural_calendar_search:
            return "calendar", natural_calendar_search
        if re.match(r"^(?:show|read|list|check|what)\b", stripped, re.I) and re.search(
                r"\bcalendar\b", stripped, re.I):
            raise DelegationError(
                "Calendar read needs a supported day or a date range of at most 31 days; "
                "for example, show my calendar for October 5–10.")
        raise DelegationError(
            "This is not a supported Calendar task. Resolve the owner's reply in the "
            "coordinator conversation and send a self-contained read or event request, "
            "or ask what they mean. No task was created.")

    route_prefix, canonical, error_word = _serve.resolve_executor(stripped)

    # A Calendar WRITER target is a distinct WRITE capability: route its
    # delegated text to its OWN confirmation-gated executor (``cal_write``),
    # which normalizes the request into ONE safe create intent and fails closed
    # on anything ambiguous BEFORE any task record or Google call. Never the
    # repo executor, the engine, or the Reader.
    if _is_calendar_writer(target):
        if not _cal_writer.create_candidate(stripped):
            raise DelegationError(
                "Calendar creation needs an event request, not a conversational reply. "
                "Resolve the owner's intent in the coordinator conversation first. No task was created.")
        return "cal_write", stripped

    # A Calendar EDITOR target is a distinct DESTRUCTIVE capability: route its
    # delegated text to its OWN approval-gated executor (``cal_edit``), which
    # deletes by EXACT event id after the mandatory T2 approval -- never the
    # repo executor, the engine, or the Reader.
    if _is_calendar_editor(target):
        if not stripped:
            raise DelegationError(
                "a calendar delete delegation requires a request")
        if _cal_editor.update_shaped(stripped) or stripped.startswith('{'):
            if not _serve.calendar_update_granted(target.get("policy")):
                raise DelegationError("Apply the current Calendar Editor preset to enable notes/location updates.")
            return "cal_edit", stripped
        return "cal_edit", _canonical_calendar_delete(stripped)

    # The reserved ``calendar:`` namespace: only the three exact commands. A
    # namespace match that did not resolve (e.g. ``calendar:week`` without the
    # separating space, or ``calendar: yesterday``) fails closed here.
    namespace = stripped.lower().startswith("calendar:")
    if error_word == "calendar" or (namespace and route_prefix != "calendar"):
        raise DelegationError(
            "unsupported calendar delegation request "
            f"{stripped!r}; the only accepted requests are "
            + ", ".join(sorted(_serve.CALENDAR_TASK_TEXTS)))

    # The reserved ``level6:`` namespace: the deterministic ``calendar``
    # command (and the pinned ``weekly`` command). A namespace match that did
    # not resolve (e.g. ``level6:calendar`` without the separating space, a
    # case-variant ``level6: Calendar``, or ``level6: something-else``) fails
    # closed here — never the repo executor, never the engine/LLM.
    level6_namespace = stripped.lower().startswith("level6:")
    if error_word == "level6" or (level6_namespace and route_prefix != "level6"):
        raise DelegationError(
            "unsupported level6 delegation request "
            f"{stripped!r}; the only accepted requests are "
            + ", ".join(sorted((
                _serve.LEVEL6_CALENDAR_TASK_TEXT,
                _serve.LEVEL6_TASK_TEXT,
            ))))

    if route_prefix != "calendar":
        # The deterministic ``level6: calendar`` command: the target MUST be
        # a Level 6 Calendar Bot (EXACTLY ``cal:list`` + ``glofox:read`` at
        # tier 0, not write-capable). The route is normalized to the exact
        # request and dispatched via serve.run_task(executor_prefix="level6")
        # -- never the generic repo executor. The job contract also refuses
        # fixed weekly reads that would otherwise fall through to repo work.
        if route_prefix == "level6" and canonical == _serve.LEVEL6_CALENDAR_REQUEST:
            target_id = str(target.get("id") or "").strip()
            try:
                writable = _serve.is_writable_bot_policy(target.get("policy"))
            except Exception:
                writable = True             # fail closed
            if writable:
                raise DelegationError(
                    f"target Bot {target_id!r} is write-capable -- a level6 "
                    "calendar read routes to the Level 6 Calendar Bot, never "
                    "the repo executor")
            if not _serve.level6_calendar_granted(target.get("policy")):
                raise DelegationError(
                    f"target Bot {target_id!r} is not a Level 6 Calendar Bot "
                    "-- configure it through the Level 6 Calendar preset "
                    "first")
            return "level6", canonical
        # Unsupported tasks for read-only connected Bots must never fall to
        # the repo executor. Calendar access alone does not make a mixed
        # capability Bot (such as Workout) a calendar-only Reader.
        if _has_read_only_calendar_access(target):
            natural_calendar_search = _serve.natural_calendar_search_command(stripped)
            if natural_calendar_search:
                return "calendar", natural_calendar_search
            if not _serve.is_calendar_reader_policy(target.get("policy")):
                raise DelegationError(
                    f"target Bot {str(target.get('id') or '')!r} cannot handle "
                    "this request with its read-only connected capabilities; "
                    "use a supported calendar, booking or wearable read")
            raise DelegationError(
                f"target Bot {str(target.get('id') or '')!r} is a Calendar "
                "Reader -- a fixed read-only capability that can run only "
                + ", ".join(sorted(_serve.CALENDAR_TASK_TEXTS))
            )

        if _serve.is_browser_bot_policy(target.get("policy")):
            return "browser", stripped

        if caller_prefix == "repo" and _serve.is_writable_bot_policy(target.get("policy")):
            if stripped.lower().startswith("repo: "):
                return "repo", stripped.split(":", 1)[1].strip()
            return "developer", stripped
        return caller_prefix, stripped
    target_id = str(target.get("id") or "").strip()
    try:
        writable = _serve.is_writable_bot_policy(target.get("policy"))
    except Exception:
        writable = True                     # fail closed
    if writable:
        raise DelegationError(
            f"target Bot {target_id!r} is write-capable -- a calendar read "
            "routes to the Calendar Reader, never the repo executor")
    if not _serve.cal_list_granted(target.get("policy")):
        raise DelegationError(
            f"target Bot {target_id!r} is not a Calendar Reader -- configure "
            "it through the Calendar Reader preset first")
    return "calendar", canonical


def calendar_create_replay_view(store, task, owner, conversation_id):
    """Return the actual approval/result identity, never a second queued card."""
    original = store.get_delegation(task.get('parent_delegation_id')) if task.get('parent_delegation_id') else None
    if (task.get('chat_id') == owner and task.get('conversation_id') == conversation_id
            and original and original.get('owner') == owner
            and original.get('parent_conversation_id') == conversation_id):
        return public_view(original)
    raise DelegationError(
        f"This event already has Calendar task {task['task_id']} ({task.get('status')}). "
        "Follow that existing task; no duplicate event was submitted.")


def submit_delegation(
    owner: str,
    coordinator_bot: dict,
    target_bot_id: str,
    text: str,
    *,
    store: CloudTaskStore | None = None,
    parent_conversation_id: str | None = None,
    parent_task_id: str | None = None,
    parent_delegation_id: str | None = None,
    executor_prefix: str = "repo",
    depth: int = 1,
    target_conversation_factory=None,
) -> dict:
    """Create a durable delegation and its ordinary target task.

    Connected-tool classification happens BEFORE repo eligibility: same-owner +
    running is enough to receive an owner-scoped Gmail read, while actual repo
    work still requires the target's Rift and provider configuration.
    """
    owner = str(owner or "").strip()
    coordinator_bot = coordinator_bot or {}
    coordinator_id = str(coordinator_bot.get("id") or "").strip()
    text = str(text or "").strip()
    request_text = text  # retain intent across host command normalization

    if not owner:
        raise DelegationError("delegation requires an owner")
    if not coordinator_id:
        raise DelegationError("a coordinator Bot is required")
    if str(coordinator_bot.get("owner") or "").strip() != owner:
        raise DelegationError("the coordinator Bot is not owned by you")
    if not _serve.coordinator_granted(coordinator_bot):
        raise DelegationError(
            f"Bot {coordinator_id!r} is not coordinator-capable"
        )
    if not text:
        raise DelegationError("a delegation task text is required")

    # ── single-level guard (no recursive delegation) ───────────────────
    if parent_delegation_id:
        raise DelegationError(
            "recursive delegation is not permitted (one level only)"
        )
    try:
        depth = int(depth)
    except (TypeError, ValueError):
        raise DelegationError("delegation depth must be an integer")
    if depth != MAX_DEPTH:
        raise DelegationError(
            f"delegation depth must be {MAX_DEPTH} (one level only)"
        )

    import rift_sandbox
    docker_smoke = executor_prefix == rift_sandbox.EXECUTOR
    if not docker_smoke:
        executor_prefix = _validate_executor_prefix(executor_prefix)

    # Connected Gmail and exact Level 6 Calendar Bot commands use their own
    # target grants without imposing repo/Rift eligibility on those executors.
    target = resolve_connected_tool_target(owner, target_bot_id)
    target_id = str(target.get("id") or target_bot_id).strip()
    if target_id == coordinator_id:
        raise DelegationError("a coordinator cannot delegate to itself")

    from fitness_delegation import is_read_request, eligible
    vision_request = executor_prefix == 'vision'
    if vision_request:
        import vision
        try:
            payload = vision.bound_request(owner, text)
            if payload['conversation_id'] != parent_conversation_id or not vision.eligible(target):
                raise ValueError('Image analysis needs an eligible Vision Bot and bound owner conversation.')
            import chat_service
            source = chat_service.get_conversation(owner, parent_conversation_id)
            if not source or source.get('bot_id') != coordinator_id:
                raise ValueError('Image request belongs to a different coordinator conversation.')
            vision.provider_config(owner, target)
        except ValueError as exc:
            raise DelegationError(str(exc)) from None
    fitness_request = not vision_request and is_read_request(text)
    if fitness_request and not eligible(target):
        raise DelegationError("Wearable analysis requires a Workout Bot with a fitness read grant; it cannot use a repository executor.")
    level6_command = None if fitness_request or vision_request else _delegated_level6_message(target, text)
    gmail_command = (None if level6_command or fitness_request or vision_request else
                     _delegated_gmail_command(target, text))
    if docker_smoke:
        if (not parent_task_id or not target_conversation_factory
                or not rift_sandbox.docker_delegation_requested(text)
                or not chat_reply_context(owner, coordinator_bot, parent_conversation_id,
                                          user_message_id=parent_task_id, request_text=text)):
            raise DelegationError('Open your Overwatcher chat and request the Docker smoke test explicitly.')
        try:
            rift_sandbox.check_docker_target(owner, target)
        except rift_sandbox.SandboxError as exc:
            raise DelegationError(str(exc)) from None
        executor_prefix, text = rift_sandbox.EXECUTOR, rift_sandbox.DOCKER_TASK_TEXT
    elif vision_request:
        pass  # Owner-bound image reads need no repository or Rift.
    elif fitness_request:
        target = resolve_delegation_target(owner, target_bot_id)
        executor_prefix = "fitness"
    elif level6_command:
        executor_prefix, text = "level6", level6_command
    elif gmail_command:
        executor_prefix, text = "gmail", gmail_command
    elif _is_unified_calendar_bot(target) and _CALENDAR_DELETE_RE.match(text):
        # A connected Calendar delete has no repository, Rift or model dependency.
        executor_prefix, text = _resolve_delegated_route(
            executor_prefix, target, text)
    elif _serve.is_browser_bot_policy(target.get("policy")):
        # Hosted Browser execution needs this owner's running Browser Bot,
        # its policy, allowlist, and host binding; it does not use a repo Rift
        # or an LLM provider. The existing browser executor rechecks those
        # browser gates before dispatching anything to the host.
        executor_prefix, text = _resolve_delegated_route(
            executor_prefix, target, text)
    else:
        target = resolve_delegation_target(owner, target_bot_id)
        executor_prefix, text = _resolve_delegated_route(
            executor_prefix, target, text)

    from job_contracts import JobContractError, validate_request_route
    try:
        validate_request_route(request_text, executor_prefix, text)
    except JobContractError as exc:
        raise DelegationError(str(exc)) from None

    # A delegated Calendar EDITOR delete resolves the OWNER-scoped title to the
    # ONE exact event BEFORE any record or task -- the SAME owner-scoped
    # preflight (and payload shape) the direct Chat ``calendar_delete`` route
    # uses. The executor then receives only an exact id and still holds its
    # mandatory T2 approval gate; zero/multiple matches fail closed with NO
    # record and NO task.
    if executor_prefix == "cal_edit":
        if _cal_editor.update_shaped(text) or text.startswith('{'):
            try:
                context = None
                if parent_conversation_id:
                    for previous in owner_scoped_delegations(owner, store=store, conversation_id=parent_conversation_id, limit=25):
                        task = (store or CloudTaskStore()).get(previous.get("task_id")) or {}
                        result = task.get("result") or {}
                        if isinstance(result, str):
                            result = json.loads(result)
                        if task.get("executor_prefix") not in {"cal_write", "cal_edit"}:
                            continue
                        if task.get("status") != "done":
                            break
                        if result.get("status") == "ok" and result.get("event_id"):
                            context = {"event_id":result["event_id"]}
                            break
                intent = _cal_editor.normalize_update_request(text, context=context)
                if not intent["event_id"]:
                    import cal_delete_preflight
                    event = cal_delete_preflight.resolve_owner_event(owner, {k:intent[k] for k in ("event_id","title")}, target)
                    intent.update(event_id=event["id"], title=None)
                text = json.dumps(intent)
            except _cal_editor.CalendarEditorError as exc:
                raise DelegationError(str(exc)) from None
        else:
            text = _resolve_delegated_calendar_delete(owner, target, text)

    if store is None:
        store = CloudTaskStore()

    if executor_prefix == 'cal_write':
        existing = store.find_calendar_create(owner, parent_conversation_id, text)
        if existing:
            return calendar_create_replay_view(store, existing, owner, parent_conversation_id)

    # Durable delegation row comes first so a target-task submission fault is
    # still visible/recoverable in the parent coordinator conversation.
    delegation_id = store.create_delegation(
        owner=owner,
        coordinator_bot_id=coordinator_id,
        target_bot_id=target_id,
        task_text=text,
        parent_conversation_id=parent_conversation_id,
        parent_task_id=parent_task_id,
        parent_delegation_id=None,
        depth=depth,
        executor_prefix=executor_prefix,
        status=STATUS_QUEUED,
        reply_context=None if docker_smoke else chat_reply_context(owner, coordinator_bot, parent_conversation_id),
    )

    # ── ordinary target task (EXISTING durable path) ───────────────────
    # Connected Gmail and Level 6 executors need Bot owner/id but no Rift.
    # Ordinary repo work still passed through resolve_delegation_target.
    try:
        conversation_id = parent_conversation_id
        if target_conversation_factory and (
                docker_smoke or executor_prefix in {"developer", "repo", "fitness", "vision"}):
            # The Chat host supplies the target thread only AFTER every route
            # and ownership check. Other transports keep their existing path.
            conversation_id = target_conversation_factory(delegation_id, target, text)
        task_id = store.submit(
            session_key=target_id,
            task_text=text,
            task_id=rift_sandbox.delegated_docker_task_id(delegation_id) if docker_smoke else None,
            repo_url=None,
            executor_prefix=executor_prefix,
            bot_id=target_id,
            rift=str(target.get("rift") or ""),
            chat_id=owner,
            resolve_bot=True,
            conversation_id=conversation_id,
            parent_delegation_id=delegation_id,
            request_text=request_text,
        )
    except Exception as exc:
        # The target task could not be created: record the refusal on the
        # delegation so the coordinator conversation reports it clearly.
        store.set_delegation_status(
            delegation_id, STATUS_DELEGATION_REJECTED,
            error=f"could not create target task: {exc}",
        )
        raise DelegationError(f"could not create target task: {exc}")

    task = store.get(task_id) or {}
    if executor_prefix == 'cal_write' and task.get('parent_delegation_id') != delegation_id:
        store.set_delegation_status(delegation_id, STATUS_DELEGATION_REJECTED,
                                    error='Reused the existing Calendar create task.')
        return calendar_create_replay_view(store, task, owner, parent_conversation_id)
    store.set_delegation_status(delegation_id, STATUS_QUEUED, task_id=task_id)
    return public_view(store.get_delegation(delegation_id) or {})


def list_delegations(
    owner: str,
    *,
    store: CloudTaskStore | None = None,
    coordinator_bot_id: str | None = None,
    parent_conversation_id: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Owner-scoped list of delegations (public views only)."""
    owner = str(owner or "").strip()
    if not owner:
        return []
    if store is None:
        store = CloudTaskStore()
    rows = store.list_delegations(
        owner=owner,
        coordinator_bot_id=coordinator_bot_id,
        parent_conversation_id=parent_conversation_id,
        limit=limit,
    )
    return [public_view(r) for r in rows]


# ── Owner-scoped status queries ────────────────────────────────────────
#
# The status path is READ-ONLY with respect to authority: it can only ever
# return delegations the SAME owner created through the SAME coordinator Bot.
# It never approves, denies, cancels, or mutates the target task — a delegated
# approval stays the owner's, through the target task's existing flow.

def is_terminal(status: str | None) -> bool:
    """True when *status* is a delegation lifecycle terminal state."""
    return str(status or "") in DELEGATION_TERMINAL_STATUSES


def fetch_delegation(
    owner: str, delegation_id: str, *,
    store: CloudTaskStore | None = None,
    coordinator_bot_id: str | None = None,
) -> dict | None:
    """Return one OWNER-scoped delegation record (raw), or ``None``.

    A coordinator may only ever see delegations it created for its OWNER. A
    delegation that belongs to another owner — or to another coordinator — is
    reported as ``None`` rather than an error, so a status query can never be
    used to probe for another owner's work.
    """
    owner = str(owner or "").strip()
    delegation_id = str(delegation_id or "").strip()
    if not owner or not delegation_id:
        return None
    if store is None:
        store = CloudTaskStore()
    rec = store.get_delegation(delegation_id)
    if rec is None:
        return None
    if str(rec.get("owner") or "").strip() != owner:
        return None
    if coordinator_bot_id is not None and \
            str(rec.get("coordinator_bot_id") or "").strip() != \
            str(coordinator_bot_id or "").strip():
        return None
    return rec


def owner_scoped_delegations(
    owner: str, *,
    store: CloudTaskStore | None = None,
    coordinator_bot_id: str | None = None,
    conversation_id: str | None = None,
    limit: int = 25,
) -> list[dict]:
    """Raw OWNER-scoped delegation records, newest first.

    Both filters are applied server-side (in SQL): a coordinator sees only the
    delegations it created, for its own owner, in the requested conversation.
    """
    owner = str(owner or "").strip()
    if not owner:
        return []
    if store is None:
        store = CloudTaskStore()
    return store.list_delegations(
        owner=owner,
        coordinator_bot_id=coordinator_bot_id,
        parent_conversation_id=conversation_id,
        limit=limit,
    )
