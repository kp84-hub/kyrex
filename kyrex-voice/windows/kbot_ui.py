"""Windows UI Automation operations scoped to the current foreground application."""
import base64
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import io
import os
import time
from urllib.parse import urlsplit

import desktop_actions as native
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


def wait_site(site, turn):
    # Confirm navigation using the browser address, not the launcher's return.
    domain = urlsplit(pointer.SITES[site]).hostname.removeprefix('www.')
    with connection() as (desktop, module, api):
        def ready():
            try:
                identity = desktop.identity()
                if desktop.process(identity[1]) not in pointer.BROWSERS:
                    return False
                root = api.ElementFromHandle(identity[0])
                for item in elements(root, api.CreatePropertyCondition(30003, 50004)):
                    if not browser_address(item, root, api):
                        continue
                    value = item.GetCurrentPattern(10002).QueryInterface(module.IUIAutomationValuePattern).CurrentValue
                    url = urlsplit(value if '://' in value else 'https://' + value)
                    if (url.scheme == 'https' and url.hostname in {domain, 'www.' + domain}
                            and desktop.identity() == identity):
                        turn.expected_window = identity
                        return True
            except Exception:
                return False
            return False
        if not native.wait_for(ready, turn.live, 8):
            raise TargetError('I requested the site but couldn’t verify the active browser address. I stopped.')


def snapshot(desktop, identity, turn):
    from PIL import ImageGrab
    ensure(desktop, identity, turn)
    box = w.RECT()
    if (identity[1] == os.getpid() or not desktop.ui.GetWindowRect(w.HWND(identity[0]), c.byref(box))
            or desktop.ui.IsIconic(w.HWND(identity[0]))):
        raise TargetError('I couldn’t isolate the active window.')
    image = ImageGrab.grab(window=identity[0]).convert('RGB')
    ensure(desktop, identity, turn)
    if image.size != (box.right - box.left, box.bottom - box.top):
        raise TargetError('Window scaling changed. I stopped.')
    def crop(bounds, margin=0):
        x, y, right, bottom = bounds
        area = (x-box.left, y-box.top, right-box.left, bottom-box.top)
        if not (0 <= area[0] < area[2] <= image.width and 0 <= area[1] < area[3] <= image.height):
            raise TargetError('The control is outside the window.')
        return image.crop((max(0, area[0]-margin), max(0, area[1]-margin),
                           min(image.width, area[2]+margin), min(image.height, area[3]+margin)))
    return crop


def jpeg(image):
    out = io.BytesIO()
    image.save(out, 'JPEG', quality=90)
    return out.getvalue()


def sheet(tiles):
    from PIL import Image, ImageDraw, ImageFont
    cols = min(6, len(tiles))
    image = Image.new('RGB', (cols*104, ((len(tiles)+cols-1)//cols)*124), 'white')
    pen = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=19)
    for i, tile in enumerate(tiles):
        x, y = (i % cols)*104, (i // cols)*124
        scaled = tile.copy()
        scaled.thumbnail((96, 90))
        image.paste(scaled, (x+(104-scaled.width)//2, y+(94-scaled.height)//2))
        pen.text((x+38, y+95), str(i+1), fill='black', font=font)
    return jpeg(image)


def visual_target(root, api, label, desktop, identity, turn):
    choices = {}
    condition = api.CreatePropertyCondition(30003, 50000)
    for kind in (50005, 50006, 50011, 50019):
        condition = api.CreateOrCondition(condition, api.CreatePropertyCondition(30003, kind))
    for item in elements(root, condition, 500):
        if item.CurrentIsOffscreen or item.CurrentIsPassword or not item.CurrentIsEnabled:
            continue
        x, y, r, b = rect(item)
        if 10 <= r-x <= 110 and 10 <= b-y <= 110:
            choices.setdefault((x, y, r, b), item)
    if not 1 <= len(choices) <= 36:
        raise TargetError('I couldn’t isolate the icons. Narrow the view or try a button name.')
    crop = snapshot(desktop, identity, turn)
    tiles = [crop(area) for area in choices]
    identities = [binding(node) for node in choices.values()]
    raw = sheet(tiles)
    turn.confirm(f'Share only these numbered crops and the label “{label}” once with Vision Bot (Groq)? '
                 'Check for private details. No Chat message will be created.', 'Share icons once', raw)
    refocus(desktop, identity, turn)
    result = turn.advice({'task': 'icon', 'text': label, 'count': len(tiles),
                          'image': base64.b64encode(raw).decode('ascii')})
    number = result.get('index')
    if type(number) is not int or not 1 <= number <= len(tiles):
        raise TargetError('I couldn’t identify one matching icon.')
    item = list(choices.values())[number-1]
    key = identities[number-1]
    if binding(item) != key or snapshot(desktop, identity, turn)(key[2]).tobytes() != tiles[number-1].tobytes():
        raise TargetError('The icon changed. Please point it out again.')
    return item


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
        raise TargetError('I couldn’t pick one scrollable area. Focus the page and try again.')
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
    crop = snapshot(desktop, identity, turn)
    preview = crop(key[2], 55)
    exact = crop(key[2])
    title = root.CurrentName or ''
    turn.confirm('Click this control once in ' + title[:110] + '?\n' +
                 (key[3] or 'Unlabeled icon')[:120] + '\nCheck the target and any consequences.',
                 'Click once', jpeg(exact))
    refocus(desktop, identity, turn)
    if (binding(item) != key or (root.CurrentName or '') != title
            or snapshot(desktop, identity, turn)(key[2], 55).tobytes() != preview.tobytes()):
        raise TargetError('The target changed. I cancelled the click.')
    visible(desktop, identity, item)
    ensure(desktop, identity, turn)
    observed = list(control_state(item, module))
    ensure(desktop, identity, turn)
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
        root = pointer.scope(root, api, step.app)
        visual = False
        if prior:
            key, visual = prior.binding
            matches = [item for item in elements(root, api.CreatePropertyCondition(30003, key[1]), 500)
                       if not item.CurrentIsOffscreen and not item.CurrentIsPassword and binding(item) == key]
            if len(matches) != 1:
                raise TargetError('I lost that target. Point to it again.')
            item = matches[0]
        else:
            try:
                found = pointer.locate(root, api, step.value, '', turn.live)
                if not found:
                    raise TargetError('PC control stopped.')
                _, item = found
            except pointer.Missing:
                item = visual_target(root, api, step.value, desktop, identity, turn)
                visual = True
            key = binding(item)
        ensure(desktop, identity, turn)
        x, y = visible(desktop, identity, item)
        if step.kind == 'click':
            return click(item, key, root, desktop, identity, turn, module)
        reply = pointer.glide(desktop, step, identity, turn.live, item, x, y, visual)
        if reply != 'I moved the pointer there.':
            raise TargetError(reply or 'I stopped moving the pointer.')
        ensure(desktop, identity, turn)
        if binding(item) != key:
            raise TargetError('The target changed during the move. Please point to it again.')
        return reply, (key, visual), identity
