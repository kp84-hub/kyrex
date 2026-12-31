"""Windows UI Automation operations scoped to the current foreground application."""
import base64
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import io
import hashlib
import os
import time
from urllib.parse import parse_qs, urlsplit

import desktop_actions as native
import kbot_cloud
import kbot_capture
import pointer_control as pointer
from pointer_control import TargetError


@contextmanager
def connection():
    import comtypes
    comtypes.CoInitialize()
    try:
        yield native.Windows(), *native.automation()
    finally:
        comtypes.CoUninitialize()


def elements(root, condition, limit=300):
    nodes = root.FindAll(4, condition)
    if nodes.Length > limit:
        raise TargetError('There are too many targets here. Narrow the view first.')
    for i in range(nodes.Length):
        yield nodes.GetElement(i)


def rect(node):
    r = node.CurrentBoundingRectangle
    return r.left, r.top, r.right, r.bottom


def binding(node):
    runtime = tuple(node.GetRuntimeId() or ())
    if not runtime:
        raise TargetError('I couldn’t identify that control reliably.')
    return (runtime, node.CurrentControlType, rect(node), pointer.accessible_label(node))


def ensure(desktop, identity, turn):
    if not turn.live() or desktop.identity() != identity:
        raise TargetError('The active window changed. I stopped.')


def refocus(desktop, identity, turn):
    if not native.wait_for(lambda: desktop.foreground() == identity[0], turn.live, 1.5):
        raise TargetError('Bring the original window back to the front.')
    ensure(desktop, identity, turn)


def browser_address(item, root, api):
    # Do not accept an editable field inside a page imitating the address bar.
    if (item.CurrentIsOffscreen or item.CurrentIsPassword
            or pointer.accessible_label(item) not in ('address and search bar', 'address bar',
                                                     'search or enter address', 'search with google or enter address')):
        return False
    walker = api.ControlViewWalker
    for _ in range(24):
        item = walker.GetParentElement(item)
        if not item or item.CurrentControlType == 50030:
            return False
        if api.CompareElements(item, root):
            return True
    return False


def browser_location(root, module, api):
    for item in elements(root, api.CreatePropertyCondition(30003, 50004)):
        if browser_address(item, root, api):
            value = item.GetCurrentPattern(10002).QueryInterface(module.IUIAutomationValuePattern).CurrentValue
            return urlsplit(value if '://' in value else 'https://' + value)


def wait_site(site, turn, expected_search=None, required_browser=None, domain=None):
    # Confirm navigation using the browser address, not the launcher's return.
    domain = (domain or urlsplit(pointer.SITES[site]).hostname).removeprefix('www.')
    with connection() as (desktop, module, api):
        def ready():
            try:
                identity = desktop.identity()
                process = desktop.process(identity[1])
                if process not in pointer.BROWSERS or (required_browser and process != required_browser):
                    return False
                root = api.ElementFromHandle(identity[0])
                url = browser_location(root, module, api)
                if not url:
                    return False
                if expected_search:
                    search = urlsplit(expected_search)
                    query = parse_qs(url.query)
                    if (url.path.rstrip('/') != search.path.rstrip('/') or
                            any(query.get(k) != v for k, v in parse_qs(search.query).items())):
                        return False
                if (url.scheme == 'https' and url.hostname in {domain, 'www.' + domain}
                        and desktop.identity() == identity):
                    turn.expected_window = identity
                    return True
            except Exception:
                return False
            return False
        if not native.wait_for(ready, turn.live, 8):
            raise TargetError('I requested the site but couldn’t verify the active browser address. I stopped.')


@contextmanager
def _dpi_context(api, context):
    # DPI_AWARENESS_CONTEXT is pointer-sized, including predefined negative handles.
    switch = api.SetThreadDpiAwarenessContext
    switch.argtypes = [w.HANDLE]
    switch.restype = w.HANDLE
    previous = switch(context)
    if not previous:
        raise TargetError('I couldn’t check the window’s display scale.')
    try:
        yield
    finally:
        if not switch(previous):
            raise TargetError('I couldn’t restore the display context.')


