import os
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np

import kbot_native as native


class NativeParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(os.environ.get('KBOT_TEST_LIBRARY', Path(__file__).with_name('kbot_native.dll')))
        if not path.exists():
            raise unittest.SkipTest('Build the Rust library first')
        cls.lib = native.bind(path.resolve())

    def test_paths(self):
        for n in range(1, 37):
            for a, b in [((-1920, 24), (720, -300)), ((0, 0), (1, 3)), ((1, 1), (1, 1))]:
                expected = native.glide(a, b, n)
                with patch.object(native, '_native', self.lib):
                    self.assertEqual(native.glide(a, b, n), expected)
                    self.assertEqual(expected[-1], b)

    def test_crop(self):
        for channels in (3, 4):
            frame = np.arange(13*17*channels, dtype=np.uint8).reshape(13, 17, channels)
            for stride in (1, 2, 4):
                with patch.object(native, '_native', self.lib):
                    got = native.rgb(frame, (2, 3, 17, 13), stride)
                np.testing.assert_array_equal(got, frame[3::stride, 2::stride, 2::-1])

    def test_short_buffer(self):
        src = np.zeros(4, dtype=np.uint8)
        dst = np.ones(6, dtype=np.uint8)
        self.assertFalse(self.lib.rgb_v1(src.ctypes.data, 4, 8, 4, 2, 1, dst.ctypes.data, 6))
        self.assertTrue(dst.all())


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.now += delay


class AdaptiveMotion(unittest.TestCase):
    def test_distance_and_endpoint(self):
        durations = []
        for distance in (0, 1, 35, 500, 1920, 7680):
            clock = Clock()
            points = list(native.motion((0, 0), (-distance, 0), clock))
            self.assertEqual(points[-1], (-distance, 0))
            self.assertEqual(points, sorted(set(points), reverse=True))
            durations.append(clock.now)
        self.assertEqual(durations, sorted(durations))
        self.assertLess(durations[2], .1)
        self.assertGreater(durations[4], .2)
        self.assertLessEqual(durations[-1], .301)

    def test_stall_does_not_cause_burst(self):
        clock = Clock()
        path = native.motion((0, 0), (2000, 20), clock)
        next(path)
        clock.now += .1
        next(path)
        resumed = clock.now
        next(path)
        self.assertGreater(clock.now, resumed)
