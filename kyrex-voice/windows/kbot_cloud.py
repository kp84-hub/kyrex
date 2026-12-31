"""Session-specific cloud vision choices. No model or provider credentials on the PC."""
import re

from desktop_actions import Action
from pointer_control import TargetError


def intent(phrase):
    start = re.fullmatch(r'(?:enable|start|turn on) (?:smart|cloud|continuous) vision(?: (?:using|with) (groq|open ?code))?', phrase)
    if start:
        mode = 'auto' if not start[1] else start[1].replace(' ', '')
        return Action('watch', mode)
    if re.fullmatch(r'(?:disable|stop|turn off) (?:(?:smart|cloud|continuous) )?vision', phrase):
        return Action('watch', 'stop')
    if phrase in ('vision cost', 'vision budget', 'check vision budget', 'how much have i spent on vision',
                  'how much did that cost', 'how much did that command cost', 'what is my vision budget'):
        return Action('budget', 'show')
    limit = re.fullmatch(r'set (?:my |the )?(?:monthly )?vision budget to \$?(\d{1,3}|zero|one|two|three|four|five|ten|twenty)(?:\.00)?(?: dollars?)?(?: (?:per|a) month)?', phrase)
    if limit:
        dollars = limit[1]
        if not dollars.isdigit():
            dollars = str(dict(zero=0,one=1,two=2,three=3,four=4,five=5,ten=10,twenty=20)[dollars])
        return Action('budget', dollars)


def status(turn, cents=None):
    turn.check()
    try:
        data = turn.client.json('kbot-budget', json={} if cents is None else {'cents':cents})
        if (not isinstance(data, dict) or type(data['opencode']) is not bool
                or any(type(data[k]) is not int or data[k] < 0 for k in ('budget_cents','used_nano','last_nano','last_calls'))):
            raise ValueError
    except Exception:
        raise TargetError('I couldn’t verify the vision budget. Check the Kyrex backend version.') from None
    turn.check()
    return data


def budget(turn, value):
    cents = None
    if value != 'show':
        cents = int(value)*100
        if cents > 5000:
            return 'Choose a monthly vision limit from zero to fifty dollars.'
        turn.confirm(f'Set the monthly Kbot vision budget to {value} dollars for this account? '
                     'Voice service charges are separate.', 'Set vision budget')
    info = status(turn, cents)
    return (f"Estimated vision use this month is ${info['used_nano']/1e9:.4f} "
            f"of ${info['budget_cents']/100:.2f}. "
            f"The last vision command used {info['last_calls']} calls, about "
            f"{info['last_nano']/1e7:.3f} cents. Voice costs are separate.")


def choice(turn, mode):
    info = status(turn)
    if info['used_nano'] >= info['budget_cents']*10_000_000:
        raise TargetError('The monthly vision budget is used up.')
    if mode == 'opencode' and not info['opencode']:
        raise TargetError('I need one paid OpenCode Console profile in Kyrex. No screen was shared.')
    if mode == 'auto' and not info['opencode']:
        return 'groq', 'OpenCode is unavailable. Use Groq only'
    return mode, {'auto':'Use OpenCode for ordinary requests and Groq for complex ones',
                  'opencode':'Use only OpenCode', 'groq':'Use only Groq'}[mode]


def route(mode, task, text):
    if mode != 'auto':
        return mode
    # Select before sharing. Never replay a failed image against another provider.
    detailed = re.search(r'\b(?:compare|transcribe|fine print|small text|analyze|analyse|explain|summarize|research)\b', text, re.I)
    return 'groq' if task == 'look' or (task == 'guide' and detailed) else 'opencode'


def approved(turn, desktop, identity):
    watch = getattr(turn, 'watch', None)
    if not watch or not watch.mode or watch.closed.is_set():
        return False
    if watch.identity != identity or desktop.identity() != identity or not watch.turn.live():
        watch.close()
        raise TargetError('The shared window changed. Start smart vision again.')
    turn.sharing = watch, desktop, identity
    return True


def session_access(turn, desktop, identity):
    if getattr(turn, 'session_control', False) is not True or not turn.direct or turn.watch:
        return False
    if not turn.live() or desktop.identity() != identity:
        raise TargetError('The active window or control session changed.')
    return True


def permitted(turn, desktop, identity):
    return approved(turn, desktop, identity) or session_access(turn, desktop, identity)


def navigation(turn, desktop, identity, item):
    """Only direct commands can use the active window grant."""
    if not getattr(turn, 'direct', False) or not permitted(turn, desktop, identity):
        return False
    import pointer_control as pointer
    if item.CurrentIsPassword or item.CurrentIsOffscreen or not item.CurrentIsEnabled:
        return False
    if pointer.search_field(item):
        return True
    name = pointer.accessible_label(item)
    if not name or re.search(r'\b(?:delete|remove|send|submit|post|share|pay|purchase|buy|order|checkout|'
                             r'confirm|subscribe|join|download|install|allow|accept|sign|logout|transfer|save|authorize|approve|cancel|unsubscribe|disconnect|publish|discard|reset|revoke|unlock|arm|disarm)\b', name):
        return False
    return item.CurrentControlType in (50005, 50019) or (
        item.CurrentControlType in (50000, 50011) and name in {
            'search', 'play', 'pause', 'next', 'previous', 'back', 'forward',
            'home', 'menu', 'settings', 'more options', 'show more', 'show less',
            'full screen', 'fullscreen', 'mute', 'unmute', 'library', 'videos', 'dot',
            'new tab', 'open new tab', 'previous page', 'next page', 'go back', 'go forward',
            'expand', 'collapse', 'show all', 'more', 'browse',
            'zoom in', 'zoom out', 'minimize', 'maximize', 'restore down', 'restore window',
            'show sidebar', 'hide sidebar', 'captions', 'subtitles', 'theater mode'})