def _client_size(api, hwnd):
    rect = w.RECT()
    if (api.IsIconic(hwnd) or not api.GetClientRect(hwnd, c.byref(rect))
            or min(rect.right, rect.bottom) <= 0):
        raise TargetError('Bring the window to the front and restore it first.')
    return rect.right, rect.bottom


def _geometry(api, hwnd):
    # Pillow 12.3 uses GetDC(hwnd) and GetClientRect in the target's DPI
    # context. Its bitmap excludes the frame, title bar and resize borders.
    bitmap_size = _client_size(api, hwnd)
    # UI Automation and physical cursor APIs use screen pixels.
    with _dpi_context(api, -3):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE
        physical_size = _client_size(api, hwnd)
        origin = w.POINT(0, 0)
        if not api.ClientToScreen(hwnd, c.byref(origin)):
            raise TargetError('I couldn’t locate the window on screen.')
    return (origin.x, origin.y), physical_size, bitmap_size


class GeometryChanged(TargetError):
    pass


def _capture(desktop, identity, turn):
    from PIL import Image, ImageGrab
    ensure(desktop, identity, turn)
    api, hwnd = desktop.ui, w.HWND(identity[0])
    if identity[1] == os.getpid():
        raise TargetError('I couldn’t isolate the active window.')
    api.GetWindowDpiAwarenessContext.restype = w.HANDLE
    context = api.GetWindowDpiAwarenessContext(hwnd)
    if not context:
        raise TargetError('I couldn’t determine the window’s display scale.')
    with _dpi_context(api, context):
        before = _geometry(api, hwnd)
        image = ImageGrab.grab(window=identity[0])
        ensure(desktop, identity, turn)
        if _geometry(api, hwnd) != before:
            raise GeometryChanged('The window moved or resized during capture. Try again once it settles.')
    origin, physical_size, bitmap_size = before
    if image.size != bitmap_size:
        raise TargetError('The picture didn’t match the window content. I stopped to avoid a misplaced click.')
    image = image.convert('RGB')
    if bitmap_size != physical_size:
        # Only map a verified target-DPI capture to independently measured pixels.
        image = image.resize(physical_size, Image.Resampling.BILINEAR)
    ensure(desktop, identity, turn)
    return origin, image


def snapshot(desktop, identity, turn):
    try:
        try:
            (left, top), image = _capture(desktop, identity, turn)
        except GeometryChanged:
            # Retry only observation, before any input. Keep the original HWND.
            if turn.stopped.wait(.12):
                raise TargetError('PC control stopped.')
            ensure(desktop, identity, turn)
            (left, top), image = _capture(desktop, identity, turn)
    except OSError:
        (left, top), image = kbot_capture.recover(desktop, identity, turn)
    if kbot_capture.blank(image):
        (left, top), image = kbot_capture.recover(desktop, identity, turn)

    def crop(bounds, margin=0):
        x, y, right, bottom = bounds
        area = (x-left, y-top, right-left, bottom-top)
        if not (0 <= area[0] < area[2] <= image.width and 0 <= area[1] < area[3] <= image.height):
            raise TargetError('The control is outside the window.')
        return image.crop((max(0, area[0]-margin), max(0, area[1]-margin),
                           min(image.width, area[2]+margin), min(image.height, area[3]+margin)))
    crop.origin = left, top
    crop.image = image
    return crop


def jpeg(image, quality=90):
    out = io.BytesIO()
    image.save(out, 'JPEG', quality=quality)
    return out.getvalue()


