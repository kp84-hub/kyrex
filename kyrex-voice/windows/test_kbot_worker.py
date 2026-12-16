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
