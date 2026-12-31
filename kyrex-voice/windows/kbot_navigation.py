"""Local interpretation of named destinations. Only reviewed, fixed search endpoints."""
import os
import re
from urllib.parse import quote_plus

from desktop_actions import Action, Unavailable, parse
import pointer_control as pointer

SEARCH = {'google': 'https://www.google.com/search?q=',
          'facebook': 'https://www.facebook.com/search/top/?q=',
          'youtube': 'https://www.youtube.com/results?search_query='}


def intent(phrase):
    destination = re.fullmatch(r'(?:navigate to|go to|take me to|bring me to|visit) (.{1,150})', phrase)
    search = re.fullmatch(r'(?:look up|search(?: (google|facebook|youtube))? for) (.{1,150})', phrase)
    if destination:
        label = destination[1]
        app = parse('open ' + label)
        if app and app.kind in ('open', 'site'):
            return app
        site = re.fullmatch(r'(.+?) on (facebook|youtube|google)', label)
        return Action('search', site[1], site[2]) if site else Action('navigate', label)
    if search:
        return Action('search', search[2], search[1] or 'google')


def execute(step, turn):
    import kbot_ui as ui
    if step.kind == 'navigate':
        # Never treat the contents of a web page as a new instruction.
        try:
            with ui.connection() as (desktop, module, api):
                identity = desktop.identity()
                if turn.expected_window and turn.expected_window != identity:
                    raise pointer.TargetError('The active window changed between steps.')
                root = api.ElementFromHandle(identity[0])
                label = pointer.normalize(step.value)
                if not label:
                    raise pointer.TargetError('What destination should I look for?')
                found = pointer.locate(root, api, label, '', turn.live, types=(50005, 50000, 50011, 50019))
                if not found:
                    raise pointer.TargetError('PC control stopped.')
                _, item = found
                ui.ensure(desktop, identity, turn)
                ui.visible(desktop, identity, item)
                return ui.click(item, ui.binding(item), root, desktop, identity, turn, module)
        except (pointer.Missing, Unavailable):
            pass
    site = step.app or 'google'
    prompt = 'I couldn’t find a visible link. ' if step.kind == 'navigate' else ''
    if (step.kind != 'search' or getattr(turn, 'session_control', False) is not True
            or not turn.direct or re.search(r'\b(?:password|passcode|secret|token|pin|otp)\b', step.value, re.I)):
        turn.confirm(prompt + f'Search {site.title()} for “{step.value}”? This sends those words to '
                 f'{site.title()} and opens results in your browser. Cancel if I misheard.',
                 'Search once')
    url = SEARCH[site] + quote_plus(step.value)
    if not turn.live():
        raise pointer.TargetError('PC control stopped.')
    os.startfile(url)
    ui.wait_site(site, turn, expected_search=url)
    return 'I opened the search results on ' + site.title() + '.', None, turn.expected_window


def chrome_intent(phrase):
    match = re.fullmatch(r'(?:open|start|launch|bring up)(?: up)? (?:google )?chrome'
                         r'(?:,? (?:and then |then |and )?(?:go to|visit|open|navigate to|take me to) (.+))?', phrase)
    if match:
        if not match[1]:
            return Action('chrome', '')
        site = parse('open ' + match[1])
    else:
        match = re.fullmatch(r'(?:open|visit|go to|launch) (.+) in (?:google )?chrome', phrase)
        if not match:
            return None
        site = parse('open ' + match[1])
    if site and site.kind == 'site':
        return Action('chrome', site.value)


def chrome_path():
    from pathlib import Path
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe') as key:
            value, kind = winreg.QueryValueEx(key, '')
        path = Path(value.strip('"'))
        if (kind == winreg.REG_SZ and path.is_absolute() and not path.drive.startswith('\\')
                and path.name.lower() == 'chrome.exe' and path.is_file()):
            return str(path)
    except (OSError, ValueError, AttributeError):
        pass
    raise pointer.TargetError('I couldn’t verify a system installation of Chrome. Try opening the site in your default browser.')


def open_chrome(site, turn):
    import subprocess
    import kbot_ui as ui
    from desktop_actions import Windows, wait_for
    command = [chrome_path()]
    if site:
        command.append(pointer.SITES[site])
    turn.check()
    subprocess.Popen(command, shell=False)
    if site:
        ui.wait_site(site, turn, required_browser='chrome.exe')
        return 'I verified the ' + site + ' address in Chrome.'
    desktop = Windows()
    def ready():
        try:
            identity = desktop.identity()
            if desktop.process(identity[1]) == 'chrome.exe':
                turn.expected_window = identity
                return True
        except Unavailable:
            return False
    if not wait_for(ready, turn.live, 8):
        raise pointer.TargetError('I requested Chrome but couldn’t verify its window.')
    return 'Chrome is in front.'
