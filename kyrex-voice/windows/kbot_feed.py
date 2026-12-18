"""Read accessible posts locally. Visual fallback has a separate sharing review."""
import base64
import hashlib
import os
import time
import re
from urllib.parse import quote_plus, parse_qs

from desktop_actions import Action, wait_for
import kbot_ui as ui
import kbot_cloud
import pointer_control as pointer
from pointer_control import TargetError


def intent(phrase):
    if re.search(r"\b(?:don't|don’t|not|never|cancel|stop|instead|except)\b", phrase):
        return []
    research = re.fullmatch(
        r'(?:research|search for|look for|find|compare)(?: posts| listings| prices)?(?: about| for)? '
        r'([\w &\x27’-]{2,80}?) (?:on|in) (?:face ?book|(?:this|the current) (?:face ?book )?group)', phrase)
    if research:
        return [Action('research', research[1], 'group' if phrase.endswith('group') else 'facebook')]
    research = re.fullmatch(r'(?:research face ?book|search face ?book posts|search this group) for ([\w &\x27’-]{2,80})', phrase)
    if research:
        return [Action('research', research[1], 'group' if 'this group' in phrase else 'facebook')]
    group_research = re.fullmatch(r'(?:research|find|look for|search for)(?: posts)?(?: about)? ([\w &\x27’-]{2,80}?) in (?:my |the )?([\w &\x27’-]{2,80}?) (?:facebook )?group', phrase)
    if group_research:
        return [Action('group', group_research[2]), Action('research', group_research[1], 'group')]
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
    deeper = re.fullmatch(r'(?:research|find posts about|search (?:the )?posts for|compare prices for) ([\w &\x27’-]{2,80})', phrase)
    if steps and deeper:
        return steps + [Action('research', deeper[1], 'group')]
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
            and not url.username and url.port in (None, 443) and re.fullmatch(r'/groups/[\w.-]+/?', url.path)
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


def posts_scope(root, module, api, term, mode):
    if mode != 'facebook':
        return active_group(root, module, api)
    url = ui.browser_location(root, module, api)
    if (url and url.scheme == 'https' and url.hostname in ('www.facebook.com', 'facebook.com')
            and not url.username and url.port in (None, 443) and url.path.rstrip('/') == '/search/posts'
            and parse_qs(url.query).get('q') == [term]):
        return url.hostname, url.path.rstrip('/'), term
    raise TargetError('I couldn’t verify the Facebook post search. I stopped.')


def evidence(text, term):
    clean = ' '.join(text.split())
    offset = max(0, clean.casefold().find(term.split()[0]) - 36)
    snippet = clean[offset:offset+150]
    prices = re.findall(r'\$\s*\d[\d,]*(?:\.\d{1,2})?', clean)
    return (prices[0] + ' — ' if prices and prices[0] not in snippet else '') + snippet


