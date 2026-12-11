"""One voice account for browser, Android and Windows; reuse ordinary Chat execution."""
import asyncio
import json
import logging
import os
import re
from contextlib import aclosing
from urllib.parse import urlsplit
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse, Response
from starlette.concurrency import run_in_threadpool
from kyrex.conversation_policy import strip_tool_call_markers
import chat_service
import chat_api
import voice_approval
from chat_api import _drive_stream, _with_chat_keepalive
from voice_devices import VoiceDevices
from voice_speech import VoiceSpeech, SpeechError

router = APIRouter()
INTERRUPT_WAIT_SECONDS = 6
logger = logging.getLogger("uvicorn.error")

_CHAT_FAILURES = (
    ("provider_config", r"no provider profile configured|model id must be|provider profile [^\n]{1,180}(?:not configured|no endpoint)",
     "The Overwatcher needs a valid model and provider connection. Check its settings."),
    ("provider_auth", r"provider authentication failed|http 401",
     "The Overwatcher’s model provider rejected its credentials. Check the provider connection in Settings."),
    ("provider_access", r"provider access was denied|http 403",
     "The Overwatcher’s model provider refused access. Check the account and model permissions in Settings."),
    ("provider_model", r"endpoint or model was not found|no model configured|http 404",
     "The Overwatcher’s model is unavailable. Check its model and provider in Settings."),
    ("provider_billing", r"http 402",
     "The Overwatcher’s model provider returned a billing error. Check the provider account."),
    ("provider_limit", r"provider usage or rate limit reached|http 429",
     "The Overwatcher’s model provider reached a usage or rate limit."),
    ("provider_timeout", r"provider request timed out|stopped responding while waiting for its model provider",
     "The Overwatcher’s model provider took too long to respond."),
    ("provider_connection", r"could not connect to the provider|provider stream (?:ended|was interrupted)",
     "The Overwatcher’s connection to its model provider ended before the reply was ready."),
    ("provider_unavailable", r"http 5\d{2}|provider request failed",
     "The Overwatcher’s model provider couldn’t finish the reply. Check the provider connection in Settings."),
    ("empty_reply", r"model finished without a visible answer",
     "The Overwatcher finished without a reply."),
    ("busy", r"previous reply is still running or stopping|engine is busy with another turn",
     "The Overwatcher is still finishing a previous request."),
    ("engine_unavailable", r"engine session failed|engine process terminated|engine turn timed out",
     "The Overwatcher’s chat engine couldn’t finish the request."),
)


def _chat_failure(request_id, message):
    # Chat may include free-form task or engine errors. Only fixed messages
    # and a random request reference belong in the voice response and logs.
    detail = str(message or "")[:2000]
    code, public = next(
        ((code, public) for code, pattern, public in _CHAT_FAILURES if re.search(pattern, detail, re.I)),
        ("chat_failed", "The Overwatcher couldn’t finish this voice request."),
    )
    reference = request_id[:10]
    logger.warning("Voice Chat failed: code=%s reference=%s", code, reference)
    return {"message": public, "voice_error": code, "reference": reference}


def owner(request):
    from connections_api import _require_user
    return _require_user(request)


def same_origin(request):
    # Cookie-authenticated mutations cannot be initiated from another origin.
    origin = request.headers.get('origin')
    if origin:
        source = urlsplit(origin)
        if source.scheme not in ('http', 'https') or source.netloc.lower() != request.headers.get('host', '').lower():
            raise HTTPException(403, 'Open Voice settings from your Kyrex Chat page.')


def phone(request):
    return identity(request)[:2]


def identity(request):
    auth = request.headers.get('authorization', '')
    if auth:
        try:
            from android_native_grants import check_native
            check_native(auth[7:] if auth.startswith('Bearer ') else '', 'voice')
            user, cid, device = VoiceDevices().resolve_device(auth[7:] if auth.startswith('Bearer ') else '')
            return user, cid, 'device:' + device
        except ValueError as exc:
            raise HTTPException(401, str(exc)) from None
    same_origin(request)
    user = owner(request)
    client = request.headers.get('x-voice-client', '')
    if not re.fullmatch('[a-f0-9]{32}', client):
        raise HTTPException(400, 'Start voice in Kyrex Chat to identify this browser session.')
    return user, voice_conversation(user), 'browser:' + client


