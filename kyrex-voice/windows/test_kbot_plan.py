"""Exercise the actual PC session, with only native IO and the advisory provider faked."""
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock
import sys
from pathlib import Path
import threading
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desktop_actions as desktop
from kbot_worker import DesktopSession
import kbot_plan as plan
import kbot_ui as ui
import pointer_control as pointer


@pytest.fixture
def pc():
    session = DesktopSession('https://example.org', 'synthetic')
    session.desktop_mode = session.controls = True
    client = Mock()
    def say(text):
        return session.desktop(text, client, threading.Event(), lambda: True, Mock())
    yield NS(say=say, session=session, client=client)
    client.ask.assert_not_called()


def test_open_and_maximize_and_stop_at_uncertain_step(pc, monkeypatch):
    replies = iter(['Notepad is in front.', 'Window maximized.', 'Unable to verify.'])
    def native(*args, plan):
        reply = next(replies)
        plan.expected_window = None if 'Unable' in reply else (1, 2, 3)
        return reply
    run = Mock(side_effect=native)
    monkeypatch.setattr(desktop, 'run', run)
    assert 'maximized' in pc.say('Open Notepad, then maximize it.')
    assert [c.args[0].value for c in run.call_args_list] == ['notepad', 'maximize']
    assert 'Unable' in pc.say('Open Notepad and maximize it')
    assert run.call_count == 3


def test_suggestion_is_checked_and_reviewed_before_execution(pc, monkeypatch):
    review = Mock(return_value=True)
    monkeypatch.setattr(plan.kbot_review, 'confirm', review)
    run = Mock(return_value='Calculator is in front.')
    monkeypatch.setattr(desktop, 'run', run)
    pc.client.json.side_effect = lambda path, **kw: {'steps':['open Calculator']} if path == 'kbot-advice' else {}
    pc.say('Find me something to do quick arithmetic with')
    assert [call.args[1] for call in review.call_args_list] == ['Plan once', 'Run these steps']
    run.assert_called_once()
    review.return_value = False
    pc.say('Find me a place to do arithmetic')
    run.assert_called_once()
    assert not plan.suggested_steps({'steps':['open Facebook', 'type into Notepad: secret']})
    assert not plan.suggested_steps({'steps':['open cmd.exe']})
    assert not plan.suggested_steps({'steps':['scroll down'] * 6})


def test_followup_is_bound_short_lived_and_consumed(pc, monkeypatch):
    perform = Mock(return_value=('Pointed.', ('target', False), (1, 2, 3)))
    monkeypatch.setattr(ui, 'perform', perform)
    pc.say('Point to the Settings button')
    remembered = pc.session.last_target
    assert remembered.action.value == 'settings'
    pc.say('Now click that.')
    assert perform.call_args.args[1] is remembered
    assert perform.call_args.args[0] == desktop.Action('click', 'settings')
    assert 'Which' in pc.say('Click that')
    pc.say('Point to Settings')
    pc.session.last_target.expires = 0
    assert 'Which' in pc.say('Click it')
    assert perform.call_count == 3


def node(number=1, name='Settings'):
    return NS(CurrentName=name, CurrentHelpText='', CurrentControlType=50000,
              CurrentBoundingRectangle=NS(left=20, top=30, right=50, bottom=60),
              CurrentIsPassword=False, CurrentIsOffscreen=False, CurrentIsEnabled=True,
              GetRuntimeId=lambda: [42, number], GetCurrentPattern=Mock())


def context(monkeypatch, item):
    win = Mock()
    win.identity.return_value = (1, 2, 3)
    win.foreground.return_value = 1
    win.ui.WindowFromPhysicalPoint.return_value = 3
    win.ui.GetAncestor.return_value = 1
    root = Mock(CurrentName='Page')
    root.FindAll.return_value = NS(Length=1, GetElement=lambda i: item)
    api = Mock()
    api.ElementFromHandle.return_value = root
    monkeypatch.setattr(ui, 'connection', lambda: nullcontext((win, Mock(), api)))
    monkeypatch.setattr(ui, 'snapshot', lambda *_: lambda *args: Image.new('RGB',(40, 40),'blue'))
    monkeypatch.setattr(pointer, 'glide', Mock(return_value='I moved the pointer there.'))
    return win, root


def test_visual_match_requires_exact_crops_and_followup_click(pc, monkeypatch):
    item = node(name='')
    win, root = context(monkeypatch, item)
    review = Mock(return_value=True)
    monkeypatch.setattr(plan.kbot_review, 'confirm', review)
    pc.client.json.side_effect = lambda path, **kw: {'index':1} if path == 'kbot-advice' else {}
    invoke = item.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke
    invoke.side_effect = lambda: setattr(root, 'CurrentName', 'Settings panel')
    assert 'moved' in pc.say('Point to the gear icon')
    assert review.call_args.args[1] == 'Share icons once'
    import base64
    advice = next(c for c in pc.client.json.call_args_list if c.args[0] == 'kbot-advice')
    assert base64.b64decode(advice.kwargs['json']['image']) == review.call_args.args[2]
    assert 'clicked once' in pc.say('Now click that')
    assert review.call_args.args[1] == 'Click once'
    invoke.assert_called_once()


