"""Private Kbot child. Inherited pipes only, no tray, pairing file or listener port."""
import json
import os
import queue
import sys
import threading
import uuid

from client import Client, checked_origin
from companion import Controller, spotter
import desktop_actions


class DesktopSession:
    def __init__(self, origin, session):
        self.origin = checked_origin(origin)
        self.session = session

    controls = False

    def desktop(self, text, client, stopped, valid, update):
        action = desktop_actions.parse(text)
        if not action:
            return NotImplemented
        if not self.controls:
            return 'To use desktop controls, stop listening, enable Control this PC in Kbot settings and start again.'
        return desktop_actions.run(action, client, stopped, valid, update)

    def load(self):
        return {'origin': self.origin, 'token': ''}

    def connect(self, saved):
        client = Client(self.origin)
        client.transport.headers.update({
            'Origin': self.origin, 'X-Voice-Client': uuid.uuid4().hex,
            'Cookie': 'session=' + self.session,
        })
        return client


def phase(message):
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


def main():
    import tkinter as tk
    if sys.argv[1:] == ['--self-test']:
        import sounddevice, comtypes
        assert spotter().create_stream() is not None
        desktop_actions.Windows()
        desktop_actions.automation()
        return
    config = json.loads(sys.stdin.buffer.readline(8192))
    account = DesktopSession(config['origin'], config['session'])
    account.controls = config.get('control') is True
    root = tk.Tk()
    root.withdraw()
    reviews = queue.Queue()

    def update(message=None, **extra):
        if message:
            print(phase(message), flush=True)
        if 'review' in extra:
            reviews.put(extra['review'])

    controller = Controller(update, account)
    controller.start(True)

    def watch_parent():
        # Stop or a crashed parent closes the pipe. Never leave a detached mic.
        sys.stdin.buffer.read(1)
        controller.stopped.set()
        controller.thread.join(timeout=1)
        os._exit(0)

    threading.Thread(target=watch_parent, daemon=True).start()

    def refresh():
        if not controller.thread.is_alive():
            root.destroy()
            return
        if not reviews.empty():
            review = reviews.get_nowait()
            try:
                review.show(root)
            except Exception:
                review.finish()
        root.after(100, refresh)

    refresh()
    root.mainloop()
    os._exit(0)


if __name__ == '__main__':
    main()
