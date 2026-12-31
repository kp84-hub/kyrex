"""Explicit owner announcements through Blink Plus. No audio files or token logs."""
import io
import json
import re
import subprocess
import time
import wave

import requests


class AnnouncementError(ValueError):
    pass


def intent(text):
    return (isinstance(text, str) and len(text) <= 400 and
            bool(re.match(r'^(?:hey )?(?:kyrex[, ]+)?(?:announce (?:in |to |throughout |everywhere)|'
                          r'tell everyone in )', text.strip(), re.I)))


def parse(text, raw):
    try:
        rooms = json.loads(raw)
        if (not isinstance(rooms, dict) or not 1 <= len(rooms) <= 8 or
                any(not re.fullmatch(r'[a-z][a-z0-9]*(?: [a-z0-9]+)*', k) or len(k) > 40
                    or k in ('whole house', 'house', 'everywhere') or not isinstance(v, str)
                    or not re.fullmatch(r'camera\.[a-z0-9_]{1,120}', v) for k, v in rooms.items())
                or len(set(rooms.values())) != len(rooms)):
            raise ValueError
    except (ValueError, TypeError):
        raise AnnouncementError('Check the Home Assistant speaker mapping.') from None

    if not intent(text) or not text.strip().isprintable():
        raise AnnouncementError('Use a single line for your announcement.')
    command = re.sub(r'^(?:hey )?(?:kyrex[, ]+)?', '', text.strip(), flags=re.I)
    match = re.fullmatch(r'(?:announce (?:in |to |throughout )?|tell everyone in )(?:the )?'
                         r'(.+?)(?:[:,] *| that )(.+)', command, re.I)
    if not match:
        raise AnnouncementError('Try “Announce in the living room: Dinner is ready” or “Announce everywhere: Dinner is ready”.')
    room, message = match[1].strip().lower(), match[2].strip()
    if not 1 <= len(message) <= 200:
        raise AnnouncementError('Use 1–200 characters for the spoken message.')
    if room in ('whole house', 'everywhere', 'house'):
        return list(rooms.items()), message
    if room not in rooms:
        raise AnnouncementError('Choose a configured speaker: ' + ', '.join(rooms))
    return [(room, rooms[room])], message


def encode(audio):
    try:
        with wave.open(io.BytesIO(audio)) as wav:
            if (wav.getnchannels() != 1 or wav.getsampwidth() != 2 or
                    not 8000 <= wav.getframerate() <= 48000):
                raise ValueError
            pcm = wav.readframes(40 * wav.getframerate() + 1)
            rate = wav.getframerate()
        if not pcm or len(pcm) > 80 * rate:
            raise ValueError
        result = subprocess.run(
            ['/usr/bin/ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 's16le', '-ar', str(rate),
             '-ac', '1', '-i', 'pipe:0', '-ar', '16000', '-ac', '1', '-c:a', 'aac',
             '-profile:a', 'aac_low', '-b:a', '48k', '-f', 'adts', 'pipe:1'],
            input=pcm, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={}, timeout=10, check=True)
        if not result.stdout:
            raise ValueError
        return result.stdout
    except (wave.Error, EOFError, ValueError, OSError, subprocess.SubprocessError):
        raise AnnouncementError('Could not convert the voice audio. Check FFmpeg and keep speech under 40 seconds.') from None


def post(session, conn, path, payload, timeout):
    audio = isinstance(payload, bytes)
    with session.post(conn.base + '/api/' + path, timeout=(3, timeout), stream=True,
                      proxies={'http': conn.proxy}, allow_redirects=False,
                      headers={'Authorization': 'Bearer ' + conn.token,
                               'Content-Type': 'audio/aac' if audio else 'application/json'},
                      data=payload if audio else json.dumps(payload)) as response:
        return response.status_code, next(response.iter_content(4096), b'') if audio else b''


def play(session, conn, entity, audio, allowed):
    service = 'services/blink_plus/'
    try:
        status, _ = post(session, conn, service + 'start_live_view',
                         {'entity_id': entity, 'seconds': 75}, 20)
    except requests.RequestException:
        return 'could not confirm camera startup'
    if status != 200:
        return f'camera startup HTTP {status}'
    try:
        for _ in range(5):
            time.sleep(3)
            if not allowed():
                return 'cancelled'
            status, body = post(session, conn, 'blink_plus/talk/' + entity, audio, 55)
            # Retry only the exact pre-stream rejection, before audio could be accepted.
            if status == 503 and body.strip() == b'Open live view before talking':
                continue
            if status != 200:
                return f'talk HTTP {status}, delivery unconfirmed'
            result = json.loads(body)
            if isinstance(result, dict) and isinstance(result.get('frames'), int) and result['frames'] > 0:
                return 'audio accepted'
            return 'delivery unconfirmed'
        return 'live view never became ready'
    except (requests.RequestException, json.JSONDecodeError, UnicodeError):
        return 'delivery uncertain, no retry'
    finally:
        try:
            post(session, conn, service + 'stop_live_view', {'entity_id': entity}, 8)
        except requests.RequestException:
            pass  # The server-side hold also expires after 75 seconds.


def announce(conn, text, allowed):
    from voice_speech import VoiceSpeech, SpeechError

    targets, message = parse(text, conn.speakers)
    if not allowed():
        return None
    try:
        audio = encode(VoiceSpeech().speak(conn.owner, message))
    except SpeechError:
        raise AnnouncementError('Check your shared Kyrex voice and speech quota in Voice settings.') from None
    reports = []
    with requests.Session() as session:
        session.trust_env = False
        for room, entity in targets:
            if not allowed():
                reports.append('Remaining rooms cancelled')
                break
            reports.append(room + ' — ' + play(session, conn, entity, audio, allowed))
    return '\n'.join(reports)
