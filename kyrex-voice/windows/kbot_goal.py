"""One visual decision per step of the existing PC plan."""
import base64
import os
import re
import time

from desktop_actions import Action, parse
import kbot_input as controls
import kbot_ui as ui
import kbot_cloud
from pointer_control import BROWSERS, TargetError

DOMAIN = r'(?:(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.)+[a-z]{2,20}'
OUTCOME = r'(?:find|locate|show me|get me to|take me to|look for|check|compare|figure out|see if|tell me|help me|search for|look up|read|go to|navigate to|open) .+'
LIMIT = 12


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
    if not hasattr(turn, 'history'):
        turn.history, turn.scope, turn.seen = [], None, set()
        turn.deadline = time.monotonic() + 180
    if len(turn.history) >= LIMIT or time.monotonic() >= turn.deadline:
        raise TargetError('I reached the review limit. Ask me to continue from this page.')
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
                if not url or not url.hostname or url.scheme != 'https' or url.username or url.port not in (443, None):
                    raise TargetError('I need a verifiable HTTPS page in the foreground.')
                return url.hostname
            return root.CurrentName or desktop.process(identity[1])
        current = scope()
        def check_scope():
            if scope() != current or time.monotonic() >= turn.deadline:
                raise TargetError('The page changed or this task expired.')
        turn.check_scope = check_scope
        frame = ui.snapshot(desktop, identity, turn)
        check_scope()
        if max(ImageStat.Stat(frame.image).stddev) < 1:
            raise TargetError('The window looks blank.')
        raw, _ = ui.scene(frame, [])
        if current != turn.scope and not kbot_cloud.approved(turn, desktop, identity):
            turn.confirm(f'Share up to {LIMIT-len(turn.history)} window views on {current[:90]} with Groq for this goal? '
                         'New content may include private details. I can scroll and point. Each click needs approval.\n' + goal,
                         'Guide this task', raw)
            ui.refocus(desktop, identity, turn)
            turn.scope = current
        check_scope()
        result = turn.advice({'task':'guide', 'text':goal + ' | Prior moves: ' + ', '.join(turn.history)[-96:],
                              'image':base64.b64encode(raw).decode('ascii')})
        action, value = decision(result, goal)
        check_scope()
        if (action in ('click', 'search') and re.search(r'\b(?:point|hover|move (?:the )?(?:mouse|pointer))\b', goal)
                and not re.search(r'\bclick\b', goal)):
            raise TargetError('I stopped because you only asked me to point.')
        if action in ('done', 'blocked'):
            return 'From the preview, ' + ('I stopped here. ' if action == 'blocked' else '') + value
        if action == 'search':
            if 'search' in turn.seen or len(turn.history) == LIMIT-1:
                raise TargetError('I stopped before repeating a search.')
            turn.seen.add('search')
            controls.keyboard(Action('write', value), frame, desktop, identity, root, module, api, turn, search=True)
            turn.history.append('filled search box')
            turn.stopped.wait(.4)
            return None
        point = tuple(o + round(v*(s-1)/999) for o,v,s in zip(frame.origin, value, frame.image.size))
        move = action + (' ' + result['direction'] if action == 'scroll' else '')
        # A repeated click at the same location could submit twice, even after a repaint.
        marker = (current, move, point[0]//16, point[1]//16) if action == 'click' else (
            current, move, frame.image.resize((24,16)).convert('L').tobytes())
        if marker in turn.seen or len(turn.history) == LIMIT-1:
            raise TargetError('I couldn’t confirm progress. I stopped before another action.')
        turn.seen.add(marker)
        turn.history.append(move + ' ' + str(value))
        if action == 'scroll':
            controls.wheel(result['direction'], point, frame, desktop, identity, turn)
        else:
            if re.search(r'\b(?:click|open|visit|play|navigate|go to|take me to|select|search)\b', goal):
                turn.hit_api = module, api
            controls.gesture('move' if action == 'point' else 'click', [point], frame,
                             desktop, identity, root, turn)
            if action == 'point':
                return 'I moved the pointer to the proposed target. Say “click that” to select it.'
        turn.stopped.wait(.55)
        return None
