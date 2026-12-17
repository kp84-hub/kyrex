"""Read-only, local checks of visible Facebook group posts. No post text leaves the worker."""
import os
import re
from urllib.parse import quote_plus

from desktop_actions import Action, wait_for
import kbot_ui as ui
import pointer_control as pointer
from pointer_control import TargetError


def intent(phrase):
    if re.search(r"\b(?:don't|don’t|not|never|cancel|stop|instead|except)\b", phrase):
        return []
    # Parse a compound request before the ordinary 'and' splitter. Group and
    # item names remain data, never instructions.
    if not re.search(r'\b(?:group|posts|selling)\b', phrase):
        return []
    group = re.fullmatch(
        r'(?:(?:open|go to|pull up) face ?book[, ]+(?:(?:and|then|and then) )?)?'
        r'(?:find|open|go to|pull up|look for|check) (?:(?:my|the) )?'
        r'(?:face ?book )?([\w &\x27’-]{1,90}?) (?:face ?book )?group(?: on face ?book)?'
        r'(?:,? (?:and then |and |then )?(.+))?', phrase)
    if group:
        name = group[1].strip()
        if not name:
            return []
        steps = [Action('group', name)]
        if not group[2]:
            return steps
        phrase = group[2]
    else:
        steps = []
    query = re.fullmatch(
        r'(?:(?:look through|read|scan|check|go through|look at) (?:the )?(?:latest |recent |new |visible )?'
        r'posts(?:,? (?:and |then )?(?:for |to )?))?'
        r'(?:(?:tell me|see|check|find out) (?:if|whether) )?'
        r'(?:(?:is )?(?:anyone|anybody|someone|people|who) (?:is |are )?selling |'
        r'(?:look|search|check) for |find )?([\w &\x27’-]{1,80})', phrase)
    if not query or not re.search(r'\bselling\b|\bposts for\b', phrase):
        return []
    term = query[1].strip()
    if re.search(r'\b(?:and|then|click|send|buy|message|post|selling|posts)\b', term) or not term:
        return []
    return steps + [Action('scan', term)]


def active_group(root, module, api):
    url = ui.browser_location(root, module, api)
    if (url and url.scheme == 'https' and url.hostname in ('www.facebook.com', 'facebook.com')
            and re.fullmatch(r'/groups/[\w.-]+/?', url.path)
            and url.path.strip('/').split('/')[-1] not in ('feed', 'discover', 'search', 'create', 'joins')):
        return url.hostname, url.path.rstrip('/')
    raise TargetError('Bring the Facebook group feed to the front first.')


def document(root, api):
    docs = [doc for doc in ui.elements(root, api.CreatePropertyCondition(30003, 50030), 40)
            if not doc.CurrentIsOffscreen and not doc.CurrentIsPassword]
    if len(docs) != 1:
        raise TargetError('I need one visible browser document to check the group.')
    return docs[0]


def open_group(name, turn):
    turn.confirm(f'Search Facebook Groups for “{name}”? You can review the matching link before opening it.',
                 'Find group')
    url = 'https://www.facebook.com/search/groups/?q=' + quote_plus(name)
    if not turn.live():
        raise TargetError('PC control stopped.')
    os.startfile(url)
    ui.wait_site('facebook', turn, expected_search=url)
    with ui.connection() as (desktop, module, api):
        identity = turn.expected_window
        def find():
            ui.ensure(desktop, identity, turn)
            root = api.ElementFromHandle(identity[0])
            try:
                doc = document(root, api)
                found = pointer.locate(doc, api, pointer.normalize(name), '', turn.live, types=(50005,))
                if found:
                    matches[:] = [root, found[1]]
                    return True
            except pointer.Missing:
                return False
        matches = []
        if not wait_for(find, turn.live, 5):
            raise TargetError('I opened group results but couldn’t find that group. Open it and ask me to check the posts.')
        root, link = matches
        ui.visible(desktop, identity, link)
        ui.click(link, ui.binding(link), root, desktop, identity, turn, module)
        def ready():
            ui.ensure(desktop, identity, turn)
            root = api.ElementFromHandle(identity[0])
            try:
                key = active_group(root, module, api)
                title = pointer.normalize(root.CurrentName)
                if ' ' + pointer.normalize(name) + ' ' in ' ' + title + ' ':
                    turn.group_key = identity, key
                    return True
            except TargetError:
                return False
        if not wait_for(ready, turn.live, 6):
            raise TargetError('I couldn’t verify the group name and address. Check the active tab.')
    return 'I opened the group.'