def marker(box, width, size, boxes, used):
    """Choose a nearby label position without moving the actual hit box."""
    x, y, r, b = box
    candidates = [(x, y-18), (x, b), (r, y), (x-width, y),
                  (r-width, y-18), (r-width, b), (r, y-18), (x-width, y-18),
                  (r, b), (x-width, b), (r, b-18), (x-width, b-18),
                  (x, y), (r-width, b-18)]

    def overlap(tag, others):
        l, t, right, bottom = tag
        return sum(max(0, min(right, c)-max(l, a)) * max(0, min(bottom, d)-max(t, q))
                   for a, q, c, d in others)

    best = None
    for left, top in candidates:
        left = max(0, min(size[0]-width, left))
        top = max(0, min(size[1]-18, top))
        tag = (left, top, left+width, top+18)
        cost = (overlap(tag, used), overlap(tag, boxes))
        if best is None or cost < best[0]:
            best = cost, tag
        if cost == (0, 0):
            break
    return best[1]


def settled_view(desktop, identity, turn, *, point=None):
    """Wait locally for two matching observations, without sending extra images."""
    import kbot_task
    import kbot_input
    frame = snapshot(desktop, identity, turn)
    watch = getattr(turn, 'watch', None)
    if getattr(turn, 'session_control', False) is not True and not (watch and watch.mode in ('auto', 'groq', 'opencode')):
        return frame
    for delay in (.12, .18, .25, .35):
        if turn.stopped.wait(delay) or not turn.live():
            raise TargetError('PC control stopped.')
        ensure(desktop, identity, turn)
        fresh = snapshot(desktop, identity, turn)
        if point is not None:
            if kbot_input.cursor(desktop) != point:
                raise TargetError('You have the pointer.')
            stable = (frame.origin == fresh.origin and frame.image.size == fresh.image.size
                      and kbot_input.fingerprint(frame, point) == kbot_input.fingerprint(fresh, point))
        else:
            stable = not kbot_task.scene_changed(frame, fresh)
        if stable:
            return fresh
        frame = fresh
    raise TargetError('The view is still changing. I stopped before acting.')


def scene(crop, choices):
    """Mark the actual Windows controls in place, retaining nearby text and layout."""
    from PIL import ImageDraw, ImageFont
    view = crop.image.copy()
    view.thumbnail((1600, 1100))
    sx, sy = view.width / crop.image.width, view.height / crop.image.height
    ox, oy = crop.origin
    pen = ImageDraw.Draw(view)
    font = ImageFont.load_default(size=14)
    boxes = []
    for l, t, r, b in choices:
        x, y, right, bottom = (round((l-ox)*sx), round((t-oy)*sy),
                               round((r-ox)*sx), round((b-oy)*sy))
        boxes.append((x, y, right, bottom))
        pen.rectangle(boxes[-1], outline='#ff3a88', width=2)
    used = []
    # Give top-edge controls first choice while preserving the original IDs.
    for number, box in sorted(enumerate(boxes, 1), key=lambda entry: entry[1][1]):
        tag = str(number)
        w = round(pen.textlength(tag, font=font)) + 6
        label = marker(box, w, view.size, boxes, used)
        used.append(label)
        tx, ty, end, bottom = label
        pen.rectangle((tx, ty, end-1, bottom-1), fill='#a60046')
        pen.text((tx+3, ty), tag, fill='white', font=font)
    for quality in (90, 75, 55, 35):
        raw = jpeg(view, quality)
        if len(raw) <= 525000:
            return raw, boxes
    raise TargetError('This window is too large. Make it smaller and try again.')


class NoBoxes(TargetError):
    """No suitable accessibility overlay, before any click was attempted."""


