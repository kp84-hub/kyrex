"""Bounded, session-local Kbot plans. Remote suggestions never execute as code."""
from dataclasses import dataclass
import re
import time

import desktop_actions as desktop
from desktop_actions import Action
import pointer_control as pointer
import kbot_review
import screen_review
import kbot_navigation
import kbot_feed
import kbot_apps
import kbot_input
import kbot_goal
import kbot_task
import kbot_watch
import kbot_cloud
import uuid


COMMAND_PREFIX = re.compile(r'^(?:hey[, ]+|ok(?:ay)?[, ]+)?(?:(?:kyrex|kbot)[, ]+)?(?:um[, ]+|uh[, ]+)?(?:and )?(?:now[, ]+|then |next[, ]+)?'
                    r'(?:(?:can|could|would|will) you (?:go ahead and )?|i (?:need|want) you to |'
                    r"i(?:'|’)d like you to |go ahead and )?(?:please )?", re.I)


def request(text):
    phrase = ' '.join(text.casefold().strip(' .?!').split())
    phrase = COMMAND_PREFIX.sub('', phrase)
    phrase = re.sub(r'^(?:go ahead and |just |could you |can you )', '', phrase)
    phrase = re.sub(r',? please$', '', phrase)
    phrase = re.sub(r'^(click|tap|press|hit|scroll|open|close) (.+?) for me$', r'\1 \2', phrase)
    return phrase


def video_request(phrase):
    # Parse before splitting on "and". A title is data, never another step.
    match = re.fullmatch(
        r'(?:(?:on )?you ?tube[, ]+)?(click(?: on)?|play|open|select|watch|point to|hover over|move (?:the |my )?(?:mouse|it) to) '
        r'(?:the |a )?(?:you ?tube )?video(?: on you ?tube)? (?:called |titled |named |about |for )?(.{1,180}?)(?: on you ?tube)?', phrase)
    if not match:
        match = re.fullmatch(r'(play|watch|click(?: on)?) (.{1,180}?) on you ?tube', phrase)
    if match:
        title = pointer.normalize(match[2])
        if title.removeprefix('the ') in pointer.SEARCH:
            return None
        if title:
            return Action('point' if match[1].startswith(('point', 'hover', 'move')) else 'click',
                          title, '@youtube')


def parse_step(text):
    phrase = request(text)
    tab = re.fullmatch(
        r'(click(?: on)?|switch to|select|point to|hover over|move (?:the |my )?mouse to) '
        r'(?:the )?(?:(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|last) (?:browser )?tab|'
        r'tab (?:number )?([1-9]))', phrase)
    if tab:
        order = 'first second third fourth fifth sixth seventh eighth ninth last'.split()
        index = int(tab[3]) if tab[3] else (order.index(tab[2])+1) % 10
        kind = 'point' if tab[1].startswith(('point', 'hover', 'move')) else 'click'
        return Action(kind, str(index), '@tab')
    if phrase in ('a bit further', 'go a little further', 'keep going', 'do that again'):
        return Action('again', 'scroll')
    if phrase in ('open that', 'click the one you found', 'click right there', 'click that one for me'):
        return Action('again', 'click')
    if phrase in ('make this window bigger', 'make this window full screen', 'maximize the current window'):
        return Action('window', 'maximize')
    direction = re.fullmatch(r'(?:move|go|scroll)(?: (?:the page|a little|a bit))? (up|down)(?: (?:some more|a bit more|a little more|a bit|a little))?', phrase)
    if direction:
        return Action('scroll', direction[1])
    chrome = kbot_navigation.chrome_intent(phrase)
    if chrome:
        return chrome
    if re.fullmatch(r'(?:click|select|tap|activate)(?: on)? (?:that|it|this|that one|that icon|that button)', phrase):
        return Action('again', 'click')
    if re.fullmatch(r'(?:do (?:it|that) |scroll )?again|keep scrolling|a little more', phrase):
        return Action('again', 'scroll')
    scroll = re.fullmatch(r'(?:scroll|go|page)(?: the page)? (?:to (?:the )?)?(up|down|top|bottom)'
                          r'(?: (?:a (?:little|bit)|one page|please))?(?: until (?:you (?:see|find) )?(?:the )?(.{1,60}))?', phrase)
    if scroll:
        label = pointer.normalize(scroll[2] or '')
        if scroll[2] and (not label or scroll[1] not in ('up', 'down')):
            return None
        return Action('scroll', scroll[1], label)
    physical = kbot_input.intent(phrase)
    if physical:
        return physical
    click = re.fullmatch(r'(?:click|select|tap|activate)(?: on)? (.{1,100})', phrase)
    if click:
        item = pointer.intent('point to ' + click[1])
        if item and item[0] == 'point' and item[1] not in ('it', 'that', 'this'):
            return Action('click', item[1], item[2])
        return None
    return desktop.parse(phrase) or kbot_navigation.intent(phrase) or kbot_apps.intent(phrase)


