"""Deterministic PC command timing checks without a microphone or Windows."""
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import companion
import desktop_actions


class CommandTiming(unittest.TestCase):
    def record(self, levels, approval=False, playback=False, disconnect=False):
        import numpy  # Load before patching sys.modules to keep native modules cached.
        controller = companion.Controller(lambda *args: None, None)
        controller.playback.enabled = playback
        connection = companion.ListeningConnection()
        device = MagicMock()
        mic = device.RawInputStream.return_value.__enter__.return_value
        source = iter(levels)

        def read(size):
            if disconnect and mic.read.call_count == 9:
                connection.pause()
            return next(source).to_bytes(2, 'little') * size, False

        mic.read.side_effect = read
        with patch.dict(sys.modules, sounddevice=device):
            result = controller.record_pc_speech(threading.Event(), connection, approval=approval)
        return mic.read.call_count, result

    def test_clear_command(self):
        count, frames = self.record([1000]*2 + [0]*7)
        self.assertEqual((count, len(frames)), (9, 5))

    def test_review_and_playback_keep_all_audio(self):
        for options in (dict(approval=True), dict(playback=True)):
            count, frames = self.record([1000]*2 + [0]*9, **options)
            self.assertEqual((count, len(frames)), (11, 11))

    def test_soft_tail_and_mid_sentence_pause(self):
        for prefix in ([1000]*2 + [160], [1000]*2 + [0]*6 + [1000]):
            levels = prefix + [0]*9
            count, frames = self.record(levels)
            self.assertEqual(count, len(levels) - int(prefix[-1] == 160))
            self.assertEqual(count, len(frames))

    def test_disconnect_discards_command(self):
        self.assertIsNone(self.record([1000]*2 + [0]*7, disconnect=True)[1])

    def test_long_instruction_discarded_before_next_command(self):
        _, frames = self.record([900]*300 + [0]*10 + [1000]*2 + [0]*7)
        self.assertEqual(len(frames), 5)
        self.assertEqual(frames[0], bytes([232, 3])*1600)

    @patch.object(desktop_actions, 'time')
    def test_fast_verification(self, clock):
        clock.monotonic.return_value = 0
        ready = iter([False, False, False, True])
        self.assertTrue(desktop_actions.wait_for(lambda: next(ready), lambda: True))
        self.assertEqual([c.args[0] for c in clock.sleep.call_args_list], [.015, .03, .05])

    @patch.object(desktop_actions, 'time')
    def test_cancel_before_second_check(self, clock):
        clock.monotonic.return_value = 0
        valid = iter([True, False])
        check = MagicMock(return_value=False)
        self.assertFalse(desktop_actions.wait_for(check, lambda: next(valid)))
        check.assert_called_once()

    @patch.object(desktop_actions, 'time')
    def test_slow_check_exhausts_deadline(self, clock):
        clock.monotonic.side_effect = [0, 0, 3]
        self.assertFalse(desktop_actions.wait_for(lambda: False, lambda: True))
        clock.sleep.assert_not_called()
