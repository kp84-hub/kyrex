import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kbot_worker import DesktopSession, phase


def test_in_memory_voice_client():
    session = DesktopSession('https://example.org', 'synthetic')
    client = session.connect(session.load())
    assert not client.token and not client.transport.trust_env
    assert client.transport.headers['Cookie'] == 'session=synthetic'
    assert client.transport.headers['Origin'] == 'https://example.org'
    assert len(client.transport.headers['X-Voice-Client']) == 32


def test_only_known_states_leave_worker():
    assert phase('Review the window on your PC') == 'review'
    assert phase('Vision Bot is reading') == 'looking'
    assert phase('Listening for Kyrex') == 'listening'
    assert phase('arbitrary private message') == 'error'


def test_desktop_commands_are_off_by_default(monkeypatch):
    import desktop_actions
    session = DesktopSession('https://example.org', 'synthetic')
    monkeypatch.setattr(desktop_actions, 'run', lambda *args: 'executed')
    assert 'enable' in session.desktop('Open calculator', None, None, None, None)
    assert 'Chat only' in session.desktop('What am I looking at now?', None, None, None, None)
    assert session.connect(session.load()).transport.headers['X-Kbot-Mode'] == 'chat'
    session.desktop_mode = True
    assert session.desktop('What am I looking at now?', None, None, None, None) is NotImplemented
    assert session.connect(session.load()).transport.headers['X-Kbot-Mode'] == 'review'
    assert 'enable' in session.desktop('Close Notepad', None, None, None, None)
    session.controls = True
    assert session.connect(session.load()).transport.headers['X-Kbot-Mode'] == 'control'
    assert session.desktop('open calculator', None, None, None, None) == 'executed'
    assert 'Kbot Control' in session.desktop('what time is it?', None, None, None, None)
    assert 'Review only' in session.desktop('What am I looking at now?', None, None, None, None)
    session.controls = False
    assert session.desktop('what time is it?', None, None, None, None) is NotImplemented


def test_desktop_startup_http():
    from kbot_worker import startup_check
    startup_check()


def test_lease_failure_is_distinct_from_settings_and_microphone(monkeypatch):
    import kbot_worker
    import threading
    from unittest.mock import Mock
    session = DesktopSession('https://example.org', 'test')
    client = Mock()
    session.connect = lambda _: client
    for config, expected in [({}, 'settings_error'), ({'configured': False}, 'setup_error'),
                             ({'configured': True}, 'lease_error')]:
        client.json.return_value = config
        client.claim.side_effect = ValueError('private')
        update = Mock()
        kbot_worker.Controller(update, session).run(True, threading.Event())
        assert update.call_args.kwargs['failure'] == expected
        assert 'private' not in str(update.call_args)
    client.claim.assert_called_once()


def test_worker_handshake_with_parent_pipe_open():
    from kbot_worker import check_pipe
    check_pipe()


def test_audio_import_failure_reports_only_stage(monkeypatch):
    import threading
    from unittest.mock import Mock
    from kbot_worker import Controller
    monkeypatch.setitem(sys.modules, 'sounddevice', None)
    session = DesktopSession('https://example.org', 'synthetic')
    session.progress = Mock()
    update = Mock()
    Controller(update, session).run(True, threading.Event())
    session.progress.assert_called_once_with('audio_start')
    update.assert_called_once_with('Desktop voice stopped', failure='audio_error')


def test_busy_response_is_distinct_and_does_not_resend():
    from unittest.mock import Mock
    from client import Client, VoiceTurnBusy
    transport = Mock()
    response = transport.request.return_value
    response.status_code = 409
    response.headers = {'X-Voice-Reason': 'turn_busy'}
    client = Client('https://example.org', transport=transport)
    try:
        client.claim()
    except VoiceTurnBusy:
        pass
    else:
        raise AssertionError('Missing pending voice request reason')
    response.close.assert_called_once()
    transport.request.assert_called_once()
    assert not client.lease


