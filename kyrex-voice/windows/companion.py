"""Kyrex Voice for Windows. No microphone starts until an explicit user action."""
import kbot_playback
import kbot_listening
import base64
import ctypes
from ctypes import wintypes
import io
import json
import os
# Local wake inference must not initialize runtime telemetry.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
from pathlib import Path
import queue
import re
import sys
import tempfile
import threading
import time
import wave
import webbrowser
import screen_review
from client import Client, VoiceError, VoiceConnectionUnavailable, VoiceTurnBusy, VoiceReplyFailed, command_wav

VERSION = '0.7'
CONTROL_HELP = ('Kbot Control is on. I didn’t recognize that PC command. '
                'Try “Open Notepad” or “Maximize this window.”')


def protect(data, decrypt=False):
    if os.name != 'nt':
        raise VoiceError('The Windows companion requires Windows.')
    class Blob(ctypes.Structure):
        _fields_ = [('length', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))); target = Blob()
    crypt = ctypes.windll.crypt32; kernel = ctypes.windll.kernel32
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise VoiceError('Windows could not unlock the voice pairing. Pair this PC again.')
    try:
        return ctypes.string_at(target.data, target.length)
    finally:
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree(ctypes.cast(target.data, ctypes.c_void_p))


class Account:
    def __init__(self):
        self.directory = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'KyrexVoice'
        self.path = self.directory / 'pairing.json'

    def load(self):
        if not self.path.exists():
            return None
        try:
            value = json.loads(self.path.read_text())
            return {'origin': value['origin'], 'token': protect(base64.b64decode(value['sealed']), True).decode()}
        except (ValueError, KeyError, OSError):
            raise VoiceError('Saved pairing is unavailable. Pair this PC again.') from None

    def save(self, origin, token):
        self.directory.mkdir(parents=True, exist_ok=True)
        value = {'origin': origin, 'sealed': base64.b64encode(protect(token.encode())).decode()}
        with tempfile.NamedTemporaryFile('w', dir=self.directory, delete=False, encoding='utf-8') as out:
            json.dump(value, out); temporary = out.name
        os.replace(temporary, self.path)

    def forget(self):
        self.path.unlink(missing_ok=True)


def assets():
    return Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent)) / 'wake'


def spotter():
    import sherpa_onnx
    root = assets()
    return sherpa_onnx.KeywordSpotter(tokens=str(root / 'tokens.txt'), encoder=str(root / 'encoder.onnx'),
        decoder=str(root / 'decoder.onnx'), joiner=str(root / 'joiner.onnx'), keywords_file=str(root / 'keywords.txt'),
        max_active_paths=32, keywords_threshold=0.19, keywords_score=1.0, num_trailing_blanks=1, num_threads=1)


class ListeningConnection:
    def __init__(self):
        self.healthy = threading.Event(); self.healthy.set()
        self.epoch = 0

    def pause(self):
        self.healthy.clear(); self.epoch += 1


def stop_pc_session(text):
    return bool(re.fullmatch(
        r'(?:kyrex[, ]+|kbot[, ]+)?(?:please )?(?:stop(?: listening| pc control| kbot control)?|'
        r'end (?:the |this )?(?:voice session|pc control|session)|turn off (?:the )?(?:mic|microphone|pc control)|'
        r'mute yourself|go to sleep)(?:,? please)?[.!?]*', ' '.join(text.lower().split())))


