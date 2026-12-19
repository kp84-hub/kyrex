"""Direct voice actions. No planner or screen content can supply arguments."""
import os
from pathlib import Path
import re
import time
from urllib.parse import quote, urlencode, urlsplit
import uuid

from pointer_control import TargetError

LOCATIONS = {
    'desktop': 'B4BFCC3A-DB2C-424C-B029-7FE99A87C641',
    'documents': 'FDD39AD0-238F-46AF-ADB4-6C85480369C7',
    'downloads': '374DE290-123F-4565-9164-39C4925E467B',
}
HOST = r'(?:(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.)+[a-z]{2,63}'
INTRO = re.compile(r'^(?:(?:hey )?(?:kbot|kyrex)[, ]+)?(?:now[, ]+)?(?:(?:can|could|would|will) you |i (?:want|need) you to )?(?:please )?', re.I)
PLACE = r'(?:on|in|under) (?:my |the )?(desktop|documents|downloads)(?: folder)?'
FOLDER = re.compile(r'(?:make|create|add) (?:me )?(?:a |the )?(?:new )?folder(?: '+PLACE+r')?(?: (?:called|named|for) (.+?))?(?: '+PLACE+r')?', re.I)
MAIL = re.compile(r'(send|draft|compose|write|email)(?: (?:an? )?(?:e-?mail|message))?(?: (?:to )?(.+))?', re.I)
WEB = re.compile(r'(?:open(?: up)?|visit|go to|take me to|browse to|navigate to|head to|pull up) (.+)', re.I)


def known_folder(place):
    import ctypes as c
    guid = c.create_string_buffer(uuid.UUID(LOCATIONS[place]).bytes_le)
    result = c.c_wchar_p()
    if c.windll.shell32.SHGetKnownFolderPath(c.byref(guid), 0, None, c.byref(result)):
        raise TargetError('Windows couldn’t locate that folder.')
    try:
        return Path(result.value)
    finally:
        c.windll.ole32.CoTaskMemFree(c.cast(result, c.c_void_p))


def create_folder(session, place, name, turn):
    if (not name or len(name) > 120 or not name.isprintable() or name.endswith((' ', '.'))
            or re.search(r'[<>:"/\\|?*]', name)
            or re.fullmatch(r'(?i)(?:con|prn|aux|nul|com[0-9]|lpt[0-9])', name.split('.')[0].strip())):
        raise TargetError('Use a single folder name without paths or reserved Windows characters.')
    parent = known_folder(place)
    target = parent / name
    turn.check()
    if not parent.is_dir() or not turn.live():
        raise TargetError('That location is unavailable.')
    try:
        target.mkdir()
    except FileExistsError:
        return 'That name is already in use. I left it alone.'
    except OSError:
        return 'Windows couldn’t create the folder there.'
    if not target.is_dir():
        raise TargetError('I couldn’t verify the folder. Check before repeating.')
    session.created_folder = (target, target.stat().st_ino, time.monotonic()+60)
    return f'I created {name} in {place.title()}.'


def dots(value):
    return re.sub(r'\s+dot\s+', '.', value, flags=re.I)


