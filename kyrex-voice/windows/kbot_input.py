"""Foreground-only Windows pointer and keyboard actions with one-use spoken review."""
import ctypes as c
from ctypes import wintypes as w
import re
import time
import kbot_native

from desktop_actions import Action, wait_for
import kbot_ui as ui
import kbot_cloud
from pointer_control import TargetError, locate, normalize

KEYS = {
    'tab': (9,), 'shift tab': (16, 9), 'escape': (27,), 'enter': (13,), 'space': (32,),
    'home': (36,), 'end': (35,), 'page up': (33,), 'page down': (34,),
    'left': (37,), 'right': (39,), 'up': (38,), 'down': (40,),
    'control a': (17, 65), 'control c': (17, 67), 'control f': (17, 70),
    'control l': (17, 76), 'control t': (17, 84), 'control w': (17, 87),
    'control shift t': (17, 16, 84), 'control tab': (17, 9), 'control shift tab': (17, 16, 9),
    'control z': (17, 90), 'control y': (17, 89), 'control s': (17, 83),
    'control plus': (17, 187), 'control minus': (17, 189), 'control zero': (17, 48),
    'alt left': (18, 37), 'alt right': (18, 39), 'f5': (116,),
}
SHORTCUTS = {
    'go back': 'alt left', 'go forward': 'alt right', 'refresh the page': 'f5',
    'reload the page': 'f5', 'new tab': 'control t', 'open a new tab': 'control t',
    'close this tab': 'control w', 'reopen the last tab': 'control shift t',
    'next tab': 'control tab', 'previous tab': 'control shift tab',
    'focus the address bar': 'control l', 'zoom in': 'control plus',
    'zoom out': 'control minus', 'reset zoom': 'control zero', 'select all': 'control a',
    'copy the selection': 'control c', 'undo that': 'control z',
}
BLOCKED = {'cmd.exe', 'powershell.exe', 'pwsh.exe', 'windowsterminal.exe', 'conhost.exe',
           'regedit.exe', 'consent.exe', 'credentialuibroker.exe', 'logonui.exe', 'taskmgr.exe'}
BROWSER_KEYS = {'control t', 'control w', 'control shift t', 'control tab', 'control shift tab',
                'control l', 'alt left', 'alt right', 'f5'}


def intent(phrase):
    display = re.fullmatch(
        r'(?:move|put|bring) (?:the |my )?(?:mouse|pointer|cursor) (?:over )?(?:to|on) '
        r'(?:the )?(?:(?:middle|center) of (?:the )?)?(left|right|top|bottom|other)(?: hand)? (?:monitor|display|screen)', phrase)
    if display:
        return Action('mouse', 'display:' + display[1], 'move')
    wheel_command = re.fullmatch(r'(?:mouse wheel|wheel|scroll here) (up|down)', phrase)
    if wheel_command:
        return Action('wheel', wheel_command[1])
    if phrase in SHORTCUTS:
        return Action('keys', SHORTCUTS[phrase])
    key = re.fullmatch(r'(?:press|hit|use) (?:the )?(.+?)(?: key)?', phrase)
    if not key:
        key = re.fullmatch(r'(?:click|tap)(?: on)? (?:the )?(.+?) key', phrase)
    if not key:
        key = re.fullmatch(r'(?:click|tap)(?: on)? (?:the )?(enter|escape|esc|spacebar|return)', phrase)
    if key:
        name = ' '.join(key[1].replace('ctrl', 'control').replace('+', ' ').replace(' arrow', '').split())
        name = name.replace(' plus ', ' ').removeprefix('arrow ')
        name = {'esc':'escape', 'return':'enter', 'spacebar':'space', 'space bar':'space'}.get(name, name)
        if name in KEYS:
            return Action('keys', name)
    if phrase in ('show the mouse grid', 'show mouse grid', 'mouse grid'):
        return Action('mouse', 'grid', 'move')
    phrase = re.sub(r'^move (?:my |the )?(?:mouse(?: pointer| cursor)?|pointer|cursor) (?:over to |to )?',
                    'move the mouse ', phrase)
    move = re.fullmatch(r'(?:move|nudge)(?: (?:the |my )?(mouse|pointer|cursor))? '
                        r'(?:(\d{1,4})(?: pixels?)? |(a little|a bit|slightly) )?(?:(?:to )?the )?'
                        r'(left|right|up|down)(?: (\d{1,4})(?: pixels?)?| (a little|a bit|slightly))?', phrase)
    if move:
        device, before, small, direction, after, little = move.groups()
        if (before or small) and (after or little):
            return
        if device or before or after or phrase.startswith('nudge'):
            distance = before or after or ('20' if small or little else '50')
            return Action('mouse', direction + ' ' + distance, 'move')
    drag = re.fullmatch(r'drag (.{1,90}?) (?:over )?to (.{1,90})', phrase)
    if drag:
        return Action('drag', drag[1], drag[2])
    match = re.fullmatch(r'(right[ -]click|double[ -]click|click|point|move (?:the )?(?:mouse|pointer|cursor))'
                         r'(?: (?:on |to |at )?(.+))?', phrase)
    if not match:
        return
    verb, target = match[1].replace('-', ' '), match[2] or 'here'
    verb = 'move' if verb == 'point' or verb.startswith('move ') else verb
    if (verb in ('right click', 'double click') or
            re.fullmatch(r'here|there|under the (?:mouse|pointer)|(?:the )?(?:center|middle|top left|top right|bottom left|bottom right)'
                         r'|(?:grid|square) \d{1,2}|(?:x )?\d{1,5}[, ]+(?:y )?\d{1,5}', target)):
        return Action('mouse', target, verb)


