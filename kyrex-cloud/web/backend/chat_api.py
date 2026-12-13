"""chat_api.py — HTTP/SSE surface for Kyrex Chat.

Mounted into the existing Kyrex Cloud FastAPI app. Endpoints:

  POST   /api/chat                     stream an assistant reply (SSE)
  POST   /api/chat/cancel              cancel an in-flight generation
  GET    /api/bots                     discover Bots visible to the user
  POST   /api/bots                     create a user-owned Bot
  PATCH  /api/bots/{id}                update a Bot's lifecycle status
  GET    /api/bots/presets             named Bot configuration presets
  POST   /api/bots/{id}/configure      owner-scoped Bot configuration
  POST   /api/bots/{id}/capability     owner-scoped Change capability control
  POST   /api/bots/{id}/delete         owner-scoped delete (explicit name confirm)
  GET    /api/bots/migrate             detect the owner's legacy calendar-family Bots
  POST   /api/bots/migrate/legacy-calendar  consolidate them into ONE Calendar Bot
  POST   /api/bots/{id}/claim          one-time claim of an OWNERLESS legacy Bot
  GET    /api/bots/{id}/browser-session            managed browser session view
  POST   /api/bots/{id}/browser-session/reconnect  reconnect/start the session
  POST   /api/bots/{id}/browser-session/end        end the session
  GET    /api/bots/{id}/browser-host               bound host + eligible hosts
  POST   /api/bots/{id}/browser-host               explicitly bind a host (owner-scoped)
  DELETE /api/bots/{id}/browser-host               remove the host binding
  GET    /api/conversations            list conversations (metadata only)
  POST   /api/conversations            create a conversation (optional bot_id)
  GET    /api/conversations/{id}       fetch one conversation + messages
  DELETE /api/conversations/{id}       delete a conversation

Authentication reuses the existing Cloud session/bearer model via
``require_user``, so Chat inherits whatever auth boundary the Cloud already
enforces without inventing a new system.

SSE event protocol (explicit and stable):
  * ``conversation`` — {type, conversation_id}        (once, first frame)
  * ``coordinator_turn`` — {type, task_id}             (accepted Overwatcher turn)
  * ``delta``        — {type, content}                (0..N incremental tokens)
  * ``done``         — {type, content, conversation_id} (terminal, success)
  * ``error``        — {type, message}                (terminal, provider/engine failure)
  * ``cancelled``    — {type, content}                (terminal, user/client cancelled)

Each new stream emits one terminal frame (``done`` | ``error`` | ``cancelled``)
if connected at completion. A repeated Overwatcher request returns its saved
result when available. If the turn is still running, the viewer follows it
through the conversation.
``conversation`` always precedes the first ``delta``. Client
request bodies may carry a ``request_id``; if omitted one is generated so the
``/api/chat/cancel`` endpoint can target the active generation.
"""

from __future__ import annotations

import asyncio
import json
import uuid
import re
import sqlite3
from contextlib import aclosing
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse, Response
from pydantic import BaseModel, ConfigDict, Field

import chat_service
import chat_privacy
import coordinator_turn
import dev_bot
import serve as kyrex_serve  # host tier table + coordinator preset/gate
import provider_profiles
# Per-Bot LLM configuration: resolves a Bot's provider profile reference to
# the exact (provider, base_url, api_key, headers, model) it must run with.
import bot_provider
# The user-facing role model: deterministic server-side names/descriptions
# for the primary Calendar / The Overwatcher / Developer / Browser roles.
import bot_roles

router = APIRouter()

# In-flight generation registry: request_id -> {"user", "event"}. A cancel
# request sets the event, which the active /api/chat generator observes to
# stop streaming and unwind the provider worker thread. Entries are scoped to
# the authenticated user so one user cannot cancel another's generation.
_active_streams: dict[str, dict] = {}
CHAT_PING_SECONDS = 15.0