def next_view(doc, module, api, desktop, identity, turn):
    try:
        ui.scroll(Action('scroll', 'down'), doc, module, api, desktop, identity, turn, None)
    except ui.NoScrollArea:
        import kbot_input
        frame = ui.snapshot(desktop, identity, turn)
        left, top, right, bottom = ui.rect(doc)
        point = ((left + right)//2, (top + bottom)//2)
        kbot_input.fingerprint(frame, point)
        kbot_input.wheel('down', point, frame, desktop, identity, turn)


def read_picture(term, turn, desktop, identity, current):
    current()
    raw, _ = ui.scene(ui.snapshot(desktop, identity, turn), [])
    current()
    if not getattr(turn, 'feed_images', 0) and not kbot_cloud.approved(turn, desktop, identity):
        turn.confirm('Windows isn’t exposing posts. Share up to six window views and the search topic '
                     'with Groq for this feed? Later views may contain private posts.', 'Read feed visually', raw)
        ui.refocus(desktop, identity, turn)
        current()
    turn.feed_images = getattr(turn, 'feed_images', 0) + 1
    result = turn.advice({'task':'look', 'text':f'Find posts about “{term}”. Return one short exact visible matching excerpt with any price, or just NONE. No contact details.',
                          'image':base64.b64encode(raw).decode('ascii')})
    current()
    answer = result.get('answer')
    if not isinstance(answer, str) or not answer.isprintable() or not 1 <= len(answer) <= 800:
        raise TargetError('I couldn’t verify the visual result.')
    return [] if answer.strip().upper().rstrip('.') == 'NONE' else [answer]


def scan(term, turn, more=False, mode='brief'):
    if mode == 'facebook' and not more:
        turn.confirm(f'Search Facebook posts for “{term}”? Facebook receives these words.', 'Search once')
        url = 'https://www.facebook.com/search/posts/?q=' + quote_plus(term)
        if not turn.live():
            raise TargetError('PC control stopped.')
        os.startfile(url)
        ui.wait_site('facebook', turn, expected_search=url)
    deep = mode != 'brief'
    limit = 15 if deep else 3
    with ui.connection() as (desktop, module, api):
        identity = desktop.identity()
        if turn.expected_window and turn.expected_window != identity:
            raise TargetError('The active window changed between steps.')
        if desktop.process(identity[1]) not in pointer.BROWSERS:
            raise TargetError('Bring the Facebook group to the front.')
        root = api.ElementFromHandle(identity[0])
        scope = identity, posts_scope(root, module, api, term, mode)
        if getattr(turn, 'group_key', scope) != scope:
            raise TargetError('The group changed. I stopped.')
        title = root.CurrentName
        if not kbot_cloud.approved(turn, desktop, identity):
            turn.confirm(f'Check up to {limit} views of “{title[:90]}” for “{term}”? '
                         'Kbot scrolls and reads visible posts locally. Matching excerpts can be spoken on this PC.',
                         'Research posts' if deep else 'Check posts')
            ui.refocus(desktop, identity, turn)
        def current():
            ui.ensure(desktop, identity, turn)
            if (identity, posts_scope(root, module, api, term, mode)) != scope or root.CurrentName != title:
                raise TargetError('The group changed. I stopped.')
            return document(root, api)
        seen = set(getattr(turn, 'seen', ())) if more else set()
        matches = []
        stale = 0
        deadline = time.monotonic() + 55
        total = hits = mentions = 0
        partial = False
        for page in range(limit):
            if time.monotonic() > deadline:
                partial = True
                break
            doc = current()
            if page or more:
                try:
                    next_view(doc, module, api, desktop, identity, turn)
                except TargetError:
                    if not total:
                        raise
                    partial = True
                    break
                turn.stopped.wait(.55)
                doc = current()
            before = total
            posts = list(visible_posts(doc, api, turn))
            if not page and deep and not posts:
                def loaded():
                    posts.extend(visible_posts(current(), api, turn))
                    return bool(posts)
                wait_for(loaded, turn.live, 4)
            if deep and not posts:
                if getattr(turn, 'feed_images', 0) >= 6:
                    break
                posts = read_picture(term, turn, desktop, identity, current)
            for text in posts:
                key = hashlib.sha256(' '.join(text.casefold().split()).encode()).digest()
                if key in seen:
                    continue
                seen.add(key)
                total += 1
                result = classify(text, term)
                hits += result == 'possible'
                mentions += bool(result)
                if result:
                    matches.append((result != 'possible', evidence(text, term)))
            stale = stale + 1 if before == total else 0
            if stale >= 2 and (posts or not getattr(turn, 'feed_images', 0)):
                break
            current()
            if not total and not more and not getattr(turn, 'feed_images', 0):
                raise TargetError('I couldn’t read visible posts here. Open the group’s discussion feed and try again.')
        turn.check()
        current()
        turn.group_key = scope
        turn.expected_window = identity
        turn.seen = seen
        turn.excerpts = [snippet for _, snippet in sorted(matches, key=lambda item: item[0])[:24]]
        if deep:
            summary = (f'From the feed, I checked {total} new visible post excerpts. '
                       f'{mentions} matched, including {hits} possible offers. ')
            if getattr(turn, 'feed_images', 0):
                summary += 'Some results are visual estimates. Verify them on screen. '
            return (summary + ('I couldn’t scroll further. ' if partial else '') +
                    ' '.join(turn.excerpts[:3]) + (' Say “read more matches” for more.' if mentions > 3 else '') +
                    ' This covers only the posts I could read.')
        return (f'I checked {total} visible post excerpts. {mentions} mentioned the item. '
                f'I found {hits} possible sale offers.' +
                (' I couldn’t scroll further.' if partial else '') +
                ' This only covers the visible feed.')