class Mouse(c.Structure):
    _fields_ = [('x', w.LONG), ('y', w.LONG), ('data', w.DWORD), ('flags', w.DWORD),
                ('time', w.DWORD), ('info', c.c_size_t)]


class Key(c.Structure):
    _fields_ = [('vk', w.WORD), ('scan', w.WORD), ('flags', w.DWORD),
                ('time', w.DWORD), ('info', c.c_size_t)]


class Event(c.Union):
    _fields_ = [('mouse', Mouse), ('key', Key)]


class Input(c.Structure):
    _fields_ = [('kind', w.DWORD), ('event', Event)]


def mouse(flags, data=0):
    return Input(0, Event(mouse=Mouse(0, 0, data, flags, 0, 0)))


def key(code, up=False):
    return Input(1, Event(key=Key(code, 0, (2 if up else 0) | (1 if 33 <= code <= 40 else 0), 0, 0)))


def send(desktop, events):
    packet = (Input * len(events))(*events)
    if desktop.ui.SendInput(len(events), packet, c.sizeof(Input)) != len(events):
        raise TargetError('Windows did not confirm all input. Check the app before repeating anything.')


def cursor(desktop):
    pos = w.POINT()
    if not desktop.ui.GetPhysicalCursorPos(c.byref(pos)):
        raise TargetError('I couldn’t locate the pointer.')
    return pos.x, pos.y


def guard(desktop, identity, turn, point=None):
    ui.ensure(desktop, identity, turn)
    proc = desktop.process(identity[1])
    if not proc or proc in BLOCKED:
        raise TargetError('I can’t safely send input to that window.')
    if point is not None:
        api = desktop.ui
        api.WindowFromPhysicalPoint.argtypes = [w.POINT]
        api.WindowFromPhysicalPoint.restype = w.HWND
        api.GetAncestor.restype = w.HWND
        hwnd = api.WindowFromPhysicalPoint(w.POINT(*point))
        if not hwnd or api.GetAncestor(w.HWND(hwnd), 2) != identity[0]:
            raise TargetError('Another window covers the target. I stopped.')


def idle(desktop):
    if any(desktop.ui.GetAsyncKeyState(k) & 0x8000 for k in (1, 2, 4, 16, 17, 18, 91, 92)):
        raise TargetError('Release the mouse buttons and modifier keys first.')


