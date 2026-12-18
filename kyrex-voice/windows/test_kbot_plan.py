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
    assert 'enable Groq' in pc.say('Find me something to do quick arithmetic with')
    pc.client.json.assert_not_called()
    pc.session.planning = True
    pc.say('Find me something to do quick arithmetic with')
    assert [call.args[1] for call in review.call_args_list] == ['Run these steps']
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


def snapshot(color='blue'):
    def crop(bounds, margin=0):
        return crop.image.crop(bounds)
    crop.image = Image.new('RGB', (640, 400), color)
    crop.origin = (0, 0)
    return crop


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
    monkeypatch.setattr(ui, 'snapshot', lambda *_: snapshot())
    monkeypatch.setattr(pointer, 'glide', Mock(return_value='I moved the pointer there.'))
    return win, root


def test_visual_match_requires_reviewed_scene_and_followup_click(pc, monkeypatch):
    item = node(name='')
    win, root = context(monkeypatch, item)
    review = Mock(return_value=True)
    monkeypatch.setattr(plan.kbot_review, 'confirm', review)
    pick = Mock(return_value='analyze')
    monkeypatch.setattr(plan.kbot_review, 'pick', pick)
    pc.client.json.side_effect = lambda path, **kw: {'index':1} if path == 'kbot-advice' else {}
    invoke = item.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke
    invoke.side_effect = lambda: setattr(root, 'CurrentName', 'Settings panel')
    assert 'moved' in pc.say('Point to the gear icon')
    pick.assert_not_called()
    assert review.call_args.args[1] == 'Find visually'
    import base64
    advice = next(c for c in pc.client.json.call_args_list if c.args[0] == 'kbot-advice')
    assert base64.b64decode(advice.kwargs['json']['image']).startswith(b'\xff\xd8')
    assert advice.kwargs['json']['task'] == 'scene'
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
    monkeypatch.setattr(plan.kbot_review, 'pick', lambda *_: None)
    assert 'Cancelled' in pc.say('Point at the star icon')
    assert all(call.args[0] == 'heartbeat' for call in pc.client.json.call_args_list)
    assert pc.session.last_target is None


def test_changed_preview_never_invokes(pc, monkeypatch):
    item = node()
    context(monkeypatch, item)
    monkeypatch.setattr(plan.kbot_review, 'confirm', lambda *_: True)
    colors = iter(['red', 'blue'])
    def snap(*_):
        return snapshot(next(colors))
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


@pytest.mark.parametrize('mode', ['local', 'uncertain', 'offline', 'wrong index'])
def test_dot_click_stays_local_unless_window_sharing_approved(pc, monkeypatch, mode):
    item = node(name='')
    _, root = context(monkeypatch, item)
    picker = Mock(side_effect=[1] if mode == 'local' else ['analyze', 1])
    monkeypatch.setattr(plan.kbot_review, 'pick', picker)
    review = Mock(return_value=True)
    monkeypatch.setattr(plan.kbot_review, 'confirm', review)
    def advice(path, **kw):
        if path == 'kbot-advice':
            assert kw['json']['task'] == 'scene' and kw['json']['text'] == 'dot'
            if mode == 'offline':
                raise ValueError
            return {'index': 2 if mode == 'wrong index' else 0}
        return {}
    pc.client.json.side_effect = advice
    invoke = item.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke
    invoke.side_effect = lambda: setattr(root, 'CurrentName', 'Dot opened')
    if mode == 'local':
        assert 'moved' in pc.say('Show numbered controls for Dot')
        assert all(c.args[0] == 'heartbeat' for c in pc.client.json.call_args_list)
        assert picker.call_count == 1 and picker.call_args.args[3] is False
        assert 'clicked once' in pc.say('Now click that')
        invoke.assert_called_once()
    else:
        reply = pc.say('Click on DOT.')
        assert 'clicked once' not in reply
        assert review.call_args.args[1] == 'Find visually'
        picker.assert_not_called()
        invoke.assert_not_called()


def test_target_by_automation_id_and_nested_image(pc, monkeypatch):
    item = node(name='My assistant')
    item.CurrentAutomationId = 'sidebarDotButton'
    _, root = context(monkeypatch, item)
    api = Mock()
    api.ElementFromHandle.return_value = root
    win = ui.connection().__enter__()[0]
    parent = node(2, 'Assistant')
    api.CompareElements.return_value = False
    api.ControlViewWalker.GetParentElement.return_value = parent
    item.GetCurrentPattern.side_effect = ValueError
    monkeypatch.setattr(ui, 'connection', lambda: nullcontext((win, Mock(), api)))
    monkeypatch.setattr(plan.kbot_review, 'confirm', lambda *_: True)
    monkeypatch.setattr(plan.kbot_review, 'pick', lambda *_: pytest.fail('unnecessary window sharing'))
    invoke = parent.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke
    invoke.side_effect = lambda: setattr(root, 'CurrentName', 'New panel')
    assert 'clicked once' in pc.say('Click on Dot')
    invoke.assert_called_once()