def _sse_frame(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


async def _with_chat_keepalive(frames, *, interval=CHAT_PING_SECONDS):
    """Keep a quiet Chat turn alive while its durable Bot task is running.

    Only one read of the underlying generator may be pending at a time. On a
    disconnected viewer, cancel that read so the task stream can release its
    local pump; the durable task itself continues independently.
    """
    pending = None
    try:
        while True:
            pending = asyncio.create_task(anext(frames))
            while True:
                done, _ = await asyncio.wait({pending}, timeout=interval)
                if done:
                    break
                yield ": ping\n\n"
            try:
                frame = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            yield frame
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


def _require_user(request: Request) -> str:
    """Reuse the Cloud's own auth resolution. Imported lazily to avoid a
    hard import during module load in test environments."""
    # main.require_user supports session cookie OR bearer token.
    import main
    return main.require_user(request)


async def _drive_stream(gen, request_id: str, conversation_id: str):
    """Drive ``stream_chat`` to completion, emitting ordered SSE frames.

    ``stream_chat`` yields control dicts: ``{type: conversation|delta}`` for
    progressive content, and finally a ``{type: status, status: complete|error|
    cancelled, ...}`` terminal frame (an async generator cannot ``return`` a
    value). This maps them onto the stable public SSE events.
    """
    try:
        async for frame in gen:
            t = frame.get("type")
            if t == "conversation":
                yield _sse_frame({"type": "conversation",
                                  "conversation_id": frame["conversation_id"]})
            elif t == "delta":
                yield _sse_frame({"type": "delta", "content": frame["content"]})
            elif t == "message_send":
                yield _sse_frame({'type': 'message_send', 'send_id': frame['send_id']})
            elif t == "task":
                yield _sse_frame({"type": "task",
                                  "task_id": frame.get("task_id"),
                                  "status": frame.get("status"),
                                  **({"developer_result": True} if frame.get("developer_result") else {})})
            elif t == "progress":
                yield _sse_frame({"type": "progress",
                                  "payload": frame.get("payload") or {}})
            elif t in ('workout_report','sleep_report'):
                yield _sse_frame({'type':t,'report':frame['report']})
            elif t == 'email_draft':
                yield _sse_frame({'type': 'email_draft', 'draft_id': frame['draft_id']})
            elif t == "approval_request":
                yield _sse_frame({
                    "type": "approval_request",
                    "task_id": frame.get("task_id"),
                    "approval_id": frame.get("approval_id"),
                    "tier": frame.get("tier"),
                    "summary": frame.get("summary", ""),
                    "detail": frame.get("detail", ""),
                    "token": frame.get("token", ""),
                })
            elif t == "approval_result":
                yield _sse_frame({"type": "approval_result",
                                  "task_id": frame.get("task_id"),
                                  "decision": frame.get("decision")})
            elif t == "delegation":
                # Safe delegation view (identities + status); never secrets.
                yield _sse_frame({"type": "delegation",
                                  "delegation": frame.get("delegation") or {}})
            elif t == "delegation_result":
                yield _sse_frame({
                    "type": "delegation_result",
                    "delegation_id": frame.get("delegation_id"),
                    "target_bot_id": frame.get("target_bot_id"),
                    "status": frame.get("status"),
                    "summary": frame.get("summary", ""),
                })
            elif t == "status":
                status = frame.get("status")
                developer = ({"developer_result": True, "events": frame.get("events") or []}
                             if frame.get("developer_result") else {})
                if frame.get("developer_verification") is not None:
                    developer["developer_verification"] = frame["developer_verification"]
                if status == "complete":
                    yield _sse_frame({"type": "done",
                                      "content": frame.get("content", ""),
                                      "conversation_id": conversation_id,
                                      **({"voice_approval": True} if frame.get("voice_approval") else {}),
                                      **({'message_draft': frame['message_draft'], 'message_id': frame['message_id']}
                                         if frame.get('message_draft') and frame.get('message_id') else {}),
                                      **({'workout_report':frame['workout_report']} if frame.get('workout_report') else {}),
                                      **({'sleep_report':frame['sleep_report']} if frame.get('sleep_report') else {}),
                                      **({'email_draft':frame['email_draft']} if frame.get('email_draft') else {}),
                                      **({'gmail_cleanup':frame['gmail_cleanup']} if frame.get('gmail_cleanup') else {}),
                                      **({'gmail_forwarding':frame['gmail_forwarding']} if frame.get('gmail_forwarding') else {}),
                                      **({'local_project': frame['local_project']} if frame.get('local_project') else {}),
                                      **({'browser_visit': frame['browser_visit']} if frame.get('browser_visit') else {}),
                                      **({'maps_route': frame['maps_route']} if frame.get('maps_route') else {}),
                                      **({'budget_worksheet': frame['budget_worksheet']} if frame.get('budget_worksheet') else {}),
                                      **developer,
                                      **({"developer_has_changes": True} if frame.get("developer_has_changes") else {})})
                elif status == "cancelled":
                    yield _sse_frame({"type": "cancelled",
                                      "content": frame.get("content", "")})
                else:
                    yield _sse_frame({"type": "error",
                                      "message": frame.get("message", "provider error"),
                                      **developer,
                                      **({"task_id": frame["task_id"], "task_status": "failed"}
                                         if frame.get("task_id") and frame.get("task_status") == "failed"
                                         else {})})
                return
    except chat_service.ChatUnavailable as exc:
        yield _sse_frame({"type": "error", "message": str(exc)})
    except Exception:
        yield _sse_frame({"type": "error", "message": "Chat request failed. Try again."})


@router.post("/api/chat")
async def chat(request: Request):
    user = _require_user(request)
    body = await request.json()
    conversation_id = (body.get("conversation_id") or "").strip()
    message = (body.get("message") or "").strip()
    request_id = (body.get("request_id") or "").strip() or uuid.uuid4().hex
    image_ids = body.get('image_ids')
    import chat_maps
    try:
        device_location = chat_maps.validate_location(body.get('device_location'))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if image_ids is not None:
        import chat_images
        try:
            chat_images.validate_ids(image_ids)
            if not chat_images.ID.fullmatch(conversation_id):
                raise chat_images.ImageError('Invalid image conversation.')
            if not chat_service.get_conversation(user, conversation_id):
                raise chat_images.ImageError('Open a conversation before attaching images.')
            chat_images.references(user, conversation_id, image_ids)
        except chat_images.ImageError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        message = message or 'Describe this image and read any relevant visible text.'

    if not message:
        raise HTTPException(status_code=400, detail="message is required (and must be non-empty)")
    if len(message) > chat_service.MAX_MESSAGE_CHARS:
        raise HTTPException(status_code=400, detail="message too long")

    # Workspace binding. The body may carry "workspace_id":
    #   * absent            → sentinel (conversation keeps its stored binding)
    #   * "" / null         → explicit detach (pure conversation turn)
    #   * "<registry id>"   → attach/verify against the SERVER-SIDE registry.
    # A browser can never submit a filesystem path: only ids that exist in the
    # server-configured registry are accepted, and only by authenticated users.
    if "workspace_id" in body and body.get("workspace_id") is not None \
            and not isinstance(body.get("workspace_id"), str):
        raise HTTPException(status_code=400, detail="workspace_id must be a string")
    if body.get("workspace_id") is None and "workspace_id" in body:
        ws_value = ""  # explicit detach
    else:
        ws_value = (body.get("workspace_id") or "").strip()
    import account_store
    if ws_value and account_store.isolated(user):
        raise HTTPException(403, 'Use your own Developer Bot repository; shared server workspaces are unavailable.')
    if ws_value and chat_service.resolve_workspace(ws_value) is None:
        raise HTTPException(
            status_code=400,
            detail=f"unknown or unavailable workspace '{ws_value}'")

    cancel_event = asyncio.Event()

    async def chat_frames():
        gen = chat_service.stream_chat(
            user, conversation_id, message, cancel_event,
            workspace_id=(chat_service._WORKSPACE_UNSET if "workspace_id" not in body else ws_value),
            request_id=request_id,
            **({'device_location': device_location} if chat_maps.requested(message) else {}),
            **({'image_ids': image_ids} if image_ids else {}))
        async with aclosing(gen), aclosing(_drive_stream(gen, request_id, conversation_id)) as frames:
            async for frame in frames:
                yield frame

    if conversation_id and not account_store.isolated(user):
        conv = chat_service.get_conversation(user, conversation_id)
        if conv and conv.get('bot_id') and not conv.get('workspace_id') and not ws_value:
            store = chat_service._task_store()
            task_id = coordinator_turn.task_id_for(user, request_id)
            bot = chat_service.bots.load_bots().get(conv['bot_id']) or {}
            previous = store.get(task_id)
            if previous or (bot.get('owner') == user and kyrex_serve.coordinator_granted(bot)
                            and chat_service.bots.is_running(bot)):
                store.register_worker(coordinator_turn.WORKER_ID)
                reserved = store.reserve_coordinator_turn(task_id, user, conversation_id,
                                                          conv['bot_id'], request_id, coordinator_turn.WORKER_ID)
                if reserved == 'busy':
                    raise HTTPException(409, 'The Overwatcher is still working on your previous message.')
                if reserved == 'conflict':
                    raise HTTPException(409, 'This request belongs to another conversation.')
                viewer = None
                if reserved == 'accepted':
                    viewer = coordinator_turn.start(store, task_id, user, conversation_id,
                                                    request_id, cancel_event, chat_frames())
                else:
                    user_id = f'turn-{request_id}-user'
                    previous_user = next((m for m in conv['messages'] if m.get('id') == user_id), None)
                    if previous_user and previous_user.get('content') != message:
                        raise HTTPException(409, 'This request identity already belongs to another message.')

                async def accepted_stream():
                    yield _sse_frame({'type': 'conversation', 'conversation_id': conversation_id})
                    yield _sse_frame({'type': 'coordinator_turn', 'task_id': task_id})
                    if viewer:
                        async with aclosing(viewer), aclosing(_with_chat_keepalive(viewer)) as stream:
                            async for frame in stream:
                                yield frame
                    else:
                        saved = coordinator_turn.replay(user, conversation_id, store.get(task_id))
                        async for frame in _drive_stream(saved, request_id, conversation_id):
                            yield frame

                return StreamingResponse(accepted_stream(), media_type='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

    _active_streams[request_id] = {"user": user, "event": cancel_event}

    async def event_stream():
        try:
            async for frame in _with_chat_keepalive(chat_frames()):
                yield frame
        except chat_service.ChatUnavailable as exc:
            yield _sse_frame({"type": "error", "message": str(exc)})
        except Exception:
            yield _sse_frame({"type": "error", "message": "Chat request failed. Try again."})
        finally:
            # A sleeping phone closes only the workout viewer. Keep explicit
            # Stop usable until its detached producer saves the final result.
            import workout_booking_chat
            producer = workout_booking_chat.running(user, request_id)
            entry = _active_streams.get(request_id)
            def forget(_=None):
                if _active_streams.get(request_id) is entry:
                    _active_streams.pop(request_id, None)
            if producer:
                producer.add_done_callback(forget)
            else:
                forget()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post('/api/conversations/{conversation_id}/images')
async def upload_chat_image(conversation_id: str, request: Request):
    user = _require_user(request)
    import chat_images
    import vision
    if not chat_images.ID.fullmatch(conversation_id):
        raise HTTPException(status_code=404, detail='Conversation not found')
    conv = chat_service.get_conversation(user, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail='Conversation not found')
    if not conv.get('bot_id'):
        raise HTTPException(status_code=400, detail='Choose The Overwatcher, Vision Bot, or Developer Bot first.')
    bot = chat_service.resolve_bot_for_user(user, conv['bot_id'])
    if bot.get('owner') != user or not (vision.eligible(bot) or kyrex_serve.coordinator_granted(bot)
                                       or vision.developer_eligible(bot, user)):
        raise HTTPException(status_code=400, detail='Choose The Overwatcher, Vision Bot, or Developer Bot first.')
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > chat_images.MAX_UPLOAD:
            raise HTTPException(status_code=413, detail='Each image must be 5 MB or smaller.')
    try:
        return await asyncio.to_thread(chat_images.save, user, conversation_id, bytes(raw))
    except chat_images.ImageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get('/api/conversations/{conversation_id}/images/{image_id}')
def get_chat_image(conversation_id: str, image_id: str, request: Request):
    user = _require_user(request)
    import chat_images
    if not chat_images.ID.fullmatch(conversation_id):
        raise HTTPException(status_code=404, detail='Image not found')
    if not chat_service.get_conversation(user, conversation_id):
        raise HTTPException(status_code=404, detail='Image not found')
    try:
        raw = chat_images.read(user, conversation_id, image_id)
    except chat_images.ImageError:
        raise HTTPException(status_code=404, detail='Image unavailable or expired') from None
    return Response(raw, media_type='image/jpeg', headers={'Cache-Control': 'private, no-store',
        'X-Content-Type-Options': 'nosniff', 'Content-Disposition': 'inline; filename="image.jpg"'})


@router.get("/api/bots")
def list_bots(request: Request):
    """Discover the Bots visible to the authenticated user.

    Reads the EXISTING Bot registry (bots.py) — no second registry, no
    invented auth. Ownership mirrors the registry's own owner field: a Bot
    owned by the user, or operator-created (no owner), is visible; any other
    owner's Bot is not. Only UI metadata is exposed (id/name/status/model/
    availability and server-derived capability flags) — never rift paths,
    policy, system prompts, or
    credentials. Registry errors are surfaced as 500, never silently
    swallowed into an empty list.
    """
    user = _require_user(request)
    try:
        return {"bots": chat_service.list_bots_for_user(user)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"bot registry unavailable: {exc}")

_BOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _browser_hosts():
    """Lazy import so chat_api stays importable without the Cloud path set."""
    import browser_hosts  # noqa: E402 — resolved via the Cloud path
    return browser_hosts


def _redacted_browser_allowlist(bot: dict) -> list:
    """The Bot's browser domain allowlist, redacted for display.

    Entries are bare hostnames (validated by ``bots.validate_browser_allowlist``)
    and carry no secrets, but every entry is still passed through the Browser
    Host redactor so a malformed or legacy entry can never surface a
    credential-shaped value. Always a list of strings; never a raw blob.
    """
    entries = (bot or {}).get("browser_allowlist")
    if not isinstance(entries, list):
        return []
    redact = _browser_hosts().redact_text
    return [redact(h) for h in entries if isinstance(h, str)]


def _nonempty_allowlist(value) -> bool:
    """True iff *value* is a list with at least one non-empty hostname entry.

    The exact "there is somewhere this Bot may go" test the Browser Bot path
    needs; an empty or malformed allowlist is the fail-closed default (deny
    every navigation).
    """
    if not isinstance(value, list):
        return False
    return any(isinstance(h, str) and h.strip() for h in value)


def _bound_browser_host(owner: str, bot_id: str) -> str:
    """The host id explicitly bound to ``(owner, bot_id)``, or ``""``.

    Fail closed: any registry fault yields no binding, so a Browser Bot can
    never be enabled on a guess.
    """
    try:
        return str(_browser_hosts().binding_for(owner, bot_id) or "")
    except Exception:
        return ""


def _browser_bot_ready(bot: dict) -> bool:
    """The server's own "this is a runnable read-only Browser Bot" predicate.

    Delegates to ``dev_bot.browser_bot_ready`` — the ONE predicate shared with
    the Chat roster — so the badge is derived entirely from server state (the
    capability grant + the allowlist + the explicit Browser Host binding) and
    can never be an optimistic local guess.
    """
    return dev_bot.browser_bot_ready(bot)


def _glofox_reader_ready(bot: dict) -> bool:
    """The server's own "this is a Glofox Reader Bot" predicate.

    Delegates to ``dev_bot.is_glofox_reader_bot`` (→
    ``serve.is_glofox_reader_policy``) — the ONE least-privilege-grant
    predicate shared with the routing layer — so the badge is derived entirely
    from server state (the exact ``glofox:read`` grant and NO other capability)
    and can never be an optimistic local guess. It under-claims the moment any
    browser, write, or other capability is present.
    """
    return dev_bot.is_glofox_reader_bot(bot)


def _level6_weekly_ready(bot: dict) -> bool:
    """The server's own "this is a Level 6 Weekly Bot" predicate.

    Delegates to ``dev_bot.is_level6_weekly_policy`` (→
    ``serve.level6_weekly_granted``) — the ONE dedicated-grant predicate shared
    with the routing/submission layer — so the badge is derived ENTIRELY from
    server state: the policy is EXACTLY the four tier-0 operations the pinned
    ``level6: weekly`` command performs (browser:navigate + browser:read +
    browser:screenshot + glofox:read) and holds no other capability. It is
    never an optimistic local guess and under-claims the moment any extra
    capability is present. Neither the Browser preset nor the Glofox Reader
    preset is a Level 6 Weekly Bot (each lacks the other's operations).
    """
    return dev_bot.is_level6_weekly_policy((bot or {}).get("policy"))


def _calendar_reader_ready(bot: dict) -> bool:
    """The server's own "this is a Calendar Reader Bot" predicate.

    Delegates to ``dev_bot.is_calendar_reader_bot`` (→
    ``serve.is_calendar_reader_policy``) — the ONE least-privilege-grant
    predicate shared with the routing layer — so the badge is derived entirely
    from server state (the exact ``cal:list`` grant and NO other capability) and
    can never be an optimistic local guess. It under-claims the moment any
    browser, write, or other capability is present.
    """
    return dev_bot.is_calendar_reader_bot(bot)


def _calendar_editor_ready(bot: dict) -> bool:
    """The server's own "this is a Calendar Editor Bot" predicate.

    Delegates to ``dev_bot.is_calendar_editor_bot`` (→
    ``serve.calendar_editor_granted_bot``) -- the ONE destructive-grant
    predicate shared with the routing/submission layer -- so the badge is
    derived ENTIRELY from server state: the policy is EXACTLY the ``cal:delete``
    tier-2 grant and holds no Reader/Writer/other capability. It under-claims
    the moment any extra capability is present.
    """
    return dev_bot.is_calendar_editor_bot(bot)


def _level6_calendar_ready(bot: dict) -> bool:
    """The server's own "this is a Level 6 Calendar Bot" predicate.

    Delegates to ``dev_bot.is_level6_calendar_policy`` (→
    ``serve.level6_calendar_granted``) — the ONE dedicated-grant predicate
    shared with the routing/submission layer — so the badge is derived
    ENTIRELY from server state: the policy is EXACTLY the two tier-0
    operations the pinned ``level6: calendar`` command performs (the owner's
    calendar read ``cal:list`` + the pinned ``glofox:read``) and holds no
    other capability. It is never an optimistic local guess and under-claims
    the moment any extra capability is present. Neither the Calendar Reader
    preset nor the Glofox Reader preset is a Level 6 Calendar Bot (each lacks
    the other's operation).
    """
    return dev_bot.is_level6_calendar_policy((bot or {}).get("policy"))


def _bot_public(bot: dict, user: str) -> dict:
    return {
        "id": bot.get("id"),
        "name": bot.get("name"),
        "status": bot.get("status"),
        "model": bot.get("model"),
        "available": chat_service._bot_rift_resolves(bot),
        # The Bot's browser domain allowlist, REDACTED (never a raw blob, never
        # a credential). Bare hostnames only; an empty list is the fail-closed
        # "deny every navigation" default.
        "browser_allowlist": _redacted_browser_allowlist(bot),
        # Coordinator capability (owner-scoped, explicitly granted). Read-only
        # flag for the UI; it never reveals the underlying policy rules.
        "coordinator": kyrex_serve.coordinator_granted(bot),
        # Read-only Browser Bot flag, derived ENTIRELY from server state: the
        # policy is exactly the read-only browser grant AND the Bot has a
        # non-empty allowlist AND an explicit Browser Host binding (and is not
        # write-capable). The UI badge renders this — it is never an optimistic
        # local guess, and it under-claims the moment any capability is present.
        "browser_bot": _browser_bot_ready(bot),
        # Read-only Glofox Reader flag, derived ENTIRELY from server state: the
        # policy is EXACTLY the least-privilege ``glofox:read`` grant and holds
        # no browser, write, or other capability. The UI badge renders this —
        # never an optimistic local guess.
        "glofox_reader": _glofox_reader_ready(bot),
        # Read-only Level 6 Weekly flag, derived ENTIRELY from server state: the
        # policy is EXACTLY the dedicated Level 6 Weekly grant (browser
        # navigate/read/screenshot + the pinned glofox:read) and holds no other
        # capability. The UI badge renders this — never an optimistic local
        # guess. Neither the Browser preset nor the Glofox Reader preset
        # qualifies here.
        "level6_weekly": _level6_weekly_ready(bot),
        # Read-only Level 6 Calendar flag, derived ENTIRELY from server
        # state: the policy is EXACTLY the dedicated Level 6 Calendar grant
        # (the owner's calendar read cal:list + the pinned glofox:read) and
        # holds no other capability. The UI badge renders this — never an
        # optimistic local guess. Neither the Calendar Reader preset nor the
        # Glofox Reader preset qualifies here.
        "level6_calendar": _level6_calendar_ready(bot),
        # Read-only Calendar Reader flag, derived ENTIRELY from server state:
        # the policy is EXACTLY the least-privilege ``cal:list`` grant and holds
        # no browser, write, or other capability. The UI badge renders this —
        # never an optimistic local guess, and it under-claims the moment any
        # extra capability is present.
        "calendar_reader": _calendar_reader_ready(bot),
        # Calendar WRITER flag, derived ENTIRELY from server state: the policy
        # is EXACTLY the distinct ``cal:create`` write grant and holds no other
        # capability. The UI renders a WRITE-CAPABILITY badge from this; writes
        # are never automatic (the executor's confirmation gate runs first).
        "calendar_writer": dev_bot.is_calendar_writer_bot(bot),
        # Calendar EDITOR flag, derived ENTIRELY from server state: the policy
        # is EXACTLY the distinct ``cal:delete`` tier-2 grant and holds no other
        # capability. The UI renders a DESTRUCTIVE-CAPABILITY badge from this;
        # every delete still shows the exact event and waits for the owner's
        # explicit T2 approval before the sole provider call.
        "calendar_editor": _calendar_editor_ready(bot),
        "manageable": str(bot.get("owner") or "") == user,
        # Resource controls use effective operation grants independently of
        # the legacy routing label. No paths, policies, or credentials exposed.
        "repository_available": (
            str(bot.get("owner") or "") == user
            and kyrex_serve.developer_repository_granted(bot.get("policy"))
        ),
        # Visible-but-ownerless (legacy) Bot: the UI offers a one-time claim,
        # nothing else. An ownerless Bot is never "manageable" until claimed.
        "claimable": str(bot.get("owner") or "").strip() == "",
        # Per-Bot LLM configuration, read-only and NON-SECRET: the referenced
        # profile id (a reference, never a secret) plus a summary the UI can
        # render — profile name/provider/base URL/model list/last-four. The
        # API key and any header VALUE are never included.
        "provider_profile_id": bot.get("provider_profile_id") or "",
        "provider": bot_provider.bot_provider_view(user, bot),
        # Deterministic server-side role view: the bot's user-facing name /
        # description come from the capability table (bot_roles), derived
        # from the exact policy — never free text, never client-supplied.
        # The Overwatcher roster context reads the SAME view.
        "role": bot_roles.role_view(bot.get("policy")),
        # Unified Calendar Bot flag, derived ENTIRELY from server state: the
        # policy is EXACTLY the unified Calendar grant (cal:list + cal:create
        # + glofox:read, tier 0, nothing else) with no browser surface. The
        # UI badge renders THIS — never an optimistic local guess.
        "calendar_bot": dev_bot.calendar_bot_granted(bot),
    }


def _validate_provider_selection(user: str, provider_profile_id, model):
    """Validate an owner's provider-profile + model selection, fail closed.

    Both values are optional individually, but:
      * A non-empty ``provider_profile_id`` MUST reference a profile owned by
        *user* (an unknown or another user's profile is a 400 — never a silent
        fallback to globals).
      * When a profile is selected AND a ``model`` is given, it must be a
        printable model ID. The profile's model list is a convenience list,
        not an allowlist: gateways such as OpenCode often expose models that
        are not discoverable through their models endpoint.

    Returns ``(provider_profile_id_or_"", model_or_None)``. Raises
    ``HTTPException(400)`` on any violation.
    """
    from bots import validate_provider_profile_id
    try:
        pid = validate_provider_profile_id(provider_profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    model_val = None
    if model is not None:
        model_val = str(model).strip()
        if not model_val:
            raise HTTPException(status_code=400, detail="model must be non-empty")

    if pid:
        profile = provider_profiles.get_profile(user, pid)
        if profile is None:
            raise HTTPException(
                status_code=400,
                detail=f"provider profile {pid!r} is not configured for this user",
            )
        if model_val is not None and (
            len(model_val) > 200 or not model_val.isprintable()
        ):
            raise HTTPException(
                status_code=400,
                detail="model must be at most 200 printable characters",
            )
    return pid, model_val


def _web_operator() -> str:
    """The single configured Kyrex web operator (allowed GitHub username).

    Read live from the Cloud app so tests may reseed it; an empty value fails
    closed (nobody is an operator).
    """
    import main
    return str(getattr(main, "ALLOWED_USERNAME", "") or "").strip()


def _require_operator(user: str) -> None:
    """Fail closed unless *user* is the configured Kyrex web operator."""
    operator = _web_operator()
    if not operator or user != operator:
        raise HTTPException(
            status_code=403,
            detail="Only the configured Kyrex web operator can claim a legacy Bot",
        )


def _owned_bot(user: str, bot_id: str) -> dict:
    try:
        bot = chat_service.bots.get_bot(bot_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Bot not found")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"bot registry unavailable: {exc}")
    if str(bot.get("owner") or "") != user:
        raise HTTPException(status_code=403, detail="Bot is not managed by this user")
    return bot


# ── Managed browser session (persistent Bot "computer") ────────────────
#
# Lifecycle only — these endpoints NEVER run a browser action and NEVER
# accept a client-supplied command. Each is owner-scoped through _owned_bot,
# so only the Bot's owner may inspect, reconnect, or end its session, and the
# session key is derived server-side from (owner, bot_id). Every response is a
# browser_sessions.public_view: the sealed credential is never serialized.

def _browser_sessions():
    """Lazy import so chat_api stays importable without the Cloud path set."""
    import browser_sessions  # noqa: E402 — resolved via the Cloud path
    return browser_sessions


@router.get("/api/bots/{bot_id}/browser-session")
def get_browser_session(bot_id: str, request: Request):
    """The NON-SECRET managed-session view for an owned Bot (or ``null``)."""
    user = _require_user(request)
    bot = _owned_bot(user, bot_id)
    sessions = _browser_sessions()
    session = sessions.get_session(bot.get("owner"), bot_id)
    return {"session": sessions.public_view(session) if session else None}


@router.post("/api/bots/{bot_id}/browser-session/reconnect")
async def reconnect_browser_session(bot_id: str, request: Request):
    """Reconnect to the live session, or start a fresh one (owner-scoped)."""
    user = _require_user(request)
    bot = _owned_bot(user, bot_id)
    sessions = _browser_sessions()
    session = sessions.reconnect(bot.get("owner"), bot_id)
    return {"session": sessions.public_view(session)}


@router.post("/api/bots/{bot_id}/browser-session/end")
async def end_browser_session(bot_id: str, request: Request):
    """Explicitly end the Bot's managed session (owner-scoped)."""
    user = _require_user(request)
    bot = _owned_bot(user, bot_id)
    sessions = _browser_sessions()
    return {"ended": sessions.end_session(bot.get("owner"), bot_id)}


# ── Browser Host binding (explicit, owner-scoped) ──────────────────────
#
# A Browser Bot runs ONLY on a Browser Host the owner has EXPLICITLY bound it
# to — there is no implicit "the owner's only host" fallback anywhere in the
# dispatch path. These endpoints are the owner's control to pick that host:
# the Bot must be owned by the caller (_owned_bot) AND the host must belong to
# the same owner (enforced inside browser_hosts, which refuses a foreign or
# unknown host). Eligibility is therefore same-owner Bots only — a host owned
# by anyone else is never offered, and its id is rejected on bind. Every
# view is a browser_hosts.public_view: no secret, no sealed blob, no CDP URL.

@router.get("/api/bots/{bot_id}/browser-host")
def get_bot_browser_host(bot_id: str, request: Request):
    """The Bot's bound host plus the owner's eligible hosts to choose from."""
    user = _require_user(request)
    _owned_bot(user, bot_id)
    hosts = _browser_hosts()
    bound_id = hosts.binding_for(user, bot_id)
    bound = None
    if bound_id:
        rec = hosts.get_host(bound_id)
        if rec is not None and rec.state != hosts.STATE_REVOKED:
            bound = hosts.public_view(rec)
    return {
        "bot_id": bot_id,
        "bound_host_id": bound_id,
        "host": bound,
        # Owner-scoped: never another owner's hosts. Only non-revoked hosts.
        "hosts": hosts.list_hosts(user),
    }


@router.post("/api/bots/{bot_id}/browser-host")
async def bind_bot_browser_host(bot_id: str, request: Request):
    """Bind an owner's Bot to one of the owner's hosts (explicit).

    Body: ``{"host_id": "..."}``. Fail closed: an unknown, revoked, or
    foreign-owned host is refused with 409 and no binding is written.
    """
    user = _require_user(request)
    _owned_bot(user, bot_id)
    body = await request.json()
    host_id = str(body.get("host_id") or "").strip()
    if not host_id:
        raise HTTPException(status_code=400, detail="host_id is required")
    hosts = _browser_hosts()
    try:
        hosts.bind_bot(user, bot_id, host_id)
    except hosts.HostError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    rec = hosts.get_host(host_id)
    return {
        "bot_id": bot_id,
        "bound_host_id": host_id,
        "host": hosts.public_view(rec) if rec is not None else None,
    }


@router.delete("/api/bots/{bot_id}/browser-host")
def unbind_bot_browser_host(bot_id: str, request: Request):
    """Remove the Bot's host binding (owner-scoped; idempotent)."""
    user = _require_user(request)
    _owned_bot(user, bot_id)
    hosts = _browser_hosts()
    return {"unbound": hosts.unbind_bot(user, bot_id), "bot_id": bot_id}


# ── Delegated work (owner-scoped) ──────────────────────────────────────
# The LIST/sync endpoints are status-only and NEVER mutate delegated work. The
# ONE mutation is the owner-scoped, EXACT-task T2 approve below: it resolves the
# named task's stored approval token host-side (never exposing it), mirroring
# the Chief exact-word "approve" shortcut. An approval still belongs to the
# TARGET task; the coordinator cannot approve its own or another Bot's action.

def _delegation():
    """Lazy import so chat_api stays importable without the Cloud path set."""
    import delegation  # noqa: E402 — resolved via the Cloud path
    return delegation


@router.get("/api/delegations")
def list_delegations(request: Request, conversation_id: Optional[str] = None):
    """Owner-scoped view of delegated work (safe public views only).

    With ``conversation_id`` this is the Delegated Work card's refresh path and
    performs a bounded SYNC: every delegation linked to the conversation is
    reconciled against its linked target task, and each terminal result is
    relayed into the parent coordinator conversation EXACTLY ONCE (idempotent —
    repeated polls never duplicate it). The response carries the reconciled
    ``delegations`` plus any ``relayed`` notices produced by THIS call, so the
    client can append a newly finished result to the open transcript.

    Without ``conversation_id`` it is a plain owner-scoped list. The result is
    status-only: no approve/cancel controls, and no secrets.
    """
    user = _require_user(request)
    delegation = _delegation()
    conv = (conversation_id or "").strip() or None
    if not conv:
        return {"delegations": delegation.list_delegations(user),
                "relayed": []}
    synced = chat_service.sync_delegated_work(user, conv)
    return {"delegations": synced.get("delegations") or [],
            "relayed": synced.get("relayed") or []}


class DelegatedResearchReply(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    conversation_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    task_id: str = Field(min_length=1, max_length=160)
    request_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    text: str = Field(min_length=1, max_length=chat_service.research_completion.MAX_TASK_REPLY)


@router.post("/api/delegations/{delegation_id}/reply")
def reply_to_delegated_task(delegation_id: str, request: Request, body: DelegatedResearchReply):
    user = _require_user(request)
    text = body.text.strip()
    if not text:
        raise HTTPException(400, 'Write a reply for this task.')
    try:
        return chat_service.research_completion.submit_task_reply(
            chat_service, user, body.conversation_id, delegation_id, body.task_id, body.request_id, text)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, 'Task replies are temporarily unavailable. Try again.') from None


@router.post("/api/task/{task_id}/approve")
def approve_delegated_task(task_id: str, request: Request, approval_id: str | None = None):
    """Owner-scoped, EXACT-task T2 approval for delegated work.

    Mirrors the Chief exact-word "approve" shortcut: the STORED approval token
    for the named task is resolved host-side, so it is never sent to -- or
    returned by -- the client or the model. Fail closed:

      * a task the caller does not own (or that does not exist) -> 404;
      * zero or many pending approvals, a non-T2 approval, a missing/empty
        token, or an already-answered approval -> 409.

    A refusal records nothing, so it never poisons ``operator_reply``. Manual
    replies and denials keep using the existing ``/api/task/{id}/respond`` flow
    unchanged. The optional approval id pins the decision to the displayed review.
    """
    user = _require_user(request)
    ok, message = (chat_service.approve_delegated_task(user, task_id, approval_id=approval_id)
                   if approval_id else chat_service.approve_delegated_task(user, task_id))
    if ok:
        return {"approved": True, "task_id": task_id}
    if message == chat_service.DELEGATED_APPROVE_NOT_FOUND:
        raise HTTPException(status_code=404, detail=message)
    raise HTTPException(status_code=409, detail=message)


@router.post("/api/bots/{bot_id}/claim")
async def claim_bot(bot_id: str, request: Request):
    """One-time claim of an OWNERLESS legacy Bot by the Kyrex web operator.

    A legacy Bot (owner empty/missing) is visible to the operator but is not
    manageable, because lifecycle/configuration require ``bot.owner == user``.
    A successful claim records the operator as ``owner`` — which is the ONLY
    change — so the EXISTING owner-scoped Start/Pause/Stop and
    Configure-as-Developer-Bot controls then apply unchanged.

    Fail closed:
      * Only the configured Kyrex web operator may claim (anyone else gets
        403, including anonymous 401).
      * Only an ownerless Bot may be claimed. A Bot owned by anyone else — or
        already owned by the operator — gets 409 and is never overwritten.
      * Claiming does not start the Bot, change its policy/status, or touch
        its Rift. It grants control only.
    """
    user = _require_user(request)
    _require_operator(user)
    try:
        updated = chat_service.bots.claim_bot(bot_id, user)
    except KeyError:
        raise HTTPException(status_code=404, detail="Bot not found")
    except chat_service.bots.BotAlreadyOwned as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"could not claim bot: {exc}")
    return _bot_public(updated, user)


# Upper bound on a create-time system prompt. The registry stores free text;
# this keeps a create from writing an unbounded blob, and matches the
# configure endpoint's system_prompt limit.
_MAX_SYSTEM_PROMPT_CHARS = 8000

# Create-time lifecycle restriction. A NEW Bot may be created stopped (the
# default) or paused — both mean "not eligible for new work". "running" is
# deliberately NOT an accepted initial status: a new Bot starts stopped and
# must be explicitly started through the lifecycle endpoint
# (PATCH /api/bots/{id}), so eligibility for new work is always an explicit,
# auditable owner action rather than a side effect of creation.
_CREATE_INITIAL_STATUSES = frozenset({
    chat_service.bots.STATUS_STOPPED,
    chat_service.bots.STATUS_PAUSED,
})


def _slugify_bot_id(name: str) -> str:
    """Derive a registry-safe Bot slug from a human name, server-side.

    Lowercases, collapses every run of non-[a-z0-9] characters into a single
    hyphen, trims leading/trailing hyphens, and caps the length at the
    registry's slug limit. Returns "" when the name has no usable characters
    (the caller then rejects the create rather than inventing an id).
    """
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower())
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    return slug[:64].strip("-")


def _unique_bot_id(base: str) -> str:
    """Return a registry-free id derived from *base* (collision-safe).

    The base itself when free; otherwise ``<base>-2``, ``<base>-3`` … The
    registry lock inside add_bot is the final authority (a racing create still
    raises), so this only picks the preferred candidate.
    """
    existing = chat_service.bots.load_bots()
    if base not in existing:
        return base
    stem = base[:60].rstrip("-") or "bot"
    n = 2
    while f"{stem}-{n}" in existing:
        n += 1
    return f"{stem}-{n}"


def _default_provider_selection(user: str):
    """The caller's default (provider_profile_id, model), or ``None``.

    Derived ONLY from the caller's own encrypted provider profiles (the store
    behind Provider settings) — never from a global/env provider. Picks the
    lowest-id profile and that profile's first model, deterministically.
    Returns ``None`` when the user has no configured profile, so the caller
    fails the create closed instead of borrowing a global default.
    """
    profiles = provider_profiles.list_profiles(user)
    if not profiles:
        return None
    first = sorted(profiles, key=lambda p: str(p.get("id") or ""))[0]
    models = [str(m).strip() for m in (first.get("models") or []) if str(m).strip()]
    if not models:
        return None
    return str(first.get("id") or ""), models[0]


@router.post("/api/bots")
async def create_bot(request: Request):
    """Create a user-owned Bot in the existing Cloud registry.

    Basic (Grok-style) creation: the caller supplies a NAME and, optionally, a
    role/prompt ("what should this Bot do?"). The stable id is DERIVED
    server-side from the name (collision-safe), the provider profile/model are
    defaulted from the caller's OWN configured profile when omitted, and the
    Rift is a safe server-generated directory — the user is never asked for a
    raw id, provider secret, or path. Advanced callers may still supply an
    explicit id, provider-profile/model, capability policy (named preset or
    explicit policy), browser domain allowlist, initial lifecycle status, and a
    SERVER-REGISTERED workspace id.

    Fail closed, at the API boundary:
      * The caller is authenticated (401 otherwise) and becomes the OWNER;
        ownership is never taken from the request body.
      * The id is a clean slug and must be UNIQUE — a duplicate is 409.
      * ``provider_profile_id`` is owner-scoped: an unknown or another user's
        profile is 400 (never a silent fallback to a global provider), and the
        exact ``model`` must be a valid printable model ID. A Bot created with no
        profile stores NO reference and NO global default — it is unconfigured
        and fails closed at turn time.
      * ``policy``/``preset`` are shape-validated with the SAME engine the
        executor enforces with. A configuration that makes the Bot writable
        (grants ``fs:write``) requires a Rift that is a real git repository —
        the configure endpoint's rule, applied here too.
      * ``browser_allowlist`` is bare hostnames only (no scheme/path/whitespace).
      * A Rift is resolved ONLY from the server-side workspace registry; a raw
        filesystem path is never accepted (any client ``rift``/``path`` key is
        ignored) and the default Rift is a server-generated directory.

    No API key or decrypted secret is ever stored: the registry holds only the
    profile REFERENCE and the exact model. The response is the standard
    non-secret ``_bot_public`` view.
    """
    user = _require_user(request)
    body = await request.json()

    # Identity — a bounded name, plus an OPTIONAL explicit slug id. This is the
    # Grok-style basic flow: the caller names the Bot and (at most) describes
    # it; the id is DERIVED server-side from the name, so a user is never asked
    # for a raw identifier. An explicit id is still supported (advanced /
    # programmatic callers) and validated exactly as before.
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Bot name is required")
    if len(name) > 100:
        raise HTTPException(status_code=400, detail="Bot name is too long")

    provided_id = str(body.get("id") or "").strip().lower()
    if provided_id and not _BOT_ID_RE.fullmatch(provided_id):
        raise HTTPException(
            status_code=400,
            detail="Bot id must use lowercase letters, numbers, hyphens, or underscores",
        )
    derived_id = "" if provided_id else _slugify_bot_id(name)
    if not provided_id and not derived_id:
        raise HTTPException(
            status_code=400,
            detail="Could not derive a Bot id from the name — provide an id",
        )

    # Role / system prompt: the basic form's "What should this Bot do?" is the
    # Bot's role, stored as its system prompt. ``role`` and ``system_prompt``
    # are accepted as aliases so existing clients keep working unchanged.
    system_prompt = ""
    raw_prompt = body.get("system_prompt")
    if raw_prompt is None:
        raw_prompt = body.get("role")
    if raw_prompt is not None:
        system_prompt = str(raw_prompt)
        if len(system_prompt) > _MAX_SYSTEM_PROMPT_CHARS:
            raise HTTPException(
                status_code=400,
                detail=f"system_prompt is too long (max {_MAX_SYSTEM_PROMPT_CHARS} characters)",
            )

    # Provider/model selection. An exact ``model`` is optional: when omitted
    # (the basic flow) it is DEFAULTED from the caller's own configured provider
    # profile — never from a global KYREX_* default. A caller with no configured
    # profile and no explicit model fails closed with a clear message rather
    # than storing a Bot that can never serve a turn.
    model = str(body.get("model") or "").strip()
    if len(model) > 200:
        raise HTTPException(status_code=400, detail="Bot model is too long")

    provider_profile_id = ""
    if "provider_profile_id" in body and body.get("provider_profile_id") is not None:
        from bots import validate_provider_profile_id
        try:
            provider_profile_id = validate_provider_profile_id(
                body.get("provider_profile_id"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    if not model:
        if provider_profile_id:
            profile = provider_profiles.get_profile(user, provider_profile_id)
            if profile is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"provider profile {provider_profile_id!r} is not "
                           "configured for this user",
                )
            models = [str(m).strip() for m in (profile.get("models") or [])
                      if str(m).strip()]
            if not models:
                raise HTTPException(
                    status_code=400,
                    detail=f"provider profile {provider_profile_id!r} has no models",
                )
            model = models[0]
        else:
            default_selection = _default_provider_selection(user)
            if default_selection is None:
                raise HTTPException(
                    status_code=400,
                    detail="A Bot needs a model — configure a provider profile "
                           "(Provider settings) or pass an explicit model",
                )
            provider_profile_id, model = default_selection

    # Owner-scoped validation of the final (profile, model) pair. When a profile
    # is referenced the model MUST belong to it; when no profile is referenced
    # an explicit model is stored as an unconfigured Bot (fails closed at turn
    # time) — never a silent fallback to globals.
    if provider_profile_id:
        provider_profile_id, model = _validate_provider_selection(
            user, provider_profile_id, model)

    # Capability/policy selection: a named preset XOR an explicit policy, both
    # validated with the existing policy engine's exact value space.
    preset = str(body.get("preset") or "").strip().lower()
    has_policy = "policy" in body and body.get("policy") is not None
    if preset and has_policy:
        raise HTTPException(
            status_code=400,
            detail="provide either a preset or an explicit policy, not both")
    policy: dict = {}
    if preset:
        if preset == 'vision':
            policy = kyrex_serve.vision_preset_policy()
            import vision
            system_prompt = vision.PROMPT
            try:
                vision.provider_config(user, {'provider_profile_id': provider_profile_id, 'model': model})
            except (ValueError, bot_provider.BotProviderError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
        elif preset == "workout":
            policy = kyrex_serve.workout_preset_policy()
            if not system_prompt:
                from fitness_connections import WORKOUT_PROMPT
                system_prompt = WORKOUT_PROMPT
        elif preset == dev_bot.DEVELOPER_PRESET_ID:
            policy = dev_bot.developer_preset_policy()
        elif preset == dev_bot.GLOFOX_READER_PRESET_ID:
            policy = dev_bot.glofox_reader_preset_policy()
        elif preset == dev_bot.CALENDAR_READER_PRESET_ID:
            policy = dev_bot.calendar_reader_preset_policy()
        elif preset == dev_bot.CALENDAR_WRITER_PRESET_ID:
            policy = dev_bot.calendar_writer_preset_policy()
        elif preset == dev_bot.CALENDAR_EDITOR_PRESET_ID:
            policy = dev_bot.calendar_editor_preset_policy()
        elif preset == dev_bot.LEVEL6_WEEKLY_PRESET_ID:
            policy = dev_bot.level6_weekly_preset_policy()
        elif preset == dev_bot.LEVEL6_CALENDAR_PRESET_ID:
            policy = dev_bot.level6_calendar_preset_policy()
        elif preset == dev_bot.CALENDAR_PRESET_ID:
            policy = dev_bot.calendar_preset_policy()
        else:
            raise HTTPException(
                status_code=400, detail=f"unknown preset '{preset}'")
    elif has_policy:
        try:
            dev_bot.validate_bot_policy(body.get("policy"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        policy = dict(body.get("policy"))

    # Optional browser domain allowlist (bare hostnames; the Browser Operator
    # enforces it server-side on every navigation).
    try:
        browser_allowlist = chat_service.bots.validate_browser_allowlist(
            body.get("browser_allowlist"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # A Level 6 Calendar Bot has NO browser capability: it must not carry a
    # browser domain allowlist either (a new Bot can have no Browser Host
    # binding yet). Fail closed before any record is written.
    if preset == kyrex_serve.LEVEL6_CALENDAR_PRESET_ID \
            and _nonempty_allowlist(browser_allowlist):
        raise HTTPException(
            status_code=400,
            detail="a Level 6 Calendar Bot must have no browser domain "
                   "allowlist — it has no browser capability")

    # A Glofox Reader has NO browser capability: it must not carry a browser
    # domain allowlist (a new Bot can have no Browser Host binding yet). Without
    # this, a later host binding could promote it onto the higher-priority
    # browser route. Fail closed before any record is written.
    if preset == kyrex_serve.GLOFOX_READER_PRESET_ID \
            and _nonempty_allowlist(browser_allowlist):
        raise HTTPException(
            status_code=409,
            detail="a Glofox Reader must have no browser domain allowlist — "
                   "it has no browser capability",
        )

    # A Calendar Reader likewise has NO browser capability: it must not carry a
    # browser domain allowlist (a later host binding could otherwise promote it
    # onto the higher-priority browser route). Fail closed before any write.
    if preset == kyrex_serve.CALENDAR_READER_PRESET_ID \
            and _nonempty_allowlist(browser_allowlist):
        raise HTTPException(
            status_code=409,
            detail="a Calendar Reader must have no browser domain allowlist — "
                   "it has no browser capability",
        )

    # The unified Calendar Bot likewise has NO browser capability: it must not
    # carry a browser domain allowlist (a later host binding could otherwise
    # promote it onto the higher-priority browser route). Fail closed before
    # any write.
    if preset == kyrex_serve.CALENDAR_PRESET_ID \
            and _nonempty_allowlist(browser_allowlist):
        raise HTTPException(
            status_code=409,
            detail="a Calendar Bot must have no browser domain allowlist — "
                   "it has no browser capability",
        )

    # A Level 6 Weekly Bot FIXES its browser domain allowlist: the pinned Level
    # 6 Facebook host. The preset stores EXACTLY this list — a caller never
    # supplies it (nor can it widen it), and the capture reuses the owner's
    # persistent ``browser-bot`` Browser Host binding through the existing
    # dispatch. The list is forced to the preset's own value here, after the
    # generic allowlist validation above, so it can never be injected.
    if preset == kyrex_serve.LEVEL6_WEEKLY_PRESET_ID:
        browser_allowlist = kyrex_serve.level6_weekly_preset_allowlist()

    # Initial lifecycle status. Defaults to stopped; only a non-running status
    # may be chosen at create (see _CREATE_INITIAL_STATUSES).
    status = chat_service.bots.STATUS_STOPPED
    if body.get("status") is not None:
        status = str(body.get("status")).strip().lower()
        if status not in _CREATE_INITIAL_STATUSES:
            raise HTTPException(
                status_code=400,
                detail="initial status must be 'stopped' or 'paused' — a new "
                       "Bot starts stopped and must be started explicitly",
            )

    # Workspace selection (advanced). The client may name a SERVER-REGISTERED
    # workspace id (the same server-controlled registry the workspace surface
    # uses); the real path is resolved server-side and never trusted from the
    # body. Any raw "rift"/"path" a client sends is ignored. With no workspace
    # id — the default — the Rift is a server-generated directory under the
    # Cloud data root; the user is never asked for a path.
    workspace_id = body.get("workspace_id")
    if workspace_id is not None and not isinstance(workspace_id, str):
        raise HTTPException(status_code=400, detail="workspace_id must be a string")
    workspace_id = (workspace_id or "").strip()
    resolved_ws = None
    if workspace_id:
        resolved_ws = chat_service.resolve_workspace(workspace_id)
        if resolved_ws is None:
            raise HTTPException(
                status_code=400,
                detail=f"unknown or unavailable workspace '{workspace_id}'")

    # Registration. A caller-provided id is used verbatim (a duplicate is 409 —
    # add_bot never overwrites). A DERIVED id picks a collision-free variant;
    # the loop re-picks if a racing create won the slug first, so a
    # server-generated id never fails on a collision.
    attempts = 8 if not provided_id else 1
    last_dup = None
    for _attempt in range(attempts):
        bot_id = _unique_bot_id(derived_id) if not provided_id else provided_id

        manage_rift = False
        if workspace_id:
            rift = resolved_ws
        else:
            rift = chat_service.bots.DATA_DIR / "rifts" / bot_id
            manage_rift = True

        # A configuration that makes the Bot writable requires a Rift that is a
        # real git repository — exactly the configure endpoint's fail-closed
        # rule. A fresh server-generated Rift is an empty directory and is
        # therefore rejected, so a writable Bot must be created against a repo
        # workspace.
        if dev_bot.is_writable_bot_policy(policy):
            try:
                dev_bot.validate_developer_rift({"id": bot_id, "rift": str(rift)})
            except dev_bot.DevBotError as exc:
                raise HTTPException(status_code=409, detail=str(exc))

        # Create the safe Rift directory (server-managed case only) before
        # registration so the stored Rift always resolves.
        if manage_rift:
            try:
                rift.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise HTTPException(
                    status_code=500, detail=f"could not create bot rift: {exc}")

        try:
            bot = chat_service.bots.add_bot(
                bot_id, name, model, str(rift),
                policy=policy, status=status, owner=user,
                system_prompt=system_prompt,
                browser_allowlist=browser_allowlist,
                provider_profile_id=provider_profile_id,
            )
        except ValueError as exc:
            # add_bot refuses to overwrite. A derived id may retry a fresh
            # candidate; an explicit id is a hard 409.
            if not provided_id and "already exists" in str(exc):
                last_dup = exc
                continue
            raise HTTPException(status_code=409, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"could not create bot: {exc}")
        return _bot_public(bot, user)
    raise HTTPException(
        status_code=409,
        detail=str(last_dup) if last_dup else "could not allocate a unique Bot id",
    )


@router.patch("/api/bots/{bot_id}")
async def update_bot(bot_id: str, request: Request):
    """Update a user-owned Bot's display name, lifecycle or LLM configuration.

    Accepts ``status`` (running/paused/stopped), and optionally the per-Bot
    LLM configuration: ``provider_profile_id`` (owner-scoped reference) and
    ``model``. A provided profile/model pair is validated exactly as on
    create; the owner supplied model ID is passed through to that provider.
    """
    user = _require_user(request)
    bot = _owned_bot(user, bot_id)
    body = await request.json()

    fields: dict = {}
    if "name" in body:
        name = body["name"]
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80 or any(ord(c) < 32 for c in name):
            raise HTTPException(status_code=400, detail="name must be 1–80 characters without control characters")
        fields["name"] = name.strip()
    if "model" in body and body.get("model") is not None:
        model = str(body.get("model")).strip()
        if not model:
            raise HTTPException(status_code=400, detail="model must be non-empty")
        if len(model) > 200:
            raise HTTPException(status_code=400, detail="model is too long")
        fields["model"] = model
    if "provider_profile_id" in body:
        eff_model = fields.get("model", bot.get("model"))
        pid, _ = _validate_provider_selection(
            user, body.get("provider_profile_id"), eff_model)
        fields["provider_profile_id"] = pid
    # Owner-editable browser domain allowlist. Bare hostnames only (the Browser
    # Operator re-validates and enforces it server-side); an empty list is the
    # fail-closed "deny every navigation" default.
    if "browser_allowlist" in body:
        try:
            fields["browser_allowlist"] = (
                chat_service.bots.validate_browser_allowlist(
                    body.get("browser_allowlist")))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    status = str(body.get("status") or "").strip().lower()
    if status and status not in {"running", "stopped", "paused"}:
        raise HTTPException(
            status_code=400, detail="status must be running, stopped, or paused")
    if not status and not fields:
        raise HTTPException(
            status_code=400,
            detail="name, status, model, provider_profile_id, or browser_allowlist "
                   "is required")

    try:
        if fields:
            bot = chat_service.bots.update_bot(bot_id, **fields)
        if status:
            bot = chat_service.bots.set_status(bot_id, status)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"could not update bot: {exc}")
    return _bot_public(bot, user)


# ── Bot configuration (explicit, owner-scoped) ─────────────────────
# A connection check exercises the draft selection, without saving it or
# starting an engine/task. All credentials stay in the owner's profile store.
@router.post('/api/bots/{bot_id}/llm/check')
async def check_bot_model(bot_id: str, request: Request):
    import bot_model_check
    import chat_onboarding
    import onboarding_api
    user = onboarding_api.owner(request)
    bot = _owned_bot(user, bot_id)
    body = await onboarding_api.body(request)
    if set(body) - {'provider_profile_id', 'model'}:
        raise HTTPException(400, 'Choose a saved provider profile and model.')
    if not isinstance(body.get('model'), str) or not isinstance(body.get('provider_profile_id'), str):
        raise HTTPException(400, 'Choose a saved provider profile and model.')
    pid, model = _validate_provider_selection(user, body['provider_profile_id'], body['model'])
    try:
        result = await bot_model_check.check(user, bot, {'provider_profile_id': pid, 'model': model})
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    except (chat_onboarding.SetupError, bot_provider.BotProviderError) as exc:
        raise HTTPException(400, str(exc)) from None


# The ONLY convenience grant is the named Developer preset. Everything else
# is explicit owner input, validated against the existing registry/policy
# model. No unsafe defaults: a Bot is writable only when its policy
# explicitly grants fs:write, and only when its Rift is a real repo.

def _preset_view() -> list[dict]:
    """Named configuration presets with their effective, host-derived
    permissions. Permission values come from the SAME policy engine the
    executor enforces with — the UI shows exactly what the host will act on.
    """
    return [{
        'id': 'vision', 'label': 'Vision Bot',
        'policy': kyrex_serve.vision_preset_policy(),
        'permissions': dev_bot.effective_permissions(kyrex_serve.VISION_PRESET),
    }, {
        "id": "workout", "label": "Workout Bot",
        "policy": kyrex_serve.workout_preset_policy(),
        "permissions": dev_bot.effective_permissions(kyrex_serve.WORKOUT_PRESET),
    }, {
        "id": dev_bot.DEVELOPER_PRESET_ID,
        "label": dev_bot.DEVELOPER_PRESET_LABEL,
        "policy": dev_bot.developer_preset_policy(),
        "permissions": dev_bot.effective_permissions(dev_bot.DEVELOPER_PRESET),
    }, {
        # Coordinator ("The Overwatcher"): may delegate work to the owner's
        # other Bots. Grants NO write/delete/push/shell — a coordinator only
        # observes and delegates; the delegated target stays authoritative.
        "id": kyrex_serve.COORDINATOR_PRESET_ID,
        "label": kyrex_serve.COORDINATOR_PRESET_LABEL,
        "policy": kyrex_serve.coordinator_preset_policy(),
        "permissions": dev_bot.effective_permissions(
            kyrex_serve.COORDINATOR_PRESET),
    }, {
        # Browser ("Browser Bot"): read-only browsing — navigation and page
        # reading at their safe tier 0. Grants NO click/type/submit/upload/
        # download/screenshot/delete, NO file write/delete, NO repo PR/push,
        # NO mail send, NO calendar create, and NO coordination authority.
        # Enabling it additionally requires a non-empty allowlist and an
        # explicit Browser Host binding (enforced in the configure endpoint).
        "id": kyrex_serve.BROWSER_PRESET_ID,
        "label": kyrex_serve.BROWSER_PRESET_LABEL,
        "policy": kyrex_serve.browser_preset_policy(),
        "permissions": dev_bot.effective_permissions(kyrex_serve.BROWSER_PRESET),
    }, {
        # Glofox Reader: the least-privilege Level 6 schedule read — EXACTLY the
        # pinned ``glofox:read`` grant and nothing else. Grants NO browser
        # (no navigate/read/click/type/submit/upload/download/screenshot), NO
        # file write/delete, NO repo PR/push, NO mail send, NO calendar create,
        # and NO coordination authority. It has no browser surface: enabling it
        # refuses a non-empty allowlist or a Browser Host binding.
        "id": kyrex_serve.GLOFOX_READER_PRESET_ID,
        "label": kyrex_serve.GLOFOX_READER_PRESET_LABEL,
        "policy": kyrex_serve.glofox_reader_preset_policy(),
        "permissions": dev_bot.effective_permissions(
            kyrex_serve.GLOFOX_READER_PRESET),
    }, {
        # Calendar Reader: the least-privilege Google Calendar read -- EXACTLY
        # the host ``cal:list`` grant and nothing else. Grants NO browser (no
        # navigate/read/click/type/submit/upload/download/screenshot), NO file
        # write/delete, NO repo PR/push, NO mail send, NO ``cal:create``, and
        # NO coordination authority. It has no browser surface: enabling it
        # refuses a non-empty allowlist or a Browser Host binding. It is its
        # own preset; no existing preset is widened.
        "id": kyrex_serve.CALENDAR_READER_PRESET_ID,
        "label": kyrex_serve.CALENDAR_READER_PRESET_LABEL,
        "policy": kyrex_serve.calendar_reader_preset_policy(),
        "permissions": dev_bot.effective_permissions(
            kyrex_serve.CALENDAR_READER_PRESET),
    }, {
        # Level 6 Weekly: the dedicated fail-closed grant for the ONE pinned
        # ``level6: weekly`` command — EXACTLY the four read-only operations it
        # performs (the browser capture's navigate/read/screenshot and the
        # pinned glofox:read) and NOTHING else. It is its own preset: the
        # Browser preset (navigate/read/glofox:read) and the Glofox Reader
        # preset (glofox:read only) are unchanged and are NOT widened. Its
        # browser allowlist is FIXED to the pinned Facebook host (facebook.com),
        # and the capture reuses the owner's persistent ``browser-bot`` Browser
        # Host binding through the existing dispatch.
        "id": kyrex_serve.LEVEL6_WEEKLY_PRESET_ID,
        "label": kyrex_serve.LEVEL6_WEEKLY_PRESET_LABEL,
        "policy": kyrex_serve.level6_weekly_preset_policy(),
        # The preset's FIXED browser domain allowlist (bare hostnames). Exposed
        # read-only so the UI can show exactly what the server will store; a
        # caller never supplies it.
        "browser_allowlist": kyrex_serve.level6_weekly_preset_allowlist(),
        "permissions": dev_bot.effective_permissions(
            kyrex_serve.LEVEL6_WEEKLY_PRESET),
    }, {
        # Level 6 Calendar: the dedicated fail-closed grant for the ONE
        # pinned ``level6: calendar`` command — EXACTLY the two read-only
        # operations it performs (the owner's calendar read ``cal:list`` and
        # the pinned ``glofox:read``) and NOTHING else. It is its own preset:
        # the Calendar Reader preset (``cal:list`` only) and the Glofox
        # Reader preset (``glofox:read`` only) are unchanged and are NOT
        # widened. It has NO browser surface — no browser domain allowlist
        # and no Browser Host binding — and it never touches the Facebook
        # capture path.
        "id": kyrex_serve.LEVEL6_CALENDAR_PRESET_ID,
        "label": kyrex_serve.LEVEL6_CALENDAR_PRESET_LABEL,
        "policy": kyrex_serve.level6_calendar_preset_policy(),
        "permissions": dev_bot.effective_permissions(
            kyrex_serve.LEVEL6_CALENDAR_PRESET),

    }, {
        # Calendar Writer: the distinct WRITE capability (create an event),
        # SEPARATE from the read-only Calendar Reader. Grants EXACTLY
        # ``cal:create`` at tier 0 and nothing else; every create still
        # requires the owner's explicit approval of the exact payload.
        "id": kyrex_serve.CALENDAR_WRITER_PRESET_ID,
        "label": kyrex_serve.CALENDAR_WRITER_PRESET_LABEL,
        "policy": kyrex_serve.calendar_writer_preset_policy(),
        "permissions": dev_bot.effective_permissions(
            kyrex_serve.CALENDAR_WRITER_PRESET),
        "write_capability": True,
    }, {
        # Calendar ("Calendar Bot"): the user-facing unified Calendar role.
        # ONE preset granting EXACTLY cal:list (reads) + cal:create (creates;
        # every create still requires the owner's explicit approval of the
        # exact payload) + glofox:read (the pinned Level 6 schedule). It is
        # its own preset: the Calendar Reader, Calendar Writer, Glofox
        # Reader, Level 6 Weekly, and Level 6 Calendar presets above are
        # unchanged and are NOT widened. It has no browser surface.
        "id": kyrex_serve.CALENDAR_PRESET_ID,
        "label": kyrex_serve.CALENDAR_PRESET_LABEL,
        "policy": kyrex_serve.calendar_preset_policy(),
        "permissions": dev_bot.effective_permissions(
            kyrex_serve.CALENDAR_PRESET),
        "write_capability": True,
    }, {
        # Calendar Editor: the DISTINCT destructive capability (delete an
        # event). Grants EXACTLY ``cal:delete`` at its host tier 2 and NOTHING
        # else -- never the Reader's ``cal:list`` and never the Writer's
        # ``cal:create``. Enabling it additionally requires the owner's Google
        # CONNECTION to carry the calendar event-write scope; every delete shows
        # the exact event and waits for the owner's explicit T2 approval.
        "id": kyrex_serve.CALENDAR_EDITOR_PRESET_ID,
        "label": kyrex_serve.CALENDAR_EDITOR_PRESET_LABEL,
        "policy": kyrex_serve.calendar_editor_preset_policy(),
        "permissions": dev_bot.effective_permissions(
            kyrex_serve.CALENDAR_EDITOR_PRESET),
        "write_capability": True,
        "destructive_capability": True,
    }]


@router.get("/api/bots/presets")
def list_bot_presets(request: Request):
    """Named Bot configuration presets: calendar, developer, coordinator,
    browser, glofox-reader, calendar-reader, calendar-writer, level6-weekly,
    and level6-calendar.

    Each preset carries its policy plus the effective, host-derived permissions
    the executor will act on, so the UI confirmation shows exactly what the
    host will enforce. Also carries the PRIMARY user-facing capability
    options (the one Change capability control) with their deterministic
    server-side names/descriptions.
    """
    _require_user(request)
    return {"presets": _preset_view(),
            "capabilities": bot_roles.capability_options()}


@router.post("/api/bots/{bot_id}/configure")
async def configure_bot(bot_id: str, request: Request):
    """Explicitly configure a user-owned Bot (owner-scoped).

    Body (all optional, at least one required):

      * ``preset``        — a named preset id (``"developer"``,
        ``"coordinator"``, ``"browser"``, ``"glofox-reader"``, or
        ``"level6-weekly"``).
      * ``policy``        — an explicit policy dict (validated shape).
      * ``system_prompt`` — the Bot's system prompt (registry-supported).
      * ``model``         — the Bot's ``provider:model`` string.

    Fail closed:
      * ``preset`` and ``policy`` are mutually exclusive — an explicit policy
        is never silently overwritten by (or merged with) a preset.
      * The ``browser`` preset is enabled only when the Bot has a non-empty
        browser domain allowlist AND an explicit Browser Host binding; without
        both it is refused (409) and nothing is written.
      * The ``glofox-reader`` preset grants ONLY the exact ``glofox:read`` read
        and is refused (409) when the Bot has a non-empty browser domain
        allowlist OR a Browser Host binding — a Glofox Reader has no browser
        surface and can never qualify for the browser route.
      * The ``level6-weekly`` preset grants EXACTLY the four tier-0 operations
        the pinned ``level6: weekly`` command performs (browser:navigate +
        browser:read + browser:screenshot + glofox:read) and stores EXACTLY the
        fixed ``facebook.com`` browser domain allowlist. It never widens the
        Browser or Glofox Reader presets, and the capture reuses the owner's
        persistent ``browser-bot`` Browser Host binding.
      * The ``level6-calendar`` preset grants EXACTLY the two tier-0
        operations the pinned ``level6: calendar`` command performs (the
        owner's calendar read ``cal:list`` + the pinned ``glofox:read``) and
        is refused (409) when the Bot has a non-empty browser domain
        allowlist OR a Browser Host binding — a Level 6 Calendar Bot has no
        browser surface (it never touches the Facebook capture path). It is
        its own preset: the Calendar Reader and Glofox Reader presets are
        unchanged and are NOT widened.
      * A configuration that makes the Bot writable (fs:write granted) is
        only accepted when the Bot's Rift is a real git repository — an
        empty or arbitrary directory is rejected with a clear error.
      * Non-owners (including operator-created Bots) get 403.

    Write-class operations still require the EXISTING approval flow at
    execution time; this endpoint grants capability, never approval.
    """
    user = _require_user(request)
    bot = _owned_bot(user, bot_id)
    body = await request.json()

    preset = str(body.get("preset") or "").strip().lower()
    has_policy = "policy" in body and body.get("policy") is not None
    if preset and has_policy:
        raise HTTPException(
            status_code=400,
            detail="provide either a preset or an explicit policy, not both")

    fields: dict = {}
    if preset:
        if preset == 'vision':
            import vision
            try:
                vision.provider_config(user, bot)
            except (ValueError, bot_provider.BotProviderError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            fields['policy'] = kyrex_serve.vision_preset_policy()
            fields['system_prompt'] = vision.PROMPT
        elif preset == "workout":
            fields["policy"] = kyrex_serve.workout_preset_policy()
            from fitness_connections import WORKOUT_PROMPT
            fields["system_prompt"] = WORKOUT_PROMPT
        elif preset == dev_bot.DEVELOPER_PRESET_ID:
            fields["policy"] = dev_bot.developer_preset_policy()
        elif preset == kyrex_serve.COORDINATOR_PRESET_ID:
            fields["policy"] = kyrex_serve.coordinator_preset_policy()
        elif preset == kyrex_serve.BROWSER_PRESET_ID:
            fields["policy"] = kyrex_serve.browser_preset_policy()
        elif preset == kyrex_serve.GLOFOX_READER_PRESET_ID:
            fields["policy"] = kyrex_serve.glofox_reader_preset_policy()
        elif preset == kyrex_serve.CALENDAR_READER_PRESET_ID:
            fields["policy"] = kyrex_serve.calendar_reader_preset_policy()
        elif preset == kyrex_serve.CALENDAR_WRITER_PRESET_ID:
            fields["policy"] = kyrex_serve.calendar_writer_preset_policy()
        elif preset == kyrex_serve.CALENDAR_EDITOR_PRESET_ID:
            fields["policy"] = kyrex_serve.calendar_editor_preset_policy()
        elif preset == kyrex_serve.LEVEL6_WEEKLY_PRESET_ID:
            fields["policy"] = kyrex_serve.level6_weekly_preset_policy()
        elif preset == kyrex_serve.LEVEL6_CALENDAR_PRESET_ID:
            fields["policy"] = kyrex_serve.level6_calendar_preset_policy()
        else:
            raise HTTPException(
                status_code=400, detail=f"unknown preset '{preset}'")
    elif has_policy:
        policy = body.get("policy")
        try:
            dev_bot.validate_bot_policy(policy)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        fields["policy"] = dict(policy)

    if "system_prompt" in body and body.get("system_prompt") is not None:
        prompt = str(body.get("system_prompt"))
        if len(prompt) > 8000:
            raise HTTPException(status_code=400, detail="system_prompt is too long")
        fields["system_prompt"] = prompt

    if "model" in body and body.get("model") is not None:
        model = str(body.get("model")).strip()
        if not model:
            raise HTTPException(status_code=400, detail="model must be non-empty")
        if len(model) > 200:
            raise HTTPException(status_code=400, detail="model is too long")
        fields["model"] = model

    # Per-Bot LLM configuration: an owner-scoped provider-profile reference.
    # Validated together with the effective model (the one just supplied, or
    # the Bot's current model) so a profile whose model list does not contain
    # it is rejected — never silently accepted.
    if "provider_profile_id" in body:
        eff_model = fields.get("model", bot.get("model"))
        pid, _ = _validate_provider_selection(
            user, body.get("provider_profile_id"), eff_model)
        fields["provider_profile_id"] = pid

    # Owner-editable browser domain allowlist — the SAME registry field the
    # create endpoint and the PATCH endpoint accept, validated identically
    # (bare hostnames only; empty = deny every navigation).
    if "browser_allowlist" in body:
        try:
            fields["browser_allowlist"] = (
                chat_service.bots.validate_browser_allowlist(
                    body.get("browser_allowlist")))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # A Level 6 Weekly Bot stores EXACTLY the preset's fixed browser domain
    # allowlist — the pinned Level 6 Facebook host (facebook.com) — and nothing
    # else. The preset forces the value HERE (after the generic allowlist
    # handling above) so a caller-supplied list can neither widen nor replace
    # it. The capture itself reuses the owner's persistent ``browser-bot``
    # Browser Host binding through the existing dispatch; no per-Bot binding is
    # created or required by this preset.
    if preset == kyrex_serve.LEVEL6_WEEKLY_PRESET_ID:
        fields["browser_allowlist"] = kyrex_serve.level6_weekly_preset_allowlist()

    if not fields:
        raise HTTPException(status_code=400, detail="no configuration fields supplied")

    # A Glofox Reader has NO browser surface. It must have no browser domain
    # allowlist and no Browser Host binding — either one would let it qualify
    # for the higher-priority browser route. Both are re-checked against the
    # EFFECTIVE values (a new allowlist in this request, or the Bot's stored
    # one) and the preset fails closed without a clean browser surface.
    if preset == kyrex_serve.GLOFOX_READER_PRESET_ID:
        eff_allowlist = fields.get(
            "browser_allowlist", bot.get("browser_allowlist"))
        if _nonempty_allowlist(eff_allowlist):
            raise HTTPException(
                status_code=409,
                detail="a Glofox Reader must have no browser domain allowlist "
                       "— it has no browser capability")
        if _bound_browser_host(str(bot.get("owner") or ""), bot_id):
            raise HTTPException(
                status_code=409,
                detail="a Glofox Reader must have no Browser Host binding — "
                       "it has no browser capability")

    # A Level 6 Calendar Bot has NO browser surface either: no browser domain
    # allowlist and no Browser Host binding, re-checked against the EFFECTIVE
    # values, so it can never qualify for the higher-priority browser route.
    # It reads the owner's calendar and the pinned Glofox schedule only —
    # never the Facebook capture path.
    if preset == kyrex_serve.LEVEL6_CALENDAR_PRESET_ID:
        eff_allowlist = fields.get(
            "browser_allowlist", bot.get("browser_allowlist"))
        if _nonempty_allowlist(eff_allowlist):
            raise HTTPException(
                status_code=409,
                detail="a Level 6 Calendar Bot must have no browser domain "
                       "allowlist — it has no browser capability")
        if _bound_browser_host(str(bot.get("owner") or ""), bot_id):
            raise HTTPException(
                status_code=409,
                detail="a Level 6 Calendar Bot must have no Browser Host "
                       "binding — it has no browser capability")

    # A Calendar Reader has NO browser surface either: no browser domain
    # allowlist and no Browser Host binding, re-checked against the EFFECTIVE
    # values, so it can never qualify for the higher-priority browser route.
    if preset == kyrex_serve.CALENDAR_READER_PRESET_ID:
        eff_allowlist = fields.get(
            "browser_allowlist", bot.get("browser_allowlist"))
        if _nonempty_allowlist(eff_allowlist):
            raise HTTPException(
                status_code=409,
                detail="a Calendar Reader must have no browser domain "
                       "allowlist — it has no browser capability")
        if _bound_browser_host(str(bot.get("owner") or ""), bot_id):
            raise HTTPException(
                status_code=409,
                detail="a Calendar Reader must have no Browser Host binding "
                       "— it has no browser capability")

    # The named Browser preset is read-only, but it is only ENABLED when the
    # Bot actually has somewhere to go and something that runs it: a non-empty
    # browser domain allowlist AND an explicit Browser Host binding. Both are
    # re-checked server-side against the EFFECTIVE values (a new allowlist in
    # this request, or the Bot's stored one) and the preset fails closed
    # without them — never a Bot that "looks" like a Browser Bot but cannot run.
    if preset == kyrex_serve.BROWSER_PRESET_ID:
        eff_allowlist = fields.get(
            "browser_allowlist", bot.get("browser_allowlist"))
        if not _nonempty_allowlist(eff_allowlist):
            raise HTTPException(
                status_code=409,
                detail="a Browser Bot needs a non-empty browser domain "
                       "allowlist — add one (bare hostnames) before enabling "
                       "the browser preset")
        if not _bound_browser_host(str(bot.get("owner") or ""), bot_id):
            raise HTTPException(
                status_code=409,
                detail="a Browser Bot needs an explicit Browser Host binding — "
                       "bind a host before enabling the browser preset")

    # A configuration that makes the Bot writable requires a real repo Rift.
    target_policy = fields.get("policy", bot.get("policy"))
    if dev_bot.is_writable_bot_policy(target_policy):
        try:
            dev_bot.validate_developer_rift(bot)
        except dev_bot.DevBotError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    try:
        updated = chat_service.bots.update_bot(bot_id, **fields)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"could not configure bot: {exc}")

    out = _bot_public(updated, user)
    out["policy"] = updated.get("policy") or {}
    out["writable"] = dev_bot.is_writable_bot_policy(updated.get("policy"))
    out["permissions"] = dev_bot.effective_permissions(updated.get("policy"))
    return out


# ── Change capability (the ONE user-facing control) ─────────────────
# Replaces the wall of "Configure as …" actions: the owner picks ONE primary
# capability (chief-of-staff / calendar / calendar-editor / developer / browser)
# and the server
# derives the policy, the bot NAME, and the DESCRIPTION deterministically
# from the server-side capability table (bot_roles) — nothing free-text, so
# The Overwatcher reports can only ever reflect the server's own role model.
#
# The same fail-closed gates the configure endpoint enforces apply here:
#   * browser — needs a non-empty allowlist AND an explicit Browser Host
#     binding (409 otherwise, nothing written);
#   * calendar — has NO browser surface (a non-empty allowlist or a Browser
#     Host binding is a 409, nothing written);
#   * developer — requires a Rift that is a real git repository;
#   * chief-of-staff — grants delegation only; no browser/write surface.

def _capability_policy(capability: str) -> dict:
    """Map a primary capability id to its exact server policy. Raises 400."""
    if capability == "chief-of-staff":
        return kyrex_serve.coordinator_preset_policy()
    if capability == "workout":
        return kyrex_serve.workout_preset_policy()
    if capability == 'vision':
        return kyrex_serve.vision_preset_policy()
    if capability == "calendar":
        return dev_bot.calendar_preset_policy()
    if capability == "calendar-editor":
        return dev_bot.calendar_editor_preset_policy()
    if capability == "developer":
        return dev_bot.developer_preset_policy()
    if capability == "browser":
        return kyrex_serve.browser_preset_policy()
    raise HTTPException(
        status_code=400,
        detail=f"unknown capability {capability!r}; choose from "
               "chief-of-staff, calendar, calendar-editor, developer, browser, workout, vision")


@router.post("/api/bots/{bot_id}/capability")
async def change_bot_capability(bot_id: str, request: Request):
    """Owner-scoped Change capability control (one control, one role).

    Body: ``{"capability": "chief-of-staff" | "calendar" | "calendar-editor" |
    "developer" | "browser"}``. The bot's policy is replaced by the server-side capability
    preset and its NAME is set to the deterministic role label — the bot's
    user-facing identity then always matches what the server will enforce.
    Advanced callers keep the configure endpoint (explicit policy / named
    legacy presets) unchanged.
    """
    user = _require_user(request)
    bot = _owned_bot(user, bot_id)
    body = await request.json()
    capability = str(body.get("capability") or "").strip().lower()
    if not capability:
        raise HTTPException(status_code=400, detail="capability is required")
    policy = _capability_policy(capability)

    # Same fail-closed browser/calendar surface gates as configure/create.
    if capability == "browser":
        eff_allowlist = bot.get("browser_allowlist")
        if not _nonempty_allowlist(eff_allowlist):
            raise HTTPException(
                status_code=409,
                detail="a Browser Bot needs a non-empty browser domain "
                       "allowlist — add one before enabling the browser "
                       "capability")
        if not _bound_browser_host(str(bot.get("owner") or ""), bot_id):
            raise HTTPException(
                status_code=409,
                detail="a Browser Bot needs an explicit Browser Host binding — "
                       "bind a host before enabling the browser capability")
    elif capability in ("calendar", "calendar-editor"):
        eff_allowlist = bot.get("browser_allowlist")
        if _nonempty_allowlist(eff_allowlist):
            raise HTTPException(
                status_code=409,
                detail="a Calendar Bot must have no browser domain allowlist "
                       "— it has no browser capability")
        if _bound_browser_host(str(bot.get("owner") or ""), bot_id):
            raise HTTPException(
                status_code=409,
                detail="a Calendar Bot must have no Browser Host binding — it "
                       "has no browser capability")
    elif capability == "developer":
        try:
            dev_bot.validate_developer_rift(bot)
        except dev_bot.DevBotError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    entry = bot_roles.ROLES.get(capability) or {}
    fields: dict = {"policy": policy}
    if capability == 'vision':
        import vision
        try:
            vision.provider_config(user, bot)
        except (ValueError, bot_provider.BotProviderError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        fields['system_prompt'] = vision.PROMPT
    if capability == "workout":
        from fitness_connections import WORKOUT_PROMPT
        fields["system_prompt"] = WORKOUT_PROMPT
    if entry.get("label"):
        fields["name"] = entry["label"]
    # Calendar roles have no browser surface: any stored allowlist is cleared.
    if capability in ("calendar", "calendar-editor"):
        fields["browser_allowlist"] = []
    try:
        updated = chat_service.bots.update_bot(bot_id, **fields)
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"could not change capability: {exc}")

    out = _bot_public(updated, user)
    out["policy"] = updated.get("policy") or {}
    out["writable"] = dev_bot.is_writable_bot_policy(updated.get("policy"))
    out["permissions"] = dev_bot.effective_permissions(updated.get("policy"))
    return out


# ── Delete bot (owner-scoped, explicit name confirmation) ───────────
# The ONLY deletion surface. It stops the bot (lifecycle never accepts new
# work again) and removes its registry/configuration entry — while
# deliberately PRESERVING everything that is not the bot's own
# registry/configuration: conversations, task history, Google authorization,
# provider profiles, and calendar events. Nothing is deleted silently: the
# caller must echo the bot's EXACT current name.

# A delete is REFUSED while the Bot still has work the shared worker has not
# finished: a queued/running turn, or a task parked awaiting the owner's
# approval. Removing the Bot now would orphan that work.
_INFLIGHT_TASK_STATUSES = ("queued", "running", "awaiting_approval")


def _bot_inflight_task_count(bot_id: str) -> int:
    """How many non-terminal tasks are bound to *bot_id*.

    Reads the SAME durable store the worker claims tasks from. Raises when the
    store is unavailable so the caller can fail closed with a sanitized error
    rather than delete a Bot whose in-flight work is unknown.
    """
    store = chat_service._task_store()
    tasks = store.list_tasks(bot_id=bot_id, limit=500)
    return sum(1 for t in tasks
               if str(t.get("status") or "") in _INFLIGHT_TASK_STATUSES)


@router.post("/api/bots/{bot_id}/delete")
async def delete_bot(bot_id: str, request: Request):
    """Owner-scoped delete with explicit name confirmation.

    Body: ``{"confirm_name": "<exact current bot name>"}``. The name must
    match the registry name byte-for-byte or nothing happens (400).

    Refused with 409 while the Bot has in-flight work (a queued/running task
    or one awaiting the owner's approval): deleting it would orphan that work.

    The deletion is ATOMIC. It stops the Bot, drops its Browser Host binding,
    and removes its registry/configuration entry as one unit; if any step
    fails, the Bot, its configuration, and its Browser Host binding are put
    back and the caller gets a sanitized 500. A failed delete never leaves a
    half-removed Bot. Conversations, task history, Google authorization,
    provider profiles, and calendar events are NEVER touched - a deleted
    bot's data is preserved exactly.
    """
    user = _require_user(request)
    bot = _owned_bot(user, bot_id)
    body = await request.json()
    confirm = str(body.get("confirm_name") or "").strip()
    if confirm != str(bot.get("name") or ""):
        raise HTTPException(
            status_code=400,
            detail="confirmation name does not match - the bot was not "
                   "deleted")

    # 0. Refuse while work is in flight. Checked BEFORE any mutation, so a
    #    conflict changes nothing at all.
    try:
        inflight = _bot_inflight_task_count(bot_id)
    except Exception:  # noqa: BLE001 - unknown state must not delete silently
        raise HTTPException(status_code=500, detail="could not delete bot")
    if inflight:
        raise HTTPException(
            status_code=409,
            detail="this Bot still has work in progress - wait for it to "
                   "finish or cancel it before deleting")

    hosts = _browser_hosts()
    original_status = bot.get("status")
    original_binding = hosts.binding_for(user, bot_id)

    def _restore() -> None:
        # Best effort: put the Bot's own configuration back so a failed delete
        # is a no-op - the Bot, its config, and its Browser Host binding all
        # survive exactly as they were.
        try:
            if original_status:
                chat_service.bots.set_status(bot_id, original_status)
        except Exception:  # noqa: BLE001
            pass
        try:
            if original_binding:
                hosts.bind_bot(user, bot_id, original_binding)
        except Exception:  # noqa: BLE001
            pass

    try:
        # 1. Stop: the lifecycle label is flipped so no new work can be
        #    accepted for this bot again.
        chat_service.bots.set_status(bot_id, chat_service.bots.STATUS_STOPPED)
        # 2. Drop the bot's Browser Host binding - part of the bot's own
        #    configuration. The HOST record itself is untouched (it is
        #    operator-owned, not bot-owned).
        hosts.unbind_bot(user, bot_id)
        # 3. Remove the registry entry (registry/config only - see
        #    bots.remove_bot).
        removed = chat_service.bots.remove_bot(bot_id)
    except KeyError:
        # The registry entry vanished concurrently; the caller sees 404. There
        # is nothing left to preserve.
        raise HTTPException(status_code=404, detail="Bot not found")
    except Exception:  # noqa: BLE001 - never leak internals to the caller
        _restore()
        raise HTTPException(status_code=500, detail="could not delete bot")

    return {
        "deleted": removed.get("id"),
        "name": removed.get("name"),
        "preserved": ["conversations", "task_history", "google_authorization",
                      "provider_profiles", "calendar_events"],
    }


# ── Safe migration: consolidate legacy calendar-family Bots ──────────
# Detects the legacy Calendar Reader / Calendar Writer / Glofox Reader /
# Level 6 / Level 6 Calendar Bots an owner still has, lets the owner
# consolidate their capabilities into ONE unified Calendar Bot, and NEVER
# silently deletes a bot: every consumed legacy bot is STOPPED and marked
# with ``migrated_to=<new bot id>`` (an explicit audit trail on the record).

def _migrate_legacy_listing(owner: str) -> list[dict]:
    """The owner's legacy calendar-family Bots (kind-labelled, safe view)."""
    out = []
    try:
        registry = chat_service.bots.load_bots()
    except Exception:
        return out
    for bot in sorted(registry.values(), key=lambda b: str(b.get("id") or "")):
        if str(bot.get("owner") or "") != owner:
            continue
        kind = bot_roles.legacy_calendar_kind(bot.get("policy"))
        if kind is None:
            continue
        out.append({
            "bot_id": bot.get("id"),
            "name": bot.get("name"),
            "status": bot.get("status"),
            "kind": kind,
            "kind_label": bot_roles.LEGACY_CALENDAR_KINDS.get(kind, kind),
        })
    return out


@router.get("/api/bots/migrate")
def list_bot_migration(request: Request):
    """Detect the owner's legacy calendar-family Bots (read-only)."""
    user = _require_user(request)
    legacy = _migrate_legacy_listing(user)
    calendar_bot_id = ""
    registry = chat_service.bots.load_bots()
    for bot in registry.values():
        if str(bot.get("owner") or "") == user \
                and dev_bot.calendar_bot_granted(bot):
            calendar_bot_id = str(bot.get("id") or "")
            break
    return {"legacy": legacy, "calendar_bot_id": calendar_bot_id}


@router.post("/api/bots/migrate/legacy-calendar")
async def migrate_legacy_calendar_bots(request: Request):
    """Consolidate the owner's legacy calendar-family Bots into ONE Calendar
    Bot. Never deletes: every consumed legacy bot is STOPPED and marked
    ``migrated_to=<calendar bot id>``; the response lists exactly what moved,
    what stopped, and what failed (if anything) — nothing is silent.
    """
    user = _require_user(request)
    legacy = _migrate_legacy_listing(user)
    if not legacy:
        return {"calendar_bot_id": "", "moved": [], "stopped": [],
                "errors": [], "notice": "no legacy calendar-family bots to "
                                        "migrate"}

    registry = chat_service.bots.load_bots()
    # Existing unified Calendar Bot (any status) is the consolidation target.
    calendar_id = ""
    for bot in registry.values():
        if str(bot.get("owner") or "") == user \
                and dev_bot.calendar_bot_granted(bot):
            calendar_id = str(bot.get("id") or "")
            break

    moved: list[dict] = []
    stopped: list[dict] = []
    errors: list[dict] = []

    if not calendar_id:
        # Deterministic new id and identity: "calendar" (+ suffix on
        # collision), labelled from the server-side capability table.
        base = "calendar"
        candidate = base
        n = 2
        while candidate in registry:
            candidate = f"{base}-{n}"
            n += 1
        calendar_id = candidate
        # Deterministic provider/model: the FIRST legacy bot's pair (lowest
        # id). A legacy bot's own profile is owner-scoped by construction.
        first = legacy[0]
        seed = registry.get(first["bot_id"]) or {}
        try:
            chat_service.bots.add_bot(
                calendar_id,
                name=bot_roles.ROLES["calendar"]["label"],
                model=str(seed.get("model") or ""),
                rift=str(seed.get("rift") or ""),
                policy=dev_bot.calendar_preset_policy(),
                status=(chat_service.bots.STATUS_RUNNING if any(
                    (registry.get(b["bot_id"]) or {}).get("status")
                    == chat_service.bots.STATUS_RUNNING for b in legacy)
                    else chat_service.bots.STATUS_STOPPED),
                owner=user,
                system_prompt=str(seed.get("system_prompt") or ""),
                browser_allowlist=[],
                provider_profile_id=str(seed.get("provider_profile_id") or ""),
            )
        except Exception as exc:  # noqa: BLE001 — never a partial migration
            raise HTTPException(
                status_code=500,
                detail=f"could not create the consolidated Calendar Bot: {exc}")

    for item in legacy:
        bot_id = item["bot_id"]
        try:
            rec = registry.get(bot_id)
            # Stop + audit-mark the legacy bot (NEVER delete).
            chat_service.bots.set_status(bot_id, chat_service.bots.STATUS_STOPPED)
            # update_bot whitelists fields; extend the record via the
            # registry's own update path with the audit marker.
            with chat_service.bots._REGISTRY_LOCK:
                current = chat_service.bots.load_bots()
                if bot_id in current:
                    current[bot_id]["migrated_to"] = calendar_id
                    chat_service.bots.save_bots(current)
            # A Calendar Bot has no browser surface: clear any legacy
            # allowlist/host binding (configuration only).
            try:
                chat_service.bots.update_bot(bot_id, browser_allowlist=[])
            except Exception:
                pass
            try:
                _browser_hosts().unbind_bot(user, bot_id)
            except Exception:
                pass
            stopped.append({"bot_id": bot_id, "name": item["name"],
                            "migrated_to": calendar_id})
        except Exception as exc:  # noqa: BLE001 — per-bot, never abort-all
            errors.append({"bot_id": bot_id, "name": item["name"],
                           "error": str(exc)})

    updated = None
    try:
        updated = chat_service.bots.get_bot(calendar_id)
    except KeyError:
        pass
    return {
        "calendar_bot_id": calendar_id,
        "moved": moved,
        "stopped": stopped,
        "errors": errors,
        "calendar_bot": _bot_public(updated, user) if updated else None,
    }


def cancel_request(user, request_id):
    """Shared owner-bound cancellation for Chat and authenticated voice clients."""
    import workout_booking_chat
    task_id = coordinator_turn.task_id_for(user, request_id)
    if coordinator_turn.cancel(chat_service._task_store(), task_id):
        return True
    if workout_booking_chat.cancel_running(user, request_id):
        return True
    entry = _active_streams.get(request_id)
    if entry is None:
        return False
    if entry["user"] != user:
        raise HTTPException(status_code=403, detail="request belongs to another user")
    entry["event"].set()
    return True


@router.post("/api/chat/cancel")
async def cancel_chat(request: Request):
    """Cancel an in-flight generation by request_id.

    The active /api/chat generator observes the set event and stops streaming,
    emits a ``cancelled`` frame, and unwinds the provider worker thread.
    Cancellation is cooperative: it stops token delivery immediately but cannot
    abort an in-flight provider HTTP request mid-flight. Not-found is
    idempotent (200) so a client that already received the terminal frame is
    not errored.
    """
    user = _require_user(request)
    body = await request.json()
    request_id = (body.get("request_id") or "").strip()
    if not request_id:
        raise HTTPException(status_code=400, detail="request_id is required")
    if not cancel_request(user, request_id):
        return {"cancelled": False, "message": "no active stream for request_id"}
    return {"cancelled": True}


@router.get("/api/conversations")
def list_conversations(request: Request):
    user = _require_user(request)
    return {"conversations": chat_service.list_conversations(user)}


@router.post("/api/conversations")
async def create_conversation(request: Request):
    """Create ordinary Chat, or open the ongoing conversation for a Bot.

    Body may carry ``bot_id``. The binding is validated here, fail-closed:
    the Bot must exist, be visible to the requesting user, and have a
    resolvable Rift. Unknown/unauthorized/unresolvable Bots are rejected
    with a 400; a corrupted registry is a 500. ``bot_id`` absent/empty
    creates ordinary Kyrex Chat exactly as before.
    """
    user = _require_user(request)
    body = await request.json() if await request.body() else {}
    title = (body.get("title") or "").strip()
    bot_id = str(body.get("bot_id") or "").strip() \
        if body.get("bot_id") is not None else ""
    try:
        conv = (chat_service.open_bot_conversation(user, bot_id) if bot_id
                else chat_service.create_conversation(user, title=title))
    except chat_service.BotUnavailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except chat_service.BotRegistryError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return conv


@router.post('/api/bots/{bot_id}/conversation')
def open_bot_conversation(bot_id: str, request: Request):
    user = _require_user(request)
    try:
        conv = chat_service.open_bot_conversation(user,bot_id)
        timeline = chat_service.conversation_timeline(user, conv)
        return chat_service.sanitize_conversation(coordinator_turn.project(user, timeline))
    except chat_service.BotUnavailable as exc:
        raise HTTPException(status_code=400,detail=str(exc)) from None
    except chat_service.BotRegistryError as exc:
        raise HTTPException(status_code=500,detail=str(exc)) from None


@router.get("/api/conversations/{conversation_id}")
def get_conversation(conversation_id: str, request: Request):
    user = _require_user(request)
    conv = chat_service.get_conversation_timeline(user, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    # Presentation boundary: a conversation stored before the sanitizer
    # existed (or written by any other path) must still render without
    # internal control markers. The stored record is not mutated — only the
    # response copy is cleaned.
    return chat_service.sanitize_conversation(coordinator_turn.project(user, conv))


@router.post("/api/conversations/{conversation_id}/messages/{message_id}/prepare-send")
def prepare_preview_message(conversation_id: str, message_id: str, request: Request):
    user = _require_user(request)
    try:
        job = chat_service.prepare_preview_message(user, conversation_id, message_id)
    except chat_service.messages_send.MessagesError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return JSONResponse(job, headers={"Cache-Control": "no-store"})


@router.post("/api/conversations/{conversation_id}/level6-preview")
def run_level6_preview(conversation_id: str, request: Request):
    user = _require_user(request)
    conv = chat_service.get_conversation(user, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.get("automation") != "level6-weekly-preview":
        raise HTTPException(status_code=400, detail="Open the L6 workout preview chat first.")
    import level6_message_schedule as schedule
    try:
        job = schedule.submit_now(chat_service._task_store(), owner=user,
                                  conversation_id=conversation_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return JSONResponse(job, headers={"Cache-Control": "no-store"})


@router.patch("/api/conversations/{conversation_id}/settings")
async def update_conversation_settings(conversation_id: str, request: Request):
    user = _require_user(request)
    body = await request.json()
    provider = str(body.get("provider") or "").strip().lower()
    model = str(body.get("model") or "").strip()
    if not provider or not model:
        raise HTTPException(status_code=400, detail="provider and model are required")
    try:
        return chat_service.set_conversation_provider(user, conversation_id, provider, model)
    except KeyError:
        raise HTTPException(status_code=404, detail="Conversation not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except chat_service.ChatUnavailable as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/api/conversations/{conversation_id}")
def delete_conversation(conversation_id: str, request: Request):
    user = _require_user(request)
    deleted = chat_service.delete_conversation(user, conversation_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"deleted": True}


# ── workspace registry surface (server-controlled ids only) ──────
@router.get("/api/chat/workspaces")
def workspaces(request: Request):
    """List the server-registered workspaces the user may attach.

    Only ids/names/availability are exposed — never filesystem paths. The
    registry itself comes exclusively from server environment configuration,
    so a browser request cannot add or select an arbitrary server path.
    """
    user = _require_user(request)
    import account_store
    return {"workspaces": [] if account_store.isolated(user) else chat_service.list_workspaces()}


@router.post("/api/chat/workspace")
async def attach_workspace(request: Request):
    """Attach (or detach) a registered workspace on a conversation.

    Body: {"conversation_id": "...", "workspace_id": "<registry id>" | null}
    A null/empty workspace_id detaches (pure-conversation mode). The id is
    validated against the server-side registry — unknown ids are rejected
    and raw paths are never accepted from the client.
    """
    user = _require_user(request)
    body = await request.json()
    conversation_id = (body.get("conversation_id") or "").strip()
    if not conversation_id:
        raise HTTPException(status_code=400, detail="conversation_id is required")
    raw = body.get("workspace_id")
    if raw is not None and not isinstance(raw, str):
        raise HTTPException(status_code=400, detail="workspace_id must be a string or null")
    ws_value = (raw or "").strip()
    import account_store
    if ws_value and account_store.isolated(user):
        raise HTTPException(403, 'Use your own Developer Bot repository; shared server workspaces are unavailable.')

    conv = chat_service.get_conversation(user, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    # A Bot-bound conversation's binding is authoritative — a workspace must
    # never be layered onto it silently.
    if conv.get("bot_id"):
        raise HTTPException(
            status_code=400,
            detail="a bot-bound conversation cannot attach a workspace")

    if ws_value:
        resolved = chat_service.resolve_workspace(ws_value)
        if resolved is None:
            raise HTTPException(
                status_code=400,
                detail=f"unknown or unavailable workspace '{ws_value}'")
        conv["workspace_id"] = ws_value
        name = next((w["name"] for w in chat_service.list_workspaces()
                     if w["id"] == ws_value), ws_value)
    else:
        conv.pop("workspace_id", None)
        name = None

    chat_service._write(user, conv)
    return {"conversation_id": conversation_id,
            "workspace_id": ws_value or None, "workspace_name": name}


@router.post("/api/chat/workspace/provision")
async def provision_workspace(request: Request):
    """Clone a repo into a server-owned Chat workspace, then auto-register it.

    Body: {"id": "<slug>", "repo_url": "https://github.com/owner/repo.git"}
    The repo_url is authorized against the same own-repo / allowlist gate the
    executor uses; the clone target path is server-generated (never supplied by
    the client). Once cloned it is discovered by list_workspaces automatically.
    """
    user = _require_user(request)  # any authenticated user (single-operator for now)
    import account_store
    if account_store.isolated(user):
        raise HTTPException(403, 'Connect a repository through your own Developer Bot.')
    body = await request.json()
    workspace_id = (body.get("id") or "").strip()
    repo_url = (body.get("repo_url") or "").strip()
    if not workspace_id or not repo_url:
        raise HTTPException(status_code=400, detail="id and repo_url are required")

    # Authorize the repo: only own or allowlisted repos may be cloned.
    import git_workflow
    if not (git_workflow.is_own_repo(repo_url)
            or git_workflow.is_allowlisted_external_repo(repo_url)):
        raise HTTPException(
            status_code=403,
            detail="repo_url is not an owned or allowlisted repository")

    try:
        result = chat_service.provision_workspace(workspace_id, repo_url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"provisioned": True, "id": result["id"]}


# ── availability probe (used by the UI to surface config state) ──
# Semantics (do not regress): "available" means the LLM PROVIDER is
# configured — it is NOT an engine/workspace indicator. The UI renders it
# as "Provider ready"; workspace attachment is reported per conversation.
@router.get("/api/chat/providers")
def chat_providers(request: Request):
    user = _require_user(request)
    return {"providers": chat_service.list_provider_profiles(user)}


@router.get("/api/chat/privacy")
def chat_privacy_get(request: Request):
    return chat_privacy.settings(_require_user(request))


@router.put("/api/chat/privacy")
async def chat_privacy_save(request: Request):
    user = _require_user(request)
    try:
        return chat_privacy.save_settings(user, await request.json())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.get("/api/chat/provider-profiles")
def provider_profiles_list(request: Request):
    user = _require_user(request)
    try:
        return {"profiles": provider_profiles.list_profiles(user)}
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

@router.get("/api/chat/provider-profiles/opencode-go/models")
def provider_go_models(request: Request):
    _require_user(request)
    return {"models": provider_profiles.go_model_catalog()}

@router.post("/api/chat/provider-profiles")
async def provider_profiles_save(request: Request):
    user = _require_user(request)
    body = await request.json()
    try:
        return provider_profiles.save_profile(user, body)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.post("/api/chat/provider-profiles/{profile_id}/consolidate")
async def provider_profiles_consolidate(profile_id: str, request: Request):
    import bots
    user = _require_user(request)
    body = await request.json()
    if not isinstance(body, dict) or set(body) != {'target_id'} or not isinstance(body['target_id'], str):
        raise HTTPException(status_code=400, detail='Choose the OpenCode profile to keep.')
    try:
        profile = provider_profiles.consolidate_go_profiles(user, profile_id, body['target_id'])
        # Aliases already preserve every saved reference. Update this owner's
        # Bot metadata as well; never change models, permissions, or other owners.
        with bots._REGISTRY_LOCK:
            registry = bots.load_bots()
            changed = False
            for bot in registry.values():
                if bot.get('owner') == user and bot.get('provider_profile_id') in profile['aliases']:
                    bot['provider_profile_id'] = profile['id']
                    changed = True
            if changed:
                bots.save_bots(registry)
        return profile
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/api/chat/provider-profiles/{profile_id}")
def provider_profiles_delete(profile_id: str, request: Request):
    user = _require_user(request)
    try:
        deleted = provider_profiles.delete_profile(user, profile_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    if not deleted:
        raise HTTPException(status_code=404, detail="Provider profile not found")
    return {"deleted": True}


@router.get("/api/chat/status")
def chat_status(request: Request):
    _require_user(request)
    ok, detail = chat_service.engine_available()
    return {
        "available": ok,
        "detail": detail,
        "provider": detail,
        "workspaces": len(chat_service.list_workspaces()),
    }


# Explicit owner actions: connected-repository workspaces and reviewed PRs.
def _repository_service():
    from developer_repositories import RepositoryWorkspaces
    return RepositoryWorkspaces()


def _repository_call(request, action, *args):
    from github_connection import GitHubError
    try:
        owner = _require_user(request)
        result = getattr(_repository_service(), action)(owner, *args)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except GitHubError as exc:
        raise HTTPException(409, detail=str(exc)) from None
    except KeyError:
        raise HTTPException(404, detail="Developer Bot was not found.") from None


async def _repository_body(request):
    _require_user(request)
    raw = await request.body()
    if len(raw) > 20000:
        raise HTTPException(400, detail="Repository request is too large.")
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, detail="A JSON object is required.") from None
    if not isinstance(body, dict):
        raise HTTPException(400, detail="A JSON object is required.")
    return body


@router.get('/api/bots/{bot_id}/repository')
def developer_repository(request: Request, bot_id: str):
    return _repository_call(request, 'view', bot_id)


@router.get('/api/bots/{bot_id}/repository/workspace')
def developer_chat_workspace(request: Request, bot_id: str, review: bool = False,
                             files_only: bool = False, file: Optional[str] = None, revision: Optional[str] = None):
    return _repository_call(request, 'chat_workspace', bot_id, review or files_only or file is not None,
                            files_only, file, revision)


@router.post('/api/bots/{bot_id}/repository')
async def select_developer_repository(request: Request, bot_id: str):
    from starlette.concurrency import run_in_threadpool
    body = await _repository_body(request)
    if set(body) != {'repository'} or (body['repository'] is not None and not isinstance(body['repository'], str)):
        raise HTTPException(400, detail="Choose a repository, or null to restore the original workspace.")
    return await run_in_threadpool(_repository_call, request, 'checkout', bot_id, body['repository'])


@router.post('/api/bots/{bot_id}/repository/review')
def review_developer_repository(request: Request, bot_id: str):
    return _repository_call(request, 'review', bot_id)


@router.post('/api/bots/{bot_id}/repository/refresh')
def refresh_developer_repository(request: Request, bot_id: str):
    return _repository_call(request, 'refresh', bot_id)


@router.post('/api/bots/{bot_id}/repository/publish')
async def publish_developer_repository(request: Request, bot_id: str):
    from starlette.concurrency import run_in_threadpool
    body = await _repository_body(request)
    if set(body) - {'snapshot', 'title', 'body'} or not {'snapshot', 'title'} <= set(body):
        raise HTTPException(400, detail="Publish requires the reviewed snapshot and a PR title.")
    return await run_in_threadpool(_repository_call, request, 'publish', bot_id,
                                  body['snapshot'], body['title'], body.get('body', ''))
