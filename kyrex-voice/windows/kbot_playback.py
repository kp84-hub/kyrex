"""Opt-in browser ducking. No speaker recording or local inference."""
import os
import threading

from pointer_control import BROWSERS


def active_sessions():
    if os.name != 'nt':
        return []
    from pycaw.utils import AudioUtilities
    return AudioUtilities.GetAllSessions()


class Playback:
    def __init__(self):
        self.enabled = False
        self.saved = {}
        self.override = set()
        self.finish = threading.Event()
        self.worker = None

    def monitor(self, stopped):
        import comtypes
        comtypes.CoInitialize()
        try:
            while not stopped.is_set() and not self.finish.is_set():
                self.refresh()
                for _ in range(30):
                    if stopped.is_set() or self.finish.wait(.1):
                        return
        finally:
            self.restore()
            comtypes.CoUninitialize()

    def refresh(self):
        if not self.enabled:
            return
        try:
            sessions = active_sessions()
        except Exception:
            return
        for session in sessions:
            try:
                if session.State != 1 or session.Process.name().lower() not in BROWSERS:
                    continue
                key = session.InstanceIdentifier
                if not key or key in self.override:
                    continue
                volume = session.SimpleAudioVolume
                level = volume.GetMasterVolume()
                if key in self.saved:
                    if abs(level - self.saved[key][2]) > .001:
                        self.override.add(key)
                        del self.saved[key]
                    continue
                if level <= .03 or volume.GetMute():
                    continue
                lower = level * .18
                volume.SetMasterVolume(lower, None)
                self.saved[key] = volume, level, lower
            except Exception:
                # Session may disappear while enumerating.
                continue

    def restore(self):
        for volume, level, lower in self.saved.values():
            try:
                if abs(volume.GetMasterVolume() - lower) <= .001:
                    volume.SetMasterVolume(level, None)
            except Exception:
                continue
        self.saved.clear()
        self.override.clear()

    def close(self):
        self.enabled = False
        self.finish.set()
        if self.worker:
            self.worker.join(timeout=.7)
            if not self.worker.is_alive():
                self.worker = None
        else:
            self.restore()

    def command(self, phrase, stopped):
        if phrase in ('video mode on', 'enable video mode', 'turn on video mode', 'start video mode'):
            if self.worker and self.worker.is_alive():
                return 'Video mode is already running.'
            self.enabled = True
            self.finish.clear()
            self.worker = threading.Thread(target=self.monitor, args=(stopped,), daemon=True)
            self.worker.start()
            return 'Video mode on. I’ll lower browser audio while I listen.'
        if phrase in ('video mode off', 'disable video mode', 'turn off video mode', 'stop video mode'):
            self.close()
            return 'Video mode off.'