def test_scene_selection_honors_offsets_nested_targets_and_ambiguous_boxes():
    crop = snapshot()
    crop.origin = (-800, 100)
    raw, boxes = ui.scene(crop, [(-790,110,-740,160), (-780,120,-750,150)])
    assert boxes == [(10,10,60,60),(20,20,50,50)]
    assert plan.kbot_review.hit(boxes, 23, 24) == 2
    assert plan.kbot_review.hit(boxes*2, 23, 24) is None
    assert plan.kbot_review.hit(boxes, 2, 3) is None


def test_navigation_uses_visible_link_before_search(pc, monkeypatch):
    item = node(name='NC Triangle')
    _, root = context(monkeypatch, item)
    monkeypatch.setattr(plan.kbot_review, 'confirm', lambda _, button, *args: button == 'Click once')
    invoke = item.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke
    invoke.side_effect = lambda: setattr(root, 'CurrentName', 'NC Triangle')
    assert 'clicked once' in pc.say('Can you navigate to NC Triangle?')
    invoke.assert_called_once()


def test_search_review_binds_query_and_does_not_follow_instructions(pc, monkeypatch):
    import kbot_navigation
    context(monkeypatch, node(name='Something else'))
    launch = Mock()
    monkeypatch.setattr(kbot_navigation.os, 'startfile', launch, raising=False)
    review = Mock(return_value=False)
    monkeypatch.setattr(plan.kbot_review, 'confirm', review)
    wait = Mock()
    monkeypatch.setattr(ui, 'wait_site', wait)
    assert 'Cancelled' in pc.say('Can you navigate to NC Triangle NIDO BST Restux?')
    launch.assert_not_called()
    assert 'nc triangle nido bst restux' in review.call_args.args[0]
    review.return_value = True
    assert 'search results' in pc.say('Navigate to NC Triangle on Facebook')
    launch.assert_called_once_with('https://www.facebook.com/search/top/?q=nc+triangle')
    assert wait.call_args.kwargs['expected_search'] == launch.call_args.args[0]
    assert not plan.suggested_steps({'steps':['navigate to arbitrary words']})
    assert not plan.local_plan('do not navigate to Facebook')
    assert plan.local_plan('Navigate to Notepad') == [desktop.Action('open', 'notepad')]


def test_local_alias_reused_only_for_matching_window_control_and_pixels(pc, monkeypatch):
    item = node(name='')
    win, root = context(monkeypatch, item)
    pick = Mock(return_value=1)
    monkeypatch.setattr(plan.kbot_review, 'pick', pick)
    for _ in range(2):
        assert 'moved' in pc.say('Show numbered controls for Dot')
    pick.assert_called_once()
    monkeypatch.setattr(ui, 'snapshot', lambda *_: snapshot('green'))
    assert 'moved' in pc.say('Show numbered controls for Dot')
    assert pick.call_count == 2
    root.CurrentName = 'Another page'
    assert 'moved' in pc.say('Show numbered controls for Dot')
    assert pick.call_count == 3
    assert all(c.args[0] == 'heartbeat' for c in pc.client.json.call_args_list)


def smart_window(pc, monkeypatch, item):
    win, root = context(monkeypatch, item)
    win.process.return_value = 'chrome.exe'
    win.ui.GetAsyncKeyState.return_value = 0
    _, _, api = ui.connection().__enter__()
    pc.session.watch = NS(identity=win.identity(), mode='groq', closed=threading.Event(),
                          turn=NS(live=lambda: True), close=Mock(), ready_to_share=Mock())
    review = Mock(return_value=False)
    monkeypatch.setattr(plan.kbot_review, 'confirm', review)
    monkeypatch.setattr(plan.kbot_input, 'cursor', lambda _: pointer.glide.call_args.args[5:7])
    return win, root, api, review


def test_search_field_tracks_reflow_and_focus_without_review(pc, monkeypatch):
    edit = node(name='Search YouTube')
    edit.CurrentControlType = 50004
    edit.SetFocus = Mock()
    _, root, api, review = smart_window(pc, monkeypatch, edit)
    omnibox = node(2, 'Address and search bar')
    omnibox.CurrentControlType = 50004
    choices = [node(3, 'Search bar'), omnibox, edit]
    root.FindAll.return_value = NS(Length=3, GetElement=choices.__getitem__)
    api.GetFocusedElement.return_value = edit
    api.CompareElements.side_effect = lambda a,b: a is b
    def reflow(*args):
        edit.CurrentBoundingRectangle.right = 300
        return 'I moved the pointer there.'
    pointer.glide.side_effect = reflow
    assert 'moved' in pc.say('Move it to the search bar.')
    assert pointer.glide.call_count == 2
    assert pointer.glide.call_args.args[5:7] == (160, 45)
    edit.CurrentBoundingRectangle.left = 80
    assert 'focused' in pc.say('Now click it.')
    assert pointer.glide.call_args.args[5:7] == (190, 45)
    edit.SetFocus.assert_called_once()
    review.assert_not_called()