def address(value):
    value = dots(re.sub(r'\s+at\s+', '@', value.strip().rstrip('.'), flags=re.I))
    if not re.fullmatch(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*@" + HOST, value, re.I | re.ASCII):
        raise TargetError('Please use one complete email address. I cancelled the message.')
    return value


def submit_outlook(to, subject, body, turn):
    import comtypes
    import comtypes.client
    comtypes.CoInitialize()
    try:
        try:
            app = comtypes.client.CreateObject('Outlook.Application', dynamic=True)
            accounts = app.Session.Accounts
            if accounts.Count != 1:
                return None
            sender = address(accounts.Item(1).SmtpAddress)
            mail = app.CreateItem(0)
            mail.BodyFormat = 1
            mail.Subject = subject
            mail.Body = body
            recipient = mail.Recipients.Add(to)
            if not recipient.Resolve() or mail.Recipients.Count != 1:
                return None
            def valid():
                return (mail.Recipients.Count == 1
                        and mail.Recipients.Item(1).Address.casefold() == to.casefold()
                        and mail.Recipients.Item(1).Type == 1
                        and not mail.CC and not mail.BCC and not mail.Attachments.Count
                        and mail.Subject == subject and mail.Body.rstrip('\r\n') == body
                        and accounts.Count == 1 and accounts.Item(1).SmtpAddress == sender)
            if not valid():
                return None
        except Exception:
            return None
        turn.confirm(f'Send once from {sender} to {to}?\nSubject: {subject}\n\n{body}', 'Send email')
        if not valid() or not turn.live():
            raise TargetError('The message or account changed. I stopped.')
        try:
            mail.Send()
        except Exception:
            return 'Outlook didn’t confirm submission. Check Sent and Outbox before repeating.'
        return 'I submitted the message to Outlook. Delivery isn’t confirmed.'
    finally:
        comtypes.CoUninitialize()


def message(data, turn):
    to, subject, body = (data[k] for k in ('to','subject','body'))
    if not (1 <= len(subject) <= 100 and 1 <= len(body) <= 500 and len(to) <= 180):
        raise TargetError('Use a shorter address, subject or message.')
    if data['send']:
        result = submit_outlook(to, subject, body, turn)
        if result is not None:
            return result
    reason = 'I couldn’t verify one Outlook account and recipient. ' if data['send'] else ''
    turn.confirm(reason + f'Open an unsent draft to {to}?\nSubject: {subject}\n\n{body}', 'Open draft')
    if not turn.live():
        raise TargetError('Cancelled.')
    os.startfile('mailto:' + quote(to, safe='@') + '?' + urlencode(
        {'subject':subject, 'body':body}, quote_via=quote))
    return 'I requested a draft in your default mail app. You’ll need to send it there.'


def website(raw, turn):
    value = re.sub(r'\s+slash\s+', '/', dots(raw), flags=re.I)
    if not re.fullmatch(r'(?:https://)?' + HOST + r'(?:/[a-z0-9._~%/?&=+#-]*)?', value, re.I | re.ASCII):
        raise TargetError('Please give a public HTTPS address without credentials or a port.')
    url = urlsplit(value if '://' in value else 'https://' + value)
    host = url.hostname
    if host.endswith(('.local','.internal','.localhost','.exe','.bat','.cmd','.msi','.ps1')) or len(value)>350:
        raise TargetError('Please give a public HTTPS website.')
    import kbot_ui
    turn.confirm('Open ' + url.geturl() + ' in your browser?', 'Open website')
    if not turn.live():
        raise TargetError('Cancelled.')
    os.startfile(url.geturl())
    kbot_ui.wait_site('', turn, domain=host, expected_search=url.geturl())
    return 'I verified the requested browser address.'


def handle(session, text, client, stopped, valid, update):
    from kbot_plan import Turn
    created = getattr(session, 'created_folder', None)
    session.created_folder = None
    pending = getattr(session, 'pending_action', None)
    session.pending_action = None
    phrase = INTRO.sub('', text.strip()).rstrip('.?!')
    if phrase.casefold() in ('stop vision', 'stop smart vision', 'stop watching', 'stop cloud vision'):
        return None
    folder = FOLDER.fullmatch(phrase)
    mail = MAIL.fullmatch(phrase) if re.match(r'(?:email\b|(?:send|compose|draft|write) (?:an? )?e-?mail\b)', phrase, re.I) else None
    web = WEB.fullmatch(phrase)
    raw = web[1] if web else ''
    explicit = bool(re.search(r'\s+(?:dot|slash)\s+|https://|[.][a-z]+/', raw, re.I)
                    or (web and re.fullmatch(HOST, raw, re.I) and not phrase.lower().startswith(
                        ('open ', 'visit ', 'go to ', 'navigate to ', 'take me to '))))
    reopen = created and phrase.casefold() in ('open it','open that folder','show me that folder')
    if not reopen and not pending and not (mail or folder or explicit):
        return None
    session.last_target = session.goal_memory = session.window_context = session.feed_context = None
    turn = Turn(client, stopped, valid, update)
    def ask(field, prompt):
        session.pending_action = (time.monotonic()+60, field, data)
        return prompt + ' Say cancel to stop.'
    try:
        if not text.isprintable() or not turn.live():
            return 'Cancelled.'
        turn.check()
        if reopen:
            target, inode, until = created
            if (time.monotonic() >= until or not target.is_dir() or target.is_symlink()
                    or getattr(target, 'is_junction', lambda: False)() or target.stat().st_ino != inode):
                return 'That folder changed or expired. I stopped.'
            if turn.live():
                os.startfile(str(target))
                return 'I asked Explorer to open the folder.'
            return 'Cancelled.'
        if pending:
            until, field, data = pending
            if time.monotonic() >= until or phrase.lower() in ('cancel','never mind','nevermind','forget it','stop'):
                return 'Cancelled.'
            data[field] = text.strip() if field == 'body' else text.strip().rstrip('.?!')
        elif folder:
            if folder[1] and folder[3]:
                return 'Please specify just one location.'
            data = {'place': (folder[1] or folder[3] or 'desktop').lower(), 'name': folder[2]}
        elif mail:
            data = {'send': mail[1].lower() in ('email','send')}
            if mail[2]:
                pieces = re.split(r'[, ]+(?:saying|that says|message|body)[:, ]+', mail[2], maxsplit=1, flags=re.I)
                if len(pieces) == 2:
                    data['body'] = pieces[1] + text.strip()[len(text.strip().rstrip('.?!')):]
                parts = re.split(r'[, ]+(?:with (?:the )?)?subject(?: line)?[:, ]+', pieces[0], maxsplit=1, flags=re.I)
                data['to'] = parts[0]
                if len(parts) == 2:
                    data['subject'] = parts[1]
        else:
            return website(raw, turn)
        if 'place' in data:
            if not data['name']:
                return ask('name', 'What should I call the folder in ' + data['place'].title() + '?')
            return create_folder(session, data['place'], data['name'], turn)
        if not data.get('to'):
            return ask('to', 'What’s the recipient’s email address?')
        data['to'] = address(data['to'])
        if not data.get('subject'):
            return ask('subject', 'What’s the subject?')
        if not data.get('body'):
            return ask('body', 'What should the email say?')
        return message(data, turn)
    except TargetError as error:
        return str(error)
    except Exception:
        return 'I couldn’t verify that action. Check the result before trying again.'
