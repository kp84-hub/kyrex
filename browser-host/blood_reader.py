"""Opt-in public static documents only. No cookies, proxy environment or redirects."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import time
from urllib.parse import urlsplit

SOCKET = '/run/kyrex-blood/read.sock'
MAX_HTML = 120000
MAX_RESULT = 65536


class Blocked(Exception):
    pass


def candidates(actions, configured, allowed):
    if not configured or len(actions) not in (2, 4, 6, 8):
        return []
    urls = []
    for nav, read in zip(actions[::2], actions[1::2]):
        url = nav.get('url')
        if (nav != {'action': 'navigate', 'url': url} or read != {'action': 'read'}
                or not isinstance(url, str) or url not in configured.split(',')
                or not re.fullmatch(r'https://[a-z0-9.-]+/[A-Za-z0-9._~/-]{0,1000}', url)
                or '..' in url or not allowed(url)):
            return []
        host = urlsplit(url).hostname
        if not host or not re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z]{2,63}', host):
            return []
        if any(host == d or host.endswith('.' + d) for d in (
                'facebook.com', 'glofox.com', 'google.com', 'localhost', 'internal', 'local')):
            return []
        urls.append(url)
    return urls


def public_address(host):
    # Resolve once, validate every result and connect to the checked numeric
    # IPv4 address. HTTPSConnection still uses the original hostname for TLS.
    addresses = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global
                            or ipaddress.ip_address(a[4][0]).is_multicast for a in addresses):
        raise Blocked()
    return addresses[0][4]


def resource(url, kind):
    types = {
        'document': ('text/html',),
        'script': ('application/javascript', 'text/javascript'),
        'stylesheet': ('text/css',),
    }
    if kind not in types:
        raise Blocked()
    parts = urlsplit(url)
    host = parts.hostname
    address = public_address(host)
    conn = http.client.HTTPSConnection(host, timeout=4, context=ssl.create_default_context())
    # Keep the default SSL context and SNI for the original server name.
    conn._create_connection = lambda *args, **kwargs: socket.create_connection(address, timeout=4)
    try:
        path = parts.path + ('?' + parts.query if parts.query else '')
        conn.request('GET', path, headers={'Accept': ', '.join(types[kind]), 'User-Agent': 'KyrexPublicReader/1'})
        response = conn.getresponse()
        if response.status != 200:
            raise Blocked()
        mime = response.headers.get_content_type()
        if (mime not in types[kind]
                or response.headers.get_content_charset('utf-8') not in ('utf-8', 'us-ascii')
                or response.getheader('Content-Encoding')):
            raise Blocked()
        start = time.monotonic()
        data = bytearray()
        while len(data) <= 1024 * 1024:
            chunk = response.read1(16384)
            if not chunk:
                return bytes(data), mime + '; charset=utf-8'
            if time.monotonic() - start > 5:
                break
            data.extend(chunk)
        raise Blocked()
    finally:
        conn.close()


def fetch(url):
    data, _ = resource(url, 'document')
    return data if len(data) <= MAX_HTML else None


def render(data):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(6)
        client.connect(SOCKET)
        client.sendall(data)
        client.shutdown(socket.SHUT_WR)
        with client.makefile('rb') as stream:
            raw = stream.read(MAX_RESULT + 1)
        return raw.decode('utf-8').strip() if len(raw) <= MAX_RESULT else ''


def one(url):
    start = time.monotonic()
    reason = 'transport'
    try:
        data = fetch(url)
        if not data or re.search(rb'<(?:form|iframe|noscript|script)\b|http-equiv\s*=', data, re.I):
            reason = 'dynamic_or_unsupported'
            return None
        reason = 'renderer'
        text = render(data)
        if len(text) < 160 or re.search(r'captcha|access denied|enable javascript|verify you are human', text, re.I):
            reason = 'insufficient'
            return None
        reason = 'ok'
        return text
    except (Blocked, ssl.SSLError):
        reason = 'blocked'
        raise Blocked() from None
    except (OSError, UnicodeError, http.client.HTTPException):
        return None
    finally:
        print(json.dumps({'engine': 'blood', 'outcome': reason,
                          'elapsed_ms': round((time.monotonic() - start) * 1000)}),
              file=sys.stderr, flush=True)


def batch(urls):
    # map preserves the requested order. A duplicate address is fetched once.
    distinct = list(dict.fromkeys(urls))
    with ThreadPoolExecutor(max_workers=min(4, len(distinct))) as pool:
        return dict(zip(distinct, pool.map(one, distinct)))
