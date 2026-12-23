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
        for n in (16, 18):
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
