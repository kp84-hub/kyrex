"""Visit the exact allowed document in Chromium and return bounded link evidence."""
import json
import os
import socket
from unittest.mock import MagicMock, Mock

import pytest

import browser_operator
import browser_visit
import browser_visit_driver
import host_allowlist

URL = 'https://example.com/start'


@pytest.mark.parametrize('url', [
    'http://example.com',
    'https://example.com/?',
    'https://example.com/%2564elete',
    'https://example.com/%64elete',
    'https://user@example.com/',
    'https://127.1/',
    'https://example.com:8443/',
])
def test_unsupported_visit_targets(url):
    with pytest.raises(ValueError):
        browser_visit.wire(url)


def test_visit_preflight_is_read_only_and_requires_both_allowlists():
    allow = host_allowlist.visit_allowlist(['example.com'], ['docs.example.com'])
    assert allow == ['docs.example.com']
    assert not host_allowlist.preflight(browser_visit.wire(URL), allow)[0]
    assert host_allowlist.preflight(browser_visit.wire('https://docs.example.com'), allow)[0]
    assert not host_allowlist.visit_allowlist([], ['docs.example.com'])
    assert host_allowlist.visit_allowlist(['*'], ['*']) == ['*']
    assert host_allowlist.visit_allowlist(['*'], ['example.com']) == ['example.com']
    assert host_allowlist.visit_allowlist(['example.com'], ['*']) == ['example.com']
    assert not host_allowlist.visit_allowlist([], ['*'])
    assert not host_allowlist.visit_allowlist(['*'], [])
    with pytest.raises(browser_operator.SpecError):
        browser_operator.parse_spec(json.dumps({
            'browser_visit': {'url': URL}, 'actions': [{'action': 'click'}]}))


def dns_answers(*addresses):
    return [(socket.AF_INET6 if ':' in value else socket.AF_INET,
             socket.SOCK_STREAM, 6, '', (value, 443)) for value in addresses]


