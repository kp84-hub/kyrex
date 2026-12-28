import ctypes as c
from ctypes import wintypes as w
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from desktop_actions import Action, Windows, Unavailable, parse, run


class Commands(unittest.TestCase):
    def test_named_window_requests(self):
        for text in ('Maximize Notepad', 'Kyrex, can you please maximize the Note Pad window?',
                     'On my PC, I want you to maximize the notepad.', 'Maximize Notepad on my computer.'):
            self.assertEqual(parse(text), Action('window', 'maximize', 'notepad'))
        self.assertEqual(parse('Restore my Notepad'), Action('window', 'restore', 'notepad'))
        self.assertEqual(parse('Minimize Calculator'), Action('window', 'minimize', 'calculator'))
        for text in ('Do not maximize Notepad', 'Why did you maximize Notepad?',
                     'Maximize Notepad and close it', 'I want you to maximize my browser'):
            self.assertIsNone(parse(text))

    def test_notepad_target_identity_and_ambiguity(self):
        desktop = Windows.__new__(Windows)
        ui = desktop.ui = Mock()
        desktop.foreground = Mock(return_value=1)
        desktop.process = lambda pid: 'notepad.exe' if pid != 1 else 'other.exe'
        ui.GetClassNameW.side_effect = lambda h, buf, size: setattr(buf, 'value', 'Notepad')
        def identify(hwnd, pid):
            pid._obj.value = hwnd.value
            return 8
        ui.GetWindowThreadProcessId.side_effect = identify
        windows = [1, 2]
        ui.EnumWindows.side_effect = lambda visit, arg: all(visit(h, arg) for h in windows)
        ui.IsIconic.return_value = False
        ui.IsZoomed.return_value = True
        action = parse('Maximize Notepad')
        with patch.object(c, 'WINFUNCTYPE', create=True, return_value=lambda fn: fn):
            target = desktop.target(action)
            self.assertEqual(target, (2, 2, 8))
            self.assertEqual(desktop.perform(action, target, lambda: True), 'Window maximized.')
            self.assertEqual(ui.ShowWindowAsync.call_args.args[0].value, 2)
            windows.append(3)
            with self.assertRaisesRegex(Unavailable, 'Which Notepad'):
                desktop.target(action)
            desktop.foreground.return_value = 3
            self.assertEqual(desktop.perform(action, target, lambda: True), 'Window action cancelled.')
            ui.ShowWindowAsync.assert_called_once()
            ui.IsWindowEnabled.return_value = False
            with self.assertRaises(Unavailable):
                desktop.target(action)

    def test_voice(self):
        for phrase, kind, value in [
            ('Kyrex, launch calculator.', 'open', 'calculator'),
            ('Open up my calculator', 'open', 'calculator'),
            ('Open calc', 'open', 'calculator'),
            ('Close Note Pad.', 'close', 'notepad'),
            ('Open Notepad', 'open', 'notepad'),
            ('Can you maximize this window?', 'window', 'maximize'),
            ('Please click five in Calculator', 'button', 'num5Button'),
            ('Press equals on the calculator.', 'button', 'equalButton'),
            ('Type in Notepad: A $10 test!', 'type', 'A $10 test!'),
        ]:
            self.assertEqual(parse(phrase), Action(kind, value))
        for phrase in ['do not open calculator', 'open notepad and send it',
                       'close everything', 'close notepad and discard', 'close cmd', 'open cmd.exe', 'click delete in calculator', 'maximize',
                       'type into notepad: line\nbreak', 'type in notepad: ' + 'a'*501]:
            self.assertIsNone(parse(phrase))

    def test_close_only_main_notepad_and_never_answer_dialog(self):
        desktop = Windows.__new__(Windows)
        desktop.ui = Mock()
        desktop.identity = Mock(return_value=(42, 1, 2))
        desktop.process = Mock(return_value='notepad.exe')
        desktop.ui.GetClassNameW.side_effect = lambda hwnd, buf, size: setattr(buf, 'value', 'Notepad')
        action = parse('Close Notepad')
        target = desktop.target(action)
        desktop.ui.IsWindow.return_value = False
        desktop.perform(action, target, lambda: True)
        desktop.ui.PostMessageW.assert_called_once()
        self.assertEqual(desktop.ui.PostMessageW.call_args.args[1:], (0x10, 0, 0))
        desktop.ui.GetClassNameW.side_effect = lambda hwnd, buf, size: setattr(buf, 'value', '#32770')
        with self.assertRaises(Unavailable):
            desktop.perform(action, target, lambda: True)
        desktop.ui.PostMessageW.assert_called_once()

    def test_calculator_handles_focus_gap_and_launch_fallback(self):
        for error in [None, OSError()]:
            desktop = Windows.__new__(Windows)
            desktop.identity = Mock(side_effect=[Unavailable(), (42, 1, 2)])
            desktop.process = Mock(return_value='calculatorapp.exe')
            with patch('desktop_actions.system_file', return_value=Path('calc.exe')), \
                 patch('desktop_actions.os.startfile', create=True, side_effect=error) as activate, \
                 patch('desktop_actions.subprocess.Popen') as start:
                result = desktop.perform(parse('Open Calculator'), (), lambda: True)
                self.assertIn('in front', result)
                activate.assert_called_once_with('calculator:')
                self.assertEqual(start.call_count, int(error is not None))

    def test_frame_host_requires_visible_calculator_child(self):
        desktop = Windows.__new__(Windows)
        desktop.ui = Mock()
        desktop.foreground = Mock(return_value=42)
        desktop.process = lambda pid: {1: 'applicationframehost.exe', 2: 'calculatorapp.exe'}[pid]
        desktop.ui.EnumChildWindows.side_effect = lambda hwnd, visit, arg: visit(7, arg)
        def child_pid(hwnd, pid):
            pid._obj.value = 2
            return 1
        desktop.ui.GetWindowThreadProcessId.side_effect = child_pid
        with patch.object(c, 'WINFUNCTYPE', create=True, return_value=lambda fn: fn):
            for visible in (False, True):
                desktop.ui.IsWindowVisible.return_value = visible
                self.assertEqual(desktop.calculator_in_front((42, 1, 2)), visible)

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
            self.assertEqual(reply, 'Verified in Notepad. Nothing sent.')
            buf = c.create_unicode_buffer(32)
            ui.GetWindowTextW(w.HWND(hwnd), buf, len(buf))
            self.assertEqual(buf.value, 'Hello Kbot')
        finally:
            ui.DestroyWindow(w.HWND(hwnd))
