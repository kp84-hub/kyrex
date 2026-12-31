"""Private Kbot child. Inherited pipes only, no tray, pairing file or listener port."""
import json
import os
import queue
import re
import time
import sys
import threading
import uuid

from client import Client, checked_origin
from companion import CONTROL_HELP, Controller, spotter
import kbot_plan
import kbot_actions
import desktop_actions
import screen_review


class DesktopSession:
    def __init__(self, origin, session):
        self.origin = checked_origin(origin)
        self.session = session

    planning = False
    controls = False
    desktop_mode = False

    def accepts_command(self, text):
        """Filter ambient transcripts before publishing a turn or consulting a planner."""
        phrase = kbot_plan.request(text)
        if not phrase or re.fullmatch(r'[\[(]?(?:(?:keyboard|typing|mouse|clicking|background) )?(?:clicks?|clicking|noise|sounds?|typing|music|silence)[\])]?', phrase):
            return False
        if re.match(r'^(?:hey )?(?:kyrex|kbot)[, ]+', text.strip(), re.I):
            return True
        pending = getattr(self, 'pending_action', None)
        if pending and time.monotonic() < pending[0]:
            return True
        if kbot_plan.local_plan(text):
            return True
        if re.match(r'^(?:open|launch|click|tap|press|hit|scroll|switch|move|drag|point|play|pause|'
                    r'search|navigate|visit|browse|type|email|send|compose|draft|write|select|'
                    r'maximize|minimize|restore|close|resize|focus|watch|mute|unmute|'
                    r'(?:make|create|add) (?:me )?(?:a |the )?(?:new )?folder|'
                    r'(?:start|stop|enable|disable|turn on|turn off) video mode|video mode|'
                    r'go to|pull up|take me to|help|what can (?:you do|i say))\b', phrase):
            return True
        if getattr(self, 'feed_context', None) and re.match(r'^(?:keep |check |any more|how about|what about|read |look for)', phrase):
            return True
        return bool((getattr(self, 'goal_memory', None) or getattr(self, 'window_context', None))
                    and (kbot_plan.kbot_task.FOLLOW.fullmatch(phrase) or phrase in ('make it bigger', 'make it smaller')))

    def desktop(self, text, client, stopped, valid, update):
        if not self.desktop_mode and screen_review.requested(text):
            return 'Chat only is on. Stop listening and select Kbot Control to review your current window.'
        action = desktop_actions.parse(text)
        if not (self.desktop_mode and self.controls):
            self.pending_action = self.created_folder = None
            self.last_target = self.feed_context = self.window_context = None
            if not action:
                return NotImplemented
            return 'To use desktop controls, stop listening, enable PC actions and select Kbot Control.'
        if client is None and screen_review.requested(text):
            self.last_target = self.feed_context = self.window_context = None
            return 'For a shared window review, stop PC control and choose Review only.'
        if client is not None and stopped is not None and valid:
            result = kbot_actions.handle(self, text, client, stopped, valid, update)
            if result is not None:
                return result
        if action and (action.kind in ('button', 'close') or (action.kind == 'type' and getattr(self, 'session_control', False) is not True) or client is None):
            self.last_target = self.feed_context = self.window_context = None
            return desktop_actions.run(action, client, stopped, valid, update)
        return kbot_plan.run(self, text, client, stopped, valid, update, CONTROL_HELP)

    def load(self):
        return {'origin': self.origin, 'token': ''}

    def voice_settings(self, client):
        # The desktop worker never displays conversation history. Avoid loading
        # recent turns and attachments just to determine voice readiness.
        return client.json('settings', method='GET', headers={'Connection': 'close'})

    def connect(self, saved):
        client = Client(self.origin)
        mode = ('control' if self.controls else 'review') if self.desktop_mode else 'chat'
        client.transport.headers['X-Kbot-Mode'] = mode
        client.transport.headers.update({
            'Origin': self.origin, 'X-Voice-Client': uuid.uuid4().hex,
            'Cookie': 'session=' + self.session, 'Accept-Encoding': 'identity',
        })
        return client


def phase(message):
    if message == 'Awaiting voice approval':
        return 'approval'
    if message == 'PC listening ended':
        return 'off'
    if message.startswith(('Listening for', 'Speak after')):
        return 'listening'
    if message.startswith('Review the window'):
        return 'review'
    if message.startswith('Vision Bot'):
        return 'looking'
    if message.startswith('Speaking'):
        return 'speaking'
    if message.startswith(('Kyrex is working', 'Recognizing', 'Preparing')):
        return 'thinking'
    if message.startswith(('Reconnecting', 'Voice connection restored')):
        return 'connecting'
    return 'error'


