"""Kbot's local, opt-in voice commands. No shell, global key injection or clipboard."""
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import Path
import re
import os
import subprocess
import time

from screen_review import Review
import pointer_control as pointer


@dataclass(frozen=True)
class Action:
    kind: str
    value: str
    app: str = ""


APPS = {'notepad': 'notepad.exe', 'calculator': 'calc.exe'}
KEYS = {str(i): 'num' + str(i) + 'Button' for i in range(10)}
KEYS.update(dict(zip('zero one two three four five six seven eight nine'.split(), list(KEYS.values()))))
KEYS.update(plus='plusButton', minus='minusButton', times='multiplyButton',
            divide='divideButton', equals='equalButton', clear='clearButton')


def parse(text):
    phrase = re.sub(r'^(?:kyrex[, ]+)?(?:please |can you |could you )?', '', text.strip(), flags=re.I)
    short = ' '.join(phrase.casefold().rstrip('?.!').split())
    # Recover joined speech tokens only for complete, supported commands.
    # Keep dictation, questions, negations and close requests untouched.
    short = re.sub(r'^(open|maximize|minimize|restore)(?=note ?pad|calculator)', r'\1 ', short)
    if re.fullmatch(r'open ?noped(?: please)?', short):
        return Action('open', 'notepad')
    match = re.fullmatch(r'(?:open(?: up)?|launch|start) (?:(?:the|my|windows) )?(notepad|note pad|calculator|calc)(?: app)?(?: please)?', short)
    if match:
        return Action('open', 'calculator' if match[1] in ('calc', 'calculator') else 'notepad')
    if re.fullmatch(r'(?:close|exit|quit) (?:the )?note ?pad(?: window)?', short):
        return Action('close', 'notepad')
    # Anchor the whole request. Never extract a command from a question,
    # negation, quoted example, or dictation payload.
    location = r'on (?:my|this|the) (?:pc|computer|desktop)'
    request = r"(?:i (?:want|need) you to|i(?:'|’)d like you to|(?:can|could|would) you)"
    match = re.fullmatch(
        rf'(?:{location},? )?(?:{request} )?(?:please,? )?'
        r'(minimize|maximize|restore) '
        r'(?:(?:this|the|my|the active|the current) window|'
        r'(?:(?:the|my|windows) )?(note ?pad|calculator|calc)(?: app)?(?: window)?)'
        rf'(?: {location})?(?:,? please)?', short)
    if match:
        app = match[2] or ''
        if app:
            app = 'calculator' if app in ('calculator', 'calc') else 'notepad'
        return Action('window', match[1], app)
    match = re.fullmatch(r'(?:press|click|tap) (\w+) (?:in|on) (?:the )?calculator', short)
    if match and match[1] in KEYS:
        return Action('button', KEYS[match[1]])
    match = re.fullmatch(r'(?:type|write) (?:this )?in(?:to)? notepad[,: ]+(.{1,500})', phrase, flags=re.I)
    if match and match[1].isprintable() and match[1].strip():
        return Action('type', match[1].strip())
    command = pointer.intent(short)
    return Action(*command) if command else None


class Draft(Review):
    def show(self, root):
        import tkinter as tk
        from tkinter import ttk
        if not self.active():
            self.finish()
            return
        win = tk.Toplevel(root)
        win.title('Kbot · Review dictation')
        win.bind('<Map>', lambda event: self.shown.set() if event.widget == win else None)
        win.attributes('-topmost', True)
        ttk.Label(win, text='Insert at the cursor in the active Notepad tab?').pack(padx=20, pady=10)
        ttk.Label(win, text=self.raw, wraplength=420).pack(padx=20, pady=8)
        ttk.Label(win, text='Say “approve” or “deny”. Expires in 30 seconds.').pack()
        def close(approved=False):
            self.finish(approved)
            win.destroy()
        ttk.Button(win, text='Cancel', command=close).pack(side='left', padx=20, pady=12)
        ttk.Button(win, text='Insert once', command=lambda: close(True)).pack(side='right', padx=20)
        win.protocol('WM_DELETE_WINDOW', close)
        win.bind('<Escape>', lambda _: close())
        def tick():
            if not self.active() or self.done.is_set():
                close()
            else:
                win.after(100, tick)
        tick()