def visible_posts(doc, api, turn):
    # Restrict reads to static text in visible article elements. Never read edit
    # values, hidden fields or passwords, and never parse page text as commands.
    visible = api.CreatePropertyCondition(30022, False)
    articles = api.CreateAndCondition(visible, api.CreatePropertyCondition(30101, 'article'))
    texts = api.CreateAndCondition(visible, api.CreatePropertyCondition(30003, 50020))
    for post in ui.elements(doc, articles, 50):
        if post.CurrentIsOffscreen or post.CurrentIsPassword:
            continue
        chunks = []
        for text in ui.elements(post, texts, 250):
            if not turn.live():
                raise TargetError('PC control stopped.')
            if not text.CurrentIsOffscreen and not text.CurrentIsPassword:
                chunks.append((text.CurrentName or '')[:2000])
        if chunks:
            yield ' '.join(chunks)[:12000]


def classify(text, term):
    folded = ' '.join(text.casefold().split())
    # Let a spoken multiword name match its joined spelling and plural.
    needle = re.sub(r'\W+', '', term.casefold())
    if len(needle) > 3 and not needle.endswith(('ss', 'us')):
        needle = needle.removesuffix('s')
    if len(needle) < 2:
        return None
    expr = r'(?<!\w)' + r'[\s-]*'.join(map(re.escape, needle)) + r's?(?!\w)'
    if not re.search(expr, folded):
        return None
    if re.search(r"\b(?:sold|iso|wanted|looking for|in search of|wtb|anyone selling|not selling|sold out)\b", folded):
        return 'mention'
    if re.search(r'\b(?:for sale|selling|wts|asking|available|fs)\b|\$\s*\d', folded):
        return 'possible'
    return 'mention'


def scan(term, turn, more=False):
    with ui.connection() as (desktop, module, api):
        identity = desktop.identity()
        if turn.expected_window and turn.expected_window != identity:
            raise TargetError('The active window changed between steps.')
        if desktop.process(identity[1]) not in pointer.BROWSERS:
            raise TargetError('Bring the Facebook group to the front.')
        root = api.ElementFromHandle(identity[0])
        scope = identity, active_group(root, module, api)
        if getattr(turn, 'group_key', scope) != scope:
            raise TargetError('The group changed. I stopped.')
        title = root.CurrentName
        turn.confirm(f'Check up to three views of “{title[:110]}” for “{term}”? '
                     'Kbot reads visible post text on this PC and scrolls the group. '
                     'Only counts go to voice playback. The feed may not be sorted by date.',
                     'Check posts')
        ui.refocus(desktop, identity, turn)
        def current():
            ui.ensure(desktop, identity, turn)
            if (identity, active_group(root, module, api)) != scope or root.CurrentName != title:
                raise TargetError('The group changed. I stopped.')
            return document(root, api)
        seen = set()
        total = hits = mentions = 0
        partial = False
        for page in range(3):
            doc = current()
            if page or more:
                try:
                    ui.scroll(Action('scroll', 'down'), doc, module, api, desktop, identity, turn, None)
                except TargetError:
                    if not total:
                        raise
                    partial = True
                    break
                turn.stopped.wait(.55)
                doc = current()
            for text in visible_posts(doc, api, turn):
                key = ' '.join(text.casefold().split())
                if key in seen:
                    continue
                seen.add(key)
                total += 1
                result = classify(text, term)
                hits += result == 'possible'
                mentions += bool(result)
            current()
            if not total:
                raise TargetError('I couldn’t read visible posts here. Open the group’s discussion feed and try again.')
        turn.check()
        current()
        turn.group_key = scope
        turn.expected_window = identity
        return (f'I checked {total} visible post excerpts. {mentions} mentioned the item. '
                f'I found {hits} possible sale offers.' +
                (' I couldn’t scroll further.' if partial else '') +
                ' This only covers the visible feed.')
