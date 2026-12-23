from pathlib import Path
import sys
import threading
from unittest.mock import Mock, MagicMock
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import companion
from kbot_worker import DesktopSession, phase


def pc():
    session = DesktopSession('https://example.org', 'test')
    session.desktop_mode = session.controls = True
    return session


def test_hands_free_idle_longer_than_follow_up_and_noise(monkeypatch):
    import sounddevice
    silence = bytes(3200)
    voice = b'\x00\x04' * 1600
    blocks = [silence]*250 + [voice] + [silence]*20 + [voice]*4 + [silence]*9
    stream = MagicMock()
    stream.__enter__.return_value.read.side_effect = [(b, False) for b in blocks]
    monkeypatch.setattr(sounddevice, 'RawInputStream', lambda **_: stream)
    controller = companion.Controller(Mock(), pc())
    result = controller.record_command(threading.Event(), 8, companion.ListeningConnection())
    # Clear speech ends after seven quiet blocks. Only three go to transcription.
    assert stream.__enter__.return_value.read.call_count == len(blocks) - 2
    assert result == [silence]*3 + [voice]*4 + [silence]*3
    assert stream.__exit__.called


def test_pc_no_wake_or_timeout_or_chat_and_stop_by_voice(monkeypatch):
    session = pc()
    client = Mock()
    session.connect = lambda _: client
    session.desktop = Mock(return_value='Done.')
    settings = {'configured': True, 'engine': 'device', 'follow_up_seconds': 0}
    client.json.side_effect = [settings, {'text':'Open Facebook'}, settings,
                               companion.VoiceError('No usable command was recognized. Try again.'),
                               {'text':'Scroll down'}, settings, {'text':'Stop listening.'}]
    monkeypatch.setattr(companion, 'spotter', lambda: pytest.fail('no wake word in PC mode'))
    controller = companion.Controller(Mock(), session)
    controller.heartbeat = Mock()
    controller.speak_device = Mock()
    controller.record_pc_speech = Mock(return_value=[bytes(3200)])
    controller.run(True, threading.Event())
    assert [call.args[0] for call in session.desktop.call_args_list] == ['Open Facebook', 'Scroll down']
    assert controller.speak_device.call_count == 2
    assert phase(controller.update.call_args.args[0]) == 'off'
    client.stop.assert_called_once()
    client.ask.assert_not_called()


def test_stop_is_an_entire_command():
    for text in ('stop', 'Kbot, stop listening!', 'Please turn off the mic.', 'Go to sleep.'):
        assert companion.stop_pc_session(text)
    for text in ('type in Notepad: stop', 'how do I stop listening?', 'do not stop', 'stop scrolling'):
        assert not companion.stop_pc_session(text)


def test_no_audio_after_lease_change(monkeypatch):
    import sounddevice
    connection = companion.ListeningConnection()
    def read(_):
        connection.pause()
        return bytes(3200), False
    stream = MagicMock()
    stream.__enter__.return_value.read.side_effect = read
    monkeypatch.setattr(sounddevice, 'RawInputStream', lambda **_: stream)
    session = pc()
    controller = companion.Controller(Mock(), session)
    assert controller.record_pc_speech(threading.Event(), connection) is None
    for session.controls, session.desktop_mode in [(False, True), (False, False), (True, False)]:
        assert not controller.hands_free

from contextlib import nullcontext
from types import SimpleNamespace as NS
from urllib.parse import urlsplit
import kbot_feed as feed
import kbot_ui as ui
import kbot_plan as plan
import kbot_navigation as nav
import desktop_actions as actions


def say(session, text):
    client = Mock()
    reply = session.desktop(text, client, threading.Event(), lambda: True, Mock())
    client.ask.assert_not_called()
    return reply


