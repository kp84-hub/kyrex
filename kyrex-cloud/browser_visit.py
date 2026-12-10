"""Wire contract for a single user-requested browser page inspection."""
import json
import re
from urllib.parse import unquote, urlsplit

from browser_diagnostics import target as public_target

ACTION = 'browser_visit'
TIMEOUT = 60
REFERENCE = re.compile(r'bv-[a-f0-9]{24}')
MAX_LINKS = 12
MAX_EXCERPT = 4800


def target(value):
    value = public_target(value)
    parsed = urlsplit(value)
    path = unquote(parsed.path)
    if (not re.fullmatch(r'[a-zA-Z0-9.-]+\.[a-zA-Z][a-zA-Z0-9-]*', parsed.hostname or '')
            or any(char in value for char in '\\?#@')
            or any(ord(char) < 33 or char in '\\?#%' for char in path)):
        raise ValueError('Use a public HTTPS page URL without query parameters or action links.')
    # Check the decoded path too, so escaped action paths cannot become links.
    public_target(parsed._replace(path=path).geturl())
    return value


def url_from_wire(value):
    spec = json.loads(value)
    if (not isinstance(spec, dict) or set(spec) != {ACTION}
            or not isinstance(spec[ACTION], dict) or set(spec[ACTION]) != {'url'}):
        raise ValueError('A browser visit accepts one page URL.')
    return target(spec[ACTION]['url'])


def wire(url):
    return json.dumps({ACTION: {'url': target(url)}}, sort_keys=True)


def page_result(value, allowed):
    """Bound host-returned DOM evidence for display and link selection."""
    if not isinstance(value, dict):
        return None
    try:
        url = target(value.get('url'))
    except ValueError:
        return None
    if not allowed(url):
        return None
    title = value.get('title')
    links = value.get('links')
    page = {'url': url, 'title': title[:160] if isinstance(title, str) else '', 'links': []}
    excerpt = value.get('excerpt')
    if isinstance(excerpt, str) and excerpt.strip():
        page['excerpt'] = excerpt.strip()[:MAX_EXCERPT]
    seen = {url}
    for link in links[:500] if isinstance(links, list) else []:
        if not isinstance(link, dict):
            continue
        try:
            href = target(link.get('url'))
        except ValueError:
            continue
        if href in seen or not allowed(href):
            continue
        seen.add(href)
        label = link.get('label')
        page['links'].append({'url': href, 'label': label[:120] if isinstance(label, str) else ''})
        if len(page['links']) >= MAX_LINKS:
            break
    return page