def speech_owner(request):
    if request.headers.get('authorization'):
        return identity(request)[0]
    same_origin(request)
    return owner(request)


def voice_conversation(user):
    registry = chat_service.bots.load_bots()
    import serve
    matches = [bot for bot in registry.values() if bot.get('owner') == user
               and bot.get('status') == 'running' and serve.coordinator_granted(bot)]
    if len(matches) != 1:
        raise HTTPException(409, 'Start one owned Overwatcher before using voice.')
    existing = VoiceDevices().view(user).get('conversation_id')
    conv = chat_service.get_conversation(user, existing) if existing else None
    if conv and conv.get('bot_id') == matches[0]['id']:
        return existing
    cid = chat_service.open_bot_conversation(user, matches[0]['id'])['conversation_id']
    VoiceDevices().remember(user, cid)
    return cid


async def read_bytes(request, limit):
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > limit:
            raise HTTPException(413, 'Voice request is too large.')
    return bytes(raw)


async def body(request, limit=12000):
    raw = await read_bytes(request, limit)
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, 'Invalid voice request.') from None
    if not isinstance(value, dict):
        raise HTTPException(400, 'Expected a voice request object.')
    return value


def lease_identity(request):
    user, cid, client = identity(request)
    secret = request.headers.get('x-voice-lease', '')
    if not secret:
        raise HTTPException(426, 'Update Kyrex Voice to v0.4, or start voice in Kyrex Chat.')
    return user, cid, client, secret


def require_lease(request):
    user, cid, client, secret = lease_identity(request)
    try:
        VoiceDevices().check(user, client, secret)
    except ValueError as exc:
        raise HTTPException(409, str(exc), headers={'X-Voice-Reason': getattr(exc, 'reason', 'unavailable')}) from None
    return user, cid, client, secret


@router.get('/api/connections/voice')
def view(request: Request):
    user = owner(request)
    return JSONResponse({**VoiceDevices().view(user), 'settings': VoiceSpeech().view(user), 'client_version': '0.4'}, headers={'Cache-Control': 'no-store'})


@router.post('/api/connections/voice/connect')
async def connect(request: Request):
    same_origin(request)
    user = owner(request)
    raw = await read_bytes(request, 12000)
    try:
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            raise ValueError()
        result = VoiceDevices().begin(user, voice_conversation(user), data.get('name', 'Android phone'), data.get('platform', 'android'))
    except ValueError:
        raise HTTPException(400, 'Choose an Android or Windows device name of up to 60 characters.') from None
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


@router.post('/api/connections/voice/disconnect')
def disconnect(request: Request):
    same_origin(request)
    VoiceDevices().revoke(owner(request))
    return {'paired': False}


@router.post('/api/connections/voice/devices/{device_id}/disconnect')
def disconnect_device(device_id: str, request: Request):
    same_origin(request)
    VoiceDevices().revoke(owner(request), device_id)
    return {'disconnected': True}


@router.get('/api/voice/settings')
def settings(request: Request):
    return JSONResponse(VoiceSpeech().view(speech_owner(request)), headers={'Cache-Control': 'no-store'})


@router.post('/api/connections/voice/settings')
async def save_settings(request: Request):
    same_origin(request)
    user = owner(request)
    data = await body(request, 32000)
    try:
        result = VoiceSpeech().configure(user, data)
    except SpeechError as exc:
        raise HTTPException(400, str(exc)) from None
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


@router.post('/api/connections/voice/preview')
async def preview(request: Request):
    same_origin(request)
    user = owner(request)
    try:
        audio = await run_in_threadpool(VoiceSpeech().speak, user, "Hi, I'm Kyrex. This is your saved reply voice.")
    except SpeechError as exc:
        raise HTTPException(400, str(exc)) from None
    return Response(audio, media_type='audio/wav', headers={'Cache-Control': 'no-store'})


@router.post('/api/voice/pair')
async def pair(request: Request):
    data = await body(request)
    try:
        result = VoiceDevices().redeem(data.get('pairing_code'))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


@router.get('/api/voice/session')
def session(request: Request):
    user, cid, _ = identity(request)
    conv = chat_service.get_conversation(user, cid)
    if not conv:
        raise HTTPException(409, 'Voice conversation was removed. Open Voice in Chat again.')
    return {'conversation_id': cid, 'title': conv.get('title'), 'messages': conv.get('messages', [])[-4:],
            'settings': VoiceSpeech().view(user), 'active_device': VoiceDevices().view(user)['active_device'],
            'client_version': '0.4'}


