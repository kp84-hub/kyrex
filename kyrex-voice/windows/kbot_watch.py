"""Opt-in, in-memory foreground change detection. No network work in sampler."""
import base64
import os
import threading
from PIL import Image, ImageChops, ImageStat

import kbot_ui as ui
from pointer_control import TargetError


class Watch:
    def __init__(self, identity, turn, initial):
        self.identity = identity
        self.turn = turn
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.previous = self.latest = None
        self.record(initial)

    def close(self):
        with self.lock:
            if not self.closed.is_set():
                self.closed.set()
                self.previous = self.latest = None
                self.turn.update(None, watch_state='off')

    def record(self, frame):
        image = frame.copy()
        image.thumbnail((1000, 720))
        with self.lock:
            if self.closed.is_set():
                return
            if self.latest is not None and self.latest.size == image.size:
                diff = ImageChops.difference(self.latest, image).convert('L')
                if ImageStat.Stat(diff).mean[0] < 1 and sum(diff.histogram()[48:]) < 350:
                    return
            self.previous, self.latest = self.latest, image
            if self.previous:
                self.turn.update(None, watch_state='changed')

    def sample(self):
        try:
            desktop = ui.native.Windows()
            while not self.closed.wait(.85) and self.turn.live():
                # A worker-owned Tk confirmation temporarily takes focus. Never
                # capture it, and never follow focus to a different application.
                if desktop.identity()[1] == os.getpid():
                    continue
                self.record(ui.snapshot(desktop, self.identity, self.turn).image)
        except Exception:
            pass
        finally:
            self.close()

    def compare(self, turn):
        desktop = ui.native.Windows()
        ui.ensure(desktop, self.identity, turn)
        with self.lock:
            if self.closed.is_set() or not self.turn.live():
                raise TargetError('Watching ended. Say “watch this window” to restart.')
            if not self.previous:
                return 'I haven’t detected a significant change yet.'
            left, right = self.previous, self.latest
        pair = Image.new('RGB', (left.width + right.width + 6, max(left.height, right.height)))
        pair.paste(left)
        pair.paste(right, (left.width + 6, 0))
        pair.thumbnail((1600, 1000))
        for q in (87, 70, 50, 35):
            raw = ui.jpeg(pair, q)
            if len(raw) <= 525000:
                break
        else:
            raise TargetError('Make the window smaller before comparing.')
        turn.confirm('Send these two views to Groq once to explain the change?', 'Compare once', raw)
        ui.refocus(desktop, self.identity, turn)
        if self.closed.is_set() or not self.turn.live():
            raise TargetError('Watching ended.')
        result = turn.advice({'task':'look','text':'Compare the earlier view on the left with the later view on the right. What changed?',
                              'image':base64.b64encode(raw).decode('ascii')})
        ui.ensure(desktop, self.identity, turn)
        answer = result.get('answer')
        if not isinstance(answer, str) or not answer.isprintable() or not 1 <= len(answer) <= 800:
            raise TargetError('I couldn’t compare the views.')
        with self.lock:
            if self.latest is right:
                self.previous = None
                self.turn.update(None, watch_state='on')
        return 'From the preview, ' + answer


def execute(session, command, turn):
    previous = getattr(session, 'watch', None)
    if command == 'compare':
        if not previous or previous.closed.is_set():
            return 'Say “watch this window” first.'
        return previous.compare(turn)
    if previous:
        previous.close()
    if command == 'stop':
        return 'Watching is off. I cleared the pictures.'
    desktop = ui.native.Windows()
    identity = desktop.identity()
    frame = ui.snapshot(desktop, identity, turn)
    raw, _ = ui.scene(frame, [])
    turn.confirm('Watch this window locally until you switch windows or say stop watching? '
                 'I keep two recent views in memory, including new tabs within this window.', 'Watch window', raw)
    ui.refocus(desktop, identity, turn)
    session.watch = Watch(identity, turn, ui.snapshot(desktop, identity, turn).image)
    turn.update(None, watch_state='on')
    threading.Thread(target=session.watch.sample, daemon=True).start()
    return 'Watching locally. My green indicator changes to gold when the view changes. Ask what changed.'
