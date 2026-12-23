"""Load only the worker's bundled library. Source runs use the reference paths."""
import ctypes as c
import math
from pathlib import Path
import sys


def bind(path):
    lib = c.CDLL(str(path))
    lib.glide_v2.argtypes = [c.c_int32]*4 + [c.c_size_t, c.POINTER(c.c_int32)]
    lib.glide_v2.restype = c.c_bool
    lib.rgb_v1.argtypes = [c.c_void_p] + [c.c_size_t]*5 + [c.c_void_p, c.c_size_t]
    lib.rgb_v1.restype = c.c_bool
    return lib


_native = None


def initialize_worker():
    # The standalone tray imports pointer constants too, but ships no worker DLL.
    global _native
    if getattr(sys, 'frozen', False):
        _native = bind(Path(sys._MEIPASS) / 'kbot_native.dll')


def glide(start, target, steps):
    if not 1 <= steps <= 36:
        raise ValueError('Invalid glide length')
    coords = (*start, *target)
    if any(not -2**31 <= n < 2**31 for n in coords):
        raise ValueError('Invalid screen coordinate')
    if _native is not None:
        points = (c.c_int32 * (2*steps))()
        if not _native.glide_v2(*coords, steps, points):
            raise ValueError('Invalid glide')
        return list(zip(points[::2], points[1::2]))
    points = []
    for i in range(1, steps+1):
        t = i / steps
        f = t*t*t*(10 + t*(6*t - 15))
        points.append(tuple(round(a+(b-a)*f) for a, b in zip(start, target)))
    return points


def motion(start, target, clock):
    """Pace at ~120 Hz. Keep each guarded step even when Windows stalls."""
    distance = math.dist(start, target)
    if distance <= 2:
        yield target
        return
    steps = min(36, 5 + math.ceil(.6 * math.sqrt(distance)))
    path = glide(start, target, steps)
    deadline = clock.monotonic()
    previous = start
    for point in path:
        deadline += 1 / 120
        delay = deadline - clock.monotonic()
        if delay > 0:
            clock.sleep(delay)
        # Never burst through points after a long scheduler stall.
        now = clock.monotonic()
        if now - deadline >= 1 / 120:
            deadline = now
        if point != previous:
            yield point
            if point == target:
                return
            previous = point


def rgb(frame, box, stride):
    l, t, r, b = box
    pixels = frame[t:b:stride, l:r:stride, :3]
    if _native is not None:
        import numpy as np
        if (isinstance(frame, np.ndarray) and frame.dtype == np.uint8
                and frame.flags.c_contiguous and frame.ndim == 3
                and frame.shape[2] in (3, 4) and stride > 0 and pixels.size):
            h, w, _ = pixels.shape
            result = np.empty((h, w, 3), dtype=np.uint8)
            available = frame.nbytes - (pixels.ctypes.data - frame.ctypes.data)
            if _native.rgb_v1(pixels.ctypes.data, available, *pixels.strides[:2],
                              w, h, result.ctypes.data, result.nbytes):
                return result
    return pixels[:, :, ::-1].copy()
