"""Visit the exact allowed document in Chromium and return bounded link evidence."""
import json
import os
from types import SimpleNamespace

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
    assert not host_allowlist.visit_allowlist(['*'], ['*'])
    with pytest.raises(browser_operator.SpecError):
        browser_operator.parse_spec(json.dumps({
            'browser_visit': {'url': URL}, 'actions': [{'action': 'click'}]}))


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


def inspect(chromium, response_status, body):
    context = chromium.new_context(service_workers='block', accept_downloads=False,
                                   java_script_enabled=False, offline=True)
    page = context.new_page()
    fetched = []

    class FixtureContext:
        service_workers = context.service_workers

        def route(self, pattern, callback):
            def handle(route):
                def fetch(*, max_redirects, timeout):
                    assert max_redirects == 0 and timeout > 0
                    fetched.append((route.request.method, route.request.url))
                    return SimpleNamespace(status=response_status, headers={'location': 'https://other.com/'})
                callback(SimpleNamespace(request=route.request, fetch=fetch, abort=route.abort,
                    fulfill=lambda **_: route.fulfill(status=response_status, content_type='text/html', body=body)))
            context.route(pattern, handle)

        def route_web_socket(self, pattern, callback):
            context.route_web_socket(pattern, callback)

    driver = browser_operator.PlaywrightDriver.__new__(browser_operator.PlaywrightDriver)
    driver._context = FixtureContext()
    driver._page = page
    try:
        result = browser_visit_driver.run(driver, browser_operator.FakeProto(), URL, ['example.com'])
        return result, fetched
    finally:
        context.close()


def test_only_exact_document_is_fetched_and_only_safe_links_are_returned(chromium):
    result, fetched = inspect(chromium, 200, '''
      <title>Example site</title><body>
      Secret text stays on the Browser Host.
      <img src="https://example.com/side-effect">
      <script>fetch('/update', {method: 'POST'})</script>
      <a href="/next">Next page</a><a href="/logout">Logout</a>
      <a href="/%64elete">Remove</a><a href="/reset?token=hidden">Reset</a>
      <a href="https://other.com/">Other site</a></body>
    ''')
    assert fetched == [('GET', URL)]
    assert result['status'] == 'no_changes'
    assert result['page'] == {'url': URL, 'title': 'Example site',
                              'links': [{'url': 'https://example.com/next', 'label': 'Next page'}]}
    assert 'Secret text' not in str(result)


def test_redirect_is_not_fetched(chromium):
    result, fetched = inspect(chromium, 302, '')
    assert fetched == [('GET', URL)]
    assert result['errors'] == ['site_unreachable']
