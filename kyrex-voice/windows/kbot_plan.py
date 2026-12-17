"""Bounded, session-local Kbot plans. Remote suggestions never execute as code."""
from dataclasses import dataclass
import re
import time

import desktop_actions as desktop
from desktop_actions import Action
import pointer_control as pointer
import kbot_review
import kbot_navigation


def parse_step(text):
    phrase = ' '.join(text.casefold().strip(' .?!').split())
    phrase = re.sub(r'^(?:kyrex[, ]+)?(?:and )?(?:now[, ]+|then |next[, ]+)?'
                    r'(?:(?:can|could|would) you |i (?:need|want) you to )?(?:please )?', '', phrase)
    phrase = re.sub(r',? please$', '', phrase)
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
    click = re.fullmatch(r'(?:click|select|tap|activate)(?: on)? (.{1,100})', phrase)
    if click:
        item = pointer.intent('point to ' + click[1])
        if item and item[0] == 'point' and item[1] not in ('it', 'that', 'this'):
            return Action('click', item[1], item[2])
        return None
    return desktop.parse(phrase) or kbot_navigation.intent(phrase)


def local_plan(text):
    # Dictated text remains one opaque payload, including words like "then".
    # Preserve the exact text after the dictation delimiter as a single
    # reviewed payload, even if it contains another apparent command.
    draft = re.fullmatch(r'(?:kyrex[, ]+)?(?:please )?open (?:the )?note ?pad,? '
                         r'(?:and then|and|then) (?:type|write)(?: this)?[,: ]+(.{1,500})',
                         text.strip(), re.I)
    if draft and draft[1].isprintable() and draft[1].strip():
        return [Action('open', 'notepad'), Action('type', draft[1].strip())]
    original = desktop.parse(text)
    if original and original.kind == 'type':
        return [original]
    parts = re.split(r'(?:,?\s+(?:and then|then|and|followed by)\s+|[.;]\s+)', text.strip(), flags=re.I)
    if len(parts) > 5:
        return []
    steps = []
    for part in parts:
        if steps and re.fullmatch(r'(?:maximize|minimize|restore) (?:it|that|that window)[.!?]?', part, re.I):
            prev = steps[-1]
            if prev.kind != 'open':
                return []
            steps.append(Action('window', part.split()[0].lower(), prev.value))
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
        step = parse_step(phrase)
        if not step or step.kind not in {'open', 'site', 'window', 'point', 'click', 'scroll', 'again'}:
            return []
        steps.append(step)
    return steps


def describe(step):
    if step.kind == 'again':
        return step.value + ' previous target'
    if step.kind == 'window':
        return step.value + ' ' + (step.app or 'active window')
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


class Turn:
    def __init__(self, client, stopped, valid, update):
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
        try:
            answer = self.client.json('kbot-advice', json=data)
        except Exception:
            raise pointer.TargetError('Kbot advice is unavailable. Check that one Vision Bot is running.') from None
        self.check()
        return answer


def run(session, text, client, stopped, valid, update, fallback):
    import kbot_ui
    old = getattr(session, 'last_target', None)
    session.last_target = None
    steps = local_plan(text)
    if not client or stopped is None or not valid:
        return fallback
    turn = Turn(client, stopped, valid, update)
    if not hasattr(session, 'aliases'):
        session.aliases = {}
    turn.aliases = session.aliases
    completed = []
    try:
        if not steps:
            if (len(text) > 500 or not text.isprintable()
                    or re.search(r"\b(?:don['’]t|not|never|avoid|cancel|stop)\b", text, re.I)
                    or not re.search(r'\b(?:open|launch|visit|find|show|locate|bring|look|navigate|go|'
                                     r'click|press|move|hover|scroll|page|select|take|switch|maximize|minimize|restore)\b', text, re.I)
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
                step = Action(step.value, prior.action.value, prior.action.app)
            else:
                prior = None
            if step.kind in ('navigate', 'search'):
                turn.check()
                reply, _, turn.expected_window = kbot_navigation.execute(step, turn)
            elif step.kind in ('point', 'click', 'scroll'):
                turn.check()
                reply, binding, identity = kbot_ui.perform(step, prior, turn)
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
                session.last_target = old
                return reply if not completed or not reply else ' '.join(completed + [reply])
            completed.append(reply)
    except (desktop.Unavailable, pointer.TargetError) as exc:
        return ' '.join(completed + [str(exc)])
    except Exception:
        return ' '.join(completed + ['I couldn’t verify that step. I stopped without retrying.'])
