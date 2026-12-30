"""Session-local cues for hands-free control. Never use these as identity or consent."""
import re
import time

TRAIN = 'kbot learn my voice for this session'
NAMED = re.compile(r'^(?:(?:hey|okay|ok)[, ]+)?(?:kyrex|kbot)[, ]+', re.I)
PC = re.compile(r'\b(?:screen|desktop|computer|cursor|pointer|mouse|keyboard|tab|button|icon|'
                r'window|page|link|browser|website|app|file|folder|menu|video|email|chrome|'
                r'google|youtube|facebook|notepad|calculator|search box|taskbar|dialog)\b')
MEDIA = re.compile(r'\b(?:like and subscribe|subscribe to (?:my|our|the) channel|smash (?:that|the)|'
                   r'(?:link|links) (?:down )?(?:below|in the description)|thanks for watching|'
                   r'hit (?:that|the) (?:like|subscribe|notification bell)|sponsored by)\b')
OTHER = re.compile(r'(?:^(?:hey |okay )?(?:honey|babe|sweetie|mom|dad|alexa|siri)[, ]|'
                   r'[, ](?:honey|babe|sweetie|mom|dad)$|^[a-z]+, (?:can|could|would|will) you )')


def words(text):
    return ' '.join(re.findall(r"[\w']+", text.casefold()))


def features(frames):
    """Robust pitch and broad spectral envelope from periodic 40 ms frames at 16 kHz."""
    import numpy as np
    audio = np.frombuffer(b''.join(frames), dtype=np.int16).astype(float) / 32768
    if audio.size < 640:
        return None
    blocks = np.lib.stride_tricks.sliding_window_view(audio, 640)[::320]
    blocks = blocks[np.mean(blocks**2, axis=1) > .006**2][:400]
    if len(blocks) < 4:
        return None
    blocks = blocks - blocks.mean(axis=1, keepdims=True)
    power = abs(np.fft.rfft(blocks * np.hanning(640), 2048))**2
    corr = np.fft.irfft(power)[:, :230]
    corr /= np.maximum(corr[:, :1], 1e-10)
    peaks = (corr[:, 45:229] >= corr[:, 44:228]) & (corr[:, 45:229] > corr[:, 46:230])
    quality = np.where(peaks, corr[:, 45:229], 0)
    best = quality.max(axis=1)
    voiced = best > .38
    if voiced.sum() < 4:
        return None
    lag = 45 + (quality[voiced] >= best[voiced, None] * .87).argmax(axis=1)
    edges = [10, 48, 90, 140, 220, 340, 530, 800]
    bands = np.stack([power[voiced, a:b].sum(axis=1) for a,b in zip(edges, edges[1:])], axis=1)
    log = np.log(bands + 1e-8)
    return float(np.median(16000 / lag)), np.median(log - log.mean(axis=1, keepdims=True), axis=0), len(lag)


class Listening:
    def __init__(self):
        self.profile = None
        self.echo = ''
        self.until = 0
        self.epoch = None

    def matches(self, frames):
        if self.profile is None:
            return True
        sample = features(frames)
        if sample is None:
            return False
        pitch, bands, _ = self.profile
        ratio = sample[0] / pitch
        distance = abs(sample[1] - bands).mean()
        return .63 <= ratio <= 1.6 and distance < 3.5 and (distance < 2 or .76 <= ratio <= 1.32)

    def remember(self, reply, epoch):
        self.echo = words(reply)
        self.epoch = epoch
        self.until = time.monotonic() + 18

    def directed(self, session, text, epoch):
        from kbot_plan import request, local_plan
        raw = text.strip().casefold()
        phrase = request(text)
        now = time.monotonic()
        recent = self.epoch == epoch and now < self.until
        named = NAMED.match(raw)
        if not phrase or not text.isprintable() or MEDIA.search(raw):
            return False
        if recent and self.until - now > 13 and len(words(text).split()) >= 2 and (
                ' ' + words(text) + ' ' in ' ' + self.echo + ' '):
            return False
        if not named and OTHER.search(re.sub(r'^(?:hey|okay|ok), ', '', raw)):
            return False
        pending = getattr(session, 'pending_action', None)
        if pending and (now >= pending[0] or not recent):
            session.pending_action = pending = None
        if pending:
            if phrase in ('cancel', 'never mind', 'nevermind', 'forget it'):
                return True
            if re.match(r"^(?:thanks?|yeah|okay|uh|no|yes|i think|did you|are you)\b", raw):
                return False
            return pending[1] != 'to' or '@' in raw or ' at ' in raw
        from kbot_plan import pointer_adjustment
        if pointer_adjustment(text, getattr(session, 'last_target', None)):
            return bool(recent or named)
        if named:
            return session.accepts_command(text)
        if re.fullmatch(r'(?:no[, ]+)?(?:try |choose )?(?:the )?other one', phrase):
            memory = getattr(session, 'goal_memory', None)
            return bool(recent and memory and memory[0] is getattr(session, 'watch', None)
                        and memory[2] > now and not memory[0].closed.is_set())
        if phrase in ('go back', 'go forward', 'play it', 'keep going', 'open it', 'do it again',
                      'a little more', 'try again', 'pause', 'play') and not recent:
            return False
        if not session.accepts_command(text):
            return False
        if re.match(r'^(?:open|close|go to|take me to|check|find|look for|play|turn on|turn off) '
                    r'(?:(?:the|my|your|a) )?(?:door|fridge|oven|garage|lights?|keys|dinner|bed|'
                    r'bathroom|kitchen|store|school|dog|cat|shoes|milk|laundry|outside)\b', phrase) and not PC.search(phrase):
            return False
        steps = local_plan(text)
        kind = steps[0].kind if steps else ''
        if kind == 'app' and not PC.search(phrase):
            # An ordinary household noun can parse as a launch request.
            try:
                import kbot_apps
                import comtypes
                comtypes.CoInitialize()
                try:
                    kbot_apps.installed(steps[0].value)
                finally:
                    comtypes.CoUninitialize()
            except Exception:
                return False
        if kind == 'again':
            target = getattr(session, 'last_target', None)
            return bool(target and target.expires > now and self.epoch == epoch)
        if kind == 'look' and not PC.search(phrase):
            return recent or phrase in ('what am i looking at', 'what can you see', 'what do you see')
        if kind in ('goal', 'navigate') and not PC.search(phrase):
            return bool(re.match(r'^(?:search for|look up|navigate to|visually|find and click) ', phrase))
        if not steps and not PC.search(phrase):
            return recent or bool(re.match(r'^(?:help$|what can |email |send |compose |draft |'
                                           r'open |visit |browse |pull up |video mode|(?:start|stop|enable|disable|turn on|turn off) video mode)', phrase))
        return True
