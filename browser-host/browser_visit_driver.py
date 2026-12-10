"""Inspect one page inside the task-owned Chromium context."""
from urllib.parse import urlsplit

from browser_operator import domain_allowed
import browser_visit


def run(driver, proto, url, allowlist):
    def failed(code):
        return {'status': 'error', 'mode': browser_visit.ACTION, 'errors': [code]}

    def allowed(value):
        # Both the effective allowlist and the public-address guard apply.
        return domain_allowed(value, allowlist)[0] and domain_allowed(value, ['*'])[0]

    def document_allowed(value):
        try:
            return allowed(browser_visit.target(value))
        except ValueError:
            return False

    sent = False

    def guard(route):
        nonlocal sent
        request = route.request
        actual = urlsplit(request.url)
        requested = urlsplit(url)
        same_page = (actual.hostname == requested.hostname and (actual.port or 443) == (requested.port or 443)
                     and (actual.path or '/') == (requested.path or '/'))
        if (sent or request.method != 'GET' or not request.is_navigation_request()
                or not same_page or not document_allowed(request.url)):
            route.abort()
            return
        sent = True
        # Chromium does not route every hop of an HTTP redirect. Stop the
        # redirect here so no uninspected destination is requested.
        try:
            response = route.fetch(max_redirects=0, timeout=10000)
        except Exception:
            route.abort()
            return
        if 300 <= response.status < 400 or 'attachment' in response.headers.get('content-disposition', '').lower():
            route.abort()
        else:
            route.fulfill(response=response)

    if not document_allowed(url) or not proto.operation('browser.navigate', url, 'Open website page'):
        return failed('site_permissions')
    context = driver._context
    try:
        if context is None or context.service_workers:
            return failed('browser_launch_failed')
        context.route('**/*', guard)
        context.route_web_socket('**/*', lambda socket: socket.close())
        response = driver._page.goto(url, wait_until='domcontentloaded', timeout=15000)
        landed = driver.current_url()
        if response is None or response.status >= 400 or not document_allowed(landed):
            return failed('site_unreachable')
        if not proto.operation('browser.read', landed, 'Read page title and links'):
            return failed('site_permissions')
        raw = {'url': landed, 'title': proto.redact(driver.title()), 'links': [
            {'url': link['url'], 'label': proto.redact(link['label'])} for link in driver.links()
        ]}
        # A navigation that races page inspection cannot supply link evidence.
        if driver.current_url() != landed:
            return failed('site_unreachable')
        page = browser_visit.page_result(raw, document_allowed)
    except Exception:
        return failed('site_unreachable')
    return {'status': 'no_changes', 'mode': browser_visit.ACTION, 'page': page}
