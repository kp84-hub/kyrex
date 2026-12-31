"""Select one installed AppsFolder item or one existing top-level window by name."""
import ctypes as c
from ctypes import wintypes as w
import os
import re
from pathlib import PureWindowsPath

from desktop_actions import Action, wait_for, Unavailable
from kbot_input import BLOCKED
import kbot_ui as ui
from pointer_control import normalize, TargetError


def intent(phrase):
    match = re.fullmatch(r'(switch to|bring up|open|launch|start) (?:the )?([\w -]{2,70}?)(?: app| window)?', phrase)
    if match and not re.search(r'\b(?:then|and|never|except|not|instead|cmd|powershell|terminal|regedit|command prompt)\b', match[2]):
        return Action('switch' if match[1] == 'switch to' else 'app', match[2])


def unique(items):
    if len(items) != 1:
        raise TargetError('I need one matching app or window. Try its full name.')
    return items[0]


def installed(name):
    import comtypes.client
    folder = comtypes.client.CreateObject('Shell.Application', dynamic=True).NameSpace('shell:AppsFolder')
    matches = []
    for item in folder.Items():
        if normalize(item.Name) != normalize(name):
            continue
        path = item.Path
        if not path or path.startswith('\\\\') or PureWindowsPath(path).name.casefold() in BLOCKED:
            continue
        matches.append((item.Name, path, item))
    return unique(matches)


def windows(desktop, name):
    matches = []
    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def collect(hwnd, _):
        handle = w.HWND(hwnd)
        pid = w.DWORD()
        thread = desktop.ui.GetWindowThreadProcessId(handle, c.byref(pid))
        if not desktop.ui.IsWindowVisible(handle) or pid.value == os.getpid():
            return True
        title = c.create_unicode_buffer(512)
        desktop.ui.GetWindowTextW(handle, title, len(title))
        proc = desktop.process(pid.value)
        if proc and proc not in BLOCKED and title.value and (
                normalize(name) == normalize(proc.removesuffix('.exe')) or
                ' ' + normalize(name) + ' ' in ' ' + normalize(title.value) + ' '):
            matches.append(((hwnd, pid.value, thread), title.value, proc))
        return True
    if not desktop.ui.EnumWindows(collect, 0):
        raise TargetError('I couldn’t check open windows.')
    return unique(matches)


def execute(step, turn):
    with ui.connection() as (desktop, _, api):
        if step.kind == 'switch':
            selection = windows(desktop, step.value)
            identity, title, proc = selection
            if getattr(turn, 'session_control', False) is not True or not turn.direct:
                turn.confirm(f'Switch to {title[:100]} in {proc}?', 'Switch window')
            if windows(desktop, step.value) != selection or not turn.live():
                raise TargetError('The requested window changed.')
            handle = w.HWND(identity[0])
            if desktop.ui.IsIconic(handle):
                desktop.ui.ShowWindowAsync(handle, 9)
            desktop.ui.SetForegroundWindow(handle)
            if not wait_for(lambda: desktop.foreground() == identity[0], turn.live):
                raise TargetError('Windows did not bring the requested window forward.')
            ui.ensure(desktop, identity, turn)
            turn.expected_window = identity
            return 'I verified the requested window is in front.'
        label, path, _ = installed(step.value)
        binary = PureWindowsPath(path)
        routine = (getattr(turn, 'session_control', False) is True and turn.direct
                   and binary.is_absolute() and '..' not in binary.parts and binary.name.lower() in {
                       'chrome.exe', 'msedge.exe', 'firefox.exe', 'notepad.exe', 'calc.exe',
                       'mspaint.exe', 'explorer.exe', 'winword.exe', 'excel.exe', 'outlook.exe'}
                   and any(binary.is_relative_to(PureWindowsPath(os.environ[key]))
                           for key in ('ProgramFiles', 'ProgramFiles(x86)', 'SystemRoot') if os.environ.get(key)))
        if not routine:
            turn.confirm(f'Launch the installed app {label[:90]}?\n{path[:300]}', 'Launch app')
        new_label, new_path, item = installed(step.value)
        if (label, path) != (new_label, new_path) or not turn.live():
            raise TargetError('The selected app changed.')
        item.InvokeVerb()
        def ready():
            try:
                identity = desktop.identity()
                proc = desktop.process(identity[1])
                if not proc or proc in BLOCKED:
                    return False
                title = api.ElementFromHandle(identity[0]).CurrentName or ''
                if (normalize(label) == normalize(proc.removesuffix('.exe')) or
                        ' ' + normalize(label) + ' ' in ' ' + normalize(title) + ' '):
                    ui.ensure(desktop, identity, turn)
                    turn.expected_window = identity
                    return True
            except Unavailable:
                return False
        if not wait_for(ready, turn.live, 8):
            raise TargetError('I requested the app once but couldn’t verify its window.')
        return 'I found the requested app in front.'
