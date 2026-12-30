"""Handle-only Windows Graphics Capture. No monitor or title-based fallback."""
import ctypes as c
from ctypes import wintypes as w
import os
import threading
import time
import kbot_native

from PIL import Image
from pointer_control import TargetError


def blank(image):
    # Test before adding any colored annotations. Uniform protected/black
    # surfaces can otherwise look like valid numbered control previews.
    probe = image.resize((96, 54), Image.Resampling.BOX)
    return all(hi - lo <= 2 for lo, hi in probe.getextrema())


def region(api, handle, size, origin, physical):
    """Accept only an exact client, DWM visible frame or full window match."""
    if size == physical:
        return (0, 0, *size)
    rect = w.RECT()
    dwm = c.WinDLL('dwmapi')
    frames = []
    if dwm.DwmGetWindowAttribute(handle, 9, c.byref(rect), c.sizeof(rect)) == 0:
        frames.append((rect.left, rect.top, rect.right, rect.bottom))
    if api.GetWindowRect(handle, c.byref(rect)):
        frames.append((rect.left, rect.top, rect.right, rect.bottom))
    matches = set()
    for x, y, right, bottom in frames:
        if (right-x, bottom-y) != size:
            continue
        left, top = origin[0]-x, origin[1]-y
        if 0 <= left <= size[0]-physical[0] and 0 <= top <= size[1]-physical[1]:
            matches.add((left, top, left+physical[0], top+physical[1]))
    if len(matches) != 1:
        raise TargetError('I couldn’t map the captured content to this window.')
    return matches.pop()


def stream(desktop, identity, turn, deliver, closed, *, once=False):
    """Keep the native mapped buffer inside its callback. Dispose on lease/focus loss."""
    import kbot_ui as ui
    from windows_capture import WindowsCapture
    ui.ensure(desktop, identity, turn)
    if identity[1] == os.getpid():
        raise TargetError('I can’t capture Kbot itself.')
    capture = WindowsCapture(window_hwnd=identity[0], cursor_capture=False,
                             minimum_update_interval=100 if once else 250)
    done = threading.Event()
    state = {'last':-1.0, 'ok':False, 'failed':False}
    api = desktop.ui
    handle = w.HWND(identity[0])

    @capture.event
    def on_frame_arrived(frame, capture_control):
        try:
            if closed.is_set() or not turn.live() or done.is_set():
                done.set()
                return
            now = time.monotonic()
            until = getattr(turn, 'speech_until', None)
            speaking = not once and isinstance(until, (int, float)) and now < until
            if not once and now - state['last'] < (.22 if speaking else .45):
                return
            state['last'] = now
            if desktop.identity()[1] == os.getpid() and not once:
                return
            ui.ensure(desktop, identity, turn)
            with ui._dpi_context(api, -3):
                origin, size, _ = ui._geometry(api, handle)
                box = region(api, handle, (frame.width, frame.height), origin, size)
                # In watch mode retain just a reduced view. Avoid converting
                # every pixel of a 4K window into a Python image on each event.
                stride = 1 if once else max(1, max(size)//800)
                image = Image.fromarray(kbot_native.rgb(frame.frame_buffer, box, stride))
                if (origin, size) != ui._geometry(api, handle)[:2]:
                    raise TargetError('The window moved.')
            ui.ensure(desktop, identity, turn)
            if blank(image):
                if state['ok']:
                    state['failed'] = True
                    done.set()
                return
            if not closed.is_set():
                deliver(origin, image)
                state['ok'] = True
                if once:
                    done.set()
        except Exception:
            state['failed'] = True
            done.set()

    @capture.event
    def on_closed():
        done.set()

    control = capture.start_free_threaded()
    try:
        deadline = time.monotonic() + 2.5
        while not done.wait(.1) and not closed.is_set() and turn.live():
            if not state['ok'] and time.monotonic() >= deadline:
                break
            if not once and desktop.identity()[1] == os.getpid():
                continue
            ui.ensure(desktop, identity, turn)
    finally:
        done.set()
        control.stop()
    if state['failed'] or not state['ok']:
        raise TargetError('Windows could not supply a clear view.')


def recover(desktop, identity, turn):
    import kbot_ui as ui
    ui.ensure(desktop, identity, turn)
    result = []
    try:
        stream(desktop, identity, turn, lambda o, im: result.append((o, im)), threading.Event(), once=True)
        ui.ensure(desktop, identity, turn)
        if len(result) == 1 and not blank(result[0][1]):
            return result[0]
    except Exception:
        pass
    raise TargetError('I can’t see this window clearly. No picture was shared. Try another window.')
