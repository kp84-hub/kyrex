"""One visual decision per step of the existing PC plan."""
import base64
import os
import re
import time

from desktop_actions import Action, parse
import kbot_input as controls
import kbot_ui as ui
import kbot_cloud
import kbot_task
from pointer_control import BROWSERS, TargetError

DOMAIN = r'(?:(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.)+[a-z]{2,20}'
OUTCOME = r'(?:find|locate|show me|get me to|take me to|look for|check|compare|figure out|see if|tell me|help me|search for|look up|read|go to|navigate to|open) .+'
LIMIT = kbot_task.LIMIT


def destination(name):
    known = parse('open ' + name)
    if known and known.kind == 'site':
        return known
    if (len(name) <= 253 and re.fullmatch(DOMAIN, name)
            and not name.endswith(('.local', '.internal', '.localhost', '.exe', '.bat', '.cmd', '.ps1', '.msi'))):
        return Action('domain', name)


def intent(phrase):
    if (len(phrase) > 380 or not phrase.isprintable()
            or re.search(r"\b(?:don't|don’t|not|never|cancel|stop|instead|except)\b", phrase)):
        return []
    site = re.fullmatch(r'(?:open|visit|go to|navigate to|take me to) (?:https://)?(' + DOMAIN + r')/?', phrase)
    if site and (start := destination(site[1])):
        return [start]
    target = re.fullmatch(r'(?:on|open|visit|go to|navigate to) (.{1,100}?)(?:, |,? and (?:then )?| then )(' + OUTCOME + ')', phrase)
    if target and (start := destination(target[1])) and not re.search(r'\b(?:notepad|calculator)\b', target[2]):
        return [start, Action('goal', target[2])]
    if re.fullmatch(r'(?:navigate to|go to|take me to|bring me to|visit) .+ on (?:facebook|youtube|google)', phrase):
        return []
    target = re.fullmatch(r'(' + OUTCOME + r') on (.{1,100})', phrase)
    if target and (start := destination(target[2])):
        return [start, Action('goal', target[1])]
    if re.fullmatch(r'(?:visually|use (?:vision|this (?:site|page|window|app)) to|on this (?:site|page|window|app),?|help me|get me to|find and (?:open|click)) .+', phrase) or re.fullmatch(
            r'(?:find|locate|look for|show me|compare|check|search for|figure out|see if|tell me|take me to) .+', phrase) and (
            not phrase.startswith('find me ') and ' group' not in phrase):
        return [Action('goal', phrase)]
    return []


def open_domain(name, turn):
    if destination(name) != Action('domain', name):
        raise TargetError('Please name a website.')
    if getattr(turn, 'session_control', False) is not True or not turn.direct:
        turn.confirm(f'Open https://{name}/ in your browser?', 'Open website')
    if not turn.live():
        raise TargetError('PC control stopped.')
    os.startfile('https://' + name + '/')
    ui.wait_site(name, turn, domain=name)
    return 'I verified the requested website.'


def decision(value, goal=''):
    if isinstance(value, dict):
        action = value.get('action')
        if action == 'search' and set(value) == {'action','query'}:
            query = value['query']
            if (isinstance(query, str) and 2 <= len(query) <= 100 and query in goal
                    and re.fullmatch(r"[\w &’'-]+", query) and query.strip() == query):
                return action, query
        if (action in ('done', 'blocked') and set(value) == {'action', 'answer'}
                and isinstance(value['answer'], str) and value['answer'].isprintable()
                and 1 <= len(value['answer'].strip()) <= 480):
            return action, value['answer'].strip()
        if (action in ('click', 'point', 'scroll') and
                set(value) == ({'action','x','y','direction'} if action == 'scroll' else {'action','x','y'})
                and (action != 'scroll' or value['direction'] in ('up','down'))
                and all(type(value[k]) is int and 0 <= value[k] <= 999 for k in ('x','y'))):
            return action, (value['x'], value['y'])
    raise TargetError('I couldn’t verify a safe next step.')