def local_plan(text):
    # Dictated text remains one opaque payload, including words like "then".
    # Preserve the exact text after the dictation delimiter as a single
    # reviewed payload, even if it contains another apparent command.
    draft = re.fullmatch(r'(?:kyrex[, ]+)?(?:please )?open (?:the )?note ?pad,? '
                         r'(?:and then|and|then) (?:type|write)(?: this)?[,: ]+(.{1,500})',
                         text.strip(), re.I)
    if draft and draft[1].isprintable() and draft[1].strip():
        return [Action('open', 'notepad'), Action('type', draft[1].strip())]
    command = COMMAND_PREFIX.sub('', text.strip())
    field = re.fullmatch(r'(?:type|write|enter)(?: this)?(?: here| (?:in|into) (?:the |this )?'
                         r'(?:field|box|search box|text box|message box))?[,: ]+(.{1,500})',
                         command, re.I)
    original = desktop.parse(text)
    if field:
        original = desktop.parse(command)
    if original and original.kind == 'type':
        return [original]
    if field and field[1].isprintable() and field[1].strip():
        return [Action('write', field[1].strip())]
    phrase = request(text)
    video = video_request(phrase)
    if video:
        return [video]
    cloud = kbot_cloud.intent(phrase)
    if cloud:
        return [cloud]
    if phrase in ('watch this window', 'watch this page', 'keep watching', 'start watching', 'watch my screen', 'watch this screen'):
        return [Action('watch', 'start')]
    if phrase in ('stop watching', 'stop watching this window', 'stop watching my screen'):
        return [Action('watch', 'stop')]
    if phrase in ('what changed', 'what changed on my screen', 'what has changed', 'what just changed', 'compare the views'):
        return [Action('watch', 'compare')]
    if (len(phrase) <= 500 and phrase.isprintable() and (screen_review.requested(phrase) or re.fullmatch(
            r"(?:look at|read|describe|explain|summarize|check) (?:this|the|my) (?:screen|window|page|image|picture|error|dialog|tab)(?: .{1,360})?"
            r"|what (?:can you|do you) see(?: .{1,320})?|what(?:'s| is) (?:this|on (?:this|the) (?:page|screen|window))(?: .{1,320})?"
            r"|where (?:is|are|can i find|do i click) .{1,340}|look at (?:this|that)(?: .{1,360})?", phrase))):
        return [Action('look', phrase)]
    feed = kbot_feed.intent(phrase)
    if feed:
        return feed
    chrome = kbot_navigation.chrome_intent(phrase)
    if chrome:
        return [chrome]
    if not original or original.kind != 'site':
        goal = kbot_goal.intent(phrase)
        if goal:
            return goal
    parts = re.split(r'(?:,?\s+(?:and then|then|and|followed by)\s+|[.;]\s+)', phrase, flags=re.I)
    if len(parts) > 5:
        return []
    steps = []
    for index, part in enumerate(parts):
        if index and index == len(parts)-1 and steps[-1].kind in ('open', 'app', 'switch', 'chrome', 'site'):
            outcome = kbot_goal.intent(part)
            if len(outcome) == 1 and outcome[0].kind == 'goal':
                steps.extend(outcome)
                continue
        if steps and re.fullmatch(r'(?:maximize|minimize|restore) (?:it|that|that window)[.!?]?', part, re.I):
            prev = steps[-1]
            if prev.kind not in ('open', 'app', 'switch', 'chrome'):
                return []
            steps.append(Action('window', part.split()[0].lower(), prev.value if prev.kind == 'open' else ''))
            continue
        step = parse_step(part)
        if not step or (len(parts) > 1 and step.kind in ('close', 'type', 'button')):
            return []
        steps.append(step)
    return steps


def suggested_steps(result):
    raw = result.get('steps') if isinstance(result, dict) else None
    if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
        return []
    steps = []
    for phrase in raw:
        if not isinstance(phrase, str) or not phrase.isprintable() or len(phrase) > 120:
            return []
        feed = kbot_feed.intent(request(phrase))
        step = feed[0] if len(feed) == 1 else parse_step(phrase)
        if not step or step.kind not in {'open', 'site', 'window', 'point', 'click', 'scroll', 'again', 'chrome', 'group', 'scan', 'search'}:
            return []
        steps.append(step)
    return steps


