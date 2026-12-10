"""Read one public HTTPS document and inspect it inside offline Chromium."""
import http.client
import ipaddress
import socket
import ssl
from threading import Timer
from urllib.parse import urlsplit

from browser_operator import domain_allowed
import browser_visit


MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
FETCH_TIMEOUT = 10
REQUEST_HEADERS = {'accept', 'accept-language', 'cookie', 'user-agent'}


class PrivateDestination(ValueError):
    pass


def public_address(host):
    # Resolve an absolute DNS name and fail on mixed public/private answers.
    answers = socket.getaddrinfo(host + '.', 443, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(record[4][0]) for record in answers]
    if not addresses or any(
            not address.is_global or address.is_multicast or address.is_reserved
            or (address.version == 6 and (address.ipv4_mapped or address.sixtofour or address.teredo))
            for address in addresses):
        raise PrivateDestination()
    return str(addresses[0])


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, address):
        self.tls_context = ssl.create_default_context()
        self.address = address
        super().__init__(host, timeout=FETCH_TIMEOUT, context=self.tls_context)

    def connect(self):
        # Keep the URL hostname for TLS and HTTP Host while connecting to the
        # exact IP that passed the check. The HTTP client cannot resolve again.
        raw_socket = socket.create_connection((self.address, 443), self.timeout)
        try:
            self.sock = self.tls_context.wrap_socket(raw_socket, server_hostname=self.host)
        except BaseException:
            raw_socket.close()
            raise


def _end_read(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def fetch_page(url, request_headers):
    target = urlsplit(url)
    conn = _PinnedHTTPSConnection(target.hostname, public_address(target.hostname))
    conn.connect()
    # Bound the whole HTTP exchange as well as individual socket reads.
    timer = Timer(FETCH_TIMEOUT, _end_read, (conn.sock,))
    timer.daemon = True
    timer.start()
    try:
        headers = {name: value for name, value in request_headers.items() if name.lower() in REQUEST_HEADERS}
        conn.request('GET', target.path or '/', headers=headers)
        with conn.getresponse() as response:
            content_type = response.getheader('Content-Type', '')
            if (not 200 <= response.status < 300
                    or response.getheader('Content-Encoding', 'identity').lower() != 'identity'
                    or 'attachment' in response.getheader('Content-Disposition', '').lower()
                    or content_type.split(';', 1)[0].strip().lower()
                    not in {'text/html', 'application/xhtml+xml', 'text/plain'}):
                return None
            body = response.read(MAX_DOCUMENT_BYTES + 1)
            if len(body) > MAX_DOCUMENT_BYTES:
                return None
            return {'status': response.status, 'content_type': content_type, 'body': body}
    finally:
        timer.cancel()
        conn.close()


def run(driver, proto, url, allowlist):
    def failed(code):
        return {'status': 'error', 'mode': browser_visit.ACTION, 'errors': [code]}

    def document_allowed(value):
        try:
            return domain_allowed(browser_visit.target(value), allowlist)[0]
        except ValueError:
            return False

    sent = False
    used_session = False
    failure = 'site_unreachable'

    def guard(route):
        nonlocal sent, used_session, failure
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
        try:
            headers = request.all_headers()
            used_session = bool(headers.get('cookie') or headers.get('authorization'))
            result = fetch_page(request.url, headers)
        except PrivateDestination:
            failure = 'private_destination'
            result = None
        except (OSError, http.client.HTTPException, ValueError):
            result = None
        if result is None:
            route.abort()
        else:
            route.fulfill(**result)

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
            return failed(failure)
        if not proto.operation('browser.read', landed, 'Read page title and links'):
            return failed('site_permissions')
        raw = {'url': landed, 'title': proto.redact(driver.title()), 'links': [
            {'url': link['url'], 'label': proto.redact(link['label'])} for link in driver.links()
        ]}
        if not used_session:
            # Prefer page content over the navigation and footer. Never pass
            # visible content from an authenticated request into model context.
            content = driver._page.locator('main, [role=main], article').first
            try:
                text = content.inner_text(timeout=1000) if content.count() and content.is_visible() else driver.text()
                raw['excerpt'] = proto.redact(text[:2 * browser_visit.MAX_EXCERPT])
            except Exception:
                pass  # Empty or non-text pages can still return observed links.
        # A navigation that races page inspection cannot supply link evidence.
        if driver.current_url() != landed:
            return failed('site_unreachable')
        page = browser_visit.page_result(raw, document_allowed)
    except Exception:
        return failed(failure)
    return {'status': 'no_changes', 'mode': browser_visit.ACTION, 'page': page}
