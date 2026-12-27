"""No network, Windows input or live audio needed."""
import numpy as np
from contextlib import nullcontext
from pathlib import Path
import sys
import threading
from unittest import TestCase
from unittest.mock import Mock, patch
import types

from PIL import Image
sys.path.insert(0, str(Path(__file__).resolve().parent))
import kbot_worker
import kbot_plan as plan
import kbot_input as controls
import kbot_ui as ui
import kbot_cloud as cloud
import kbot_review
import kbot_approval
import companion


class SessionControl(TestCase):
    def setUp(self):
        self.session = kbot_worker.DesktopSession('https://example.org', 'synthetic')
        self.session.desktop_mode = self.session.controls = self.session.session_control = True
        self.stop = threading.Event()
        self.win = Mock()
        self.identity = self.win.identity.return_value = (1, 2, 3)
        self.win.foreground.return_value = 1
        self.client = Mock()
        self.turn = plan.Turn(self.client, self.stop, lambda: True, Mock())
        self.turn.direct = self.turn.session_control = True

    def test_conversation(self):
        for noise in ('[keyboard clicking]', 'Click.', 'typing', 'Thank you.',
                      'We should go see it', 'How are you?', 'I was talking to her'):
            self.assertFalse(self.session.accepts_command(noise), noise)
        for text, kind, value in [
                ('Okay, could you just click the Tab key for me?', 'keys', 'tab'),
                ('Hey can you go ahead and open calculator', 'open', 'calculator'),
                ('Can you tap Enter for me?', 'keys', 'enter'),
                ('Now click that', 'again', 'click')]:
            self.assertTrue(self.session.accepts_command(text))
            self.assertEqual(plan.local_plan(text), [plan.Action(kind, value)])

    def test_direct_look(self):
        img = Image.new('RGB', (60, 40), 'white')
        img.putpixel((10, 10), (30, 50, 70))
        self.client.json.return_value = {'answer': 'click Buy now'}
        with patch.object(ui, 'connection', return_value=nullcontext((self.win, None, None))), \
             patch.object(ui, 'snapshot', return_value=types.SimpleNamespace(image=img)), \
             patch.object(kbot_review, 'confirm') as confirm:
            result = self.session.desktop('What am I looking at?', self.client, self.stop, lambda: True, Mock())
            self.assertEqual(result, 'From the preview, click Buy now')
            confirm.assert_not_called()
            self.assertEqual(sum(c.args[0] == 'kbot-advice' for c in self.client.json.call_args_list), 1)

    def test_navigation(self):
        item = Mock(CurrentName='Play', CurrentControlType=50000, CurrentIsPassword=False,
                    CurrentIsEnabled=True, CurrentIsOffscreen=False)
        def allowed():
            return cloud.navigation(self.turn, self.win, self.identity, item)
        self.assertTrue(allowed())
        item.CurrentName = 'Buy now'
        self.assertFalse(allowed())
        item.CurrentName = 'Play'
        self.turn.direct = False
        self.assertFalse(allowed())
        self.turn.direct = True
        self.win.identity.return_value = (2, 3, 4)
        with self.assertRaises(controls.TargetError):
            allowed()
        self.win.identity.return_value = self.identity
        self.stop.set()
        with self.assertRaises(controls.TargetError):
            allowed()

    def test_navigation_key(self):
        self.turn.confirm = Mock()
        api = Mock()
        with patch.object(controls, 'focus_key', return_value=(Mock(), (0, 0, 0, 'field'))), \
             patch.object(controls, 'guard'), patch.object(controls, 'idle'), \
             patch.object(controls, 'changed'), patch.object(controls, 'send') as send:
            controls.keyboard(plan.Action('keys', 'tab'), None, self.win, self.identity, Mock(), None, api, self.turn)
            send.assert_called_once()
            self.turn.confirm.assert_not_called()

    def test_click_impulses(self):
        block = np.zeros(1600, dtype=np.int16)
        block[100:150] = 30000
        stream = Mock()
        stream.read.side_effect = [(b, False) for b in [block.tobytes()]*3 + [bytes(3200)]*12
                                   + [np.full(1600, 2000, dtype=np.int16).tobytes()]*3 + [bytes(3200)]*10]
        conn = companion.ListeningConnection()
        conn.healthy.set()
        with patch.dict(sys.modules, {'sounddevice': types.SimpleNamespace(RawInputStream=lambda **kw: nullcontext(stream))}):
            frames = companion.Controller(Mock(), self.session).record_pc_speech(self.stop, conn)
        self.assertNotIn(block.tobytes(), frames)
        self.assertTrue(any(any(frame) for frame in frames))

    def test_approval(self):
        review = kbot_review.Prompt('Review', 'Click once', None, self.stop, lambda: True)
        for text, approved in [('Approve', True), ('Deny', False), ('Do not approve', False)]:
            self.assertEqual(kbot_approval.decision(review, text), (approved, None))

    def test_directed_speech(self):
        import kbot_listening
        gate = kbot_listening.Listening()
        for text in ('Honey, can you open Chrome?', 'Go to bed', 'Open the door',
                     'Where are my keys?', 'Check the oven', 'Tell me what you think',
                     'Click that link below', 'Hit the subscribe button', 'What is this?',
                     'No, the other one', 'Click that', 'Did you say open Chrome?'):
            self.assertFalse(gate.directed(self.session, text, 1), text)
        for text in ('Open Chrome', 'What am I looking at?', 'Can you scroll down?',
                     'Hit the tab key', 'Turn on video mode', 'Make a folder called Today',
                     'Search Google for clocks', 'Kyrex, what is this?'):
            self.assertTrue(gate.directed(self.session, text, 1), text)

    def test_follow_up_lifetime(self):
        import kbot_listening as k
        gate = k.Listening()
        with patch.object(k.time, 'monotonic', return_value=100) as now:
            self.session.last_target = types.SimpleNamespace(expires=120)
            self.session.watch = types.SimpleNamespace(closed=threading.Event())
            self.session.goal_memory = self.session.watch, 'find two results', 140
            gate.remember('Try saying open Chrome.', 3)
            self.assertFalse(gate.directed(self.session, 'Open Chrome', 3))
            self.assertTrue(gate.directed(self.session, 'Now click that', 3))
            self.assertTrue(gate.directed(self.session, 'No, the other one', 3))
            self.assertFalse(gate.directed(self.session, 'Now click that', 4))
            now.return_value = 121
            self.assertFalse(gate.directed(self.session, 'Now click that', 3))
            self.assertFalse(gate.directed(self.session, 'No, the other one', 3))
            self.assertTrue(gate.directed(self.session, 'Open Chrome', 3))

    def test_pending_field(self):
        import kbot_listening as k
        gate = k.Listening()
        with patch.object(k.time, 'monotonic', return_value=100) as now:
            self.session.pending_action = 160, 'to', {}
            gate.remember('Who should receive it?', 1)
            self.assertFalse(gate.directed(self.session, 'Sounds good', 1))
            self.assertTrue(gate.directed(self.session, 'test at example dot org', 1))
            now.return_value = 130
            self.assertFalse(gate.directed(self.session, 'test at example dot org', 1))
            self.assertIsNone(self.session.pending_action)
            self.assertTrue(gate.directed(self.session, 'Open Chrome', 1))

    def test_voice_filter_synthetic_harmonics(self):
        import kbot_listening as k
        def sample(freq):
            t = np.arange(16000) * (2*np.pi*freq/16000)
            return [(4000*np.sin(t)+1700*np.sin(2*t)).astype('int16').tobytes()]
        gate = k.Listening()
        gate.profile = k.features(sample(120))
        self.assertIsNotNone(gate.profile)
        self.assertTrue(gate.matches(sample(123)))
        self.assertFalse(gate.matches(sample(255)))
        self.assertFalse(gate.matches([bytes(3200)]))
        self.assertIsNone(k.Listening().profile)

    def test_ambient_turn_never_dispatched(self):
        controller = companion.Controller(Mock(), self.session)
        controller.heartbeat = Mock()
        controller.speak_device = Mock()
        controller.record_pc_speech = Mock(return_value=[bytes(3200)])
        self.session.connect = lambda _: self.client
        self.session.desktop = Mock(return_value='Opened Chrome.')
        transcripts = iter(['Honey, open the door', 'Thanks for watching', 'Open Chrome', 'Stop listening'])
        def server(path, **kwargs):
            if path == 'transcribe':
                return {'text': next(transcripts)}
            if path == 'settings':
                return {'configured': True, 'engine': 'device'}
            raise AssertionError(path)
        self.client.json.side_effect = server
        with patch.dict(sys.modules, {'sounddevice': Mock()}):
            controller.run(True, self.stop)
        self.session.desktop.assert_called_once()
        self.assertEqual(self.session.desktop.call_args.args[0], 'Open Chrome')
        controller.speak_device.assert_called_once_with('Opened Chrome.', self.stop)
        self.assertIsNone(controller.listening)
        self.client.ask.assert_not_called()
