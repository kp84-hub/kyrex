"""Check the capture-to-pointer boundary without inspecting the user's desktop."""
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import sys
from unittest.mock import Mock

from PIL import Image, ImageGrab
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kbot_input
import kbot_plan
import kbot_ui as ui
from pointer_control import TargetError


@pytest.fixture
def window(monkeypatch):
    desktop = Mock()
    api = desktop.ui
    desktop.identity.return_value = (101, os.getpid() + 1, 7)
    api.IsIconic.return_value = False
    api.GetWindowDpiAwarenessContext.return_value = 0x100000001
    api.active = 0x100000002
    api.origin = (-1320, 46)
    api.physical = api.logical = (480, 320)

    def switch(context):
        previous, api.active = api.active, context
        return previous

    def size(hwnd, out):
        out._obj.right, out._obj.bottom = api.physical if api.active == -3 else api.logical
        return True

    def position(hwnd, out):
        assert api.active == -3
        out._obj.x, out._obj.y = api.origin
        return True

    api.SetThreadDpiAwarenessContext.side_effect = switch
    api.GetClientRect.side_effect = size
    api.ClientToScreen.side_effect = position
    api.GetWindowRect.side_effect = AssertionError('Outside frame is not the captured area')

    def grab(*, window):
        assert api.active == 0x100000001 and window == 101
        image = Image.new('RGB', api.logical, 'black')
        image.paste('red', (120, 80, 360, 240))
        return image

    monkeypatch.setattr(ImageGrab, 'grab', Mock(side_effect=grab))
    yield desktop
    assert api.active == 0x100000002


@pytest.mark.parametrize('physical', [(480, 320), (600, 400), (720, 480), (960, 640)])
def test_client_area_maps_to_physical_cursor_and_crop(window, physical):
    window.ui.physical = physical
    view = ui.snapshot(window, window.identity(), Mock())
    assert view.origin == (-1320, 46)
    assert view.image.size == physical
    cx, cy = -1320 + physical[0]//2, 46 + physical[1]//2
    step, = kbot_plan.local_plan('Move the mouse to the center')
    assert step.kind == 'mouse' and step.app == 'move'
    assert kbot_input.point_for(step.value, view, window, None, None, None) == (cx, cy)
    assert view((cx, cy, cx+1, cy+1)).getpixel((0, 0)) == (255, 0, 0)
    assert view((-1320, 46, -1319, 47)).getpixel((0, 0)) == (0, 0, 0)
    with pytest.raises(TargetError, match='outside'):
        view((-1320, 45, -1319, 47))
    ImageGrab.grab.assert_called_once_with(window=101)


@pytest.mark.parametrize('change', ['move', 'resize', 'scale', 'focus', 'wrong image', 'stopped'])
def test_untrusted_frame_never_moves_pointer(window, change):
    turn = Mock()
    api = window.ui
    api.origin = (0, 0)

    def changed(**kwargs):
        if change == 'move':
            api.origin = (1, 0)
        elif change == 'resize':
            api.logical = (490, 320)
        elif change == 'scale':
            api.physical = (600, 400)
        elif change == 'focus':
            window.identity.return_value = (800, 9, 10)
        elif change == 'stopped':
            turn.live.return_value = False
        return Image.new('RGB', (481 if change == 'wrong image' else 480, 320))

    ImageGrab.grab.side_effect = changed
    with pytest.raises(TargetError):
        ui.snapshot(window, window.identity(), turn)
    api.SetPhysicalCursorPos.assert_not_called()
    api.SendInput.assert_not_called()
    ImageGrab.grab.assert_called_once_with(window=101)


def test_minimized_or_own_window_not_captured(window):
    original = window.identity()
    window.identity.return_value = (101, os.getpid(), 7)
    with pytest.raises(TargetError, match='isolate'):
        ui.snapshot(window, window.identity(), Mock())
    window.identity.return_value = original
    window.ui.IsIconic.return_value = True
    with pytest.raises(TargetError):
        ui.snapshot(window, window.identity(), Mock())
    ImageGrab.grab.assert_not_called()


