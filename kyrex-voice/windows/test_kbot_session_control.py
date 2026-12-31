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

    def test_pointer_corrections_follow_motion_without_scroll_or_click(self):
        import kbot_listening
        listener = kbot_listening.Listening()
        moves = []
        def execute(step, turn):
            if moves:
                self.assertEqual(turn.expected_window, self.identity)
                self.assertEqual(turn.adjust_from, (90, 90))
            moves.append(step.value)
            turn.expected_window = self.identity
            turn.point = ((90, 90), b'pixels')
            return 'I moved the pointer there.'
        with patch.object(controls, 'execute', execute):
            for phrase in ('move the mouse right', 'a little more', 'too far',
                           'a touch higher', 'now a little to the left'):
                listener.remember('', 3)
                self.assertTrue(listener.directed(self.session, phrase, 3), phrase)
                self.assertEqual(self.session.desktop(phrase, self.client, self.stop, lambda: True, Mock()),
                                 'I moved the pointer there.')
        self.assertEqual(moves, ['right 50', 'right 20', 'left 10', 'up 6', 'left 20'])
        self.assertFalse(listener.directed(self.session, 'a touch higher', 4))
        for phrase in ('right', 'do not move left', 'type a little more', 'scroll down'):
            self.assertIsNone(plan.pointer_adjustment(phrase, self.session.last_target))
        self.session.last_target.expires = 0
        self.assertIsNone(plan.pointer_adjustment('a touch higher', self.session.last_target))

    def test_manual_takeover_cancels_correction(self):
        self.turn.adjust_from = (10, 10)
        crop = types.SimpleNamespace(origin=(0, 0), image=Image.new('RGB', (100, 100)))
        with patch.object(controls, 'cursor', return_value=(40, 40)):
            with self.assertRaisesRegex(controls.TargetError, 'moved the pointer'):
                controls.point_for('right 20', crop, self.win, None, None, self.turn)

    def test_speech_revokes_old_command_and_preserves_next_recording(self):
        controller = companion.Controller(Mock(), self.session)
        connection = types.SimpleNamespace(epoch=8, healthy=threading.Event())
        connection.healthy.set()
        heard = threading.Event()
        def record(*args, onset, finished):
            if onset():
                heard.set()
                return [b'next command']
        controller.record_pc_speech = record
        def desktop(text, client, stopped, valid, update):
            self.assertTrue(heard.wait(2))
            self.assertFalse(valid())
            update('stale result')
            return 'old result'
        update = Mock()
        result = controller.interruptible_desktop(desktop, 'start', self.client, self.stop,
                                                  connection, 8, update)
        self.assertEqual(result, (None, [b'next command']))
        update.assert_not_called()
        self.assertFalse(self.stop.is_set())

    def test_approval_keeps_mic_exclusive(self):
        controller = companion.Controller(Mock(), self.session)
        connection = types.SimpleNamespace(epoch=1, healthy=threading.Event())
        connection.healthy.set()
        controller.record_pc_speech = Mock()
        def desktop(text, client, stopped, valid, update):
            update(review='exact review')
            return 'done'
        update = Mock()
        result = controller.interruptible_desktop(desktop, 'type', self.client, self.stop,
                                                  connection, 1, update)
        self.assertEqual(result, ('done', None))
        update.assert_called_once_with(None, review='exact review')
        controller.record_pc_speech.assert_not_called()

    def test_display_coordinates_stay_inside_foreground(self):
        rects = [(-2560, -200, 0, 1240), (0, 0, 1920, 1080)]
        self.assertEqual(plan.local_plan('move the mouse to the left monitor'),
                         [plan.Action('mouse', 'display:left', 'move')])
        self.assertEqual(controls.display_target('left', rects, (-1500, 0, 800, 900)), (-750, 450))
        self.assertEqual(controls.display_target('right', rects, (-1500, 0, 800, 900)), (400, 450))
        for side in ('left', 'top'):
            with self.assertRaises(controls.TargetError):
                controls.display_target(side, rects, (10, 10, 300, 300))

    def test_recapture_only_after_geometry_race(self):
        image = Image.new('RGB', (40, 40))
        image.putpixel((10, 10), (255, 255, 255))
        with patch.object(ui, '_capture', side_effect=[ui.GeometryChanged(), ((-80, 0), image)]) as capture:
            self.assertEqual(ui.snapshot(self.win, self.identity, self.turn).origin, (-80, 0))
            self.assertEqual(capture.call_count, 2)
        with patch.object(ui, '_capture', side_effect=controls.TargetError('blocked')) as capture:
            with self.assertRaises(controls.TargetError):
                ui.snapshot(self.win, self.identity, self.turn)
            self.assertEqual(capture.call_count, 1)

    def test_watch_signal_never_substitutes_for_verified_capture(self):
        image = Image.new('RGB', (40, 40))
        changed = image.copy()
        changed.paste('white', (0, 0, 20, 20))
        watch = plan.kbot_watch.Watch(self.identity, self.turn, image)
        self.turn.watch = watch
        frame = types.SimpleNamespace(image=image)
        fresh = types.SimpleNamespace(image=changed)
        task = plan.kbot_task.Task('test')
        task.pending_view = task.signature(frame)
        check, capture = Mock(), Mock(return_value=fresh)
        with patch.object(watch.changed_event, 'wait', side_effect=lambda _: watch.record(changed)):
            self.assertIs(task.settle(frame, self.turn, capture, check), fresh)
        self.assertTrue(watch.changed_event.is_set())
        capture.assert_called_once()
        self.assertEqual(check.call_count, 2)

    def test_other_monitor_move_without_capture_or_activation(self):
        self.win.process.return_value = 'notepad.exe'
        self.win.ui.GetAsyncKeyState.return_value = 0
        layout = [(-2560, -200, 0, 1240), (0, 0, 1920, 1080)]
        with patch.object(ui, 'connection', return_value=nullcontext((self.win, None, None))), \
             patch.object(controls, 'display_rects', return_value=layout), \
             patch.object(controls, 'cursor', side_effect=[(100, 60), (100, 60), (-1280, 520)]), \
             patch.object(ui, 'snapshot') as capture:
            reply = self.session.desktop('Move my mouse to the other monitor', self.client,
                                         self.stop, lambda: True, Mock())
            self.assertEqual(reply, 'I moved the pointer there.')
            self.win.ui.SetPhysicalCursorPos.assert_called_once_with(-1280, 520)
            self.win.ui.SendInput.assert_not_called()
            self.win.ui.SetForegroundWindow.assert_not_called()
            capture.assert_not_called()
            self.assertIsNone(self.session.last_target)

    def test_display_change_or_manual_override_stops_handoff(self):
        self.win.process.return_value = 'notepad.exe'
        self.win.ui.GetAsyncKeyState.return_value = 0
        layout = [(-1200, 0, 0, 900), (0, 0, 1200, 900)]
        for new, pos in [(layout[:1], (1, 1)), (layout, (30, 10))]:
            with patch.object(ui, 'connection', return_value=nullcontext((self.win, None, None))), \
                 patch.object(controls, 'display_rects', side_effect=[layout, new]), \
                 patch.object(controls, 'cursor', side_effect=[(1, 1), pos]), \
                 self.assertRaises(controls.TargetError):
                controls.move_display('other', self.turn)
        self.win.ui.SetPhysicalCursorPos.assert_not_called()

    def test_tab_order_uses_visible_geometry(self):
        for text, expected in [('click the second tab', '2'), ('switch to tab number 3', '3'),
                               ('select the last tab', '0')]:
            self.assertEqual(plan.local_plan(text), [plan.Action('click', expected, '@tab')])
        api = Mock()
        group = Mock(CurrentControlType=50018)
        group.GetRuntimeId.return_value = (1,)
        api.ControlViewWalker.GetParentElement.side_effect = lambda item: None if item is group else group
        def tab(left):
            return Mock(CurrentIsOffscreen=False, CurrentIsPassword=False, CurrentIsEnabled=True,
                        CurrentBoundingRectangle=types.SimpleNamespace(left=left, top=0, right=left+50, bottom=30))
        first, second = tab(-300), tab(-200)
        with patch.object(ui, 'elements', return_value=[second, first]):
            self.assertIs(ui.numbered_tab(None, api, 2, self.turn), second)
            self.assertIs(ui.numbered_tab(None, api, 0, self.turn), second)
            with self.assertRaises(controls.TargetError):
                ui.numbered_tab(None, api, 3, self.turn)
            second.CurrentBoundingRectangle.left = -275
            with self.assertRaises(controls.TargetError):
                ui.numbered_tab(None, api, 1, self.turn)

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
             patch.object(ui, 'snapshot', return_value=types.SimpleNamespace(image=img, origin=(0, 0))), \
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

    def test_mouse_phrasing_and_opaque_dictation(self):
        for phrase, value in [('move the mouse left', 'left 50'),
                              ('move my mouse 50 pixels right', 'right 50'),
                              ('move the mouse up a little', 'up 20'),
                              ('move the pointer to the left', 'left 50'),
                              ('move my cursor over to the top right', 'the top right')]:
            self.assertEqual(plan.local_plan(phrase), [plan.Action('mouse', value, 'move')])
        self.assertEqual(plan.local_plan('Hey Kyrex, could you type in this text box: Hi, then click Send!'),
                         [plan.Action('write', 'Hi, then click Send!')])

    def test_silent_pointer_followup_and_audible_error(self):
        controller = companion.Controller(Mock(), self.session)
        controller.heartbeat = Mock()
        controller.speak_device = Mock()
        controller.record_pc_speech = Mock(return_value=[bytes(3200)])
        self.session.connect = lambda _: self.client
        self.session.desktop = Mock(side_effect=['I moved the pointer there.',
                                                'I clicked once and the interface changed.',
                                                'That target has changed.'])
        transcripts = iter(['Move the mouse left', 'Click that', 'Click here', 'Stop listening'])
        import time
        self.session.last_target = types.SimpleNamespace(expires=time.monotonic()+45)
        def server(path, **kwargs):
            if path == 'transcribe':
                return {'text': next(transcripts)}
            if path == 'settings':
                return {'configured': True, 'engine': 'device'}
            raise AssertionError(path)
        self.client.json.side_effect = server
        controller.run(True, self.stop)
        self.assertEqual(self.session.desktop.call_count, 3)
        controller.speak_device.assert_called_once_with('That target has changed.', self.stop)

    def test_empty_rich_editor_readback(self):
        item = Mock(CurrentControlType=50030, CurrentHasKeyboardFocus=True)
        pattern = Mock()
        document = pattern.DocumentRange
        document.GetAttributeValue.return_value = False
        pattern_ref = Mock()
        pattern_ref.QueryInterface.return_value = pattern
        item.GetCurrentPattern.side_effect = [OSError(), pattern_ref]*2
        self.turn.confirm = Mock()
        text = 'Hi 👋'
        with patch.object(controls, 'focus_key', return_value=(item, (1,2,3,'editor'))), \
             patch.object(controls, 'marked'), patch.object(ui, 'refocus'), \
             patch.object(controls, 'guard'), patch.object(controls, 'idle'), \
             patch.object(controls, 'send') as send, \
             patch.object(controls, 'wait_for', side_effect=lambda test, *_: test()):
            def run():
                return controls.keyboard(plan.Action('write', text), None, self.win, self.identity,
                                         Mock(CurrentName='Editor'), Mock(), Mock(), self.turn)
            document.GetText.side_effect = ['', '', text, '', '', 'Hi !!']
            self.assertIn('verified', run())
            events = send.call_args.args[1]
            self.assertEqual([e.event.key.flags for e in events], [4,6]*5)
            self.assertTrue(all(e.event.key.vk == 0 for e in events))
            with self.assertRaisesRegex(controls.TargetError, 'verify'):
                run()
            self.assertEqual(send.call_count, 2)
            self.turn.confirm.assert_not_called()

    def test_notepad_equal_length_mismatch(self):
        desktop = plan.desktop.Windows.__new__(plan.desktop.Windows)
        target = (1,2,3,4,1,2)
        desktop.target = Mock(return_value=target)
        desktop.message = Mock()
        desktop.document_text = Mock(side_effect=[s.encode('utf-16-le') for s in ('ab','aXb','ab','aYb')])
        for expected in ('Verified', 'could not verify'):
            self.assertIn(expected, desktop.perform(plan.Action('type','X'), target, lambda: True))
        self.assertEqual(desktop.message.call_count, 2)

    def test_settle_waits_for_matching_frames_and_stops_on_motion(self):
        def frame(color):
            return types.SimpleNamespace(origin=(0, 0), image=Image.new('RGB', (160,120), color))
        a, b = frame('red'), frame('blue')
        with patch.object(self.stop, 'wait', return_value=False), patch.object(
                ui, 'snapshot', side_effect=[a, b, b, a, b, a, b, a]) as snap:
            self.assertIs(ui.settled_view(self.win, self.identity, self.turn), b)
            self.assertEqual(snap.call_count, 3)
            with self.assertRaisesRegex(controls.TargetError, 'still changing'):
                ui.settled_view(self.win, self.identity, self.turn)

    def test_direct_notepad_draft_needs_no_second_grant(self):
        desktop = Mock()
        desktop.target.return_value = self.identity
        desktop.perform.return_value = 'Verified in Notepad. Nothing sent.'
        update = Mock()
        with patch.object(plan.desktop, 'Windows', return_value=desktop):
            reply = self.session.desktop('Type in Notepad: hello', self.client, self.stop, lambda: True, update)
        self.assertIn('Verified', reply)
        self.assertFalse(any('review' in call.kwargs for call in update.call_args_list))

    def test_routine_navigation_and_sensitive_links(self):
        item = Mock(CurrentControlType=50000, CurrentIsPassword=False,
                    CurrentIsOffscreen=False, CurrentIsEnabled=True)
        for name in ('Next page', 'New tab', 'Show sidebar', 'Maximize'):
            item.CurrentName = name
            self.assertTrue(cloud.navigation(self.turn, self.win, self.identity, item), name)
        item.CurrentControlType = 50005
        for name in ('Send email', 'Delete', 'Pay now', 'Authorize access', 'Unlock door'):
            item.CurrentName = name
            self.assertFalse(cloud.navigation(self.turn, self.win, self.identity, item), name)
