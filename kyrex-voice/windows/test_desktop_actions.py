import ctypes as c
from ctypes import wintypes as w
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from desktop_actions import Action, Windows, parse, run


class Commands(unittest.TestCase):
    def test_voice(self):
        for phrase, kind, value in [
            ('Kyrex, launch calculator.', 'open', 'calculator'),
            ('Open Notepad', 'open', 'notepad'),
            ('Can you maximize this window?', 'window', 'maximize'),
            ('Please click five in Calculator', 'button', 'num5Button'),
            ('Press equals on the calculator.', 'button', 'equalButton'),
            ('Type in Notepad: A $10 test!', 'type', 'A $10 test!'),
        ]:
            self.assertEqual(parse(phrase), Action(kind, value))
        for phrase in ['do not open calculator', 'open notepad and send it',
                       'open cmd.exe', 'click delete in calculator', 'maximize',
                       'type into notepad: line\nbreak', 'type in notepad: ' + 'a'*501]:
            self.assertIsNone(parse(phrase))

    def test_insert_once(self):
        for case in ('cancel', 'approve', 'stop', 'expired', 'moved', 'lost', 'changed'):
            client, desktop = Mock(), Mock()
            stopped = threading.Event()
            desktop.foreground.return_value = 42
            desktop.target.side_effect = [(42, 1), (42, 2 if case == 'changed' else 1)]
            if case == 'lost':
                client.json.side_effect = ValueError()
            if case == 'moved':
                desktop.foreground.return_value = 43
            def update(value, review=None):
                if review:
                    self.assertEqual(review.raw, 'Exact words.')
                    if case == 'stop':
                        stopped.set()
                    if case == 'expired':
                        review.deadline = 0
                    review.finish(case != 'cancel')
                    review.finish(True)
            run(Action('type', 'Exact words.'), client, stopped, lambda: True, update, lambda: desktop)
            self.assertEqual(desktop.perform.call_count, int(case == 'approve'), case)

    def test_lease_fenced_before_window_action(self):
        stopped, client, desktop = threading.Event(), Mock(), Mock()
        client.json.side_effect = lambda path: stopped.set()
        run(Action('window', 'minimize'), client, stopped, lambda: True, Mock(), lambda: desktop)
        desktop.perform.assert_not_called()

    @unittest.skipUnless(sys.platform == 'win32', 'requires Win32')
    def test_insert_into_real_private_edit_control(self):
        desktop = Windows()
        ui = desktop.ui
        ui.CreateWindowExW.restype = w.HWND
        hwnd = ui.CreateWindowExW(0, 'EDIT', '', 0, 0, 0, 200, 100, None, None, None, None)
        self.assertTrue(hwnd)
        try:
            target = (None, None, None, hwnd, 0, 0)
            desktop.target = lambda action: target
            reply = desktop.perform(Action('type', 'Hello Kbot'), target, lambda: True)
            self.assertEqual(reply, 'Inserted into Notepad.')
            buf = c.create_unicode_buffer(32)
            ui.GetWindowTextW(w.HWND(hwnd), buf, len(buf))
            self.assertEqual(buf.value, 'Hello Kbot')
        finally:
            ui.DestroyWindow(w.HWND(hwnd))