def advance(goal, turn):
    from PIL import ImageStat
    if not hasattr(turn, 'task'):
        turn.task = kbot_task.Task(goal)
        turn.scope = None
    task = turn.task
    if getattr(turn, "watch", None) and turn.watch.mode and turn.watch.closed.is_set():
        if task.attempts or getattr(turn, 'reference', None):
            raise TargetError('Smart vision ended.')
        turn.watch = None
    task.begin_step()
    with ui.connection() as (desktop, module, api):
        identity = desktop.identity()
        if turn.expected_window not in (None, identity):
            raise TargetError('The active window changed between steps.')
        turn.expected_window = identity
        root = api.ElementFromHandle(identity[0])
        def scope():
            controls.guard(desktop, identity, turn)
            if desktop.process(identity[1]) in BROWSERS:
                url = ui.browser_location(root, module, api)
                # Browser fullscreen can hide the URL. Only allow a final
                # observation of the already shared window, never new input.
                if not url and task.last_scope and kbot_cloud.approved(turn, desktop, identity):
                    return None, None
                if not url or not url.hostname or url.scheme != 'https' or url.username or url.port not in (443, None):
                    raise TargetError('I need a verifiable HTTPS page in the foreground.')
                # Consent is per host outside Smart Vision, but any URL
                # change invalidates the observation behind a pending action.
                return url.hostname, url
            return (root.CurrentName or desktop.process(identity[1])), None
        observed = scope()
        current = observed[0]
        def check_scope():
            if getattr(turn, 'smart_task', False) and not kbot_cloud.approved(turn, desktop, identity):
                raise TargetError('Smart vision ended.')
            if scope() != observed or time.monotonic() >= task.expires:
                raise TargetError('The page changed or this task expired.')
        turn.check_scope = check_scope
        frame = ui.settled_view(desktop, identity, turn)
        check_scope()
        if task.pending_view:
            cursor = controls.cursor(desktop) if hasattr(desktop.ui, 'GetPhysicalCursorPos') else None

            def still_active():
                check_scope()
                if cursor is not None and controls.cursor(desktop) != cursor:
                    raise TargetError('You have the pointer.')

            frame = task.settle(frame, turn, lambda: ui.snapshot(desktop, identity, turn), still_active)
        prompt = task.prompt(turn)
        if max(ImageStat.Stat(frame.image).stddev) < 1:
            raise TargetError('The window looks blank.')
        raw, _ = ui.scene(frame, [])
        smart = kbot_cloud.approved(turn, desktop, identity)
        turn.smart_task = smart
        if current != turn.scope and not smart and not turn.scope and kbot_cloud.session_access(turn, desktop, identity):
            turn.scope = current
        if current != turn.scope and not smart:
            turn.confirm(f'Share up to {LIMIT-task.attempts+1} window views on {current[:90]} with Groq for this goal? '
                         'New content may include private details. I can scroll and point. Each click needs approval.\n' + goal,
                         'Guide this task', raw)
            ui.refocus(desktop, identity, turn)
            turn.scope = current
        check_scope()
        if getattr(turn, 'reference', None) and not smart:
            raise TargetError('That task session ended.')
        before_pointer = controls.cursor(desktop) if smart and hasattr(desktop.ui, 'GetPhysicalCursorPos') else None
        result = turn.advice({'task':'guide', 'text':prompt,
                              'image':base64.b64encode(raw).decode('ascii')})
        action, value = decision(result, goal)
        check_scope()
        if smart and not kbot_cloud.approved(turn, desktop, identity):
            raise TargetError('Smart vision ended.')
        if before_pointer is not None and controls.cursor(desktop) != before_pointer:
            raise TargetError('You have the pointer.')
        if (action in ('click', 'search') and re.search(r'\b(?:point|hover|move (?:the )?(?:mouse|pointer))\b', goal)
                and not re.search(r'\bclick\b', goal)):
            raise TargetError('I stopped because you only asked me to point.')
        if smart and action in ('done', 'blocked', 'scroll', 'search') and not (
                task.reviewed or task.uncertain or current is None):
            fresh = ui.snapshot(desktop, identity, turn)
            check_scope()
            if before_pointer is not None and controls.cursor(desktop) != before_pointer:
                raise TargetError('You have the pointer.')
            if kbot_task.scene_changed(frame, fresh):
                return task.correct('View changed during planning. Recheck the goal on the new view.', turn)
        if task.uncertain and action == 'done':
            return 'From the preview, I couldn’t independently verify that input. The latest view suggests: ' + value
        if action in ('done', 'blocked'):
            return 'From the preview, ' + ('I stopped here. ' if action == 'blocked' else '') + value
        if task.reviewed:
            raise TargetError('I sent the reviewed click once. Check the result before continuing.')
        if task.uncertain or current is None:
            raise TargetError('I couldn’t verify the last action. I stopped without repeating it.')
        task.last_scope = current
        if action == 'search':
            task.reserve('search')
            controls.keyboard(Action('write', value), frame, desktop, identity, root, module, api, turn, search=True)
            if smart:
                task.pending_view = task.signature(frame)
            task.history.append('filled search box')
            turn.stopped.wait(.4)
            return None
        point = tuple(o + round(v*(s-1)/999) for o,v,s in zip(frame.origin, value, frame.image.size))
        move = action + (' ' + result['direction'] if action == 'scroll' else '')
        turn.hit_api = None
        target = None
        guided = smart or kbot_cloud.session_access(turn, desktop, identity)
        if guided and action in ('click', 'point'):
            point, target = kbot_task.resolve(point, desktop, identity, turn, module, api)
            if kbot_task.stale(frame, point, desktop, identity, turn):
                return task.correct('view moved before input, locate again', turn)
        if target:
            # A new or different control can occupy unchanged pixels.
            hit = controls.navigation_hit(point, desktop, identity, turn, module, api)
            if not hit or hit[1] != target[1]:
                return task.correct('control changed, locate again', turn)
        if action == 'click':
            markers = [(current, move, point[0]//16, point[1]//16)]
            if target:
                markers.append((current, 'element', target[1][0], target[1][3]))
            if smart and any(marker in task.seen for marker in markers):
                return task.correct('Already clicked this control. Choose another visible route or report blocked.', turn)
            for marker in markers:
                task.reserve(marker)
        else:
            marker = (current, move, frame.image.resize((24,16)).convert('L').tobytes())
            if smart and action == 'scroll' and marker in task.seen:
                return task.correct('Repeated scroll blocked. Choose a different route or report blocked.', turn)
            task.reserve(marker)
        check_scope()
        if before_pointer is not None and controls.cursor(desktop) != before_pointer:
            raise TargetError('You have the pointer.')
        task.history.append(move + ' ' + str(value))
        try:
            if action == 'scroll':
                controls.wheel(result['direction'], point, frame, desktop, identity, turn)
            else:
                if guided and target and re.search(r'\b(?:click|open|visit|play|navigate|go to|take me to|select|search|choose|put|watch|expand)\b', goal):
                    turn.hit_api = module, api
                kwargs = {'target': target} if target and turn.hit_api else {}
                controls.gesture('move' if action == 'point' else 'click', [point], frame,
                                 desktop, identity, root, turn, **kwargs)
                if action == 'point':
                    if target:
                        hovered = controls.navigation_hit(point, desktop, identity, turn, module, api)
                        if not hovered or hovered[1] != target[1]:
                            if controls.cursor(desktop) != point:
                                raise TargetError('You have the pointer.')
                            if hasattr(turn, 'point'):
                                del turn.point
                            return task.correct('Hover changed the target. Re-read and point only.', turn)
                    return 'I moved the pointer to the proposed target. Say “click that” to select it.'
        except controls.Unverified:
            if not smart:
                raise
            task.uncertain = True
            return task.correct('input sent once, verify only, return done with evidence or blocked', turn)
        if smart and not task.reviewed:
            task.pending_view = task.signature(frame)
        turn.stopped.wait(.55)
        return None