class Controller:
    def __init__(self, update, account):
        self.update = update; self.account = account; self.stopped = threading.Event(); self.thread = None
        self._start_lock = threading.Lock()
        self._claim_lock = threading.Lock()
        self.client = None
        self.listening = None
        self.playback = kbot_playback.Playback()

    @property
    def hands_free(self):
        return (getattr(self.account, 'desktop_mode', False) is True
                and getattr(self.account, 'controls', False) is True)

    def stop(self):
        self.stopped.set()
        if os.name == 'nt':
            import winsound
            winsound.PlaySound(None, 0)
        self.update('Stopped. Sent requests can still finish in Chat.')

    def start(self, wake):
        with self._start_lock:
            if self.thread and self.thread.is_alive():
                self.stopped.set()
                if os.name == 'nt':
                    import winsound
                    winsound.PlaySound(None, 0)
            stopped = self.stopped = threading.Event()

            def current_update(*args, **kwargs):
                if self.stopped is stopped:
                    self.update(*args, **kwargs)

            # Keep each runner's client and playback private. A slow finally
            # from the previous request must never close the new microphone.
            runner = Controller(current_update, self.account)
            runner._claim_lock = self._claim_lock
            runner.stopped = stopped
            self.thread = threading.Thread(target=runner.run, args=(wake, stopped), daemon=True)
            self.thread.start()

    def heartbeat(self, client, stopped, connection):
        failed_at = None
        while not stopped.wait(15):
            if failed_at is not None and time.monotonic() - failed_at >= 90:
                stopped.set(); self.update('Voice connection could not recover. Check this PC connection, then Start listening again.', level=0); return
            try:
                client.json('heartbeat')
                if stopped.is_set(): return
                if failed_at is not None:
                    if time.monotonic() - failed_at >= 90:
                        stopped.set(); self.update('Voice connection could not recover. Check this PC connection, then Start listening again.', level=0); return
                    failed_at = None; connection.healthy.set()
                    self.update('Voice connection restored. Waiting for listening to resume.')
            except VoiceConnectionUnavailable:
                if stopped.is_set(): return
                if failed_at is None:
                    failed_at = time.monotonic(); connection.pause()
                self.update('Reconnecting voice… Microphone paused; no request will be resent.', level=0)
            except Exception as error:
                if stopped.is_set(): return
                connection.pause(); stopped.set()
                self.update(str(error) if isinstance(error, VoiceError) else 'The voice session could not be verified. Start listening again.', level=0)
                return

    def run(self, wake, stopped):
        progress = getattr(self.account, 'progress', lambda stage: None)
        client = None
        connection = ListeningConnection()
        failure = 'audio_error'
        try:
            progress('audio_start')
            import numpy as np
            import sounddevice as sd
            failure = 'settings_error'
            progress('settings_start')
            saved = self.account.load()
            if not saved:
                raise VoiceError('Pair this PC from Kyrex Chat → Connections → Voice first.')
            client = (self.account.connect(saved) if hasattr(self.account, 'connect')
                      else Client(saved['origin'], saved['token']))
            self.client = client
            if hasattr(self.account, 'voice_settings'):
                settings = self.account.voice_settings(client)
            else:
                settings = client.json('session', method='GET')['settings']
            self.shared_voice = settings.get('engine') == 'openai'
            if not settings['configured']:
                failure = 'setup_error'
                raise VoiceError('Set up the speech key in Kyrex Chat → Connections → Voice once for all devices.')
            if stopped.is_set(): return
            failure = 'lease_error'
            progress('lease_start')
            with self._claim_lock:
                if stopped.is_set(): return
                client.claim()
            if stopped.is_set(): return
            failure = 'wake_error'
            progress('wake_start')
            threading.Thread(target=self.heartbeat, args=(client, stopped, connection), daemon=True).start()
            hands_free = self.hands_free
            if hands_free and getattr(self.account, 'session_control', False) is True:
                self.listening = kbot_listening.Listening()
            kws = spotter() if wake and not hands_free else None
            first_open = True
            following_up = 0
            queued = None
            while not stopped.is_set():
                if not connection.healthy.is_set():
                    if not wake: raise VoiceError('Connection interrupted. The recording was discarded. Try Talk again when connected.')
                    while not stopped.is_set() and not connection.healthy.wait(.1): pass
                    if stopped.is_set(): return
                    following_up = 0
                epoch = connection.epoch
                if hands_free and first_open:
                    progress('mic_start')
                    first_open = False
                if wake and not hands_free and not following_up:
                    failure = 'wake_error'
                    stream = kws.create_stream()
                    failure = 'mic_error'
                    if first_open:
                        progress('mic_start')
                        first_open = False
                    with sd.RawInputStream(samplerate=16000, channels=1, dtype='int16', blocksize=1600) as mic:
                        self.update('Listening for Kyrex')
                        while not stopped.is_set() and connection.healthy.is_set() and connection.epoch == epoch:
                            data, overflow = mic.read(1600)
                            if stopped.is_set() or not connection.healthy.is_set() or connection.epoch != epoch: break
                            if overflow: raise VoiceError('The microphone fell behind. Stop other recording apps and try again.')
                            samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768
                            self.update(None, level=int(np.max(np.abs(samples)) * 100))
                            stream.accept_waveform(16000, samples)
                            while kws.is_ready(stream):
                                kws.decode_stream(stream)
                            if kws.get_result(stream): break
                if stopped.is_set(): return
                if not connection.healthy.is_set() or connection.epoch != epoch: continue
                failure = 'mic_error'
                if queued is not None and queued[0] == epoch:
                    frames = queued[1]
                else:
                    frames = self.record_command(stopped, following_up, connection)
                queued = None
                if not connection.healthy.is_set() or connection.epoch != epoch:
                    if wake:
                        following_up = 0; continue
                    raise VoiceError('Connection interrupted. The recording was discarded. Try Talk again when connected.')
                if not frames:
                    if stopped.is_set(): return
                    if hands_free:
                        continue
                    if following_up:
                        following_up = 0
                        if wake: continue
                        self.update('Voice off'); break
                    raise VoiceError('No speech was heard. Try Talk now again.')
                if stopped.is_set(): return
                failure = 'transcription_error'
                self.update('Recognizing your request…')
                try:
                    text = client.json('transcribe', data=command_wav(frames), headers={'Content-Type': 'audio/wav'})['text']
                except VoiceError as exc:
                    if hands_free and str(exc).startswith(('No speech was heard.', 'No usable command was recognized.',
                                                            'The speech provider returned no audio or transcript.')):
                        continue
                    raise
                if stopped.is_set(): return
                if not connection.healthy.is_set() or connection.epoch != epoch:
                    raise VoiceError('Connection interrupted before submission. Your recording was discarded; no command was sent.')
                voice_reply = None
                if hands_free:
                    if not text.strip():
                        continue
                    if stop_pc_session(text):
                        stopped.set()
                        self.update('PC listening ended')
                        return
                    accepts = getattr(self.account, 'accepts_command', None)
                    if self.listening:
                        if not self.listening.matches(frames):
                            continue
                        if kbot_listening.words(text) == kbot_listening.TRAIN:
                            sample = kbot_listening.features(frames)
                            if sample is not None and sample[2] >= 18:
                                self.listening.profile = sample
                                voice_reply = 'Voice filter on until you stop listening.'
                            else:
                                voice_reply = 'I need a clearer voice sample. Try again.'
                        elif not self.listening.directed(self.account, text, epoch):
                            continue
                    elif accepts and not accepts(text):
                        continue
                failure = 'request_error'
                self.update('Kyrex is working…', transcript=text)
                desktop = getattr(self.account, 'desktop', None)
                reply = NotImplemented
                if hands_free:
                    phrase = ' '.join(text.casefold().strip(' .?!').split())
                    reply = voice_reply or self.playback.command(phrase, stopped) or NotImplemented
                if desktop and reply is NotImplemented:
                    def desktop_update(message=None, **details):
                        self.update(message, **details)
                        if hands_free and 'review' in details:
                            import kbot_approval
                            kbot_approval.ask(self, details['review'], connection, stop_pc_session)
                    if hands_free and self.listening and not self.playback.enabled:
                        reply, audio = self.interruptible_desktop(
                            desktop, text, client, stopped, connection, epoch, desktop_update)
                        if audio:
                            queued = epoch, audio
                            continue
                        if reply is None:
                            continue
                    else:
                        reply = desktop(text, client, stopped,
                            lambda lease=epoch: connection.healthy.is_set() and connection.epoch == lease, desktop_update)
                # The active PC session owns every turn, including follow-ups.
                # No unhandled command may enter either remote conversation path.
                if reply is NotImplemented and getattr(self.account, 'controls', False) is True:
                    reply = CONTROL_HELP
                failed_turn = False
                try:
                    if reply is NotImplemented and screen_review.requested(text):
                        reply = screen_review.describe(client, stopped,
                            lambda: connection.healthy.is_set() and connection.epoch == epoch, self.update)
                    elif reply is NotImplemented:
                        reply = client.ask(text, stopped)
                except VoiceReplyFailed:
                    # Only a terminal error can return to wake mode. Never
                    # resubmit, re-claim a lease, or open a follow-up on error.
                    if not wake or not hasattr(self.account, 'voice_settings'):
                        raise
                    failed_turn = True
                    reply = 'I couldn’t finish that request. Check Chat before repeating it.'
                if stopped.is_set() or reply is None: return
                if hands_free and reply in (
                    'I moved the pointer there.',
                    'I moved the pointer to the proposed target. Say “click that” to select it.',
                    'I clicked once and the interface changed.',
                    'I used the mouse and the window changed.',
                ):
                    # Keep the follow-up window for “click that” without creating a speech echo.
                    if self.listening:
                        self.listening.remember('', epoch)
                    self.update('Listening for PC commands')
                    continue
                settings = client.json('settings', method='GET')
                if stopped.is_set(): return
                failure = 'speech_error'
                self.update('Preparing the reply…')
                if getattr(self.account, 'desktop_mode', False):
                    self.update(None, spoken_reply=reply)
                self.shared_voice = settings['engine'] == 'openai'
                watch = getattr(self.account, 'watch', None)
                smart = hands_free and watch and watch.mode and not watch.closed.is_set() and watch.turn.live()
                private = hands_free and reply.startswith(('From the preview, ', 'From the feed, '))
                if self.shared_voice and (not private or smart):
                    audio = client.speech(reply)
                    if stopped.is_set(): return
                    self.play(audio, stopped)
                else:
                    self.speak_device(reply, stopped)
                if self.listening:
                    self.listening.remember(reply, epoch)
                if hands_free and stopped.wait(.3):
                    return
                following_up = 0 if failed_turn else settings.get('follow_up_seconds', 8)
                if type(following_up) is not int or following_up not in (8, 15): following_up = 0
                if not wake and not following_up: break
        except Exception as error:
            if not stopped.is_set():
                if hasattr(self.account, 'voice_settings'):
                    if isinstance(error, VoiceTurnBusy):
                        failure = 'turn_busy_error'
                    self.update('Desktop voice stopped', failure=failure)
                else:
                    self.update(str(error) if isinstance(error, VoiceError) else 'Voice could not start or complete. Check microphone access and your voice chat.')
        finally:
            stopped.set()
            self.listening = None
            self.playback.close()
            if client: client.stop()
            self.client = None


    def interruptible_desktop(self, desktop, text, client, stopped, connection, epoch, update):
        """One microphone owner. New speech revokes only the running turn."""
        done, interrupted = threading.Event(), threading.Event()
        gate = threading.Lock()
        pending = []

        def valid():
            return (not interrupted.is_set() and connection.healthy.is_set()
                    and connection.epoch == epoch)

        def onset():
            with gate:
                if done.is_set() or stopped.is_set() or not valid():
                    return False
                interrupted.set()
                return True

        def listen():
            # Short pointer gestures usually finish before we need another stream.
            if done.wait(.32) or stopped.is_set() or not valid():
                return
            try:
                audio = self.record_pc_speech(stopped, connection, onset=onset, finished=done)
                if audio and interrupted.is_set():
                    pending.append(audio)
            except Exception:
                # Never dispatch a partial recording after device failure.
                return

        worker = threading.Thread(target=listen, daemon=True)
        worker.start()

        def finish():
            with gate:
                done.set()
            worker.join()

        def relay(message=None, **details):
            if 'review' in details:
                finish()  # The approval listener takes exclusive ownership.
            if valid():
                update(message, **details)

        try:
            result = desktop(text, client, stopped, valid, relay)
        finally:
            finish()
        if interrupted.is_set():
            # A replacement utterance cannot complete an abandoned draft.
            self.account.pending_action = None
            self.account.last_target = self.account.goal_memory = None
            return None, pending[0] if pending else None
        return result, None

    def record_pc_speech(self, stopped, connection, *, approval=False, onset=None, finished=None):
        """Block until one utterance. Keep only a short local lead-in during silence."""
        from collections import deque
        import numpy as np
        import sounddevice as sd

        epoch = connection.epoch
        deadline = time.monotonic() + 10 if approval else None
        def available():
            return (not stopped.is_set() and connection.healthy.is_set() and connection.epoch == epoch
                    and (deadline is None or time.monotonic() < deadline)
                    and (finished is None or frames or not finished.is_set()))

        lead = deque(maxlen=5)
        frames = []
        attack = quiet = 0
        clear_tail = True
        noise = .002
        with sd.RawInputStream(samplerate=16000, channels=1, dtype='int16', blocksize=1600) as mic:
            if not available():
                return None
            if onset is None:
                self.update('Awaiting voice approval' if approval else 'Listening for PC commands')
            while available():
                data, overflow = mic.read(1600)
                if not available():
                    return None
                if overflow:
                    raise VoiceError('Command recording was interrupted. Try again.')
                block = bytes(data)
                samples = np.frombuffer(block, dtype=np.int16).astype(np.float32) / 32768
                rms = float(np.sqrt(np.mean(samples * samples)))
                # During reduced playback reject steady residual speaker
                # noise without continuously adapting to the user's speech.
                threshold = max(.008, noise * 2.8)
                if self.playback.enabled and self.playback.saved:
                    threshold = max(.012, noise * 2.2)
                voiced = rms >= threshold
                if voiced and not frames:
                    # Require energy beyond a short key impact in each onset block.
                    slices = samples.reshape(10, -1)
                    voiced = np.count_nonzero(np.mean(slices * slices, axis=1) >= (threshold * .5)**2) >= 3
                if not frames:
                    lead.append(block)
                    if not voiced:
                        noise = .95 * noise + .05 * rms
                    attack = attack + 1 if voiced else 0
                    if attack >= 2:
                        if onset is not None and not onset():
                            return None
                        # Only accelerate an already authorized local watch.
                        # No transcript, action or upload before final speech.
                        watch = getattr(self.account, 'watch', None)
                        if not approval and watch and not watch.closed.is_set():
                            watch.turn.speech_until = time.monotonic() + 3
                        frames = list(lead)
                        lead.clear()
                    continue
                frames.append(block)
                # Each block is 100 ms. Keep the longer pause allowance for
                # reviews, playback, soft endings and speakers who hesitate.
                if voiced:
                    if quiet >= 3:
                        clear_tail = False
                    quiet = 0
                else:
                    quiet += 1
                    if rms >= .004:
                        clear_tail = False
                fast = clear_tail and not approval and not self.playback.enabled
                if quiet >= (7 if fast else 9):
                    # Retain 300 ms of padding for transcription. Reviews
                    # always use the original, complete recording.
                    return frames[:-4] if fast else frames
                if len(frames) >= 300:
                    # Never dispatch a truncated instruction or its trailing fragment.
                    frames.clear()
                    clear_tail = True
                    attack = quiet = 0
                    while available() and quiet < 10:
                        data, overflow = mic.read(1600)
                        if overflow:
                            raise VoiceError('Command recording was interrupted. Try again.')
                        samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768
                        quiet = quiet + 1 if np.mean(samples * samples) < .008 ** 2 else 0
                    quiet = 0

    def record_command(self, stopped, follow_up_seconds=0, connection=None):
        if self.hands_free:
            return self.record_pc_speech(stopped, connection)
        import numpy as np
        import sounddevice as sd
        import winsound
        if follow_up_seconds and stopped.wait(.25): return None
        epoch = connection.epoch if connection else None
        def available():
            return not stopped.is_set() and (connection is None or connection.healthy.is_set() and connection.epoch == epoch)
        frames = []; voiced = 0; silence = 0
        wait_frames = (follow_up_seconds or 8) * 10
        if not available(): return None
        winsound.Beep(880, 120)
        with sd.RawInputStream(samplerate=16000, channels=1, dtype='int16', blocksize=1600) as mic:
            if not available(): return None
            self.update('Listening for your follow-up' if follow_up_seconds else 'Speak after the tone')
            for _ in range(300):
                if not available(): return None
                data, overflow = mic.read(1600)
                if not available(): return None
                if overflow: raise VoiceError('Command recording was interrupted. Try again.')
                data = bytes(data); frames.append(data)
                samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768
                self.update(None, level=int(np.max(np.abs(samples)) * 100))
                if np.sqrt(np.mean(samples * samples)) >= 0.008:
                    voiced += 1600; silence = 0
                else: silence += 1600
                if voiced >= 2400 and silence >= 19200: break
                if voiced < 2400 and len(frames) >= wait_frames: return None
        return frames if available() and voiced >= 2400 else None

    def play(self, audio, stopped, *, approval=False):
        import winsound
        with wave.open(io.BytesIO(audio)) as wav:
            duration = wav.getnframes() / wav.getframerate()
        if duration > 120: raise VoiceError('Reply audio was too long. Read it in Chat.')
        with tempfile.TemporaryDirectory(prefix='kyrex-voice-') as directory:
            path = Path(directory) / 'reply.wav'; path.write_bytes(audio)
            if stopped.is_set(): return
            self.update('Review the window on your PC.' if approval else 'Speaking the reply')
            winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC)
            stopped.wait(duration + .1)
            winsound.PlaySound(None, 0)

    def speak_device(self, text, stopped, *, approval=False):
        import comtypes
        import comtypes.client
        comtypes.CoInitialize()
        try:
            speaker = comtypes.client.CreateObject('SAPI.SpVoice')
            self.update('Review the window on your PC.' if approval else 'Speaking the reply')
            if stopped.is_set(): return
            speaker.Speak(text, 17)  # Async plain text. Never parse page content as SAPI XML.
            while not speaker.WaitUntilDone(100):
                if stopped.is_set(): speaker.Speak('', 3); break
        finally:
            comtypes.CoUninitialize()