@pytest.mark.parametrize('case', ['other window', 'replaced', 'cancel', 'offscreen', 'lease lost', 'unchanged'])
def test_click_stops_safely(pc, monkeypatch, case):
    item = node()
    win, root = context(monkeypatch, item)
    invoke = item.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke
    pc.say('Point to Settings')
    if case == 'other window':
        win.identity.return_value = (4, 5, 6)
    if case == 'replaced':
        item.GetRuntimeId = lambda: [43, 2]
    if case == 'offscreen':
        item.CurrentIsOffscreen = True
    if case == 'lease lost':
        pc.client.json.side_effect = ValueError
    monkeypatch.setattr(plan.kbot_review, 'confirm', lambda *_: case != 'cancel')
    monkeypatch.setattr(desktop, 'wait_for', lambda check, *_: check())
    reply = pc.say('Now click that and then scroll down')
    assert not pc.session.last_target
    if case == 'unchanged':
        assert 'couldn’t verify' in reply
        invoke.assert_called_once()
    else:
        invoke.assert_not_called()


def test_scroll_repeats_only_the_verified_direction(pc, monkeypatch):
    item = node()
    context(monkeypatch, item)
    pattern = Mock(CurrentVerticalScrollPercent=10)
    pattern.Scroll.side_effect = lambda *_: setattr(pattern, 'CurrentVerticalScrollPercent',
                                                     pattern.CurrentVerticalScrollPercent + 20)
    monkeypatch.setattr(ui, 'scrollable', lambda *_: (item, pattern))
    assert pc.say('Scroll down') == 'Scrolled down.'
    assert pc.say('Again') == 'Scrolled down.'
    assert pattern.Scroll.call_count == 2
    assert pattern.Scroll.call_args.args == (2, 3)
    item.CurrentName = 'Other area'
    assert 'changed' in pc.say('Again')
    assert pattern.Scroll.call_count == 2


def test_multi_step_dictation_is_one_reviewed_payload():
    assert plan.local_plan('Open Notepad and then type: Call Sam and then click Submit!') == [
        desktop.Action('open', 'notepad'), desktop.Action('type', 'Call Sam and then click Submit!')]


def test_unapproved_visual_request_never_sends_image(pc, monkeypatch):
    context(monkeypatch, node(name=''))
    monkeypatch.setattr(plan.kbot_review, 'confirm', lambda *_: False)
    assert 'Cancelled' in pc.say('Point at the star icon')
    assert all(call.args[0] == 'heartbeat' for call in pc.client.json.call_args_list)
    assert pc.session.last_target is None


def test_changed_preview_never_invokes(pc, monkeypatch):
    item = node()
    context(monkeypatch, item)
    monkeypatch.setattr(plan.kbot_review, 'confirm', lambda *_: True)
    colors = iter(['red', 'blue'])
    def snap(*_):
        image = Image.new('RGB', (40, 40), next(colors))
        return lambda *args: image
    monkeypatch.setattr(ui, 'snapshot', snap)
    assert 'cancelled' in pc.say('Click Settings')
    item.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke.assert_not_called()


def test_scroll_until_then_click_uses_found_control_and_verifies_menu(pc, monkeypatch):
    item = node()
    context(monkeypatch, item)
    pane = node(9, 'Page')
    scroll = Mock(CurrentVerticalScrollPercent=0)
    pane.FindAll = Mock(side_effect=[NS(Length=0), NS(Length=1, GetElement=lambda i: item)])
    scroll.Scroll.side_effect = lambda *_: setattr(scroll, 'CurrentVerticalScrollPercent', 20)
    monkeypatch.setattr(ui, 'scrollable', lambda *_: (pane, scroll))
    monkeypatch.setattr(plan.kbot_review, 'confirm', lambda *_: True)
    menu = item.GetCurrentPattern.return_value.QueryInterface.return_value
    menu.CurrentExpandCollapseState = 0
    menu.Invoke.side_effect = lambda: setattr(menu, 'CurrentExpandCollapseState', 1)
    assert pc.say('Scroll down until you see Settings') == 'I found settings.'
    scroll.Scroll.assert_called_once()
    assert 'clicked once' in pc.say('Now click that.')
    menu.Invoke.assert_called_once()


def test_verified_app_window_cannot_be_replaced_between_steps(pc, monkeypatch):
    opened = (10, 20, 30)
    replacement = (11, 20, 30)
    first = Mock(verified_window=opened)
    first.target.return_value = ()
    first.perform.return_value = 'Notepad is in front.'
    second = Mock()
    second.identity.return_value = replacement
    second.target.return_value = replacement
    monkeypatch.setattr(desktop, 'Windows', Mock(side_effect=[first, second]))
    assert 'window changed' in pc.say('Open Notepad and maximize it')
    second.perform.assert_not_called()


@pytest.mark.parametrize('inside_page,host,ok', [
    (False, 'https://www.facebook.com/', True),
    (True, 'https://www.facebook.com/', False),
    (False, 'https://www.facebook.com.example.com', False),
    (False, 'http://facebook.com/', False),
])
def test_browser_address_must_belong_to_browser(pc, monkeypatch, inside_page, host, ok):
    field = node(name='Address and search bar')
    field.GetCurrentPattern.return_value.QueryInterface.return_value.CurrentValue = host
    win, root = context(monkeypatch, field)
    win.process.return_value = 'chrome.exe'
    root.CurrentControlType = 50032
    api = Mock()
    api.ElementFromHandle.return_value = root
    api.ControlViewWalker.GetParentElement.return_value = NS(CurrentControlType=50030) if inside_page else root
    api.CompareElements.side_effect = lambda a, b: a is b
    monkeypatch.setattr(ui, 'connection', lambda: nullcontext((win, Mock(), api)))
    monkeypatch.setattr(desktop, 'wait_for', lambda check, *_: check())
    monkeypatch.setattr(desktop, 'run', Mock(return_value='I asked your browser to open facebook.'))
    perform = Mock(return_value=('Scrolled down.', (), (1, 2, 3)))
    monkeypatch.setattr(ui, 'perform', perform)
    reply = pc.say('Open Facebook then scroll down')
    assert ('verified the facebook address' in reply) == ok
    assert perform.call_count == int(ok)