@pytest.mark.parametrize('address', [
    '127.0.0.1', '169.254.169.254', '10.0.0.5', '100.64.0.1', '224.0.0.1',
    'fd00::1', 'fe80::1', '::ffff:127.0.0.1', 'ff02::1', '2002:a00:5::1',
])
def test_mixed_private_dns_is_blocked_before_connecting(monkeypatch, address):
    resolve = Mock(return_value=dns_answers('93.184.216.34', address))
    connect = Mock()
    monkeypatch.setattr(socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(socket, 'create_connection', connect)
    with pytest.raises(browser_visit_driver.PrivateDestination):
        browser_visit_driver.fetch_page(URL, {})
    resolve.assert_called_once_with('example.com.', 443, type=socket.SOCK_STREAM)
    connect.assert_not_called()


def test_tls_connects_to_the_checked_ip_and_verifies_the_site_hostname(monkeypatch):
    resolve = Mock(return_value=dns_answers('93.184.216.34'))
    connect = Mock()
    context = Mock()
    monkeypatch.setattr(socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(socket, 'create_connection', connect)
    monkeypatch.setattr(browser_visit_driver.ssl, 'create_default_context', lambda: context)
    address = browser_visit_driver.public_address('example.com')
    connection = browser_visit_driver._PinnedHTTPSConnection('example.com', address)
    connection.connect()
    resolve.assert_called_once()
    connect.assert_called_once_with(('93.184.216.34', 443), browser_visit_driver.FETCH_TIMEOUT)
    context.wrap_socket.assert_called_once_with(connect.return_value, server_hostname='example.com')


@pytest.mark.parametrize('status, disposition, body, accepted', [
    (200, '', b'<title>Example</title>', True),
    (302, '', b'', False),
    (200, 'attachment', b'download', False),
    (200, '', b'x' * 65, False),
])
def test_fetch_is_exact_bounded_and_does_not_follow_redirects(monkeypatch, status, disposition, body, accepted):
    conn = MagicMock()
    response = conn.getresponse.return_value.__enter__.return_value
    response.status = status
    response.getheader.side_effect = lambda name, default='': {
        'Content-Type': 'text/html',
        'Content-Disposition': disposition,
    }.get(name, default)
    response.read.return_value = body
    monkeypatch.setattr(browser_visit_driver, 'public_address', lambda host: '93.184.216.34')
    monkeypatch.setattr(browser_visit_driver, '_PinnedHTTPSConnection', Mock(return_value=conn))
    monkeypatch.setattr(browser_visit_driver, 'MAX_DOCUMENT_BYTES', 64)
    result = browser_visit_driver.fetch_page(URL, {'cookie': 'fixture=one', 'authorization': 'fixture'})
    conn.request.assert_called_once_with('GET', '/start', headers={'cookie': 'fixture=one'})
    conn.close.assert_called_once()
    assert (result is not None) == accepted


@pytest.fixture
def chromium():
    if os.environ.get('KYREX_TEST_BROWSER') != '1':
        pytest.skip('Set KYREX_TEST_BROWSER=1 for real Chromium.')
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True,
                                     executable_path=os.environ.get('KYREX_TEST_BROWSER_EXECUTABLE'))
        yield browser
        browser.close()


def inspect(chromium, monkeypatch, body, allowlist, *, signed_in=True):
    context = chromium.new_context(service_workers='block', accept_downloads=False,
                                   java_script_enabled=False, offline=True)
    if signed_in:
        context.add_cookies([
            {'name': 'fixture_session', 'value': 'read', 'url': 'https://example.com'},
            {'name': 'unrelated_session', 'value': 'ignored', 'url': 'https://other.com'},
        ])
    page = context.new_page()
    fetched = []

    def fetch(url, headers):
        assert headers.get('cookie') == ('fixture_session=read' if signed_in else None)
        fetched.append(url)
        return {'status': 200, 'content_type': 'text/html', 'body': body.encode()}

    monkeypatch.setattr(browser_visit_driver, 'fetch_page', fetch)
    driver = browser_operator.PlaywrightDriver.__new__(browser_operator.PlaywrightDriver)
    driver._context = context
    driver._page = page
    try:
        result = browser_visit_driver.run(driver, browser_operator.FakeProto(), URL, allowlist)
        return result, fetched
    finally:
        context.close()


def test_only_exact_document_is_fetched_and_only_safe_links_are_returned(chromium, monkeypatch):
    result, fetched = inspect(chromium, monkeypatch, '''
      <title>Example site</title><body>
      Secret text stays on the Browser Host.
      <img src="https://example.com/side-effect">
      <script>fetch('/update', {method: 'POST'})</script>
      <a href="/next">Next page</a><a href="/logout">Logout</a>
      <a href="/%64elete">Remove</a><a href="/reset?token=hidden">Reset</a>
      <a href="https://other.com/">Other site</a></body>
    ''', ['example.com'])
    assert fetched == [URL]
    assert result['status'] == 'no_changes'
    assert result['page'] == {'url': URL, 'title': 'Example site',
                              'links': [{'url': 'https://example.com/next', 'label': 'Next page'}]}
    assert 'Secret text' not in str(result)



def test_public_mode_discovers_links_to_other_public_sites(chromium, monkeypatch):
    result, fetched = inspect(chromium, monkeypatch, """
        <a href="https://other.com/">Next site</a>
        <a href="https://127.0.0.1/">Local</a>
        <iframe src="https://other.com/embedded"></iframe>
    """, ['*'])
    assert fetched == [URL]
    assert result['page']['links'] == [{'url': 'https://other.com/', 'label': 'Next site'}]


def test_credential_free_page_returns_main_text(chromium, monkeypatch):
    result, fetched = inspect(chromium, monkeypatch, '''
        <nav>Navigation</nav><main><h1>Fixture event</h1><p>It starts at noon.</p></main>
    ''', ['*'], signed_in=False)
    assert fetched == [URL]
    assert 'It starts at noon.' in result['page']['excerpt']
    assert 'Navigation' not in result['page']['excerpt']
