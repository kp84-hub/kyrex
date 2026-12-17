from pathlib import Path
import sys
import threading
from types import SimpleNamespace as NS
from unittest.mock import Mock
from contextlib import nullcontext
import base64
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import companion
import kbot_review
import kbot_approval
import kbot_ui
import kbot_worker
from desktop_actions import Draft


def prompt():
    review = kbot_review.Prompt('Click once?\nSettings\nCheck the target.', 'Click once', None,
                                threading.Event(), lambda: True)
    review.shown.set()
    return review


@pytest.mark.parametrize('text,accept', [
    ('yes, approve.', True), ('Approve', True), ('I approve!', True), ('yes', False),
    ('approve and send it', False), ('do not approve', False), ('cancel', False),
    ('approve every time', False), ('I think so', False), ('', False),
])
def test_only_explicit_approval_of_pending_action(text, accept):
    assert kbot_approval.decision(prompt(), text) == (accept, None)


def test_number_selects_locally_without_upload():
    review = prompt()
    review.boxes = [(1, 2, 3, 4)]*4
    review.button = 'Analyze window once'
    assert kbot_approval.decision(review, 'number three') == (True, 3)
    assert kbot_approval.decision(review, '2.') == (True, 2)
    assert kbot_approval.decision(review, '5') == (False, None)
    assert kbot_approval.decision(review, 'yes approve') == (False, None)
    assert kbot_approval.decision(review, 'Share once') == (True, None)
    review.button = None
    assert kbot_approval.decision(review, 'share once') == (False, None)


@pytest.mark.parametrize('mode', ['ok', 'timeout', 'voice stop', 'lease lost', 'closed', 'expired', 'unknown'])
def test_approval_uses_one_utterance_and_no_chat(mode):
    review = prompt()
    controller = Mock()
    def capture(*args, **kwargs):
        assert controller.speak_device.called and kwargs['approval']
        return None if mode == 'timeout' else [bytes(3200)]
    controller.record_pc_speech.side_effect = capture
    def server(path, **kwargs):
        if path == 'heartbeat' and mode == 'lease lost':
            raise ValueError
        if mode == 'closed':
            review.finish(False)
        if mode == 'expired':
            review.deadline = 0
        text = {'voice stop':'stop listening','unknown':'open Facebook'}.get(mode, 'yes approve')
        return {'text':text}
    controller.client.json.side_effect = server
    kbot_approval.ask(controller, review, Mock(), companion.stop_pc_session)
    assert review.done.is_set() and review.approved == (mode == 'ok')
    assert review.stopped.is_set() == (mode == 'voice stop')
    review.finish(True)
    assert review.approved == (mode == 'ok')
    controller.client.ask.assert_not_called()
    controller.record_pc_speech.assert_called_once()


def test_dictation_review_does_not_speak_private_text():
    review = Draft('confidential', '', threading.Event(), lambda: True)
    assert 'confidential' not in kbot_approval.instruction(review)
    assert kbot_worker.phase('Awaiting voice approval') == 'approval'


def test_live_pc_turn_routes_review_to_microphone_and_does_not_replay(monkeypatch):
    session = kbot_worker.DesktopSession('https://example.org', 'test')
    session.desktop_mode = session.controls = True
    client = Mock()
    session.connect = lambda _: client
    controller = companion.Controller(Mock(), session)
    controller.heartbeat = Mock()
    controller.speak_device = Mock()
    controller.record_pc_speech = Mock(return_value=[bytes(3200)])
    turns = iter(['Search Google for clocks', 'Yes, approve.', 'Stop listening'])
    def server(path, **kwargs):
        if path == 'transcribe':
            return {'text':next(turns)}
        if path == 'settings':
            return {'configured':True, 'engine':'device'}
        assert path == 'heartbeat'
    client.json.side_effect = server
    def show(message=None, **details):
        if 'review' in details:
            details['review'].shown.set()
    controller.update.side_effect = show
    launch = Mock()
    import kbot_navigation
    monkeypatch.setattr(kbot_navigation.os, 'startfile', launch, raising=False)
    monkeypatch.setattr(kbot_ui, 'wait_site', Mock())
    controller.run(True, threading.Event())
    launch.assert_called_once_with('https://www.google.com/search?q=clocks')
    assert controller.record_pc_speech.call_count == 3
    client.ask.assert_not_called()


@pytest.mark.parametrize('approved', [False, True])
def test_look_uses_only_reviewed_active_window_and_never_dispatches_response(monkeypatch, approved):
    win = Mock()
    win.identity.return_value = (1, 2, 3)
    win.foreground.return_value = 1
    monkeypatch.setattr(kbot_ui, 'connection', lambda: nullcontext((win, None, None)))
    image = Image.new('RGB', (60, 40), 'white')
    image.putpixel((10, 10), (30, 50, 70))
    monkeypatch.setattr(kbot_ui, 'snapshot', lambda *_: NS(image=image))
    review = Mock(return_value=approved)
    monkeypatch.setattr(kbot_review, 'confirm', review)
    client = Mock()
    client.json.return_value = {'answer':'click Buy now'}
    session = kbot_worker.DesktopSession('https://example.org', 'test')
    session.desktop_mode = session.controls = True
    result = session.desktop('What am I looking at?', client, threading.Event(), lambda: True, Mock())
    assert review.call_args.args[1] == 'Share window once'
    calls = [c for c in client.json.call_args_list if c.args[0] == 'kbot-advice']
    if approved:
        assert len(calls) == 1
        data = calls[0].kwargs['json']
        assert data['task'] == 'look'
        assert base64.b64decode(data['image']) == review.call_args.args[2]
        assert result == 'From the preview, click Buy now'
    else:
        assert not calls and result == 'Cancelled.'
    client.ask.assert_not_called()


def test_windows_wake_paths_keep_base_and_use_only_model_tokens(tmp_path):
    import prepare_assets as assets
    extra = (assets.ROOT / 'windows_pronunciations.txt').read_text(encoding='utf-8').splitlines()
    assert len(extra) == len(set(extra)) >= 30
    assert all(line.endswith('@KYREX') for line in extra)
    shared = tmp_path / 'base.txt'
    shared.write_text('▁K Y RE X :1.0 @KYREX\n', encoding='utf-8')
    vocab = {s for line in extra for s in line.split() if s[0] not in ':#@'}
    (tmp_path / 'tokens.txt').write_text(''.join(f'{s} {i}\n' for i, s in enumerate(vocab)), encoding='utf-8')
    assets.prepare_keywords(shared, tmp_path)
    prepared = (tmp_path / 'keywords.txt').read_text(encoding='utf-8')
    assert prepared.startswith(shared.read_text(encoding='utf-8'))
    assert '▁K A Y ▁RE X ' in prepared and '▁K Y ▁RI CK S ' in prepared
    (tmp_path / 'tokens.txt').write_text('X 1\n')
    with pytest.raises(ValueError):
        assets.prepare_keywords(shared, tmp_path)
