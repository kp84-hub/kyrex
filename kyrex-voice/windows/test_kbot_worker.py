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
    session.controls = True
    assert session.desktop('open calculator', None, None, None, None) == 'executed'
    assert session.desktop('what time is it?', None, None, None, None) is NotImplemented