def main():
    import tkinter as tk
    from tkinter import ttk, messagebox
    from concurrent.futures import ThreadPoolExecutor
    import pystray
    from PIL import Image, ImageDraw
    account = Account(); events = queue.Queue(); executor = ThreadPoolExecutor(max_workers=1)
    root = tk.Tk(); root.title('Kyrex Voice v' + VERSION); root.geometry('480x540')
    status = tk.StringVar(value='Voice off'); transcript = tk.StringVar(); origin = tk.StringVar(value='https://chat.kyrex.dev'); code = tk.StringVar(); level = tk.IntVar()
    try:
        saved = account.load()
        if saved: origin.set(saved['origin']); status.set('Paired. Start listening or Talk now.')
    except VoiceError as error: status.set(str(error))
    controller = Controller(lambda value=None, **extra: events.put((value, extra)), account)
    def task(function):
        def run():
            try: function()
            except Exception as error: events.put((str(error) if isinstance(error, VoiceError) else 'Pairing failed. Generate a new code in Kyrex Chat.', {}))
        executor.submit(run)
    def pair():
        try: client = Client(origin.get())
        except VoiceError as error: status.set(str(error)); return
        pairing = code.get(); code.set('')
        def run():
            value = client.pair(pairing); account.save(client.origin, value['device_token']); events.put(('Paired. Start listening or Talk now.', {}))
        task(run)
    def open_chat(settings=False):
        from client import checked_origin
        try: webbrowser.open(checked_origin(origin.get()) + ('/?settings=voice' if settings else '/'))
        except VoiceError as error: status.set(str(error))
    frame = ttk.Frame(root, padding=20); frame.pack(fill='both', expand=True)
    ttk.Label(frame, text='Kyrex Voice · PC & phone', font=('Segoe UI', 17)).pack(anchor='w')
    ttk.Label(frame, text='Say Kyrex, wait for the tone, then speak.\nAfter replies, wait for the beep to continue.\nWake audio stays on this PC. Command audio goes\nto your shared speech provider.', wraplength=430).pack(anchor='w', pady=12)
    ttk.Label(frame, textvariable=status, wraplength=430, font=('Segoe UI', 11)).pack(anchor='w', pady=8)
    ttk.Progressbar(frame, maximum=100, variable=level).pack(fill='x')
    ttk.Label(frame, textvariable=transcript, wraplength=430).pack(anchor='w', pady=8)
    ttk.Label(frame, text='Kyrex HTTPS server').pack(anchor='w'); ttk.Entry(frame, textvariable=origin).pack(fill='x')
    ttk.Label(frame, text='Pairing code from Connections → Voice → Pair Windows PC').pack(anchor='w', pady=(10, 0)); ttk.Entry(frame, textvariable=code, show='•').pack(fill='x')
    ttk.Button(frame, text='Link this PC', command=pair).pack(fill='x', pady=5)
    row = ttk.Frame(frame); row.pack(fill='x', pady=6)
    ttk.Button(row, text='Start listening', command=lambda: controller.start(True)).pack(side='left', expand=True, fill='x')
    ttk.Button(row, text='Talk now', command=lambda: controller.start(False)).pack(side='left', expand=True, fill='x')
    ttk.Button(row, text='Stop', command=controller.stop).pack(side='left', expand=True, fill='x')
    ttk.Button(frame, text='Shared voice settings', command=lambda: open_chat(True)).pack(fill='x', pady=4)
    ttk.Button(frame, text='Open Kyrex Chat', command=open_chat).pack(fill='x', pady=4)
    def forget():
        controller.stop(); account.forget(); status.set('Pairing removed. Disconnect this PC in Chat to revoke it.')
    ttk.Button(frame, text='Forget pairing', command=forget).pack(fill='x', pady=4)
    image = Image.new('RGBA', (64, 64), '#181828'); ImageDraw.Draw(image).text((19, 13), 'K', fill='#bdacff', stroke_width=1)
    def show(): root.after(0, lambda: (root.deiconify(), root.lift()))
    def quit_app(): controller.stop(); icon.stop(); root.after(0, root.destroy); executor.shutdown(wait=False, cancel_futures=True)
    icon = pystray.Icon('KyrexVoice', image, 'Kyrex Voice — stopped', pystray.Menu(
        pystray.MenuItem('Open Kyrex Voice', lambda *_: show(), default=True),
        pystray.MenuItem('Start listening', lambda *_: controller.start(True)),
        pystray.MenuItem('Talk now', lambda *_: controller.start(False)),
        pystray.MenuItem('Stop listening', lambda *_: controller.stop()),
        pystray.MenuItem('Quit', lambda *_: quit_app())))
    threading.Thread(target=icon.run, daemon=True).start()
    root.protocol('WM_DELETE_WINDOW', root.withdraw)
    ttk.Button(frame, text='Hide to tray', command=root.withdraw).pack(fill='x', pady=4)
    def refresh():
        while True:
            try: value, extra = events.get_nowait()
            except queue.Empty: break
            if value:
                status.set(value); icon.title = ('Kyrex Voice — ' + value)[:120]
            if 'transcript' in extra: transcript.set('Last heard: ' + extra['transcript'][:300])
            if 'review' in extra:
                try:
                    extra['review'].show(root)
                except Exception:
                    extra['review'].finish()
            if 'level' in extra: level.set(extra['level'])
        root.after(100, refresh)
    refresh(); root.mainloop()


if __name__ == '__main__':
    if '--self-test' in sys.argv:
        import numpy, sounddevice, sherpa_onnx, tkinter, pystray, PIL, comtypes
        payload = b'test-only-voice-pairing'
        assert protect(protect(payload), True) == payload
        engine = spotter(); assert engine.create_stream() is not None
        result = Path(sys.argv[sys.argv.index('--self-test') + 1])
        result.write_text('Windows DPAPI, wake model, audio, tray and UI imports passed; no microphone opened.')
    else:
        main()