def describe(step):
    if step.kind == 'again':
        return step.value + ' previous target'
    if step.kind == 'window':
        return step.value + ' ' + (step.app or 'active window')
    if step.kind == 'group':
        return 'find Facebook group ' + step.value
    if step.kind == 'scan':
        return 'check visible group posts for ' + step.value
    if step.kind == 'chrome':
        return 'open Chrome ' + pointer.SITES.get(step.value, '')
    if step.kind == 'site':
        return 'open ' + pointer.SITES[step.value]
    if step.kind == 'scroll' and step.app:
        return 'scroll ' + step.value + ' until ' + step.app
    return ' '.join((step.kind, step.value, step.app)).strip()


@dataclass
class Memory:
    action: Action
    identity: tuple
    binding: tuple
    expires: float
    direction: str = ''


def pointer_adjustment(text, target):
    """Resolve one small correction against the last verified pointer move."""
    if (not isinstance(target, Memory) or target.action.app != '@pixel'
            or not target.identity or not target.binding or time.monotonic() >= target.expires):
        return None
    phrase = request(text)
    if phrase in ('a little more', 'a bit more', 'a bit further', 'keep going', 'again', 'same way'):
        direction = target.direction
        distance = 20
    elif phrase in ('back a bit', 'back a little', 'too far', 'a little less'):
        direction = {'left':'right', 'right':'left', 'up':'down', 'down':'up'}.get(target.direction)
        distance = 10
    else:
        match = re.fullmatch(
            r'(?:(?:move|go|nudge)(?: it)? )?(?:(?:a (?:little(?: bit)?|bit|touch|hair)|slightly) )?'
            r'(?:(?:to )?the )?(left|right|up|down|higher|lower)'
            r'(?: (?:a little|a bit|slightly|some more))?', phrase)
        if not match or phrase in ('left', 'right', 'up', 'down'):
            return None
        direction = {'higher':'up', 'lower':'down'}.get(match[1], match[1])
        distance = 6 if 'hair' in phrase or 'touch' in phrase else 20
    if direction:
        return Action('mouse', f'{direction} {distance}', 'move')


class Turn:
    def __init__(self, client, stopped, valid, update):
        self.command = uuid.uuid4().hex
        self.watch = self.sharing = None
        self.manual = False
        self.expected_window = None
        self.client, self.stopped, self.valid, self.update = client, stopped, valid, update

    def live(self):
        return not self.stopped.is_set() and self.valid()

    def check(self):
        if not self.live():
            raise pointer.TargetError('PC control stopped.')
        self.client.json('heartbeat')
        if not self.live():
            raise pointer.TargetError('PC control stopped.')

    def confirm(self, text, button, image=None):
        if not self.live() or not kbot_review.confirm(text, button, image, self.stopped, self.valid, self.update):
            raise pointer.TargetError('Cancelled.')
        self.check()

    def pick(self, text, image, boxes, allow_share):
        if not self.live():
            raise pointer.TargetError('PC control stopped.')
        result = kbot_review.pick(text, image, boxes, allow_share, self.stopped, self.valid, self.update)
        if result is None:
            raise pointer.TargetError('Cancelled.')
        self.check()
        return result

    def advice(self, data):
        self.check()
        self.update('Vision Bot is analyzing the request…')
        route = 'groq'
        if self.sharing and 'image' in data:
            watch, desktop, identity = self.sharing
            if not kbot_cloud.approved(self, desktop, identity):
                raise pointer.TargetError('Window sharing ended.')
            route = kbot_cloud.route(watch.mode, data['task'], data['text'])
            watch.ready_to_share(self, desktop)
        try:
            answer = self.client.json('kbot-advice', json={**data, 'route':route, 'command':self.command})
        except Exception as exc:
            if str(exc) == 'Kbot vision budget reached.':
                raise pointer.TargetError('The monthly vision budget is too low for another request.') from None
            if str(exc) == 'Kbot vision is busy.':
                raise pointer.TargetError('Vision is busy. Wait a minute before trying again.') from None
            if route == 'opencode':
                raise pointer.TargetError('OpenCode could not answer. I stopped without retrying elsewhere.') from None
            raise pointer.TargetError('Kbot advice is unavailable. Check that one Vision Bot is running.') from None
        self.check()
        return answer