def glide(desktop, identity, turn, target):
    start = prior = cursor(desktop)
    for point in kbot_native.motion(start, target, time):
        ui.ensure(desktop, identity, turn)
        if point == target:
            guard(desktop, identity, turn, target)
        if cursor(desktop) != prior:
            raise TargetError('You have the pointer.')
        prior = point
        if not desktop.ui.SetPhysicalCursorPos(*prior):
            raise TargetError('Windows declined the pointer move.')
    if cursor(desktop) != target:
        raise TargetError('I couldn’t verify the pointer position.')


def display_rects(api):
    # Enumerate geometry only. Screenshots stay bound to the authorized HWND.
    rects = []
    callback_type = c.WINFUNCTYPE(w.BOOL, w.HANDLE, w.HDC, c.POINTER(w.RECT), w.LPARAM)
    @callback_type
    def collect(handle, dc, area, data):
        r = area.contents
        rects.append((r.left, r.top, r.right, r.bottom))
        return True
    with ui._dpi_context(api, -4):
        if not api.EnumDisplayMonitors(None, None, collect, 0) or not rects:
            raise TargetError('I couldn’t verify the display layout.')
    return rects


def display_target(side, rects, bounds=None):
    axis = 0 if side in ('left', 'right') else 1
    centers = [(r[axis] + r[axis+2]) for r in rects]
    edge = (min if side in ('left', 'top') else max)(centers)
    if len(rects) < 2 or centers.count(edge) != 1:
        raise TargetError('I need a distinct ' + side + ' display.')
    rect = rects[centers.index(edge)]
    if bounds is None:
        bounds = rect
    x, y, right, bottom = [op(a, b) for a, b, op in zip(rect, bounds, (max, max, min, min))]
    if right-x < 20 or bottom-y < 20:
        raise TargetError('Bring the window on the ' + side + ' display to the front first.')
    return (x+right)//2, (y+bottom)//2