def test_smart_youtube_title_with_metadata_and_conjunction(pc, monkeypatch):
    from urllib.parse import urlsplit
    link = node(name='Cats and Dogs | Best moments by Pet Channel 123,456 views 12 minutes ago')
    link.CurrentControlType = 50005
    _, root, api, review = smart_window(pc, monkeypatch, link)
    root.CurrentName = 'Home - YouTube'
    root.CurrentIsOffscreen = False
    all_links = root.FindAll.return_value
    root.FindAll.side_effect = [NS(Length=1, GetElement=lambda i: root), all_links]
    monkeypatch.setattr(ui, 'browser_location', lambda *_: urlsplit('https://www.youtube.com/'))
    invoke = link.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke
    invoke.side_effect = lambda: setattr(root, 'CurrentName', 'Cats and Dogs - YouTube')
    assert 'clicked once' in pc.say('Click on the YouTube video called Cats and Dogs.')
    invoke.assert_called_once()
    review.assert_not_called()


def test_smart_rejects_ambiguous_titles(pc, monkeypatch):
    from urllib.parse import urlsplit
    links = [node(1, 'Cats and Dogs episode one'), node(2, 'Cats and Dogs episode two')]
    for link in links:
        link.CurrentControlType = 50005
    links[1].CurrentBoundingRectangle.bottom = 160
    _, root, _, review = smart_window(pc, monkeypatch, links[0])
    root.CurrentName = 'YouTube'
    root.CurrentIsOffscreen = False
    root.FindAll.side_effect = [NS(Length=1, GetElement=lambda i: root), NS(Length=2, GetElement=links.__getitem__)]
    monkeypatch.setattr(ui, 'browser_location', lambda *_: urlsplit('https://www.youtube.com/'))
    assert 'Several videos' in pc.say('Play Cats and Dogs on YouTube')
    pointer.glide.assert_not_called()
    review.assert_not_called()


@pytest.mark.parametrize('condition', ['closed', 'sensitive', 'wrong window', 'takeover'])
def test_smart_stops_or_reviews(pc, monkeypatch, condition):
    item = node(name='Delete' if condition == 'sensitive' else 'Settings')
    win, _, _, review = smart_window(pc, monkeypatch, item)
    if condition == 'closed':
        pc.session.watch.closed.set()
    elif condition == 'wrong window':
        win.identity.return_value = (7,8,9)
        win.ui.GetAncestor.return_value = 7
    elif condition == 'takeover':
        monkeypatch.setattr(plan.kbot_input, 'cursor', lambda _: (100,100))
    reply = pc.say('Click ' + item.CurrentName)
    item.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke.assert_not_called()
    if condition in ('closed','sensitive'):
        review.assert_called_once()
    else:
        assert 'pointer' in reply or 'window changed' in reply
        review.assert_not_called()


def test_smart_search_text_and_enter_without_second_approval(pc, monkeypatch):
    edit = node(name='Search')
    edit.CurrentControlType = 50004
    win, _, api, review = smart_window(pc, monkeypatch, edit)
    api.GetFocusedElement.return_value = edit
    value = edit.GetCurrentPattern.return_value.QueryInterface.return_value
    value.CurrentIsReadOnly = False
    value.CurrentValue = ''
    value.SetValue.side_effect = lambda text: setattr(value, 'CurrentValue', text)
    send = Mock()
    monkeypatch.setattr(plan.kbot_input, 'send', send)
    monkeypatch.setattr(plan.kbot_input, 'changed', Mock())
    assert 'verified' in pc.say('Type here: Cats and Dogs')
    assert value.CurrentValue == 'Cats and Dogs'
    assert 'pressed' in pc.say('Press Enter')
    send.assert_called_once()
    review.assert_not_called()


def test_smart_youtube_visual_title_fallback(pc, monkeypatch):
    from urllib.parse import urlsplit
    link = node(name='Watch video')
    link.CurrentControlType = 50005
    _, root, _, review = smart_window(pc, monkeypatch, link)
    root.CurrentName = 'YouTube'
    root.CurrentIsOffscreen = False
    monkeypatch.setattr(ui, 'browser_location', lambda *_: urlsplit('https://www.youtube.com/'))
    rows = root.FindAll.return_value
    root.FindAll.side_effect = [NS(Length=1, GetElement=lambda i: root), rows, rows]
    pc.client.json.side_effect = lambda path, **kw: {'index':1} if path == 'kbot-advice' else {}
    invoke = link.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke
    invoke.side_effect = lambda: setattr(root, 'CurrentName', 'Puppies - YouTube')
    assert 'clicked once' in pc.say('Click on the video titled Puppies')
    data = [c.kwargs['json'] for c in pc.client.json.call_args_list if c.args[0] == 'kbot-advice']
    assert len(data) == 1 and 'puppies' in data[0]['text'] and data[0]['route'] == 'groq'
    invoke.assert_called_once()
    review.assert_not_called()
