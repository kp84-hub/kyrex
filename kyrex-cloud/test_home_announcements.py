import io
import json
import os
import sys
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import home_announcements as a
import home_assistant as home


ROOMS = '{"living room":"camera.lounge","playroom":"camera.play"}'
CMD = 'Announce throughout the house: Dinner is ready!'


class AnnouncementTests(unittest.TestCase):
    def setUp(self):
        self.conn = home.Connection('owner', 'bot', 'Desk', 'switch.desk', 'base', 'proxy',
                                    'token', speakers=ROOMS)
        self.voice = MagicMock()
        self.voice.SpeechError = ValueError
        for p in (patch.dict(sys.modules, voice_speech=self.voice),
                  patch.object(a.time, 'sleep'), patch.object(a, 'encode', return_value=b'aac'),
                  patch.object(a, 'post')):
            self.addCleanup(p.stop)
            self.post = p.start()

    def test_target(self):
        self.assertEqual(a.parse('Kyrex, tell everyone in the living room that Hi Mom!', ROOMS),
                         ([('living room', 'camera.lounge')], 'Hi Mom!'))
        self.assertEqual(a.parse('Announce in the playroom: Hello', ROOMS)[0], [('playroom', 'camera.play')])
        self.assertEqual(len(a.parse('Announce everywhere: Hello', ROOMS)[0]), 2)

    def test_reject(self):
        for message, rooms in [('Announce in the garage: Hello', ROOMS), ('Turn on lights', ROOMS),
                               (CMD, '{"a":"camera.x","b":"camera.x"}'), (CMD, '{"a":"camera.x/other"}'),
                               ('Announce everywhere: ' + 'x'*201, ROOMS), (CMD, '{}')]:
            with self.assertRaises(a.AnnouncementError):
                a.parse(message, rooms)

    def test_owner_and_revision(self):
        with patch.dict(os.environ, KYREX_HOME_ASSISTANT_OWNER='owner',
                        KYREX_HOME_ASSISTANT_SWITCH_NAME='Desk', KYREX_HOME_ASSISTANT_SPEAKERS=ROOMS):
            self.assertTrue(home.announcement_request('owner', CMD))
            self.assertFalse(home.announcement_request('other', CMD))
            self.assertFalse(home.announcement_request('owner', 'turn on the living room lights'))
        from dataclasses import replace
        self.assertNotEqual(self.conn.revision, replace(self.conn, speakers='').revision)

    def test_broadcast_partial(self):
        ok = (200, b'')
        self.post.side_effect = [ok, (503, b'Open live view before talking'),
                                 (200, b'{"frames":158}'), ok, (403, b'')]
        report = a.announce(self.conn, CMD, lambda: True)
        self.assertIn('living room — audio accepted', report)
        self.assertIn('playroom — camera startup HTTP 403', report)
        self.voice.VoiceSpeech.return_value.speak.assert_called_once_with('owner', 'Dinner is ready!')
        self.assertEqual(self.post.call_args_list[3].args[2], 'services/blink_plus/stop_live_view')

    def test_uncertain_never_replayed(self):
        self.post.side_effect = [(200,b''), a.requests.Timeout(), (200,b'')]
        report = a.announce(self.conn, 'Announce in playroom: Hi', lambda: True)
        self.assertIn('uncertain', report)
        self.assertEqual(self.post.call_count, 3)

    def test_cancel_after_start(self):
        self.post.return_value = (200,b'')
        a.announce(self.conn, CMD, iter([True, True, False, False]).__next__)
        self.assertEqual([c.args[2] for c in self.post.call_args_list],
                         ['services/blink_plus/start_live_view','services/blink_plus/stop_live_view'])


class Conversion(unittest.TestCase):
    @unittest.skipUnless(os.path.exists('/usr/bin/ffmpeg'), 'requires the production FFmpeg binary')
    def test_blink_frames(self):
        data = io.BytesIO()
        with wave.open(data, 'wb') as wav:
            wav.setparams((1, 2, 24000, 0, 'NONE', ''))
            wav.writeframes(bytes(48000))
        frames = a.encode(data.getvalue())
        count = 0
        while frames:
            self.assertEqual(frames[0], 255)
            self.assertEqual(frames[2] >> 6, 1)
            self.assertEqual((frames[2] >> 2) & 15, 8)
            self.assertEqual(((frames[2] & 1) << 2) | (frames[3] >> 6), 1)
            size = ((frames[3] & 3) << 11) | (frames[4] << 3) | (frames[5] >> 5)
            self.assertTrue(7 < size <= len(frames))
            frames = frames[size:]
            count += 1
        self.assertGreaterEqual(count, 15)