@router.post('/api/voice/listen')
async def listen(request: Request):
    user, _, client = identity(request)
    data = await body(request)
    name = data.get('name', 'Browser')
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
        raise HTTPException(400, 'Choose a device name of up to 60 characters.')
    try:
        result = VoiceDevices().claim(user, client, name.strip(), data.get('takeover') is True)
    except ValueError as exc:
        raise HTTPException(409, str(exc), headers={'X-Voice-Reason': getattr(exc, 'reason', 'unavailable')}) from None
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


@router.post('/api/voice/heartbeat')
def heartbeat(request: Request):
    # One atomic check/renew allows a delayed heartbeat to recover the same
    # lease. Command and speech routes continue to require an unexpired lease.
    user, _, client, secret = lease_identity(request)
    try:
        return VoiceDevices().check(user, client, secret, renew=True)
    except ValueError as exc:
        raise HTTPException(409, str(exc), headers={'X-Voice-Reason': getattr(exc, 'reason', 'unavailable')}) from None


@router.post('/api/voice/stop')
def stop(request: Request):
    user, _, client = identity(request)
    VoiceDevices().release(user, client, request.headers.get('x-voice-lease', ''))
    return {'stopped': True}


@router.post('/api/voice/transcribe')
async def transcribe(request: Request):
    user, _, _, _ = require_lease(request)
    if request.headers.get('content-type', '').split(';')[0] != 'audio/wav':
        raise HTTPException(415, 'Record the command as WAV audio.')
    audio = await read_bytes(request, 1_000_000)
    try:
        result = await run_in_threadpool(VoiceSpeech().transcribe, user, audio)
    except SpeechError as exc:
        raise HTTPException(400, str(exc)) from None
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


@router.post('/api/voice/speech')
async def speech(request: Request):
    user, _, _, _ = require_lease(request)
    data = await body(request)
    try:
        audio = await run_in_threadpool(VoiceSpeech().speak, user, data.get('text'))
    except SpeechError as exc:
        raise HTTPException(400, str(exc)) from None
    return Response(audio, media_type='audio/wav', headers={'Cache-Control': 'no-store'})