def test_movement_uses_negative_monitor_and_scaled_client(window, monkeypatch):
    from contextlib import nullcontext
    api = window.ui
    api.physical = (720, 480)
    api.GetAsyncKeyState.return_value = 0
    api.WindowFromPhysicalPoint.return_value = 101
    api.GetAncestor.return_value = 101
    window.process.return_value = 'chrome.exe'
    monkeypatch.setattr(ui, 'connection', lambda: nullcontext((window, Mock(), Mock())))
    pos = [-1200, 180]
    monkeypatch.setattr(kbot_input, 'cursor', lambda _: tuple(pos))

    def move(x, y):
        pos[:] = x, y
        return True

    api.SetPhysicalCursorPos.side_effect = move
    turn = Mock(expected_window=None)
    for command, expected in [('Move the mouse to the center', [-960, 286]),
                              ('Move the mouse right 100 pixels', [-860, 286])]:
        step, = kbot_plan.local_plan(command)
        kbot_input.execute(step, turn)
        assert pos == expected
    api.SendInput.assert_not_called()


def test_capture_error_restores_thread_context(window):
    ImageGrab.grab.side_effect = OSError('No image')
    with pytest.raises(OSError):
        ui._capture(window, window.identity(), Mock())
    assert window.ui.active == 0x100000002


@pytest.mark.skipif(sys.platform != 'win32', reason='Uses a native Windows frame')
def test_real_framed_window_matches_pillow_client_size():
    # A hidden synthetic window exercises the actual pinned Pillow and Win32
    # APIs on the Windows runner. No desktop screenshot or input injection.
    api = c.WinDLL('user32')
    api.CreateWindowExW.restype = w.HWND
    handle = api.CreateWindowExW(0, 'STATIC', 'Kbot test', 0x00CF0000,
                                 50, 60, 480, 320, None, None, None, None)
    assert handle
    hwnd = w.HWND(handle)
    try:
        api.GetWindowDpiAwarenessContext.restype = w.HANDLE
        with ui._dpi_context(api, api.GetWindowDpiAwarenessContext(hwnd)):
            origin, physical, size = ui._geometry(api, hwnd)
            assert ImageGrab.grab(window=handle).size == size
        with ui._dpi_context(api, -3):
            outer = w.RECT()
            assert api.GetWindowRect(hwnd, c.byref(outer))
            assert origin[1] > outer.top
            assert physical[1] < outer.bottom - outer.top
    finally:
        api.DestroyWindow(hwnd)


@pytest.mark.parametrize('failure', ['black', 'white', 'exception'])
def test_bad_capture_recovers_same_handle(window, monkeypatch, failure):
    import kbot_capture
    if failure == 'exception':
        ImageGrab.grab.side_effect = OSError()
    else:
        ImageGrab.grab.side_effect = lambda **_: Image.new('RGB', (480,320), failure)
    replacement = Image.new('RGB', (480,320))
    replacement.paste('white', (10,10,150,150))
    def capture(desktop, identity, turn, deliver, closed, *, once):
        assert desktop is window and identity == window.identity() and once
        deliver(window.ui.origin, replacement)
    monkeypatch.setattr(kbot_capture, 'stream', capture)
    view = ui.snapshot(window, window.identity(), Mock())
    assert view.origin == window.ui.origin
    assert view.image is replacement
    ImageGrab.grab.assert_called_once_with(window=101)


def test_blank_recovery_never_falls_back_to_whole_screen(window, monkeypatch):
    import kbot_capture
    black = Image.new('RGB', (480,320))
    ImageGrab.grab.side_effect = lambda **_: black
    monkeypatch.setattr(kbot_capture, 'stream',
                        lambda d,i,t,deliver,*a,**kw: deliver((0,0),black))
    turn = Mock()
    with pytest.raises(TargetError, match='No picture'):
        ui.snapshot(window, window.identity(), turn)
    ImageGrab.grab.assert_called_once_with(window=101)
    turn.advice.assert_not_called()


def test_native_capture_only_binds_hwnd_and_crops_bgra(window, monkeypatch):
    import kbot_capture
    import numpy as np
    module = Mock()
    capture = module.WindowsCapture.return_value
    monkeypatch.setitem(sys.modules, 'windows_capture', module)
    handlers = {}
    capture.event.side_effect = lambda fn: handlers.setdefault(fn.__name__, fn)
    pixels = np.zeros((320,480,4), dtype=np.uint8)
    pixels[20:100,20:100,2] = 255
    def run():
        handlers['on_frame_arrived'](Mock(width=480,height=320,frame_buffer=pixels),Mock())
        return Mock()
    capture.start_free_threaded.side_effect = run
    result = []
    import threading
    kbot_capture.stream(window,window.identity(),Mock(),lambda o,i: result.append((o,i)),
                        threading.Event(),once=True)
    assert len(result) == 1
    pixels[:,:,:] = 0
    assert result[0][1].getpixel((50,50)) == (255,0,0)
    assert module.WindowsCapture.call_args.kwargs == {
        'window_hwnd':101,'cursor_capture':False,'minimum_update_interval':100}
