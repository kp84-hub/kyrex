"""One voice account for browser, Android and Windows; reuse ordinary Chat execution."""
import asyncio
import json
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
import chat_identity
import voice_approval
from voice_progress import VoiceProgress
from chat_api import _drive_stream, _with_chat_keepalive
from voice_devices import VoiceDevices
from voice_speech import VoiceSpeech, SpeechError

router = APIRouter()
INTERRUPT_WAIT_SECONDS = 6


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


# Speech presentation only. Preserve text, digits, and the original saved
# transcript. Remove decorative pictographs together with flags, modifiers
# and joined sequences, without stripping joiners from non-emoji scripts.
_EMOJI = re.compile(
    r'[\U0001f1e6-\U0001f1ff\U0001f300-\U0001faff\u2600-\u26ff\u270a-\u270d\u2728\u2764]'
    r'[\ufe0e\ufe0f\U000e0020-\U000e007f]*'
    r'(?:\u200d[\U0001f300-\U0001faff\u2600-\u27bf][\ufe0e\ufe0f]*)*'
    r'|(?<=[0-9#*])\ufe0f?\u20e3'
)


def _spoken_reply(content):
    text = strip_tool_call_markers(content).strip()
    if not _EMOJI.search(text):
        return text
    text = re.sub(r'[ \t]+', ' ', _EMOJI.sub(' ', text)).strip()
    return re.sub(r' +([,.!?])', r'\1', text) or 'The reply is in your chat.'


def voice_conversation(user):
    registry = chat_service.bots.load_bots()
    import serve
    matches = [bot for bot in registry.values() if bot.get('owner') == user
               and bot.get('status') == 'running' and serve.coordinator_granted(bot)]
    if len(matches) != 1:
        raise HTTPException(409, 'Start one owned Overwatcher before using voice.')
    # A saved voice thread can be an older conversation for the same Bot.
    # Use Chat's pinned coordinator thread, keeping the original task IDs intact.
    devices = VoiceDevices()
    cid = chat_service.open_bot_conversation(user, matches[0]['id'])['conversation_id']
    if devices.view(user).get('conversation_id') != cid:
        devices.remember(user, cid)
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
        audio = await run_in_threadpool(
            VoiceSpeech().speak, user, f'Hi, {chat_identity.INTRODUCTION} This is your saved reply voice.')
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
    user, cid, client = identity(request)
    if client.startswith('device:'):
        # Refresh an existing pairing at session start, after device authorization.
        cid = voice_conversation(user)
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
        devices = VoiceDevices()
        takeover = data.get('takeover') is True
        # A deliberate new Talk or device takeover supersedes voice only.
        # Heartbeats, disconnects and ordinary chat submissions never do.
        result = devices.claim(user, client, name.strip(), takeover,
                               replace=takeover or request.headers.get('x-voice-replace') == '1',
                               previous=request.headers.get('x-voice-lease'))
        replaced = result.pop('_replaced', None)
        entry = chat_api._active_streams.get(replaced) if replaced else None
        if entry and entry.get('user') == user and entry.get('voice_client'):
            entry['event'].set()
            chat_api.cancel_request(user, replaced)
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


@router.post('/api/voice/kbot-budget')
async def kbot_budget(request: Request):
    import kbot_meter
    same_origin(request)
    account = require_lease(request)
    user, _, client, _ = account
    if (not client.startswith('browser:') or not request.headers.get('origin')
            or request.headers.get('x-kbot-mode') != 'control'):
        raise HTTPException(403, 'Start Kbot PC control first.')
    data = await body(request, 128)
    if set(data) not in (set(), {'cents'}) or ('cents' in data and type(data['cents']) is not int):
        raise HTTPException(400, 'Invalid Kbot budget.')
    if require_lease(request) != account:
        raise HTTPException(409, 'Voice session changed.')
    result = await run_in_threadpool(kbot_meter.status, user, data.get('cents'))
    return JSONResponse(result, headers={'Cache-Control':'no-store'})


