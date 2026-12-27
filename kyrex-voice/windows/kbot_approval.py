"""One live review, one spoken response. Never feed a response into the planner."""
import re
from client import command_wav
from desktop_actions import Draft
from kbot_review import Prompt


def instruction(review):
    if isinstance(review, Draft):
        return 'Insert the displayed text at the cursor in Notepad?'
    if not isinstance(review, Prompt):
        return None
    if review.boxes:
        if review.button:
            return ('Say a target number to choose locally, or say “share once” to send '
                    'this window to Groq for help. Say cancel to stop.')
        return 'Say the target number from the preview, or cancel.'
    if review.button in ('Start smart vision', 'Set vision budget'):
        return review.text
    if review.button == 'Send email':
        return 'Send the exact displayed email once? Check sender, recipient, subject and message.'
    if review.button == 'Open draft':
        return 'Open the displayed message as a draft in your mail app? It will not be sent.'
    if review.button == 'Find visually':
        return 'Send the current window and the target name to Groq once to find it?'
    if review.button == 'Type once':
        return 'Append the displayed text to the focused field without pressing Enter?'
    if review.button in ('Press keys once', 'Use mouse once', 'Watch window', 'Guide this task',
                         'Open website', 'Launch app', 'Switch window', 'Research posts', 'Compare once', 'Read feed visually'):
        return review.text.splitlines()[0][:300]
    if review.button == 'Click once':
        parts = review.text.splitlines()
        name = parts[1] if len(parts) == 3 else ''
        if not name or len(name) > 60 or name == 'Unlabeled icon':
            return 'Click the highlighted control once? Check its effect in the preview.'
        return f'Click the highlighted control named {name} once?'
    if review.button == 'Share window once':
        return 'Send this window and your question to Groq once? Check the preview for private details.'
    if review.button == 'Run these steps':
        return 'Run the displayed plan? ' + ' '.join(review.text.splitlines()[2:])[:260]
    if review.button in ('Search once', 'Find group', 'Check posts'):
        return review.text[:270]
    return None


# Only fixed cues go to shared speech. Keep filenames, browser titles,
# search phrases, private fields and page-controlled labels out of TTS.
SHARED = {
    'Click once': 'Click the highlighted control once?',
    'Use mouse once': 'Perform the mouse action shown in the preview?',
    'Press keys once': 'Press the displayed keys in the focused control?',
    'Guide this task': 'Share successive views on the displayed site or app with Groq for this task? Check the preview.',
    'Open website': 'Open the website shown in the preview?',
    'Launch app': 'Launch the displayed application?',
    'Switch window': 'Switch to the displayed window?',
    'Research posts': 'Scroll and check the displayed Facebook posts?',
    'Check posts': 'Check the visible group posts?',
    'Find group': 'Search Facebook for the displayed group?',
    'Search once': 'Run the search shown in the preview?',
    'Run these steps': 'Run the displayed steps? Clicks still need approval.',
}


def decision(review, text):
    phrase = ' '.join(re.sub(r'[,!.?]+', ' ', text.casefold()).split())
    if isinstance(review, Prompt) and review.boxes:
        if review.button and phrase in ('share once', 'analyze once', 'analyse once'):
            return True, None
        words = 'zero one two three four five six seven eight nine ten eleven twelve'.split()
        words += 'thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split()
        for tens in ('twenty', 'thirty', 'forty'):
            words.extend([tens] + [tens + ' ' + unit for unit in words[1:10]])
        number = re.sub(r'^(?:number |choose |target )', '', phrase).replace('-', ' ')
        index = words.index(number) if number in words else int(number) if re.fullmatch('[0-9]{1,3}', number) else 0
        if 1 <= index <= len(review.boxes):
            return True, index
        return False, None
    return phrase in ('approve', 'yes approve', 'i approve', 'approve once'), None


class Pending:
    """Stop playback and capture when the local review closes, expires or loses its lease."""
    def __init__(self, review):
        self.review = review

    def wait(self, seconds):
        import time
        end = time.monotonic() + seconds
        while not self.is_set() and time.monotonic() < end:
            self.review.done.wait(min(.05, max(0, end-time.monotonic())))
        return self.is_set()

    def is_set(self):
        return self.review.done.is_set() or not self.review.active()


def ask(controller, review, connection, stop_command):
    pending = Pending(review)
    try:
        prompt = instruction(review)
        if not prompt:
            return
        while not pending.is_set() and not review.shown.wait(.05):
            pass
        if pending.is_set():
            return
        shared = getattr(controller, 'shared_voice', False) is True
        if shared:
            prompt = SHARED.get(getattr(review, 'button', None), prompt)
        if not getattr(review, 'boxes', None):
            prompt = 'Approve or deny?'
        # Do not capture speech until playback and its tail are over.
        if shared:
            audio = controller.client.speech(prompt)
            if pending.is_set():
                return
            controller.play(audio, pending, approval=True)
        else:
            controller.speak_device(prompt, pending, approval=True)
        if pending.is_set() or review.done.wait(.35) or pending.is_set():
            return
        frames = controller.record_pc_speech(pending, connection, approval=True)
        if not frames or pending.is_set():
            return
        controller.update('Recognizing your approval…')
        answer = controller.client.json('transcribe', data=command_wav(frames),
                                        headers={'Content-Type': 'audio/wav'})['text']
        if pending.is_set():
            return
        if stop_command(answer):
            review.stopped.set()
            controller.update('PC listening ended')
            return
        approved, choice = decision(review, answer)
        listening = getattr(controller, "listening", None)
        if approved and (not listening or listening.matches(frames)):
            controller.client.json('heartbeat')
            if not pending.is_set():
                review.finish(True, choice=choice)
    except Exception:
        # No retry or fallback to treating the answer as a new instruction.
        pass
    finally:
        review.finish()
