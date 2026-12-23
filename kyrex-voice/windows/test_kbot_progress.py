"""Exercise visual planning across changing screens without sending real input."""
from contextlib import nullcontext
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kbot_goal as guide
from kbot_task import Task, TargetError


def view(color):
    image = Image.new('RGB', (160, 120), color)
    image.paste('white', (10, 10, 50, 50))
    return SimpleNamespace(image=image, origin=(0, 0))


class Progress(unittest.TestCase):
    def setUp(self):
        self.old, self.new = view('red'), view('blue')
        self.task = Task('Find the reviews and read the rating')
        self.task.pending_view = self.task.signature(self.old)
        self.turn = SimpleNamespace(stopped=Mock(), expected_window=None, advice=Mock())
        self.turn.stopped.wait.return_value = False

    def test_loading_then_ready(self):
        blank = SimpleNamespace(image=Image.new('RGB', (160, 120)))
        capture = Mock(side_effect=[blank, self.new])
        result = self.task.settle(self.old, self.turn, capture, Mock())
        self.assertIs(result, self.new)
        self.assertIn('next unfinished step', self.task.prompt(self.turn))
        self.assertFalse(self.task.pending_view)
        self.turn.advice.assert_not_called()

    def test_cancel_before_recapture(self):
        self.turn.stopped.wait.return_value = True
        capture = Mock()
        with self.assertRaises(TargetError):
            self.task.settle(self.old, self.turn, capture, Mock())
        capture.assert_not_called()

    def test_no_recovery_after_uncertain_or_reviewed_click(self):
        capture = Mock()
        for flag in ('reviewed', 'uncertain'):
            task = Task('Open details', pending_view=self.task.signature(self.old))
            setattr(task, flag, True)
            task.settle(self.old, self.turn, capture, Mock())
        capture.assert_not_called()

    def configure(self):
        desktop = Mock()
        desktop.identity.return_value = (1, 2, 3)
        desktop.process.return_value = 'sample.exe'
        api = Mock()
        api.ElementFromHandle.return_value.CurrentName = 'Catalog'
        self.enterContext(patch.object(guide.ui, 'connection',
                                       return_value=nullcontext((desktop, Mock(), api))))
        self.enterContext(patch.object(guide.ui, 'snapshot', return_value=self.old))
        self.enterContext(patch.object(guide.ui, 'scene', return_value=(b'image', None)))
        self.enterContext(patch.object(guide.kbot_cloud, 'approved', return_value=True))
        self.enterContext(patch.object(guide.controls, 'guard'))
        self.cursor = self.enterContext(patch.object(guide.controls, 'cursor', return_value=(0, 0)))
        self.wheel = self.enterContext(patch.object(guide.controls, 'wheel'))

    def test_duplicate_scroll_replans_without_replaying(self):
        self.configure()
        down = dict(action='scroll', direction='down', x=500, y=500)
        self.turn.advice.side_effect = [down, down, dict(down, direction='up'),
                                        dict(action='done', answer='Rating is visible.')]
        for _ in range(3):
            self.assertIsNone(guide.advance(self.task.goal, self.turn))
        self.assertIn('Rating is visible', guide.advance(self.task.goal, self.turn))
        self.assertEqual([c.args[0] for c in self.wheel.call_args_list], ['down', 'up'])
        prompts = [c.args[0]['text'] for c in self.turn.advice.call_args_list]
        self.assertIn('unchanged', prompts[1])
        self.assertIn('Repeated scroll blocked', prompts[2])

    def test_pointer_takeover_during_wait(self):
        self.configure()
        self.turn.task = self.task
        self.turn.smart_task = True
        self.cursor.side_effect = [(0, 0), (10, 20)]
        with self.assertRaisesRegex(TargetError, 'pointer'):
            guide.advance(self.task.goal, self.turn)
        self.turn.advice.assert_not_called()
        self.wheel.assert_not_called()