def wait_for(test, valid, seconds=2):
    until = time.monotonic() + seconds
    # Check quick transitions sooner, then resume the normal polling rate.
    interval = .015
    while valid() and time.monotonic() < until:
        if test():
            return True
        remaining = until - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
        interval = min(.05, interval * 2)
    return False


def run(action, client, stopped, valid, update, factory=None, *, plan=None):
    expected = getattr(plan, 'expected_window', None)
    if plan is not None:
        plan.expected_window = None

    def live():
        return not stopped.is_set() and valid()
    if not live():
        return None
    try:
        desktop = (factory or Windows)()
        target = desktop.target(action)
        if expected and target and (target[:3] != expected or desktop.identity() != expected):
            raise Unavailable('The active window changed between steps. I stopped.')
        draft = None
        if action.kind == 'type' and not (
                getattr(plan, 'session_control', False) is True and plan.direct
                and action.value.isprintable()):
            draft = Draft(action.value, '', stopped, valid)
            update('Review the window for Notepad dictation.', review=draft)
            while draft.active() and not draft.done.wait(.1):
                pass
            if not draft.active() or not draft.approved:
                return 'Dictation cancelled.'
            if not wait_for(lambda: desktop.foreground() == target[0], live, .8):
                return 'Notepad lost focus. Nothing was inserted.'
        if not live():
            return None
        client.json('heartbeat')
        if not live() or (draft is not None and not draft.active()):
            return 'Desktop action cancelled.'
        if target != desktop.target(action) or (expected and target and desktop.identity() != expected):
            return 'The target changed. I cancelled the action.'
        if not live():
            return None
        update('Kyrex is working…')
        reply = desktop.perform(action, target, live)
        if plan is not None:
            plan.expected_window = desktop.verified_window
        return reply
    except (Unavailable, pointer.TargetError) as exc:
        return str(exc)
    except Exception:
        return 'I could not verify the desktop action. Check the window before trying again.'


class Unavailable(Exception):
    pass


def system_file(name):
    folder = c.create_unicode_buffer(32768)
    if not c.WinDLL('kernel32').GetSystemDirectoryW(folder, len(folder)):
        raise OSError()
    return Path(folder.value) / name


def automation():
    import comtypes.client as com
    com.gen_dir = None
    module = com.GetModule(str(system_file('UIAutomationCore.dll')))
    return module, com.CreateObject(module.CUIAutomation, interface=module.IUIAutomation)