def move_display(side, turn):
    """Explicit pointer-only handoff. Never capture or activate the other window."""
    with ui.connection() as (desktop, _, __):
        identity = desktop.identity()
        guard(desktop, identity, turn)
        idle(desktop)
        start = cursor(desktop)
        layout = sorted(display_rects(desktop.ui))
        if side == 'other':
            if len(layout) != 2:
                raise TargetError('Which display? Say left, right, top or bottom.')
            choices = [r for r in layout if not
                       (r[0] <= start[0] < r[2] and r[1] <= start[1] < r[3])]
            if len(choices) != 1:
                raise TargetError('I couldn’t identify the other display.')
            x, y, right, bottom = choices[0]
            target = ((x + right)//2, (y + bottom)//2)
        else:
            target = display_target(side, layout)
        if sorted(display_rects(desktop.ui)) != layout:
            raise TargetError('The display layout changed. Try again.')
        idle(desktop)
        guard(desktop, identity, turn)
        if cursor(desktop) != start:
            raise TargetError('You have the pointer.')
        # One absolute move avoids crossing gaps in an irregular monitor layout.
        if not desktop.ui.SetPhysicalCursorPos(*target) or cursor(desktop) != target:
            raise TargetError('I couldn’t verify the pointer position.')
        return 'I moved the pointer there.'


def point_for(target, crop, desktop, root, api, turn):
    ox, oy = crop.origin
    width, height = crop.image.size
    if re.fullmatch('display:(left|right|top|bottom)', target):
        return display_target(target.split(':')[1], display_rects(desktop.ui), (ox, oy, ox+width, oy+height))
    target = target.removeprefix('the ')
    if target in ('here', 'there', 'under the mouse', 'under the pointer'):
        return cursor(desktop)
    if target == 'grid':
        cols = 8
        boxes = [(i*width//cols, j*height//6, (i+1)*width//cols, (j+1)*height//6)
                 for j in range(6) for i in range(cols)]
        raw, display = ui.scene(crop, [(l+ox,t+oy,r+ox,b+oy) for l,t,r,b in boxes])
        index = turn.pick('Say the square number to move there. This preview stays local.', raw, display, False)
        if type(index) is not int or not 1 <= index <= 48:
            raise TargetError('Choose a number between 1 and 48.')
        target = 'grid ' + str(index)
    square = re.fullmatch(r'(?:grid|square) (\d+)', target)
    if square:
        n = int(square[1])-1
        if not 0 <= n < 48:
            raise TargetError('Choose a number between 1 and 48.')
        return ox + int((n%8+.5)*width/8), oy + int((n//8+.5)*height/6)
    pos = re.fullmatch(r'(?:x )?(\d{1,5})[, ]+(?:y )?(\d{1,5})', target)
    if pos:
        return ox + int(pos[1]), oy + int(pos[2])
    relative = re.fullmatch(r'(left|right|up|down) (\d{1,4})', target)
    if relative:
        x, y = cursor(desktop)
        anchor = getattr(turn, 'adjust_from', None)
        if isinstance(anchor, tuple) and anchor != (x, y):
            raise TargetError('You moved the pointer. Tell me where to point next.')
        dx, dy = {'left':(-1,0), 'right':(1,0), 'up':(0,-1), 'down':(0,1)}[relative[1]]
        return x + dx*int(relative[2]), y + dy*int(relative[2])
    if target in ('center', 'middle', 'top left', 'top right', 'bottom left', 'bottom right'):
        return (ox + (10 if 'left' in target else width-11 if 'right' in target else width//2),
                oy + (10 if 'top' in target else height-11 if 'bottom' in target else height//2))
    found = locate(root, api, normalize(target), '', turn.live)
    if not found:
        raise TargetError('PC control stopped.')
    ui.visible(desktop, desktop.identity(), found[1])
    return found[0]


def marked(crop, points):
    from PIL import ImageDraw
    picture = crop.image.copy()
    picture.thumbnail((1260, 850))
    pen = ImageDraw.Draw(picture)
    local = []
    for x, y in points:
        x = round((x-crop.origin[0])*picture.width/crop.image.width)
        y = round((y-crop.origin[1])*picture.height/crop.image.height)
        local.append((x,y))
        pen.ellipse((x-14,y-14,x+14,y+14), outline='#ff3080', width=3)
        pen.ellipse((x-2,y-2,x+2,y+2), fill='#ff3080')
    if len(local) == 2:
        pen.line(local, fill='#ff3080', width=2)
        pen.text(local[-1], ' DROP', fill='white', stroke_width=2, stroke_fill='black')
    return ui.jpeg(picture)


def fingerprint(crop, point):
    x,y = point
    return crop((x,y,x+1,y+1), 48).tobytes()


class Unverified(TargetError):
    """Input already dispatched. Never replay it."""


def changed(before, desktop, identity, turn):
    from PIL import ImageChops
    def observed():
        guard(desktop, identity, turn)
        now = ui.snapshot(desktop, identity, turn)
        if before.origin != now.origin or before.image.size != now.image.size:
            return True
        diff = ImageChops.difference(before.image, now.image).convert('L')
        # A blinking caret or a few antialiased pixels are not useful evidence.
        return sum(diff.histogram()[24:]) >= 100
    if not wait_for(observed, turn.live, 2):
        raise Unverified('I sent the input once but couldn’t verify a visible change. I stopped.')


def navigation_hit(point, desktop, identity, turn, module, api):
    """Resolve visual coordinates to a live navigation control before using approval."""
    if not getattr(turn, 'direct', False) or not kbot_cloud.permitted(turn, desktop, identity):
        return None
    try:
        item = api.ElementFromPoint(module.tagPOINT(*point))
        for _ in range(5):
            if not item or item.CurrentIsPassword or item.CurrentControlType == 50030:
                break
            l, t, r, b = ui.rect(item)
            if not (l <= point[0] < r and t <= point[1] < b):
                break
            if kbot_cloud.navigation(turn, desktop, identity, item):
                return item, ui.binding(item)
            if item.CurrentControlType in (50000, 50004, 50005, 50011):
                break
            item = api.ControlViewWalker.GetParentElement(item)
    except TargetError:
        raise
    except Exception:
        pass
    return None


def gesture(action, points, crop, desktop, identity, root, turn, *, target=None):
    title = root.CurrentName or ''
    for p in points:
        guard(desktop, identity, turn, p)
        fingerprint(crop, p)
    idle(desktop)
    if action == 'move':
        glide(desktop, identity, turn, points[0])
        # Remember the hover state, which can differ from the initial rendering.
        after = ui.settled_view(desktop, identity, turn, point=points[0])
        if after.origin != crop.origin or after.image.size != crop.image.size or (root.CurrentName or '') != title:
            raise TargetError('The window moved while pointing. Please point again.')
        if cursor(desktop) != points[0]:
            raise TargetError('You have the pointer.')
        turn.point = points[0], fingerprint(after, points[0])
        return 'I moved the pointer there.'
    if action == 'click' and target is None and getattr(turn, 'hit_api', None):
        target = navigation_hit(points[0], desktop, identity, turn, *turn.hit_api)
    automatic = (action == 'click' and target and kbot_cloud.navigation(turn, desktop, identity, target[0]))
    if not automatic:
        turn.confirm(f'{action.capitalize()} at the marked position in {title[:100]}? Check the highlighted target and any consequences.',
                     'Use mouse once', marked(crop, points))
        ui.refocus(desktop, identity, turn)
    fresh = ui.snapshot(desktop, identity, turn)
    if ((root.CurrentName or '') != title or fresh.origin != crop.origin or fresh.image.size != crop.image.size
            or any(fingerprint(fresh, p) != fingerprint(crop, p) for p in points)):
        raise TargetError('The marked target changed. Nothing was clicked.')
    idle(desktop)
    glide(desktop, identity, turn, points[0])
    guard(desktop, identity, turn, points[0])
    idle(desktop)
    before = ui.settled_view(desktop, identity, turn, point=points[0])
    if (before.origin != crop.origin or before.image.size != crop.image.size
            or cursor(desktop) != points[0] or (root.CurrentName or '') != title):
        raise TargetError('The pointer or window changed.')
    guard(desktop, identity, turn, points[0])
    if getattr(turn, 'check_scope', None):
        turn.check_scope()
    idle(desktop)
    if cursor(desktop) != points[0]:
        raise TargetError('You have the pointer.')
    if automatic and (not kbot_cloud.navigation(turn, desktop, identity, target[0])
                      or ui.binding(target[0]) != target[1]
                      or (getattr(turn, 'hit_api', None) and
                          (navigation_hit(points[0], desktop, identity, turn, *turn.hit_api) or (None, None))[1] != target[1])):
        raise TargetError('The target changed before the click.')
    if action == 'drag':
        guard(desktop, identity, turn, points[1])
        try:
            send(desktop, [mouse(2)])
            glide(desktop, identity, turn, points[1])
            guard(desktop, identity, turn, points[1])
        except Exception:
            if desktop.foreground() == identity[0]:
                send(desktop, [key(27), key(27, True)])
            raise
        finally:
            send(desktop, [mouse(4)])
    else:
        down, up = (8, 16) if action == 'right click' else (2,4)
        try:
            send(desktop, [mouse(down), mouse(up)] * (2 if action == 'double click' else 1))
        except TargetError:
            send(desktop, [mouse(up)])
            raise
    if action == 'click' and not automatic and hasattr(turn, 'task'):
        # A reviewed coordinate can have arbitrary effects. Only observe
        # after dispatch, even if a repaint makes it look clickable again.
        turn.task.reviewed = True
    changed(before, desktop, identity, turn)
    return 'I used the mouse and the window changed.'


def focus_key(api):
    item = api.GetFocusedElement()
    if not item or item.CurrentIsPassword or item.CurrentIsOffscreen or not item.CurrentIsEnabled:
        raise TargetError('Focus an available, non-password control first.')
    return item, ui.binding(item)


def unicode_events(text):
    # KEYEVENTF_UNICODE takes one UTF-16 code unit per down/up pair.
    raw = text.encode('utf-16-le')
    return [Input(1, Event(key=Key(0, int.from_bytes(raw[i:i+2], 'little'), flags, 0, 0)))
            for i in range(0, len(raw), 2) for flags in (4, 6)]


def editor_text(pattern):
    document = pattern.DocumentRange
    if document.GetAttributeValue(40015) is not False:  # UIA_IsReadOnlyAttributeId
        raise TargetError('Focus a writable editor first.')
    return document.GetText(10001).removesuffix('\r')


def keyboard(step, crop, desktop, identity, root, module, api, turn, search=False):
    item, key_id = focus_key(api)
    title = root.CurrentName or ''
    typing = step.kind == 'write'
    if typing:
        if item.CurrentControlType not in (50004, 50030) or 'address' in key_id[3].split():
            raise TargetError('Focus an editable text field, outside the address bar.')
        try:
            value = item.GetCurrentPattern(10002).QueryInterface(module.IUIAutomationValuePattern)
        except Exception:
            value = None
        if value is not None:
            if value.CurrentIsReadOnly:
                raise TargetError('Focus a writable editor first.')
            previous = value.CurrentValue or ''
            if len(previous) > 10000:
                raise TargetError('This field is too long to verify.')
        else:
            # Rich editors may expose TextPattern only. Never retry a SetValue
            # attempt with keystrokes, or replace an unknown selection.
            if search or not getattr(turn, 'direct', False) or not step.value.isprintable():
                raise TargetError('Windows does not expose a writable value for this field.')
            try:
                pattern = item.GetCurrentPattern(10014).QueryInterface(module.IUIAutomationTextPattern)
                previous = editor_text(pattern)
            except Exception:
                raise TargetError('Windows cannot verify this editor.') from None
            if previous:
                raise TargetError('Focus an empty editor so I can verify the draft.')
        if search and (previous or item.CurrentControlType != 50004 or 'search' not in key_id[3].split()):
            raise TargetError('I need an empty, focused search box.')
        prompt = 'Append this exact text to the focused field? It will not press Enter.\n' + step.value
    else:
        if step.value in BROWSER_KEYS and desktop.process(identity[1]) not in ui.pointer.BROWSERS:
            raise TargetError('Bring a browser to the front for that shortcut.')
        prompt = 'Press ' + step.value + ' once? Check the focused control and any consequences.'
    search_action = ((typing and value is not None and getattr(turn, 'watch', None))
                     or (not typing and step.value == 'enter'))
    automatic = (search_action and kbot_cloud.navigation(turn, desktop, identity, item)
                 and ui.pointer.search_field(item))
    navigation_key = (not typing and step.value in {
        'tab', 'shift tab', 'escape', 'home', 'end', 'page up', 'page down',
        'left', 'right', 'up', 'down', 'control f', 'control l', 'control t',
        'control tab', 'control shift tab', 'control plus', 'control minus', 'control zero'
    } and getattr(turn, 'direct', False) and kbot_cloud.permitted(turn, desktop, identity))
    # Only printable, directly dictated text; never approve Enter or submission here.
    draft = (typing and not search and step.value.isprintable()
             and getattr(turn, 'session_control', False) is True and turn.direct
             and not re.search(r'\b(?:password|passcode|pin|otp|card|security|terminal|command|token|payment)\b',
                               key_id[3], re.I)
             and kbot_cloud.permitted(turn, desktop, identity))
    if not automatic and not navigation_key and not draft:
        turn.confirm(prompt + '\nWindow: ' + title[:100] + '\nField: ' + key_id[3][:80],
                     'Type once' if typing else 'Press keys once', marked(crop, []))
        ui.refocus(desktop, identity, turn)
    same, now = focus_key(api)
    if not api.CompareElements(item, same) or now != key_id or (root.CurrentName or '') != title:
        raise TargetError('The focused control changed.')
    guard(desktop, identity, turn)
    idle(desktop)
    if getattr(turn, 'check_scope', None):
        turn.check_scope()
    if (navigation_key or draft) and not kbot_cloud.permitted(turn, desktop, identity):
        raise TargetError('PC control ended.')
    if automatic and not kbot_cloud.navigation(turn, desktop, identity, same):
        raise TargetError('Search permission ended.')
    if typing:
        expected = previous + step.value
        if value is None:
            if editor_text(pattern) or not same.CurrentHasKeyboardFocus:
                raise TargetError('The editor or focus changed before insertion.')
            guard(desktop, identity, turn)
            if not api.CompareElements(item, api.GetFocusedElement()):
                raise TargetError('The focused control changed.')
            send(desktop, unicode_events(step.value))
            read = lambda: editor_text(pattern)
        else:
            if value.CurrentIsReadOnly or value.CurrentValue != previous:
                raise TargetError('The text changed before insertion.')
            guard(desktop, identity, turn)
            value.SetValue(expected)
            read = lambda: value.CurrentValue
        if not wait_for(lambda: read() == expected, turn.live, 1):
            raise TargetError('I couldn’t verify the text. Check the field before repeating.')
        return 'Text verified. Nothing sent.'
    keys = KEYS[step.value]
    if step.value == 'control c':
        sequence = desktop.ui.GetClipboardSequenceNumber()
    guard(desktop, identity, turn)
    try:
        send(desktop, [key(k) for k in keys] + [key(k, True) for k in reversed(keys)])
    except TargetError:
        send(desktop, [key(k, True) for k in reversed(keys)])
        raise
    if step.value == 'control c':
        if not wait_for(lambda: desktop.ui.GetClipboardSequenceNumber() != sequence, turn.live, 1):
            raise TargetError('The clipboard did not change. Check the selection.')
        return 'The clipboard changed after copying.'
    changed(crop, desktop, identity, turn)
    return 'I pressed the shortcut and the window changed.'


def execute(step, turn):
    with ui.connection() as (desktop, module, api):
        identity = desktop.identity()
        if turn.expected_window and turn.expected_window != identity:
            raise TargetError('The active window changed between steps.')
        guard(desktop, identity, turn)
        root = api.ElementFromHandle(identity[0])
        crop = ui.snapshot(desktop, identity, turn)
        if step.kind == 'wheel':
            reply = wheel(step.value, cursor(desktop), crop, desktop, identity, turn)
        elif step.kind == 'pixel':
            (point, pixels) = turn.previous_point
            if fingerprint(crop, point) != pixels:
                raise TargetError('That target has changed. Point again.')
            turn.hit_api = module, api
            reply = gesture('click', [point], crop, desktop, identity, root, turn)
        elif step.kind in ('write', 'keys'):
            reply = keyboard(step, crop, desktop, identity, root, module, api, turn)
        else:
            targets = [step.value, step.app] if step.kind == 'drag' else [step.value]
            points = [point_for(t, crop, desktop, root, api, turn) for t in targets]
            if step.value == 'grid':
                ui.refocus(desktop, identity, turn)
            if step.kind == 'mouse' and step.app == 'click':
                turn.hit_api = module, api
            reply = gesture('drag' if step.kind == 'drag' else step.app, points, crop, desktop, identity, root, turn)
        turn.expected_window = identity
        return reply


def wheel(direction, point, frame, desktop, identity, turn):
    guard(desktop, identity, turn, point)
    idle(desktop)
    glide(desktop, identity, turn, point)
    before = ui.snapshot(desktop, identity, turn)
    guard(desktop, identity, turn, point)
    idle(desktop)
    if before.origin != frame.origin or before.image.size != frame.image.size or cursor(desktop) != point:
        raise TargetError('The scroll area moved.')
    if getattr(turn, 'check_scope', None):
        turn.check_scope()
    send(desktop, [mouse(0x0800, 360 if direction == 'up' else -360)])
    changed(before, desktop, identity, turn)
    return 'I scrolled ' + direction + ' and the view changed.'