@router.post('/api/voice/kbot-advice')
async def kbot_advice(request: Request):
    import kbot_advisor
    account = require_lease(request)
    user, cid, client, _ = account
    if (not client.startswith('browser:') or not request.headers.get('origin')
            or request.headers.get('x-kbot-mode') != 'control'):
        raise HTTPException(403, 'Start Kbot PC control first.')
    result = await kbot_advisor.suggest(user, cid, await body(request, 710000))
    if require_lease(request) != account:
        raise HTTPException(409, 'Voice session changed.')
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


async def _screen_frames(user, conv, raw, question, rid, cancel):
    """Use only the read-only image route, never command or developer routing."""
    import chat_images
    import vision
    cid = conv['conversation_id']
    try:
        image = await run_in_threadpool(chat_images.save, user, cid, raw)
    except chat_images.ImageError:
        yield {'type': 'status', 'status': 'complete', 'content': 'Cannot save that window. Check image size and Chat storage.'}
        return
    did = None
    async with aclosing(vision.stream(user, conv, question, [image['id']], rid, cancel,
                                     chat_service._WORKSPACE_UNSET)) as frames:
        async for frame in frames:
            if frame.get('type') == 'delegation':
                did = frame['delegation'].get('delegation_id')
            if did and frame.get('type') == 'status' and frame.get('status') == 'complete':
                # Wait for the existing task's sanitized result, without resubmitting it.
                store = chat_service._task_store()
                for _ in range(90):
                    if cancel.is_set():
                        yield {'type': 'status', 'status': 'cancelled', 'content': ''}
                        return
                    rec = store.get_delegation(did) or {}
                    if (rec.get('owner') != user or rec.get('parent_conversation_id') != cid
                            or rec.get('parent_task_id') != 'vision-request-' + rid
                            or rec.get('executor_prefix') != 'vision'):
                        break
                    rec = chat_service._reconcile_delegation(store, rec) or {}
                    if rec.get('status') == 'done':
                        frame = {**frame, 'content': rec.get('result_summary') or 'Check the image result in Chat.'}
                        break
                    if rec.get('status') not in ('queued', 'running'):
                        frame = {**frame, 'content': 'Image analysis stopped. Check Vision Bot in Chat.'}
                        break
                    await asyncio.sleep(1)
            yield frame


@router.post('/api/voice/screen')
async def screen(request: Request):
    user, cid, client, secret = require_lease(request)
    # A signed-in Kbot uses its existing same-origin Chat lease. Only a
    # supplied JPEG is accepted. This route cannot initiate a local capture.
    if client.startswith('browser:') and not request.headers.get('origin'):
        raise HTTPException(403, 'Share from the signed-in Chat origin.')
    if request.headers.get('content-type') != 'image/jpeg':
        raise HTTPException(400, 'Share a JPEG from your active voice session.')
    raw = await read_bytes(request, 2_000_000)
    if not raw.startswith(b'\xff\xd8'):
        raise HTTPException(400, 'Expected a JPEG window capture.')
    return await _voice_turn(request, {
        'message': 'Describe my active window in two short spoken sentences. Explain any visible error. Omit private identifiers and secrets.',
        'request_id': request.headers.get('x-voice-request'),
    }, raw, (user, cid, client, secret))


@router.post('/api/voice/chat')
async def chat(request: Request):
    identity = require_lease(request)
    return await _voice_turn(request, await body(request), None, identity)