def run(session, text, client, stopped, valid, update, fallback):
    import kbot_ui
    old = getattr(session, 'last_target', None)
    session.last_target = None
    window = getattr(session, 'window_context', None)
    session.window_context = None
    previous = getattr(session, 'feed_context', None)
    session.feed_context = None
    adjustment = pointer_adjustment(text, old)
    steps = [adjustment] if adjustment else local_plan(text)
    if request(text) in ('help', 'what can you do', 'what can i say'):
        return ('You can speak without saying Kyrex. Ask me to open an app or site, scroll, '
                'create a folder, send an email, watch this window, '
                'or research posts on Facebook. Say stop listening to finish.')
    if not client or stopped is None or not valid:
        return fallback
    turn = Turn(client, stopped, valid, update)
    if adjustment:
        turn.expected_window = old.identity
        turn.adjust_from = old.binding[0]
    if not hasattr(session, 'aliases'):
        session.aliases = {}
    turn.aliases = session.aliases
    turn.watch = getattr(session, 'watch', None)
    memory = getattr(session, 'goal_memory', None)
    session.goal_memory = None
    spoken_steps = bool(steps)
    steps = kbot_task.route(request(text), steps, turn, memory)
    turn.direct = bool(steps) and not getattr(turn, "inferred", False)
    turn.session_control = (spoken_steps and turn.direct and getattr(session, 'session_control', False) is True
                            and session.desktop_mode and session.controls)
    completed = []
    follow = request(text)
    if follow.startswith('show numbered controls for '):
        turn.manual = True
        steps = local_plan('point to ' + follow.removeprefix('show numbered controls for '))
    resize = re.fullmatch(r'(maximize|minimize|restore) (?:it|that|that one)|make it (bigger|smaller)', follow)
    if resize:
        if not window or time.monotonic() >= window[1]:
            return 'Which window? Tell me its name or say “this window”.'
        turn.expected_window = window[0]
        verb = resize[1] or ('maximize' if resize[2] == 'bigger' else 'minimize')
        steps = [Action('window', verb)]
    if previous and time.monotonic() < previous[2]:
        term, scope, _ = previous
        another = re.fullmatch(r'(?:how about|what about|check for|look for) ([\w -]{2,80})', follow)
        if follow in ('keep looking', 'check more posts', 'any more', 'keep checking', 'keep going') or another:
            steps = [Action('scan', another[1] if another else term, '' if another else 'more')]
            turn.group_key = scope
        mode = getattr(session, 'feed_mode', 'brief')
        if follow in ('read the matches', 'read me the matches', 'read more matches', 'read the results'):
            session.feed_context = previous
            excerpts = getattr(session, 'excerpts', [])
            session.excerpts = excerpts[3:]
            if not turn.live():
                return None
            return 'From the feed, ' + (' '.join(excerpts[:3]) or 'I have no more matching excerpts.')
        if steps and steps[0].kind == 'scan' and (steps[0].app == 'more' or another):
            if not another:
                turn.seen = session.seen
            if mode != 'brief':
                steps = [Action('research', steps[0].value, mode)]
                turn.more = not another
                if another and mode == 'facebook':
                    del turn.group_key
    session.seen, session.excerpts = set(), []
    try:
        if not steps:
            if (len(text) > 500 or not text.isprintable()
                    or re.search(r"\b(?:don['’]t|not|never|avoid|cancel|stop)\b", text, re.I)
                    or not re.search(r'\b(?:open|launch|visit|find|show|locate|bring|look|navigate|go|'
                                     r'click|press|move|hover|scroll|page|select|take|switch|maximize|minimize|restore|pull|check|scan|search|read|make|head|jump|focus|browse|shrink|expand|enlarge|resize|pop|load|locate|display)\b', text, re.I)
                    or re.match(r'^(?:how|why|what|where|when|who)\b', text, re.I)):
                return fallback
            if not getattr(session, 'planning', False):
                return 'For unfamiliar commands, enable Groq text planning when starting Kbot Control.'
            steps = suggested_steps(turn.advice({'task': 'plan', 'text': text}))
            if not steps:
                return 'I couldn’t make a supported PC plan. No action was taken.'
            if any(s.kind not in ('point', 'scroll', 'click') for s in steps):
                turn.confirm('Review the proposed steps. Clicks require a separate review.\n\n' +
                             '\n'.join(f'{i}. {describe(s)}' for i, s in enumerate(steps, 1)), 'Run these steps')
        for index, step in enumerate(steps):
            if not turn.live():
                return None
            last = index == len(steps) - 1
            prior, old = old, None
            if step.kind == 'again':
                expected = 'point' if step.value == 'click' else 'scroll'
                if not prior or time.monotonic() >= prior.expires or prior.action.kind != expected:
                    raise pointer.TargetError('Which control?' if expected == 'point' else 'Which direction?')
                if prior.action.app == '@pixel':
                    turn.expected_window, turn.previous_point = prior.identity, prior.binding
                    step = Action('pixel', 'click')
                else:
                    step = Action(step.value, prior.action.value, prior.action.app)
            else:
                prior = None
            if step.kind == 'budget':
                return kbot_cloud.budget(turn, step.value)
            if step.kind == 'watch':
                turn.check()
                return kbot_watch.execute(session, step.value, turn)
            elif step.kind == 'goal':
                turn.check()
                reply = kbot_goal.advance(step.value, turn)
                if reply is None:
                    steps.append(step)
                    continue
                if turn.watch and turn.watch.mode and not turn.watch.closed.is_set():
                    previous_goal = getattr(turn, 'reference', '')
                    context = (previous_goal[:65] + ' / ' + step.value[:37]) if previous_goal else step.value
                    session.goal_memory = turn.watch, context, time.monotonic() + 120
                if hasattr(turn, 'point'):
                    session.last_target = Memory(Action('point', '', '@pixel'), turn.expected_window,
                                                 turn.point, time.monotonic() + 45)
                return reply
            elif step.kind in ('mouse', 'drag', 'keys', 'write', 'pixel', 'wheel'):
                turn.check()
                if step.kind == 'mouse' and step.app == 'move' and step.value.startswith('display:'):
                    if not turn.session_control or len(steps) != 1:
                        raise pointer.TargetError('Ask for a display move by itself in Kbot Control.')
                    return kbot_input.move_display(step.value.split(':', 1)[1], turn)
                reply = kbot_input.execute(step, turn)
                if step.kind == 'mouse' and step.app == 'move':
                    move = re.fullmatch(r'(left|right|up|down) [0-9]+', step.value)
                    old = Memory(Action('point', '', '@pixel'), turn.expected_window, turn.point,
                                 time.monotonic()+45, move[1] if move else '')
            elif step.kind in ('app', 'switch'):
                turn.check()
                reply = kbot_apps.execute(step, turn)
            elif step.kind == 'domain':
                turn.check()
                reply = kbot_goal.open_domain(step.value, turn)
            elif step.kind == 'look':
                turn.check()
                return kbot_ui.look(step.value, turn)
            elif step.kind == 'chrome':
                reply = kbot_navigation.open_chrome(step.value, turn)
            elif step.kind == 'group':
                turn.check()
                reply = kbot_feed.open_group(step.value, turn)
            elif step.kind in ('scan', 'research'):
                turn.check()
                mode = step.app if step.kind == 'research' else 'brief'
                reply = kbot_feed.scan(step.value, turn, more=step.app == 'more' or getattr(turn, 'more', False), mode=mode)
                session.feed_mode, session.seen = mode, turn.seen
                session.excerpts = turn.excerpts[3:] if mode != 'brief' else turn.excerpts
                session.feed_context = step.value, turn.group_key, time.monotonic() + 120
            elif step.kind in ('navigate', 'search'):
                turn.check()
                reply, _, turn.expected_window = kbot_navigation.execute(step, turn)
            elif step.kind in ('point', 'click', 'scroll'):
                turn.check()
                try:
                    reply, binding, identity = kbot_ui.perform(step, prior, turn)
                except kbot_ui.NoBoxes:
                    if prior or step.app == '@youtube' or not last or step.kind not in ('click', 'point'):
                        raise
                    steps.append(Action('goal', step.kind + ' ' + step.value))
                    continue
                turn.expected_window = identity
                if step.kind in ('point', 'scroll'):
                    remembered = Action('point', step.app) if step.kind == 'scroll' and step.app else step
                    old = Memory(remembered, identity, binding, time.monotonic() + 45)
            else:
                reply = desktop.run(step, client, stopped, valid, update, plan=turn)
                if step.kind == 'site' and reply and reply.startswith('I asked your browser'):
                    kbot_ui.wait_site(step.value, turn)
                    reply = 'I verified the ' + step.value + ' address in your browser.'
                elif not last and (not turn.expected_window or not reply):
                    raise pointer.TargetError(reply or 'I could not verify that step.')
            if last:
                if reply and reply.startswith('From the feed, '):
                    return reply
                if turn.expected_window and step.kind in ('open', 'window', 'chrome', 'site', 'domain', 'app', 'switch'):
                    session.window_context = turn.expected_window, time.monotonic() + 90
                session.last_target = old
                return reply if not completed or not reply else ' '.join(completed + [reply])
            completed.append(reply)
    except (desktop.Unavailable, pointer.TargetError) as exc:
        return ' '.join(completed + [str(exc)])
    except Exception:
        return ' '.join(completed + ['I couldn’t verify that step. I stopped without retrying.'])
