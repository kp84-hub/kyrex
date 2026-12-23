import sys
import threading
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desktop_actions as actions
import pointer_control as pointer
from kbot_worker import DesktopSession


def control(name, x=20, hidden=False, password=False):
    return NS(CurrentName=name, CurrentIsOffscreen=hidden, CurrentIsPassword=password,
              CurrentBoundingRectangle=NS(left=x, top=10, right=x+20, bottom=30), CurrentHelpText='')


def tree(*children):
    return NS(FindAll=lambda *_: NS(Length=len(children), GetElement=children.__getitem__))


def page(*items):
    doc = tree(*items)
    doc.CurrentName = 'ChatGPT - Test'
    doc.CurrentIsOffscreen = False
    return tree(doc)


def test_site_and_named_pointer_utterances():
    for text in ['Open Facebook', 'Take me to Facebook.', 'Can you pull up face book in my browser?']:
        assert actions.parse(text) == actions.Action('site', 'facebook')
    for text in ['Move the mouse over to the dot icon on the ChatGPT page.',
                 'Hover over Dot on ChatGPT', 'Please point to the Dot button on the Chat GPT page']:
        assert actions.parse(text) == actions.Action('point', 'dot', 'chatgpt')
    for text in ['do not open Facebook', 'open facebook.com.evil', 'how do I open facebook?',
                 'open facebook and post this', 'move the mouse over to Dot and click it']:
        assert actions.parse(text) is None


def test_site_requires_control_and_live_lease(monkeypatch):
    session = DesktopSession('https://example.org', 'test')
    start = Mock()
    monkeypatch.setattr(actions.os, 'startfile', start, raising=False)
    desktop = actions.Windows.__new__(actions.Windows)
    monkeypatch.setattr(actions, 'Windows', lambda: desktop)
    session.desktop_mode = True
    stop = threading.Event()
    client = Mock()
    args = ('open Facebook', client, stop, lambda: True, Mock())
    assert 'enable' in session.desktop(*args)
    start.assert_not_called()
    session.controls = True
    session.desktop(*args)
    client.json.assert_called_once_with('heartbeat')
    start.assert_called_once_with('https://www.facebook.com/')
    stop.set()
    session.desktop(*args)
    start.assert_called_once()


def test_visible_unique_target_only():
    api = Mock()
    target = control('Dot')
    root = page(control('Dot', 5, True), control('Dot', 80, password=True), control('Dot settings'), target)
    assert pointer.locate(root, api, 'dot', 'chatgpt', lambda: True) == ((30, 20), target)
    with pytest.raises(pointer.TargetError, match='More than one'):
        pointer.locate(page(target, control('Dot', 40)), api, 'dot', 'chatgpt', lambda: True)
    with pytest.raises(pointer.TargetError, match='page'):
        pointer.locate(root, api, 'dot', 'facebook', lambda: True)
    with pytest.raises(pointer.TargetError, match='visible'):
        pointer.locate(root, api, 'missing', 'chatgpt', lambda: True)


@pytest.mark.parametrize('interrupt', [False, True])
def test_pointer_motion_yields_to_manual_input(monkeypatch, interrupt):
    monkeypatch.setitem(sys.modules, 'comtypes', Mock())
    monkeypatch.setattr(pointer.time, 'sleep', lambda *_: None)
    api = Mock()
    api.ElementFromHandle.return_value = page(control('Dot'))
    desktop = Mock()
    desktop.identity.return_value = (7, 2, 3)
    ui = desktop.ui
    ui.WindowFromPhysicalPoint.return_value = 7
    ui.GetAncestor.return_value = 7
    position = [0, 0]
    def read(buf):
        buf._obj.x, buf._obj.y = position
        return True
    def write(x, y):
        position[:] = [x + int(interrupt), y]
        return True
    ui.GetPhysicalCursorPos.side_effect = read
    ui.SetPhysicalCursorPos.side_effect = write
    reply = pointer.point(desktop, actions.Action('point', 'dot', 'chatgpt'),
                          (7, 2, 3), lambda: True, lambda: (None, api))
    if interrupt:
        assert 'You have' in reply
        ui.SetPhysicalCursorPos.assert_called_once()
    else:
        assert position == [30, 20]
        assert 'moved' in reply
    ui.SendInput.assert_not_called()


@pytest.mark.parametrize('interrupt', ['stop', 'takeover', 'focus'])
def test_adaptive_glide_interruption(monkeypatch, interrupt):
    import kbot_input as controls
    desktop, turn = Mock(), Mock()
    desktop.identity.return_value = (7, 2, 3)
    position = [0, 0]
    monkeypatch.setattr(controls, 'cursor', lambda _: tuple(position))
    monkeypatch.setattr(controls.time, 'sleep', lambda _: None)

    def write(x, y):
        position[:] = [x, y]
        if interrupt == 'stop':
            turn.live.return_value = False
        elif interrupt == 'focus':
            desktop.identity.return_value = (8, 2, 3)
        else:
            position[0] += 1
        return True

    desktop.ui.SetPhysicalCursorPos.side_effect = write
    with pytest.raises(pointer.TargetError):
        controls.glide(desktop, (7, 2, 3), turn, (1800, 200))
    desktop.ui.SetPhysicalCursorPos.assert_called_once()
    desktop.ui.SendInput.assert_not_called()
