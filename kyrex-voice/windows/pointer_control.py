"""Local Kbot pointer targeting. No clicks, screen capture or outbound UI data."""
import ctypes as c
from ctypes import wintypes as w
import re
import time

SITES = {
    'facebook': 'https://www.facebook.com/', 'chatgpt': 'https://chatgpt.com/',
    'youtube': 'https://www.youtube.com/', 'gmail': 'https://mail.google.com/',
    'google': 'https://www.google.com/', 'google maps': 'https://maps.google.com/',
    'github': 'https://github.com/', 'linkedin': 'https://www.linkedin.com/',
    'instagram': 'https://www.instagram.com/', 'reddit': 'https://www.reddit.com/',
    'outlook': 'https://outlook.live.com/', 'amazon': 'https://www.amazon.com/',
}
ALIASES = {'face book': 'facebook', 'chat gpt': 'chatgpt', 'chat g p t': 'chatgpt',
           'you tube': 'youtube', 'git hub': 'github', 'linked in': 'linkedin'}
BROWSERS = {'chrome.exe', 'msedge.exe', 'firefox.exe', 'brave.exe', 'opera.exe'}


def intent(short):
    # Parse the operation separately from the target. A label is data only.
    request = re.sub(r'^(?:on my (?:pc|computer),? )?(?:(?:i (?:want|need) you to|'
                     r"i(?:'|’)d like you to|(?:can|could|would) you) )?(?:please,? )?", '', short)
    request = re.sub(r',? please$', '', request)
    site = re.fullmatch(r'(?:open(?: up)?|pull up|go to|take me to|launch|bring up|navigate to|'
                        r'visit|show me) (?:the )?([a-z .]{1,45}?)(?: website| page)?'
                        r'(?: (?:in|on) (?:my |the )?(?:browser|pc|computer))?', request)
    if site:
        name = site[1]
        key = ALIASES.get(name, name)
        for label, url in SITES.items():
            if key == label or name == url.split('/')[2].removeprefix('www.'):
                return 'site', label, ''
    move = re.fullmatch(
        r'(?:(?:move|put|place|position|bring|take|slide) (?:my |the |your )?'
        r'(?:mouse(?: pointer| cursor)?|cursor|pointer|it) (?:over )?(?:to|on|onto|over|into|inside|in)|'
        r'hover (?:the mouse |my mouse )?(?:on|over)|point (?:at|to)) '
        r'(?:the |that )?(.{1,100}?)(?: (?:on|in) (?:the )?([a-z0-9 .]{1,40}?)'
        r'(?: page| website| tab| window))?', request)
    if not move or re.search(r'\b(?:then|and|click|press|type|instead)\b', move[1]):
        return None
    label = normalize(move[1])
    if not label:
        return None
    page = normalize(move[2] or '')
    if not page:
        target, sep, suffix = label.rpartition(' on ')
        if sep and normalize(suffix) in SITES:
            label, page = normalize(target), normalize(suffix)
    return 'point', label, page


def normalize(value):
    value = ' '.join(re.findall(r'\w+', (value or '').casefold().replace('_', ' ')))
    value = re.sub(r' (?:icon|button|link|image|symbol|control)$', '', value)
    return ALIASES.get(value, value)


SEARCH = {'search bar', 'search box', 'search field', 'search input', 'search textbox'}


def search_field(item):
    if item.CurrentControlType not in (50004, 50003):
        return False
    name = accessible_label(item)
    if not name and getattr(item, 'CurrentAutomationId', '') in ('search', 'searchbox', 'search-input'):
        name = 'search'
    return ('search' in name.split() and not {'address', 'url', 'enter'} & set(name.split())
            and not item.CurrentIsPassword and item.CurrentIsEnabled)


def video_rank(label, name):
    # YouTube appends channel, duration and view count to the accessible name.
    if label and name == label:
        return 6
    if not label or (' ' + label + ' ') not in (' ' + name + ' '):
        return 0
    return 5 if name.startswith(label + ' ') else 4


def score(label, name):
    if label == name:
        return 3
    if not name or len(name) > 100:
        return 0
    tokens = name.split()
    if len(tokens) <= 6 and (' ' + label + ' ') in (' ' + name + ' '):
        return 2
    return 0


class TargetError(Exception):
    pass


def accessible_label(item):
    return normalize(item.CurrentName or item.CurrentHelpText)


class Ambiguous(TargetError):
    pass


class Missing(TargetError):
    pass


def scope(root, api, page):
    # UI Automation control types: document, button, link, image, menu item,
    # tab item, edit, checkbox and list item. Never read values or passwords.
    if page:
        # Scope to the named active browser document, never other tabs.
        docs = root.FindAll(4, api.CreatePropertyCondition(30003, 50030))
        pages = []
        for i in range(min(docs.Length, 32)):
            doc = docs.GetElement(i)
            if not doc.CurrentIsOffscreen and (' ' + page + ' ') in (' ' + normalize(doc.CurrentName) + ' '):
                pages.append(doc)
        if len(pages) != 1:
            raise TargetError('Bring the requested page to the front so I can identify it.')
        root = pages[0]
    return root