class Windows:
    verified_window = None

    def __init__(self):
        self.ui = c.WinDLL('user32')
        self.kernel = c.WinDLL('kernel32')
        self.ui.GetForegroundWindow.restype = w.HWND
        self.kernel.OpenProcess.restype = w.HANDLE
        self.ui.GetShellWindow.restype = w.HWND
        self.ui.GetDesktopWindow.restype = w.HWND
        self.ui.SendMessageTimeoutW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM,
                                                w.UINT, w.UINT, c.POINTER(c.c_size_t)]

    def foreground(self):
        return self.ui.GetForegroundWindow()

    def identity(self):
        hwnd = self.foreground()
        if not hwnd or hwnd in (self.ui.GetShellWindow(), self.ui.GetDesktopWindow()):
            raise Unavailable('Bring an application window to the front first.')
        pid = w.DWORD()
        thread = self.ui.GetWindowThreadProcessId(w.HWND(hwnd), c.byref(pid))
        return hwnd, pid.value, thread

    def process(self, pid):
        handle = self.kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ''
        try:
            path = c.create_unicode_buffer(32768)
            size = w.DWORD(len(path))
            if self.kernel.QueryFullProcessImageNameW(w.HANDLE(handle), 0, path, c.byref(size)):
                return Path(path.value).name.lower()
            return ''
        finally:
            self.kernel.CloseHandle(w.HANDLE(handle))

    def calculator_in_front(self, identity):
        names = ('calculatorapp.exe', 'calculator.exe')
        process = self.process(identity[1])
        if process != 'applicationframehost.exe':
            return process in names
        # A frame host alone could be any packaged app. Verify its visible child.
        found = False

        @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        def inspect(hwnd, _):
            nonlocal found
            pid = w.DWORD()
            if (self.ui.IsWindowVisible(w.HWND(hwnd))
                    and self.ui.GetWindowThreadProcessId(w.HWND(hwnd), c.byref(pid))
                    and self.process(pid.value) in names):
                found = True
                return False
            return True

        self.ui.EnumChildWindows(w.HWND(identity[0]), inspect, 0)
        return found and self.foreground() == identity[0]

    def notepad_window(self):
        # Prefer a focused document. Otherwise require one unambiguous main
        # window, including a minimized one. Never match a document by title.
        def identify(hwnd):
            if not hwnd:
                return None
            handle = w.HWND(hwnd)
            name = c.create_unicode_buffer(100)
            self.ui.GetClassNameW(handle, name, len(name))
            if (name.value.casefold() != 'notepad' or not self.ui.IsWindowVisible(handle)
                    or not self.ui.IsWindowEnabled(handle)):
                return None
            pid = w.DWORD()
            thread = self.ui.GetWindowThreadProcessId(handle, c.byref(pid))
            if thread and self.process(pid.value) == 'notepad.exe':
                return hwnd, pid.value, thread
            return None

        active = identify(self.foreground())
        if active:
            return active
        matches = []

        @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        def inspect(hwnd, _):
            try:
                candidate = identify(hwnd)
                if candidate:
                    matches.append(candidate)
                return len(matches) < 2
            except Exception:
                return False

        if self.ui.EnumWindows(inspect, 0) and len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise Unavailable('Which Notepad window? Bring the one you want to the front.')
        raise Unavailable('Open Notepad or bring its main window to the front first.')

    def target(self, action):
        if action.kind in ('open', 'site'):
            return ()
        if action.kind == 'window' and action.app == 'notepad':
            return self.notepad_window()
        identity = self.identity()
        if action.kind == 'point' and action.app and self.process(identity[1]) not in pointer.BROWSERS:
            raise Unavailable('Bring the browser page to the front first.')
        if action.kind == 'window' and action.app == 'calculator' and not self.calculator_in_front(identity):
            raise Unavailable('Bring Calculator to the front first.')
        if action.kind == 'close':
            name = c.create_unicode_buffer(100)
            self.ui.GetClassNameW(w.HWND(identity[0]), name, len(name))
            if (action.value != 'notepad' or self.process(identity[1]) != 'notepad.exe'
                    or name.value.casefold() != 'notepad'):
                raise Unavailable('Bring the main Notepad window to the front first.')
        if action.kind == 'type':
            if self.process(identity[1]) != 'notepad.exe':
                raise Unavailable('Focus the Notepad document and try again.')
            return identity + self.editor(identity)
        if action.kind == 'button':
            if self.process(identity[1]) not in ('calculatorapp.exe', 'calculator.exe', 'applicationframehost.exe'):
                raise Unavailable('Bring Calculator to the front first.')
        return identity

    def message(self, hwnd, msg, wp=0, lp=0):
        result = c.c_size_t()
        if not self.ui.SendMessageTimeoutW(hwnd, msg, wp, lp, 2, 750, c.byref(result)):
            raise OSError()
        return result.value

    def document_text(self, hwnd, length):
        # WM_GETTEXT counts UTF-16 units. Leave room to detect unexpected growth.
        if length > 1_000_000:
            raise Unavailable('This document is too long to verify.')
        buffer = c.create_unicode_buffer(length + 2)
        if self.message(hwnd, 0x000D, len(buffer), c.addressof(buffer)) != length:
            raise Unavailable('The document changed. Check Notepad before repeating.')
        return buffer.value.encode('utf-16-le')

    def editor(self, identity):
        class Info(c.Structure):
            _fields_ = [('cbSize', w.DWORD), ('flags', w.DWORD)] + [
                (name, w.HWND) for name in ('active', 'focus', 'capture', 'menu', 'move', 'caret')
            ] + [('rect', w.RECT)]
        info = Info()
        info.cbSize = c.sizeof(info)
        name = c.create_unicode_buffer(100)
        if (not self.ui.GetGUIThreadInfo(identity[2], c.byref(info)) or not info.focus
                or info.active != identity[0] or not self.ui.IsChild(w.HWND(identity[0]), w.HWND(info.focus))):
            raise Unavailable('Click in the Notepad editing area first.')
        self.ui.GetClassNameW(w.HWND(info.focus), name, len(name))
        if name.value.lower() not in ('edit', 'richeditd2dpt', 'richedit50w'):
            raise Unavailable('I could not identify the Notepad editor.')
        start, end = w.DWORD(), w.DWORD()
        self.message(info.focus, 0x00B0, c.addressof(start), c.addressof(end))
        if start.value != end.value:
            raise Unavailable('Clear the selection first so no text is replaced.')
        return info.focus, start.value, self.message(info.focus, 0x000E)

    def perform(self, action, target, live):
        if action.kind == 'site':
            url = pointer.SITES[action.value]
            if not live():
                return None
            os.startfile(url)
            return 'I asked your browser to open ' + action.value + '.'
        if action.kind == 'point':
            if not live() or self.target(action) != target:
                return 'Pointer move cancelled.'
            return pointer.point(self, action, target, live, automation)
        if action.kind == 'open':
            executable = system_file(APPS[action.value])
            if not live():
                return None
            try:
                if action.value == 'calculator':
                    # Activate the packaged Windows app without a command shell.
                    os.startfile('calculator:')
                else:
                    subprocess.Popen([str(executable)], cwd=str(executable.parent))
            except OSError:
                if action.value != 'calculator' or not live():
                    raise
                subprocess.Popen([str(executable)], cwd=str(executable.parent))

            def opened():
                try:
                    identity = self.identity()
                except Unavailable:
                    return False  # The shell can own focus during activation.
                match = (self.process(identity[1]) == 'notepad.exe' if action.value == 'notepad'
                         else self.calculator_in_front(identity))
                if match:
                    self.verified_window = identity
                return match
            if wait_for(opened, live, 8):
                return action.value.title() + ' is in front.'
            return 'I requested the app but could not verify its window.'
        if action.kind == 'close':
            if not live() or self.target(action) != target or not live():
                return 'Close cancelled.'
            hwnd = w.HWND(target[0])
            # WM_CLOSE leaves document handling and any save prompt to Notepad.
            if not self.ui.PostMessageW(hwnd, 0x0010, 0, 0):
                return 'Windows declined the close request.'
            if wait_for(lambda: not self.ui.IsWindow(hwnd), live):
                return 'The Notepad window closed.'
            return 'I requested close. Check Notepad for a save prompt.'
        if action.kind == 'window':
            hwnd = w.HWND(target[0])
            cmd = {'maximize': 3, 'minimize': 6, 'restore': 9}[action.value]
            if not live() or self.target(action) != target or not live():
                return 'Window action cancelled.'
            self.ui.ShowWindowAsync(hwnd, cmd)
            def verified():
                if not self.ui.IsWindow(hwnd):
                    return False
                return (bool(self.ui.IsZoomed(hwnd)), bool(self.ui.IsIconic(hwnd))) == (cmd == 3, cmd == 6)
            if wait_for(verified, live):
                self.verified_window = target[:3]
                return 'Window ' + action.value + 'd.'
            return 'I could not verify the window change.'
        if action.kind == 'type':
            before = self.document_text(target[3], target[5])
            offset = target[4] * 2
            inserted = action.value.encode('utf-16-le')
            expected = before[:offset] + inserted + before[offset:]
            buffer = c.create_unicode_buffer(action.value)
            if not live() or self.target(action) != target:
                return 'Dictation cancelled.'
            self.message(target[3], 0x00C2, 1, c.addressof(buffer))
            if live() and self.document_text(target[3], len(expected) // 2) == expected:
                return 'Verified in Notepad. Nothing sent.'
            return 'I could not verify the insertion. Check Notepad before repeating.'
        return self.press(action, target, live)

    def press(self, action, target, live):
        import comtypes
        comtypes.CoInitialize()
        try:
            module, api = automation()
            root = api.ElementFromHandle(target[0])
            def find(key):
                condition = api.CreatePropertyCondition(30011, key)
                return root.FindFirst(4, condition)
            button = find(action.value)
            display = find('CalculatorResults')
            if (not button or not display or button.CurrentControlType != 50000
                    or self.process(button.CurrentProcessId) not in ('calculatorapp.exe', 'calculator.exe')):
                raise Unavailable('Open Calculator in standard mode first.')
            before = display.CurrentName
            pattern = button.GetCurrentPattern(10000).QueryInterface(module.IUIAutomationInvokePattern)
            if not live() or self.target(action) != target or not live():
                return 'Calculator action cancelled.'
            pattern.Invoke()
            if wait_for(lambda: display.CurrentName != before, live, .8):
                return 'Calculator now shows ' + display.CurrentName[:90]
            return 'I invoked the button. The display did not change.'
        finally:
            comtypes.CoUninitialize()
