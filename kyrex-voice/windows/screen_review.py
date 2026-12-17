"""Single user-reviewed foreground window. Never capture on a timer."""
import ctypes
from ctypes import wintypes
import io
import os
import re
import threading
import time


def requested(text):
    phrase = ' '.join(text.casefold().replace('’', "'").split()).rstrip('?.!')
    return bool(re.fullmatch(
        r"(?:kyrex,? )?(?:please )?(?:what am i looking at|"
        r"what(?:'s| is) on my screen|(?:describe|explain|read) my screen|"
        r"(?:can you )?(?:describe|explain) (?:this|the active) window)"
        r"(?:,? (?:right )?now)?", phrase))


def capture():
    from PIL import ImageGrab
    user = ctypes.WinDLL('user32')
    user.GetForegroundWindow.restype = wintypes.HWND
    hwnd = user.GetForegroundWindow()
    pid = wintypes.DWORD()
    if not hwnd or not user.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid)):
        raise ValueError()
    if pid.value == os.getpid() or user.IsIconic(wintypes.HWND(hwnd)):
        raise ValueError()
    # Capture by handle only. Never fall back to grabbing the entire desktop.
    image = ImageGrab.grab(window=hwnd)
    if user.GetForegroundWindow() != hwnd or min(image.size) < 32:
        raise ValueError()
    image.thumbnail((1800, 1800))
    image = image.convert('RGB')
    if all(low == high for low, high in image.getextrema()):
        raise ValueError()
    buffer = io.BytesIO()
    image.save(buffer, 'JPEG', quality=85)
    if buffer.tell() > 2_000_000:
        raise ValueError()
    return buffer.getvalue()


class Review:
    def __init__(self, raw, origin, stopped, valid):
        self.raw = raw
        self.origin = origin
        self.stopped = stopped
        self.valid = valid
        self.deadline = time.monotonic() + 30
        self.done = threading.Event()
        self.shown = threading.Event()
        self.decision_lock = threading.Lock()
        self.approved = False

    def active(self):
        return self.valid() and not self.stopped.is_set() and time.monotonic() < self.deadline

    def finish(self, allow=False, *, choice=None):
        with self.decision_lock:
            if not self.done.is_set():
                self.approved = allow and self.active()
                self.choice = choice if self.approved else None
                self.done.set()

    def show(self, root):
        import tkinter as tk
        from tkinter import ttk
        from PIL import Image, ImageTk
        if not self.active():
            self.finish()
            return
        image = Image.open(io.BytesIO(self.raw))
        image.thumbnail((min(760, root.winfo_screenwidth() - 80),
                         min(460, root.winfo_screenheight() - 260)))
        win = tk.Toplevel(root)
        win.title('Kyrex · Review screen capture')
        win.attributes('-topmost', True)
        win.photo = ImageTk.PhotoImage(image)
        ttk.Label(win, image=win.photo).pack(padx=12, pady=8)
        ttk.Label(win, wraplength=440, text=(
            f'Share this image once with {self.origin} and Vision Bot (Groq)? '
            'It will be saved in your Kyrex chat. Check for private information. '
            'The answer will be spoken aloud.')).pack(padx=12)
        ttk.Button(win, text='Cancel', command=self.finish).pack(side='left', padx=12, pady=12)
        ttk.Button(win, text='Share once', command=lambda: self.finish(True)).pack(
            side='right', padx=12, pady=12)
        win.bind('<Escape>', lambda event: self.finish())
        win.protocol('WM_DELETE_WINDOW', self.finish)

        def tick():
            if self.done.is_set() or not self.active():
                self.finish()
                win.destroy()
            else:
                win.after(100, tick)
        tick()


def describe(client, stopped, valid, update):
    if stopped.is_set() or not valid():
        return None
    try:
        raw = capture()
    except Exception:
        return 'I could not capture that window. Bring the app to the front and ask again.'
    review = Review(raw, client.origin, stopped, valid)
    update('Review the window on your PC to share it once.', review=review)
    while review.active() and not review.done.wait(.1):
        pass
    if stopped.is_set() or not valid():
        return None
    if not review.active() or not review.approved:
        return 'Screen sharing cancelled.'
    update('Vision Bot is reading the shared window…')
    return client.ask('', stopped, screenshot=raw)
