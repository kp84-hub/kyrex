"""Local interpretation of named destinations. Only reviewed, fixed search endpoints."""
import os
import re
from urllib.parse import quote_plus

from desktop_actions import Action, Unavailable, parse
import pointer_control as pointer

SEARCH = {'google': 'https://www.google.com/search?q=',
          'facebook': 'https://www.facebook.com/search/top/?q=',
          'youtube': 'https://www.youtube.com/results?search_query='}


def intent(phrase):
    destination = re.fullmatch(r'(?:navigate to|go to|take me to|bring me to|visit) (.{1,150})', phrase)
    search = re.fullmatch(r'(?:look up|search(?: (google|facebook|youtube))? for) (.{1,150})', phrase)
    if destination:
        label = destination[1]
        app = parse('open ' + label)
        if app and app.kind in ('open', 'site'):
            return app
        site = re.fullmatch(r'(.+?) on (facebook|youtube|google)', label)
        return Action('search', site[1], site[2]) if site else Action('navigate', label)
    if search:
        return Action('search', search[2], search[1] or 'google')


def execute(step, turn):
    import kbot_ui as ui
    if step.kind == 'navigate':
        # Never treat the contents of a web page as a new instruction.
        try:
            with ui.connection() as (desktop, module, api):
                identity = desktop.identity()
                if turn.expected_window and turn.expected_window != identity:
                    raise pointer.TargetError('The active window changed between steps.')
                root = api.ElementFromHandle(identity[0])
                label = pointer.normalize(step.value)
                if not label:
                    raise pointer.TargetError('What destination should I look for?')
                found = pointer.locate(root, api, label, '', turn.live, types=(50005, 50000, 50011, 50019))
                if not found:
                    raise pointer.TargetError('PC control stopped.')
                _, item = found
                ui.ensure(desktop, identity, turn)
                ui.visible(desktop, identity, item)
                return ui.click(item, ui.binding(item), root, desktop, identity, turn, module)
        except (pointer.Missing, Unavailable):
            pass
    site = step.app or 'google'
    prompt = 'I couldn’t find a visible link. ' if step.kind == 'navigate' else ''
    turn.confirm(prompt + f'Search {site.title()} for “{step.value}”? This sends those words to '
                 f'{site.title()} and opens results in your browser. Cancel if I misheard.',
                 'Search once')
    url = SEARCH[site] + quote_plus(step.value)
    if not turn.live():
        raise pointer.TargetError('PC control stopped.')
    os.startfile(url)
    ui.wait_site(site, turn, expected_search=url)
    return 'I opened the search results on ' + site.title() + '.', None, turn.expected_window