async def _voice_turn(request, data, screenshot, identity):
    user, cid, client, secret = identity
    # Fixed presentation hints only. The server never grants desktop access.
    mode = request.headers.get('x-kbot-mode')
    hint = {'desktop_mode': mode} if mode in ('chat', 'review', 'control') else {}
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
    if screenshot is not None:
        import vision
        import serve
        bot = chat_service.resolve_bot_for_user(user, conv['bot_id'])
        if bot.get('owner') != user or not (vision.eligible(bot) or serve.coordinator_granted(bot)):
            raise HTTPException(403, 'Select the Overwatcher or a Vision Bot.')
        if not vision.eligible(bot):
            try:
                vision.select_target(user, bot['id'])
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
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
        terminal = None
        async def observed():
            nonlocal complete
            if cancel_event.is_set():
                yield {'type': 'status', 'status': 'cancelled', 'content': ''}
                return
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
            progress = VoiceProgress(text)
            async for frame in source:
                if cancel_event.is_set():
                    yield {'type': 'status', 'status': 'cancelled', 'content': ''}
                    return
                if frame.get('type') == 'voice_effort':
                    progress.detailed |= frame.get('effort') == 'detailed'
                    continue
                if frame.get('type') == 'delta':
                    continue  # Provisional model text is never spoken.
                if frame.get('type') == 'progress':
                    payload = dict(frame.get('payload') or {})
                    payload.pop('speech', None)
                    if commentary := progress.presentation(payload):
                        payload['speech'] = commentary
                    frame = {**frame, 'payload': payload}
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
                    if screenshot is None and delegated and frame['status'] == 'complete':
                        row = await voice_approval.find(chat_service._task_store(), user, cid, cancel_event,
                                                        turn=f'turn-{request_id}-user',
                                                        wait=not (client.startswith('browser:') and
                                                                  data.get('background_reviews') is True))
                        if row:
                            frame = voice_approval.prompt(devices, user, cid, secret, request_id, row)
                    if frame['status'] == 'complete' and not frame.get('voice_approval'):
                        content = frame.get('content')
                        if isinstance(content, str):
                            frame = {**frame, 'content': _spoken_reply(content)}
                yield frame
        # Construct the stream inside _drive_stream's error boundary. A
        # synchronous adapter failure must also produce a terminal event.
        async def dispatch():
            if screenshot is not None:
                source = _screen_frames(user, conv, screenshot, text, request_id, cancel_event)
            else:
                source = chat_service.stream_chat(user, cid, text.strip(), cancel_event, request_id=request_id, voice_reply=True, **hint,
                    **({'device_location': device_location} if chat_maps.requested(text) else {}))
            async with aclosing(source):
                async for frame in source:
                    yield frame

        source = dispatch()
        try:
            # Close every suspended generator before deciding whether execution
            # is finished. Detached booking producers keep their existing guard.
            async with (aclosing(source), aclosing(observed()) as frames,
                        aclosing(_drive_stream(frames, request_id, cid)) as driven,
                        aclosing(_with_chat_keepalive(driven)) as kept):
                async for frame in kept:
                    # Finalize before handing off the terminal SSE. A native
                    # reader may vanish without requesting another chunk.
                    if frame.startswith('data: ') and json.loads(frame[6:]).get('type') in ('done', 'error', 'cancelled'):
                        terminal = frame
                        complete = True
                        break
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
        if terminal is not None:
            yield terminal
    return StreamingResponse(stream(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


@router.post('/api/voice/interrupt')
async def interrupt(request: Request):
    """Explicitly interrupt this lease's turn through ordinary Chat cancellation."""
    data = await body(request)
    user, _, client, secret = require_lease(request)
    request_id = data.get('request_id')
    if not isinstance(request_id, str) or not re.fullmatch('[a-f0-9]{32}', request_id):
        raise HTTPException(400, 'A voice request identity is required.')
    entry = chat_api._active_streams.get(request_id)
    cancelled = False
    if entry is not None:
        if entry.get('user') != user or entry.get('voice_client') != client:
            raise HTTPException(403, 'This voice request belongs to another session.')
    if data.get('replace_turn') is True:
        try:
            VoiceDevices().interrupt_turn(user, client, secret, request_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        if entry is not None:
            entry['event'].set()
            cancelled = chat_api.cancel_request(user, request_id)
        return {'cancelled': cancelled, 'ready': True}
    if entry is not None:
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