def test_spoken_launch_and_safe_app_followup(monkeypatch):
    import subprocess
    launch = Mock()
    monkeypatch.setattr(subprocess, 'Popen', launch)
    monkeypatch.setattr(nav, 'chrome_path', lambda: 'installed-chrome.exe')
    def verified(site, turn, required_browser):
        assert site == 'facebook' and required_browser == 'chrome.exe'
        turn.expected_window = (1, 2, 3)
    monkeypatch.setattr(ui, 'wait_site', verified)
    session = pc()
    assert 'in Chrome' in say(session, 'Can you go ahead and open Chrome and go to Facebook?')
    launch.assert_called_once_with(['installed-chrome.exe', 'https://www.facebook.com/'], shell=False)
    other = Mock()
    other.target.return_value = (11, 2, 3)
    monkeypatch.setattr(actions, 'Windows', lambda: other)
    assert 'window changed' in say(session, 'Now make it bigger')
    other.perform.assert_not_called()
    assert 'Which window' in say(session, 'Maximize it')
    assert not plan.local_plan('do not start Chrome')
    assert not nav.chrome_intent('open chrome and visit untrusted.example')
    assert plan.local_plan('open Facebook in Chrome') == [actions.Action('chrome', 'facebook')]


def test_natural_language_variants_and_remote_validation():
    assert plan.local_plan('Hey Kbot, would you go down a bit more?') == [actions.Action('scroll', 'down')]
    assert plan.local_plan('Click the one you found') == [actions.Action('again', 'click')]
    expected = [actions.Action('group', 'nc triangle'), actions.Action('scan', 'needohs')]
    request = 'Open Facebook, find my NC Triangle group, look through the latest posts, and tell me if anyone is selling NeeDohs.'
    assert plan.local_plan(request) == expected
    assert plan.suggested_steps({'steps':['find my NC Triangle Facebook group', 'check posts for NeeDohs']}) == expected
    assert not plan.suggested_steps({'steps':['open Chrome', 'send a message']})
    assert plan.local_plan('Type in Notepad: Stop listening') == [actions.Action('type','Stop listening')]


def test_visible_sale_signals_are_limited_to_one_post():
    for text in ['Selling NeeDohs for $8', 'Nee Doh for sale', 'Nee-doh $10']:
        assert feed.classify(text, 'NeeDohs') == 'possible'
    for text in ['ISO NeeDohs $6', 'Sold NeeDohs for $5','Looking for Nee Doh', 'Anyone selling NeeDohs?']:
        assert feed.classify(text, 'NeeDohs') == 'mention'
    assert feed.classify('selling a couch', 'needohs') is None
    assert feed.classify('Selling classic glass', 'glass') == 'possible'


def test_group_flow_and_scoped_followups(monkeypatch):
    session = pc()
    identity = (10, 20, 30)
    root = Mock(CurrentName='NC Triangle | Facebook')
    api, win = Mock(), Mock()
    win.identity.return_value = identity
    win.process.return_value = 'chrome.exe'
    win.foreground.return_value = identity[0]
    api.ElementFromHandle.return_value = root
    monkeypatch.setattr(ui, 'connection', lambda: nullcontext((win, Mock(), api)))
    monkeypatch.setattr(feed, 'document', lambda *_: root)
    monkeypatch.setattr(ui, 'visible', lambda *_: True)
    monkeypatch.setattr(ui, 'binding', lambda *_: ('group',))
    location = ['https://www.facebook.com/search/groups/?q=nc+triangle']
    monkeypatch.setattr(ui, 'browser_location', lambda *_: urlsplit(location[0]))
    monkeypatch.setattr(feed.pointer, 'locate', lambda *a, **kw: ((1, 2), Mock()))
    def click(*_):
        location[0] = 'https://www.facebook.com/groups/1234/'
    monkeypatch.setattr(ui, 'click', click)
    launch = Mock()
    monkeypatch.setattr(feed.os, 'startfile', launch, raising=False)
    monkeypatch.setattr(ui, 'wait_site', lambda site, turn, **kw: setattr(turn, 'expected_window', identity))
    review = Mock(return_value=True)
    monkeypatch.setattr(plan.kbot_review, 'confirm', review)
    scroll = Mock()
    monkeypatch.setattr(ui, 'scroll', scroll)
    monkeypatch.setattr(feed, 'visible_posts', Mock(side_effect=[
        ['Selling NeeDohs $5'], ['Selling NeeDohs $5','ISO NeeDohs'], ['A new bike'],
        ['No new posts'], ['Bikes for sale'], ['Vintage bicycles']]))
    real_wait = threading.Event.wait
    monkeypatch.setattr(threading.Event, 'wait', lambda self, t=None: False if t == .55 else real_wait(self, t))
    reply = say(session, 'Open Facebook, find my NC Triangle group, look through the latest posts, and tell me if anyone is selling NeeDohs.')
    assert '3 visible post excerpts' in reply and '2 mentioned' in reply and '1 possible' in reply
    assert '$5' not in reply and 'NeeDohs' not in reply
    assert [c.args[1] for c in review.call_args_list] == ['Find group', 'Check posts']
    launch.assert_called_once_with('https://www.facebook.com/search/groups/?q=nc+triangle')
    assert scroll.call_count == 2
    assert '1 possible' in say(session, 'What about bikes?')
    location[0] = 'https://www.facebook.com/groups/456/'
    assert 'group changed' in say(session, 'Keep looking')
    assert scroll.call_count == 4


