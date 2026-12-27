"""No network, Windows input or live audio needed."""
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
        import numpy as np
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