def startup_check():
    """Exercise packaged HTTP preparation and JSON handling without a network or mic."""
    from requests import Response
    from requests.adapters import BaseAdapter
    session = DesktopSession('https://example.invalid', 'synthetic')
    client = session.connect(session.load())
    calls = []

    class Offline(BaseAdapter):
        def send(self, request, **kwargs):
            calls.append((request.method, request.path_url))
            assert request.headers['Cookie'] == 'session=synthetic'
            assert request.headers['Origin'] == session.origin
            assert len(request.headers['X-Voice-Client']) == 32
            reply = Response()
            reply.status_code = 200
            reply._content = (b'{"configured":true}' if request.method == 'GET'
                              else b'{"lease":"synthetic-lease"}')
            reply._content_consumed = True
            return reply

    client.transport.mount('https://', Offline())
    assert session.voice_settings(client)['configured']
    client.claim()
    assert client.lease == 'synthetic-lease'
    assert calls == [('GET', '/api/voice/settings'), ('POST', '/api/voice/listen')]


def check_pipe():
    """Keep stdin open like Kbot. No real cookie, network, mic or review."""
    import subprocess
    cmd = [sys.executable]
    if not getattr(sys, 'frozen', False):
        cmd.append(__file__)
    with subprocess.Popen(cmd + ['--startup-probe'], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        try:
            child.stdin.write(b'{"origin":"https://example.invalid","session":"synthetic"}\n')
            child.stdin.flush()
            child.wait(timeout=30)
            phases = child.stdout.read().splitlines()
            if child.returncode or phases != [b'pipe_ready', b'audio_start', b'settings_start', b'setup_error']:
                raise RuntimeError('Worker startup pipe check failed')
        finally:
            if child.poll() is None:
                child.kill()


def wait_for_parent_close():
    """After the single config frame, EOF or any extra byte means stop."""
    if sys.platform != 'win32':
        sys.stdin.buffer.read(1)
        return
    # A blocking CRT stdin read can hold a descriptor lock during Windows
    # runtime startup or shutdown. Observe the pipe without consuming data.
    import ctypes
    import msvcrt
    import time
    from ctypes import wintypes
    peek = ctypes.WinDLL('kernel32', use_last_error=True).PeekNamedPipe
    peek.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                     wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD)
    peek.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    available = wintypes.DWORD()
    while peek(handle, None, 0, None, ctypes.byref(available), None):
        if available.value:
            return
        time.sleep(.1)


def main():
    import kbot_native
    kbot_native.initialize_worker()
    if sys.argv[1:] == ['--self-test']:
        import sounddevice, comtypes
        from windows_capture import WindowsCapture
        from pycaw.utils import AudioUtilities
        assert callable(WindowsCapture) and callable(AudioUtilities.GetAllSessions)
        assert spotter().create_stream() is not None
        startup_check()
        check_pipe()
        desktop_actions.Windows()
        desktop_actions.automation()
        return
    config = json.loads(sys.stdin.buffer.readline(8192))
    account = DesktopSession(config['origin'], config['session'])
    account.desktop_mode = config.get('desktop') is True
    account.controls = account.desktop_mode and config.get('control') is True
    # Native Start binds this grant to this worker. Stop destroys the worker.
    account.session_control = account.controls
    account.planning = account.controls and config.get('planning') is True
    if sys.argv[1:] == ['--startup-probe']:
        account.voice_settings = lambda client: {'configured': False}
    print('pipe_ready', flush=True)
    account.progress = lambda stage: print(stage, flush=True)
    reviews = queue.Queue()

    pending_caption = None

    def update(message=None, **extra):
        nonlocal pending_caption
        if account.controls and extra.get('watch_state') in ('on', 'off', 'changed', 'cloud'):
            print('watch:' + extra['watch_state'], flush=True)
        if account.desktop_mode and isinstance(extra.get('spoken_reply'), str):
            pending_caption = extra['spoken_reply'][:2400]
        if message == 'Speaking the reply' and pending_caption:
            print('caption:' + json.dumps(pending_caption, ensure_ascii=True), flush=True)
            pending_caption = None
        if message:
            print(extra.get('failure') or phase(message), flush=True)
        if 'review' in extra:
            reviews.put(extra['review'])

    controller = Controller(update, account)
    controller.start(True)

    def watch_parent():
        # Stop or a crashed parent closes the pipe. Never leave a detached mic.
        try:
            wait_for_parent_close()
        finally:
            controller.stopped.set()
            controller.thread.join(timeout=1)
            os._exit(0)

    threading.Thread(target=watch_parent, daemon=True).start()

    # Stay on the main thread for Tk, but only initialize it for an actual review.
    root = None
    while controller.thread.is_alive():
        if root is not None:
            root.update()
        try:
            review = reviews.get(timeout=.1)
        except queue.Empty:
            continue
        try:
            if root is None:
                import tkinter as tk
                root = tk.Tk()
                root.withdraw()
            review.show(root)
        except Exception:
            review.finish()
    if root is not None:
        root.destroy()
    os._exit(0)


if __name__ == '__main__':
    main()