@pytest.mark.parametrize('url', ['https://facebook.com.evil.net/groups/1', 'http://facebook.com/groups/1',
                                 'https://www.facebook.com/groups/feed', 'https://www.facebook.com/messages'])
def test_never_scan_outside_a_verified_group(monkeypatch, url):
    monkeypatch.setattr(ui, 'browser_location', lambda *_: urlsplit(url))
    with pytest.raises(feed.TargetError):
        feed.active_group(None, None, None)


def test_cancelled_group_review_never_searches(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(feed.os, 'startfile', launch, raising=False)
    monkeypatch.setattr(plan.kbot_review, 'confirm', lambda *_: False)
    assert 'Cancelled' in say(pc(), 'Find my cooking group on Facebook')
    launch.assert_not_called()


def test_video_mode_restore_and_user_override(monkeypatch):
    import kbot_playback as playback
    def session(key, app):
        row = Mock(State=1, InstanceIdentifier=key)
        row.Process.name.return_value = app
        volume = row.SimpleAudioVolume
        volume.GetMute.return_value = False
        volume.GetMasterVolume.return_value = .8
        volume.SetMasterVolume.side_effect = lambda v,_: setattr(volume.GetMasterVolume, 'return_value', v)
        return row
    browser = session('a','chrome.exe')
    other = session('b','music.exe')
    later = session('c','msedge.exe')
    rows = [browser, other]
    monkeypatch.setattr(playback,'active_sessions',lambda: rows)
    mode = playback.Playback()
    mode.enabled = True
    mode.refresh()
    assert browser.SimpleAudioVolume.GetMasterVolume() == pytest.approx(.144)
    other.SimpleAudioVolume.SetMasterVolume.assert_not_called()
    rows.append(later)
    mode.refresh()
    browser.SimpleAudioVolume.GetMasterVolume.return_value = .5
    mode.command('video mode off', threading.Event())
    assert later.SimpleAudioVolume.GetMasterVolume() == .8
    assert browser.SimpleAudioVolume.GetMasterVolume() == .5
    assert not mode.enabled


def test_video_mode_residual_background(monkeypatch):
    import sounddevice
    stream = MagicMock()
    quiet = (310).to_bytes(2,'little') * 1600
    voice = (1600).to_bytes(2,'little') * 1600
    stream.__enter__.return_value.read.side_effect = [(b, False) for b in [quiet]*30+[voice]*5+[quiet]*9]
    monkeypatch.setattr(sounddevice, 'RawInputStream', lambda **_: stream)
    controller = companion.Controller(Mock(), pc())
    controller.playback.enabled = True
    controller.playback.saved = {'a': True}
    result = controller.record_command(threading.Event(), 8, companion.ListeningConnection())
    assert result == [quiet]*3+[voice]*5+[quiet]*9


def test_video_monitor_restores_on_stop(monkeypatch):
    import kbot_playback as playback
    monkeypatch.setitem(sys.modules, 'comtypes', Mock())
    mode = playback.Playback()
    stopped = threading.Event()
    ready = threading.Event()
    mode.refresh = ready.set
    mode.restore = Mock()
    assert 'Video mode on' in mode.command('turn on video mode', stopped)
    assert ready.wait(2)
    stopped.set()
    mode.worker.join(2)
    mode.restore.assert_called_once()
    assert not mode.worker.is_alive()