def test_terminal_failure_returns_to_wake_without_replay(monkeypatch):
    import threading
    from unittest.mock import Mock, MagicMock
    import companion
    import sounddevice
    from client import VoiceReplyFailed

    session = DesktopSession('https://example.org', 'test')
    client = Mock()
    session.connect = lambda _: client
    client.json.side_effect = [{'configured': True}, {'text': 'Tell me a story'},
                               {'engine': 'device', 'follow_up_seconds': 15}]
    client.ask.side_effect = VoiceReplyFailed('private detail')
    stopped = threading.Event()
    wake_events = []
    def update(message=None, **extra):
        if message == 'Listening for Kyrex':
            wake_events.append(message)
            if len(wake_events) == 2:
                stopped.set()
    mic = MagicMock()
    mic.__enter__.return_value.read.return_value = (bytes(3200), False)
    monkeypatch.setattr(sounddevice, 'RawInputStream', lambda **kw: mic)
    monkeypatch.setattr(companion, 'spotter', lambda: Mock(is_ready=lambda _: False))
    controller = companion.Controller(update, session)
    controller.heartbeat = lambda *_: None
    controller.record_command = Mock(return_value=[bytes(3200)])
    controller.speak_device = Mock()
    controller.run(True, stopped)
    assert len(wake_events) == 2
    client.claim.assert_called_once()
    client.ask.assert_called_once()
    controller.record_command.assert_called_once()
    controller.speak_device.assert_called_once()
    assert 'Check Chat' in controller.speak_device.call_args.args[0]


def test_conversational_notepad_request_stays_local(monkeypatch):
    import desktop_actions
    from unittest.mock import Mock
    session = DesktopSession('https://example.org', 'test')
    run = Mock(return_value='Window maximized.')
    monkeypatch.setattr(desktop_actions, 'run', run)
    text = 'On my PC, I want you to maximize the notepad.'
    for session.desktop_mode, session.controls in [(False, False), (True, False), (False, True)]:
        assert 'enable' in session.desktop(text, None, None, None, None)
    run.assert_not_called()
    session.desktop_mode = session.controls = True
    assert session.desktop(text, None, None, None, None) == 'Window maximized.'
    assert run.call_args.args[0] == desktop_actions.Action('window', 'maximize', 'notepad')
    assert 'Kbot Control' in session.desktop('How do I maximize Notepad?', None, None, None, None)
    run.assert_called_once()


def test_notepad_transcript_pair_stays_local_with_pc_control(monkeypatch):
    import desktop_actions
    from unittest.mock import Mock
    session = DesktopSession('https://example.org', 'test')
    run = Mock(return_value='handled')
    monkeypatch.setattr(desktop_actions, 'run', run)
    session.desktop_mode = True
    assert 'enable' in session.desktop('OpenNoped', None, None, None, None)
    run.assert_not_called()
    session.controls = True
    for text in ('OpenNoped', 'Maximize Notepad.'):
        assert session.desktop(text, None, None, None, None) == 'handled'
    assert [call.args[0] for call in run.call_args_list] == [
        desktop_actions.Action('open', 'notepad'),
        desktop_actions.Action('window', 'maximize', 'notepad')]
    for text in ('OpenNotepad', 'Open Noped.', 'Kyrex, OpenNoped!'):
        assert desktop_actions.parse(text) == desktop_actions.Action('open', 'notepad')
    for text in ('Do not OpenNoped', 'OpenNoped and type', 'Close Noped', 'How do I OpenNoped?'):
        assert desktop_actions.parse(text) is None
    assert desktop_actions.parse('Type in Notepad: OpenNoped').value == 'OpenNoped'


def test_pc_control_never_routes_unknown_or_followup_to_chat(monkeypatch):
    import companion
    import threading
    import sounddevice
    from unittest.mock import Mock, MagicMock
    session = DesktopSession('https://example.org', 'test')
    session.desktop_mode = session.controls = True
    client = Mock()
    session.connect = lambda _: client
    # Simulate a future desktop handler declining a turn. The dispatch
    # boundary must still keep both Chat and shared screen review out.
    session.desktop = Mock(return_value=NotImplemented)
    settings = {'engine': 'device', 'follow_up_seconds': 8}
    client.json.side_effect = [{'configured': True}, {'text': 'Tell me a story'}, settings,
                               {'text': 'What am I looking at now?'}, settings]
    review = Mock()
    monkeypatch.setattr(companion.screen_review, 'describe', review)
    mic = MagicMock()
    mic.__enter__.return_value.read.return_value = (bytes(3200), False)
    monkeypatch.setattr(sounddevice, 'RawInputStream', lambda **kw: mic)
    monkeypatch.setattr(companion, 'spotter', lambda: Mock(is_ready=lambda _: False))
    controller = companion.Controller(Mock(), session)
    controller.heartbeat = lambda *_: None
    controller.record_command = Mock(return_value=[bytes(3200)])
    stopped = threading.Event()
    replies = []
    def speak(text, event):
        replies.append(text)
        if len(replies) == 2:
            event.set()
    controller.speak_device = speak
    controller.run(True, stopped)
    assert replies == [companion.CONTROL_HELP] * 2
    assert session.desktop.call_count == 2
    assert controller.record_command.call_args.args[1] == 8
    client.ask.assert_not_called()
    review.assert_not_called()