@router.post('/api/voice/chat')
async def chat(request: Request):
    user, cid, client, secret = require_lease(request)
    data = await body(request)
    text = data.get('message')
    request_id = data.get('request_id')
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise HTTPException(400, 'Speak a request of up to 4000 characters.')
    if not isinstance(request_id, str) or not re.fullmatch('[a-f0-9]{32}', request_id):
        raise HTTPException(400, 'A voice request identity is required.')
    import chat_maps
    try:
        device_location = chat_maps.validate_location(data.get('device_location'))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    conv = chat_service.get_conversation(user, cid)
    if not conv or not conv.get('bot_id'):
        raise HTTPException(409, 'Voice conversation was removed. Open Voice in Chat again.')
    if request_id in chat_api._active_streams:
        raise HTTPException(409, 'This request is already active. Check your voice chat.')
    command = text.strip().casefold().rstrip('.!?')
    devices = VoiceDevices()
    try:
        review = devices.reserve(user, client, secret, request_id, cid, approval_reply=command in voice_approval.APPROVE)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    cancel_event = asyncio.Event()
    entry = {'user': user, 'event': cancel_event, 'voice_client': client}
    chat_api._active_streams[request_id] = entry
    async def stream():
        complete = False

        def present_error(message):
            nonlocal complete
            # A terminal failure also settles the stream if the client closes
            # as soon as it sees the error, before the loop can finish reading.
            complete = True
            return _chat_failure(request_id, message)

        async def observed():
            nonlocal complete
            if command in voice_approval.APPROVE:
                content = await voice_approval.approve(chat_service._task_store(), user, cid, review, cancel_event)
                complete = True
                yield {'type': 'status', 'status': 'complete', 'content': content}
                return
            if command == voice_approval.REVIEW or review and command in {'yes', 'okay', 'ok'}:
                store = chat_service._task_store()
                row = (voice_approval.pending(store, user, cid, *review)
                       if command != voice_approval.REVIEW else await voice_approval.find(store, user, cid, cancel_event))
                complete = True
                yield (voice_approval.prompt(devices, user, cid, secret, request_id, row) if row
                       else {'type': 'status', 'status': 'complete', 'content': voice_approval.NO_REVIEW})
                return
            delegated = False
            async for frame in source:
                if frame.get('type') == 'delta':
                    # Keep progress events, but let every voice client speak
                    # only after the turn has a final reply or review.
                    continue
                if frame.get('type') == 'delegation':
                    delegated = True
                if frame.get('type') == 'approval_request' and frame.get('tier') == 2:
                    if frame.get('delegation_id'):
                        delegated = True
                        continue  # Only the current turn's delegation may be offered below.
                    row = voice_approval.pending(chat_service._task_store(), user, cid,
                                                 frame.get('task_id'), frame.get('approval_id'))
                    if row:
                        complete = True
                        yield voice_approval.prompt(devices, user, cid, secret, request_id, row)
                        return  # Detach the viewer. The durable task still awaits approval.
                    continue
                # Native clients may close as soon as they read the final SSE
                # event. Completion is server evidence, not a further HTTP read.
                if frame.get('type') == 'status' and frame.get('status') in ('complete', 'error', 'cancelled'):
                    complete = True
                    if delegated and frame['status'] == 'complete':
                        row = await voice_approval.find(chat_service._task_store(), user, cid, cancel_event,
                                                        turn=f'turn-{request_id}-user')
                        if row:
                            frame = voice_approval.prompt(devices, user, cid, secret, request_id, row)
                    if frame['status'] == 'complete' and not frame.get('voice_approval'):
                        content = frame.get('content')
                        if isinstance(content, str):
                            frame = {**frame, 'content': strip_tool_call_markers(content).strip()}
                yield frame
        try:
            source = chat_service.stream_chat(user, cid, text.strip(), cancel_event, request_id=request_id, voice_reply=True,
                **({'device_location': device_location} if chat_maps.requested(text) else {}))
            # Close every suspended generator before deciding whether execution
            # is finished. Detached booking producers keep their existing guard.
            async with (aclosing(source), aclosing(observed()) as frames,
                        aclosing(_drive_stream(frames, request_id, cid, present_error=present_error)) as driven,
                        aclosing(_with_chat_keepalive(driven)) as kept):
                async for frame in kept:
                    yield frame
            complete = True
        finally:
            import workout_booking_chat
            producer = workout_booking_chat.running(user, request_id)
            def forget(_=None):
                if chat_api._active_streams.get(request_id) is entry:
                    chat_api._active_streams.pop(request_id, None)
                if complete or cancel_event.is_set() or producer is not None:
                    VoiceDevices().finish(user, request_id)
            if producer:
                producer.add_done_callback(forget)
            else:
                forget()
    return StreamingResponse(stream(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


@router.post('/api/voice/interrupt')
async def interrupt(request: Request):
    """Explicitly interrupt this lease's turn through ordinary Chat cancellation."""
    user, _, client, _ = require_lease(request)
    data = await body(request)
    request_id = data.get('request_id')
    if not isinstance(request_id, str) or not re.fullmatch('[a-f0-9]{32}', request_id):
        raise HTTPException(400, 'A voice request identity is required.')
    entry = chat_api._active_streams.get(request_id)
    cancelled = False
    if entry is not None:
        if entry.get('user') != user or entry.get('voice_client') != client:
            raise HTTPException(403, 'This voice request belongs to another session.')
        cancelled = chat_api.cancel_request(user, request_id)
        deadline = asyncio.get_running_loop().time() + INTERRUPT_WAIT_SECONDS
        while chat_api._active_streams.get(request_id) is entry:
            if asyncio.get_running_loop().time() >= deadline:
                return {'cancelled': cancelled, 'ready': False}
            await asyncio.sleep(.05)
    try:
        remaining = VoiceDevices().turn_remaining(user, request_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    # A detached/unknown request retains its reservation. Only a completed or
    # cooperatively cancelled turn reaches the existing short cooldown.
    if remaining > VoiceDevices.COOLDOWN_SECONDS + .1:
        return {'cancelled': cancelled, 'ready': False}
    if remaining:
        await asyncio.sleep(remaining)
    return {'cancelled': cancelled, 'ready': True}