def visual_target(root, api, label, desktop, identity, turn, *, video=False):
    choices = {}
    crop = settled_view(desktop, identity, turn)
    condition = api.CreatePropertyCondition(30003, 50000)
    for kind in (50005, 50006, 50011, 50019, 50007, 50025, 50002, 50031, 50004, 50003):
        condition = api.CreateOrCondition(condition, api.CreatePropertyCondition(30003, kind))
    condition = api.CreateAndCondition(condition, api.CreatePropertyCondition(30022, False))
    ox, oy = crop.origin
    if video:
        condition = api.CreateAndCondition(api.CreatePropertyCondition(30003, 50005),
                                           api.CreatePropertyCondition(30022, False))
    for item in elements(root, condition, 800):
        if not turn.live():
            raise TargetError('PC control stopped.')
        if item.CurrentIsOffscreen or item.CurrentIsPassword or not item.CurrentIsEnabled:
            continue
        if video and item.CurrentControlType != 50005:
            continue
        if not video and label in pointer.SEARCH and (item.CurrentControlType not in (50004, 50003)
                                        or 'address' in pointer.accessible_label(item).split()):
            continue
        x, y, r, b = rect(item)
        if not (ox <= x < r <= ox+crop.image.width and oy <= y < b <= oy+crop.image.height
                and 8 <= r-x <= (crop.image.width if label in pointer.SEARCH else 550) and 8 <= b-y <= (440 if video else 180)):
            continue
        center = ((x+r)//2, (y+b)//2)
        # A nested icon often covers a link or button. Prefer the actionable parent.
        if center not in choices or item.CurrentControlType in (50000, 50005):
            choices[center] = item
    if not choices:
        raise NoBoxes('I found no accessible controls here. Bring the app to the front and try again.')
    nodes = sorted(choices.values(), key=lambda v: (rect(v)[1], rect(v)[0]))
    if len(nodes) > 120:
        raise NoBoxes('More than 120 controls are visible. Zoom in or narrow the window.')
    keys = [binding(node) for node in nodes]
    # Retain only the last few local picks, scoped to the same session, view and pixels.
    if video:
        label = 'YouTube video link with the visible title “' + label + '”. Read the titles. Return 0 if uncertain or ambiguous.'
    scope = (identity, root.CurrentName, label)
    previous = turn.aliases.pop(scope, None)
    if previous:
        key, fingerprint = previous
        if keys.count(key) == 1 and hashlib.sha256(crop(key[2]).tobytes()).digest() == fingerprint:
            turn.aliases[scope] = previous
            return nodes[keys.index(key)]
    raw, boxes = scene(crop, [key[2] for key in keys])
    ensure(desktop, identity, turn)
    manual = turn.manual
    if manual:
        number = turn.pick(f'Choose “{label}” by number. This preview stays on your PC.', raw, boxes, False)
        refocus(desktop, identity, turn)
    else:
        if not kbot_cloud.permitted(turn, desktop, identity):
            preview, _ = scene(crop, [])
            turn.confirm(f'Find “{label}” by sending this view with control markers to Groq once? '
                         'Say start smart vision to approve a window for this session.',
                         'Find visually', preview)
            refocus(desktop, identity, turn)
        result = turn.advice({'task': 'scene', 'text': label, 'count':len(nodes),
                              'image':base64.b64encode(raw).decode('ascii')})
        number = result.get('index')
        if type(number) is int and number == 0:
            raise TargetError('Which one did you mean? Try its location or say “visually point to” and its name.')
    if type(number) is not int or not 1 <= number <= len(nodes):
        raise TargetError('I couldn’t verify that selection.')
    item, key = nodes[number-1], keys[number-1]
    if (binding(item) != key or
            snapshot(desktop, identity, turn)(key[2]).tobytes() != crop(key[2]).tobytes()):
        raise TargetError('That control changed. Please point it out again.')
    if manual:
        if len(turn.aliases) >= 12:
            del turn.aliases[next(iter(turn.aliases))]
        turn.aliases[scope] = key, hashlib.sha256(crop(key[2]).tobytes()).digest()
    return item


class NoScrollArea(TargetError):
    """No scroll event has been sent."""


def scrollable(root, module, api):
    matches = []
    for item in [root, *elements(root, api.CreatePropertyCondition(30034, True), 60)]:
        if item.CurrentIsOffscreen or item.CurrentIsPassword:
            continue
        try:
            pattern = item.GetCurrentPattern(10004).QueryInterface(module.IUIAutomationScrollPattern)
            if pattern.CurrentVerticallyScrollable:
                x, y, r, b = rect(item)
                matches.append(((r-x)*(b-y), item, pattern))
        except Exception:
            continue
    matches.sort(key=lambda match: -match[0])
    if not matches or (len(matches) > 1 and matches[1][0] >= matches[0][0]*.85):
        raise NoScrollArea('I couldn’t pick one scrollable area. Focus the page and try again.')
    return matches[0][1:]


def scroll(step, root, module, api, desktop, identity, turn, prior):
    item, pattern = scrollable(root, module, api)
    key = binding(item)
    if prior and key != prior.binding:
        raise TargetError('That scroll area changed.')
    for page in range(7 if step.app else 1):
        if step.app:
            try:
                found = pointer.locate(item, api, step.app, '', turn.live)
                if not found:
                    raise TargetError('PC control stopped.')
                target = found[1]
                ensure(desktop, identity, turn)
                visible(desktop, identity, target)
                return 'I found ' + step.app + '.', (binding(target), False), identity
            except pointer.Missing:
                if page == 6:
                    raise TargetError('I didn’t find that control in six pages.')
        before = pattern.CurrentVerticalScrollPercent
        down = step.value in ('down', 'bottom')
        if before < 0 or (before >= 99.99 if down else before <= .01):
            raise TargetError('I reached the end of that scroll area.')
        turn.check()
        ensure(desktop, identity, turn)
        if binding(item) != key or pattern.CurrentVerticalScrollPercent != before:
            raise TargetError('The scroll area changed.')
        if step.value in ('top', 'bottom'):
            pattern.SetScrollPercent(-1.0, 100.0 if down else 0.0)
        else:
            # ScrollAmount_NoAmount, LargeIncrement / LargeDecrement.
            pattern.Scroll(2, 3 if down else 0)
        def changed():
            value = pattern.CurrentVerticalScrollPercent
            if step.value == 'top':
                return 0 <= value <= .01
            if step.value == 'bottom':
                return value >= 99.99
            return value > before if down else 0 <= value < before
        if not native.wait_for(changed, turn.live, 1.5):
            raise TargetError('I couldn’t verify scrolling. I stopped.')
        ensure(desktop, identity, turn)
        if not step.app:
            return 'Scrolled ' + step.value + '.', key, identity
        turn.stopped.wait(.18)
    raise TargetError('I stopped looking for the control.')


def visible(desktop, identity, node):
    if node.CurrentIsOffscreen or node.CurrentIsPassword or not node.CurrentIsEnabled:
        raise TargetError('The target is unavailable.')
    left, top, right, bottom = rect(node)
    x, y = (left+right)//2, (top+bottom)//2
    ui = desktop.ui
    ui.WindowFromPhysicalPoint.argtypes = [w.POINT]
    ui.WindowFromPhysicalPoint.restype = w.HWND
    ui.GetAncestor.restype = w.HWND
    hwnd = ui.WindowFromPhysicalPoint(w.POINT(x, y))
    if not hwnd or ui.GetAncestor(w.HWND(hwnd), 2) != identity[0]:
        raise TargetError('The control is covered. I stopped.')
    return x, y


def control_state(item, module):
    # Observe only non-content properties supported by the original control.
    for code, interface, prop in (
            (10005, 'IUIAutomationExpandCollapsePattern', 'CurrentExpandCollapseState'),
            (10015, 'IUIAutomationTogglePattern', 'CurrentToggleState'),
            (10010, 'IUIAutomationSelectionItemPattern', 'CurrentIsSelected')):
        try:
            pattern = item.GetCurrentPattern(code).QueryInterface(getattr(module, interface))
            yield pattern, prop, int(getattr(pattern, prop))
        except Exception:
            continue


def click(item, key, root, desktop, identity, turn, module):
    # Use the specific control's Invoke pattern. Never inject a global click.
    try:
        invoke = item.GetCurrentPattern(10000).QueryInterface(module.IUIAutomationInvokePattern)
    except Exception:
        raise TargetError('This control doesn’t expose a safe click action.') from None
    automatic = kbot_cloud.navigation(turn, desktop, identity, item)
    if automatic:
        import kbot_input
        title = root.CurrentName or ''
        kbot_input.guard(desktop, identity, turn, visible(desktop, identity, item))
    else:
        crop = snapshot(desktop, identity, turn)
        preview = crop(key[2], 55)
        from PIL import ImageDraw
        marked = preview.copy()
        bounds = key[2]
        left, top = min(55, bounds[0]-crop.origin[0]), min(55, bounds[1]-crop.origin[1])
        ImageDraw.Draw(marked).rectangle((left, top, left+bounds[2]-bounds[0]-1,
                                          top+bounds[3]-bounds[1]-1), outline='#ff3a88', width=2)
        title = root.CurrentName or ''
        turn.confirm('Click this control once in ' + title[:110] + '?\n' +
                     (key[3] or 'Unlabeled icon')[:120] + '\nCheck the target and any consequences.',
                     'Click once', jpeg(marked))
        refocus(desktop, identity, turn)
        if (binding(item) != key or (root.CurrentName or '') != title
                or snapshot(desktop, identity, turn)(key[2], 55).tobytes() != preview.tobytes()):
            raise TargetError('The target changed. I cancelled the click.')
    visible(desktop, identity, item)
    ensure(desktop, identity, turn)
    observed = list(control_state(item, module))
    ensure(desktop, identity, turn)
    if automatic and (not kbot_cloud.navigation(turn, desktop, identity, item)
                      or binding(item) != key or (root.CurrentName or '') != title):
        raise TargetError('The selected control changed. I stopped.')
    try:
        invoke.Invoke()
    except Exception:
        raise TargetError('Windows did not confirm the click. Check the window before trying again.') from None
    def changed():
        try:
            if desktop.foreground() != identity[0]:
                return False
            return ((root.CurrentName or '') != title or item.CurrentIsOffscreen
                    or not item.CurrentIsEnabled or pointer.accessible_label(item) != key[3]
                    or any(int(getattr(pattern, prop)) != before for pattern, prop, before in observed))
        except Exception:
            return False
    if not native.wait_for(changed, turn.live, 2):
        raise TargetError('I requested one click but couldn’t verify the result. I stopped.')
    ensure(desktop, identity, turn)
    return 'I clicked once and the interface changed.', None, identity


def actionable(item, api, root, module):
    # DOM text and SVGs can expose their label on a child of the actual button.
    for _ in range(5):
        if item.CurrentIsPassword or item.CurrentIsOffscreen or not item.CurrentIsEnabled:
            break
        try:
            pattern = item.GetCurrentPattern(10000).QueryInterface(module.IUIAutomationInvokePattern)
            if pattern:
                return item
        except Exception:
            pass
        parent = api.ControlViewWalker.GetParentElement(item)
        if not parent or api.CompareElements(parent, root) or parent.CurrentControlType == 50030:
            break
        x, y, r, b = rect(parent)
        if r-x > 600 or b-y > 220:
            break
        item = parent
    raise TargetError('I see that target, but Windows doesn’t offer a click action for it.')


def numbered_tab(root, api, index, turn):
    """One visible horizontal or vertical tab strip, ordered by screen position."""
    candidates = []
    groups = set()
    for item in elements(root, api.CreatePropertyCondition(30003, 50019)):
        if not turn.live():
            raise TargetError('PC control stopped.')
        if item.CurrentIsOffscreen:
            continue
        parent = api.ControlViewWalker.GetParentElement(item)
        # A web page may expose its own tabs underneath a Document.
        ancestor = parent
        for _ in range(24):
            if not ancestor or ancestor.CurrentControlType in (50030, 50032):
                break
            ancestor = api.ControlViewWalker.GetParentElement(ancestor)
        else:
            raise TargetError('I couldn’t verify the tab strip.')
        if ancestor and ancestor.CurrentControlType == 50030:
            continue
        group = tuple(parent.GetRuntimeId() or ()) if parent else ()
        if not group or item.CurrentIsPassword:
            raise TargetError('I couldn’t verify the tab strip.')
        groups.add(group)
        x, y, r, b = rect(item)
        if x >= r or y >= b:
            raise TargetError('I couldn’t verify the visible tab order.')
        candidates.append(((x, y, r, b), item))
    if not candidates or index > len(candidates):
        raise TargetError('I can’t see that many tabs.')
    if len(groups) != 1:
        raise TargetError('I see multiple tab groups. Tell me the tab title.')
    for axis in (0, 1):
        ordered = sorted(candidates, key=lambda pair: pair[0][axis])
        cross = 1 - axis
        if (max(box[cross] for box, _ in ordered) < min(box[cross+2] for box, _ in ordered)
                and all(a[0][axis+2] <= b[0][axis] for a, b in zip(ordered, ordered[1:]))):
            target = ordered[index-1][1]
            if not target.CurrentIsEnabled:
                raise TargetError('That tab is disabled.')
            return target
    raise TargetError('The tab order is unclear. Tell me the tab title.')


def aim(item, key, step, desktop, identity, turn):
    # Hover may expand a card or reflow a page. Re-center only while the
    # same element owns the target and the user has not taken the mouse.
    import kbot_input
    for _ in range(3):
        ensure(desktop, identity, turn)
        point = visible(desktop, identity, item)
        reply = pointer.glide(desktop, step, identity, turn.live, item, *point, True)
        if reply != 'I moved the pointer there.':
            raise TargetError(reply or 'I stopped moving the pointer.')
        time.sleep(.09)
        ensure(desktop, identity, turn)
        if kbot_input.cursor(desktop) != point:
            raise TargetError('You have the pointer.')
        current = binding(item)
        if current[:2] != key[:2] or current[3] != key[3]:
            raise TargetError('The target changed. I stopped.')
        if visible(desktop, identity, item) == point:
            return current
    raise TargetError('The control is still moving. I stopped.')


def perform(step, prior, turn):
    with connection() as (desktop, module, api):
        identity = desktop.identity()
        if getattr(turn, 'expected_window', None) not in (None, identity):
            raise TargetError('The active window changed between steps.')
        if prior and (prior.identity != identity or time.monotonic() >= prior.expires):
            raise TargetError('The previous target changed or expired. Point to it again.')
        if step.kind != 'scroll' and step.app and desktop.process(identity[1]) not in pointer.BROWSERS:
            raise TargetError('Bring the browser page to the front first.')
        root = api.ElementFromHandle(identity[0])
        if step.kind == 'scroll':
            return scroll(step, root, module, api, desktop, identity, turn, prior)
        video = step.app == '@youtube'
        window = root
        if video:
            url = browser_location(root, module, api)
            if not url or url.scheme != 'https' or url.hostname not in ('www.youtube.com', 'youtube.com', 'm.youtube.com'):
                raise TargetError('Bring YouTube to the front so I can match the video title.')
        root = pointer.scope(root, api, 'youtube' if video else ('' if step.app == '@tab' else step.app))
        visual = False
        if prior:
            key, visual = prior.binding
            matches = []
            for node in elements(root, api.CreatePropertyCondition(30003, key[1]), 500):
                if node.CurrentIsOffscreen or node.CurrentIsPassword:
                    continue
                if tuple(node.GetRuntimeId() or ()) != key[0]:
                    continue
                current = binding(node)
                if current == key or ((video or step.value in pointer.SEARCH)
                                      and current[:2] == key[:2] and current[3] == key[3]):
                    matches.append((node, current))
            if len(matches) != 1:
                raise TargetError('I lost that target. Point to it again.')
            item, key = matches[0]
        elif step.app == '@tab':
            item = numbered_tab(root, api, int(step.value), turn)
            key, visual = binding(item), True
        else:
            try:
                options = {'video': True} if video else {}
                found = pointer.locate(root, api, step.value, '', turn.live, **options)
                if not found:
                    raise TargetError('PC control stopped.')
                _, item = found
                visual = not pointer.score(step.value, pointer.accessible_label(item))
            except (pointer.Missing, pointer.Ambiguous) as exc:
                if video and isinstance(exc, pointer.Ambiguous):
                    raise TargetError('Several videos match. Say more of the title.')
                item = visual_target(root, api, step.value, desktop, identity, turn, **options)
                visual = True
            key = binding(item)
        ensure(desktop, identity, turn)
        x, y = visible(desktop, identity, item)
        field = step.value in pointer.SEARCH and not video
        if field and not pointer.search_field(item):
            raise TargetError('I couldn’t verify an editable search box.')
        automatic = step.kind == 'click' and kbot_cloud.navigation(turn, desktop, identity, item)
        if automatic or field or video:
            key = aim(item, key, step, desktop, identity, turn)
            x, y = visible(desktop, identity, item)
            if step.kind == 'point':
                return 'I moved the pointer there.', (key, True), identity
        if step.kind == 'click':
            if video and browser_location(api.ElementFromHandle(identity[0]), module, api) != url:
                raise TargetError('The YouTube page changed. I stopped.')
            if automatic and field:
                import kbot_input
                kbot_input.guard(desktop, identity, turn, (x, y))
                if not kbot_cloud.navigation(turn, desktop, identity, item) or binding(item) != key:
                    raise TargetError('Search target changed.')
                item.SetFocus()
                if not native.wait_for(lambda: api.CompareElements(api.GetFocusedElement(), item), turn.live, 1):
                    raise TargetError('I couldn’t verify focus in the search box.')
                ensure(desktop, identity, turn)
                return 'The search box is focused.', None, identity
            try:
                target = actionable(item, api, root, module)
            except TargetError:
                import kbot_input
                if item.CurrentIsPassword or not item.CurrentIsEnabled or binding(item) != key:
                    raise
                frame = snapshot(desktop, identity, turn)
                reply = kbot_input.gesture('click', [(x, y)], frame, desktop, identity, root, turn,
                                           target=(item, key) if automatic else None)
                return reply, None, identity
            visible(desktop, identity, target)
            if binding(item) != key:
                raise TargetError('The selected control changed. I stopped.')
            return click(target, binding(target), window if video else root, desktop, identity, turn, module)
        reply = pointer.glide(desktop, step, identity, turn.live, item, x, y, visual)
        if reply != 'I moved the pointer there.':
            raise TargetError(reply or 'I stopped moving the pointer.')
        ensure(desktop, identity, turn)
        if binding(item) != key:
            raise TargetError('The target changed during the move. Please point to it again.')
        return reply, (key, visual), identity


def look(question, turn):
    """One approved, read-only view. The description is never parsed as an action."""
    with connection() as (desktop, _, _):
        identity = desktop.identity()
        if turn.expected_window and turn.expected_window != identity:
            raise TargetError('The window changed before I could look.')
        frame = settled_view(desktop, identity, turn).image.copy()
        frame.thumbnail((1600, 1100))
        if all(low == high for low, high in frame.getextrema()):
            raise TargetError('Windows returned a blank picture. Bring the app to the front.')
        for quality in (88, 72, 55, 35):
            raw = jpeg(frame, quality)
            if len(raw) <= 525000:
                break
        else:
            raise TargetError('Please make the window smaller and ask again.')
        if not kbot_cloud.permitted(turn, desktop, identity):
            turn.confirm('Send this window and question to Vision Bot (Groq) once? '
                         'Review the image for private details.\\n' + question,
                         'Share window once', raw)
            refocus(desktop, identity, turn)
        result = turn.advice({'task': 'look', 'text': question,
                              'image': base64.b64encode(raw).decode('ascii')})
        ensure(desktop, identity, turn)
        answer = result.get('answer')
        if (set(result) != {'answer'} or not isinstance(answer, str) or not answer.isprintable()
                or not 1 <= len(answer.strip()) <= 800):
            raise TargetError('I couldn’t verify a description of that window.')
        return 'From the preview, ' + answer.strip()