def locate(root, api, label, page, live, *, types=None, video=False):
    root = scope(root, api, page)
    search = label in SEARCH and not types and not video
    if search:
        types = (50004, 50003)
    if video:
        types = (50005,)
    types = types or (50000, 50005, 50006, 50011, 50019, 50004, 50002, 50007, 50025, 50031)
    condition = api.CreatePropertyCondition(30003, types[0])
    for kind in types[1:]:
        condition = api.CreateOrCondition(condition, api.CreatePropertyCondition(30003, kind))
    condition = api.CreateAndCondition(condition, api.CreatePropertyCondition(30022, False))
    items = root.FindAll(4, condition)
    if items.Length > 500:
        raise TargetError('There are too many controls here. Narrow the view and try again.')
    candidates = {}
    for i in range(items.Length):
        if not live():
            return None
        item = items.GetElement(i)
        if item.CurrentIsOffscreen or item.CurrentIsPassword:
            continue
        if video:
            rank = video_rank(label, accessible_label(item))
            if not rank or item.CurrentControlType != 50005 or not item.CurrentIsEnabled:
                continue
        elif search:
            if not search_field(item):
                continue
            rank = 5 if item.CurrentControlType == 50004 else 4
        else:
            rank = score(label, accessible_label(item))
        if not rank:
            for field in ('CurrentHelpText', 'CurrentAutomationId', 'CurrentAriaProperties'):
                try:
                    value = getattr(item, field, '')
                except Exception:
                    continue
                if isinstance(value, str) and value:
                    if field == 'CurrentAriaProperties':
                        names = re.findall(r'(?:^|;)\s*(?:label|aria-label)=([^;]+)', value, re.I)
                        value = ' '.join(names)
                    value = re.sub(r'([a-z])([A-Z])', r'\1 \2', value)
                    if score(label, normalize(value)):
                        rank = 1
                        break
        if not rank:
            continue
        rect = item.CurrentBoundingRectangle
        if rect.right <= rect.left or rect.bottom <= rect.top:
            continue
        center = ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        if center not in candidates or rank > candidates[center][0]:
            candidates[center] = rank, item
    if not candidates:
        raise Missing('I couldn’t find a visible control with that label. Try its tooltip or button name.')
    best = max(rank for rank, _ in candidates.values())
    matches = [(center, item) for center, (rank, item) in candidates.items() if rank == best]
    if len(matches) != 1:
        raise Ambiguous('More than one control matches. Give me a more specific label.')
    return matches[0]


def point(desktop, action, target, live, automation):
    import comtypes
    comtypes.CoInitialize()
    try:
        _, api = automation()
        result = locate(api.ElementFromHandle(target[0]), api, action.value, action.app, live)
        if result is None:
            return None
        (x, y), item = result
        return glide(desktop, action, target, live, item, x, y)
    finally:
        comtypes.CoUninitialize()



def glide(desktop, action, target, live, item, x, y, visual=False):
    ui = desktop.ui
    ui.WindowFromPhysicalPoint.argtypes = [w.POINT]
    ui.WindowFromPhysicalPoint.restype = w.HWND
    ui.GetAncestor.restype = w.HWND

    def visible():
        hwnd = ui.WindowFromPhysicalPoint(w.POINT(x, y))
        return hwnd and ui.GetAncestor(w.HWND(hwnd), 2) == target[0]

    rect = item.CurrentBoundingRectangle
    if (not visible() or item.CurrentIsOffscreen or item.CurrentIsPassword
            or (not visual and not score(action.value, accessible_label(item)))
            or not (rect.left <= x < rect.right and rect.top <= y < rect.bottom)):
        raise TargetError('That control moved or is covered. I left the pointer alone.')
    pos = w.POINT()
    if not ui.GetPhysicalCursorPos(c.byref(pos)):
        raise TargetError('Windows couldn’t read the pointer position.')
    start = previous = (pos.x, pos.y)
    for step in range(1, 17):
        if not live() or desktop.identity() != target or not visible() or not live():
            return 'I stopped moving the pointer.'
        if not ui.GetPhysicalCursorPos(c.byref(pos)) or (pos.x, pos.y) != previous:
            return 'You have the pointer.'
        t = step / 16
        t = t * t * (3 - 2 * t)
        previous = (round(start[0] + t * (x - start[0])), round(start[1] + t * (y - start[1])))
        if not ui.SetPhysicalCursorPos(*previous):
            raise TargetError('Windows declined the pointer move.')
        time.sleep(.012)
    if ui.GetPhysicalCursorPos(c.byref(pos)) and (pos.x, pos.y) == (x, y):
        return 'I moved the pointer there.'
    return 'I couldn’t verify the pointer position.'
