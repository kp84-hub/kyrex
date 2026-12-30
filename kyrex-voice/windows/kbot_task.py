"""Short-lived goal state. Only spoken requests cross turns, never page text."""
from dataclasses import dataclass, field
import hashlib
import re
import time
import threading

from desktop_actions import Action
import kbot_input as controls
import kbot_ui as ui
from pointer_control import TargetError

LIMIT = 12
FOLLOW = re.compile(r'(?:play it|open it|make it .+|put (?:that|it) .+|go (?:to )?(?:the )?(?:next|previous) one|'
                    r'(?:choose|select|open|show me|try) (?:the )?(?:first|second|third|last|other|next) (?:one|result)|'
                    r'(?:what|how) about .+|instead .+|do the same (?:for|with) .+)')
NEGATIVE = re.compile(r"\b(?:don['’]t|do not|never|cancel|stop|avoid|without)\b")


def route(phrase, steps, turn, memory):
    """Keep exact commands local. Use the approved guide for open-ended work."""
    watch = turn.watch
    if not watch or not watch.mode or watch.closed.is_set() or not watch.turn.live():
        return steps
    if not phrase.isprintable() or len(phrase) > 350 or NEGATIVE.search(phrase):
        return steps
    # Exact OS commands, approvals, dictation and remembered pointer
    # targets have stricter semantics than an inferred visual objective.
    if steps and (len(steps) > 1 or steps[0].kind not in ('click','point','app','navigate','look','goal')):
        return steps
    related = (memory and memory[0] is watch and time.monotonic() < memory[2])
    if related and (FOLLOW.fullmatch(phrase) or re.search(
            r"\b(?:it|that|those|there|them|instead|other|same|previous|second|third|last one|next one)\b", phrase)):
        turn.reference = memory[1]
        if not steps or steps[0].kind in ('goal','navigate','app'):
            return [Action('goal', phrase)]
    if re.search(r'\b(?:and then|then|and|followed by)\s+(?:open|play|put|make|click|select|find|show|read|switch|go|turn|choose)\b', phrase):
        return [Action('goal', phrase)]
    if steps:
        return steps
    if re.search(r"\b(?:password|passcode|secret|pin|token|dictate|type|write|press|delete|pay|purchase|send|submit|install|download|cmd|powershell)\b", phrase):
        return []
    if len(phrase.split()) < 2 or phrase in ('thank you', 'thanks kbot', 'all good', 'never mind'):
        return []
    # Let the guide infer the next step for unfamiliar phrasing. It can
    # inspect and suggest movement, but cannot silently authorize a click.
    turn.inferred = True
    return [Action('goal', phrase)]


@dataclass
class Task:
    goal: str
    expires: float = field(default_factory=lambda: time.monotonic() + 180)
    history: list = field(default_factory=list)
    seen: set = field(default_factory=set)
    attempts: int = 0
    corrections: int = 0
    uncertain: bool = False
    reviewed: bool = False
    last_scope: str = ''

    pending_view: bytes = b''

    @staticmethod
    def signature(frame):
        # Keep a digest only for the next step, never a screenshot or page text.
        preview = frame.image.resize((96, 64)).convert('RGB')
        return hashlib.sha256(preview.tobytes()).digest()

    def settle(self, frame, turn, capture, check):
        """Allow a delayed transition to appear without repeating the input."""
        previous, self.pending_view = self.pending_view, b''
        if not previous or self.uncertain or self.reviewed:
            return frame
        from PIL import ImageStat
        for delay in (.2, .4):
            if self.signature(frame) != previous and max(ImageStat.Stat(frame.image).stddev) >= 1:
                break
            # A watcher is a wake-up hint only. Never act on its cached preview.
            event = getattr(getattr(turn, 'watch', None), 'changed_event', None)
            if isinstance(event, threading.Event):
                event.clear()
                event.wait(delay)
                stopped = turn.stopped.is_set()
            else:
                stopped = turn.stopped.wait(delay)
            if stopped:
                raise TargetError('PC control stopped.')
            check()
            frame = capture()
            check()
        if self.signature(frame) == previous:
            self.history.append('View looks unchanged. Do not repeat. Try another visible route or report blocked.')
        else:
            self.history.append('View changed. Verify progress, then choose the next unfinished step.')
        return frame

    def begin_step(self):
        if time.monotonic() >= self.expires or self.attempts >= LIMIT:
            raise TargetError('I reached the task limit. I stopped.')
        self.attempts += 1

    def prompt(self, turn):
        reference = getattr(turn, 'reference', '')
        context = ('Previous request for reference only, do not repeat: ' + reference[:105] + '. ') if reference else ''
        text = self.goal + ' | Prior moves: '
        history = ', '.join(self.history)[-max(96, 390-len(text)):]
        if self.reviewed:
            history = 'Reviewed click sent once. Observe only. Return done with visible evidence or blocked.'
        return text + context[:max(0, 499-len(text)-len(history))] + history

    def correct(self, reason, turn):
        if self.corrections >= 2 or self.attempts >= LIMIT:
            raise TargetError('I couldn’t confirm a stable target. I stopped.')
        self.corrections += 1
        self.history.append(reason)
        turn.stopped.wait(.35)

    def reserve(self, marker):
        if marker in self.seen or self.attempts >= LIMIT:
            raise TargetError('I couldn’t confirm progress. I stopped before another action.')
        self.seen.add(marker)


def resolve(point, desktop, identity, turn, module, api):
    """Snap inside a verified UIA hit only when its center hits the same node."""
    target = controls.navigation_hit(point, desktop, identity, turn, module, api)
    if not target:
        return point, None
    center = ui.visible(desktop, identity, target[0])
    other = controls.navigation_hit(center, desktop, identity, turn, module, api)
    if other and other[1] == target[1]:
        return center, target
    return point, target


def scene_changed(frame, fresh):
    """Reject a stale observation or scroll plan, ignoring small cursor/caret changes."""
    if frame.origin != fresh.origin or frame.image.size != fresh.image.size:
        return True
    from PIL import ImageChops
    def preview(view):
        return view.image.convert('RGB').resize((128, 80))
    delta = ImageChops.difference(preview(frame), preview(fresh))
    # Count localized changes in any channel, including equal-luminance colors.
    return any(sum(channel.histogram()[32:]) >= 80 for channel in delta.split())


def stale(frame, point, desktop, identity, turn):
    fresh = ui.snapshot(desktop, identity, turn)
    return (frame.origin != fresh.origin or frame.image.size != fresh.image.size or
            controls.fingerprint(frame, point) != controls.fingerprint(fresh, point))
