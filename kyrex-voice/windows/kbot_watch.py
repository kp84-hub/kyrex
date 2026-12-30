"""Opt-in, in-memory foreground change detection. No network work in sampler."""
import base64
import os
import threading
import kbot_cloud
import kbot_capture
from PIL import Image, ImageChops

import kbot_ui as ui
from pointer_control import TargetError


def changed(left, right):
    if left.size != right.size or left.mode != right.mode:
        return True
    # Count once. A small high-contrast control can change without affecting
    # the overall mean. This signal is only for local history, never approval.
    hist = ImageChops.difference(left, right).convert('L').histogram()
    return (sum(hist[96:]) >= 64 or sum(hist[48:]) >= 350
            or sum(i*n for i, n in enumerate(hist)) >= left.width*left.height)


class Watch:
    def __init__(self, identity, turn, initial):
        self.mode = None
        self.identity = identity
        self.turn = turn
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.changed_event = threading.Event()
        self.previous = self.latest = None
        self.record(initial)

    def ready_to_share(self, turn, desktop):
        if (self.closed.is_set() or not self.turn.live() or not turn.live()
                or desktop.identity() != self.identity):
            raise TargetError('Window sharing ended.')

    def close(self):
        with self.lock:
            if not self.closed.is_set():
                self.closed.set()
                self.previous = self.latest = None
                self.turn.update(None, watch_state='off')

    def record(self, frame):
        scale = min(1, 800/frame.width, 540/frame.height)
        image = frame.resize((max(1, int(frame.width*scale)), max(1, int(frame.height*scale))),
                             Image.Resampling.BILINEAR)
        with self.lock:
            if self.closed.is_set():
                return
            if self.latest is not None and not changed(self.latest, image):
                return
            self.previous, self.latest = self.latest, image
            if self.previous:
                self.changed_event.set()
                self.turn.update(None, watch_state='cloud' if self.mode else 'changed')

    def sample(self):
        try:
            desktop = ui.native.Windows()
            try:
                kbot_capture.stream(desktop, self.identity, self.turn,
                                    lambda origin, image: self.record(image), self.closed)
                return
            except (ImportError, OSError, RuntimeError, TargetError):
                # Older Windows releases may not support Graphics Capture.
                ui.ensure(desktop, self.identity, self.turn)
            while not self.closed.wait(1.25) and self.turn.live():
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
        if not kbot_cloud.approved(turn, desktop, self.identity):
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
                self.turn.update(None, watch_state='cloud' if self.mode else 'on')
        return 'From the preview, ' + answer


def execute(session, command, turn):
    previous = getattr(session, 'watch', None)
    if command == 'compare':
        if not previous or previous.closed.is_set():
            return 'Say “watch this window” first.'
        return previous.compare(turn)
    if previous:
        previous.close()
        turn.watch = None
        session.watch = None
    if command == 'stop':
        return 'Watching is off. I cleared the pictures.'
    desktop = ui.native.Windows()
    identity = desktop.identity()
    frame = ui.snapshot(desktop, identity, turn)
    raw, _ = ui.scene(frame, [])
    mode = None
    if command in ('auto','groq','opencode'):
        mode, label = kbot_cloud.choice(turn, command)
        ui.ensure(desktop, identity, turn)
        turn.confirm(label + ' for this window, including new tabs? Unfamiliar speech may share a view. I can read and scroll pages, follow links, use navigation controls and type and submit searches without asking again. '
                     'Replies may go to your speech service. Say stop vision or switch windows to end.',
                     'Start smart vision', raw)
    else:
        turn.confirm('Watch this window locally until you switch windows or say stop watching? '
                     'I keep two recent views in memory, including new tabs within this window.', 'Watch window', raw)
    ui.refocus(desktop, identity, turn)
    session.watch = Watch(identity, turn, ui.snapshot(desktop, identity, turn).image)
    session.watch.mode = mode
    turn.update(None, watch_state='cloud' if mode else 'on')
    threading.Thread(target=session.watch.sample, daemon=True).start()
    if mode:
        return 'Smart vision is on for this window. Say stop vision to end sharing.'
    return 'Watching locally. My green indicator changes to gold when the view changes. Ask what changed.'
