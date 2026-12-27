import io
import socket
import unittest
from unittest.mock import patch, Mock
import browser_operator as operator
import blood_reader as reader

URL = 'https://example.org/news'
OTHER = 'https://example.org/about'


def pair(url):
    return [{'action': 'navigate', 'url': url}, {'action': 'read'}]


class PublicReads(unittest.TestCase):
    def setUp(self):
        env = patch.dict(operator.os.environ, {'KYREX_BLOOD_PUBLIC_URLS': URL + ',' + OTHER})
        env.start()
        self.addCleanup(env.stop)
        self.driver = Mock(spec=operator.PlaywrightDriver)
        self.driver.managed = True
        self.driver.endpoint = ''
        self.driver.current_url.return_value = URL
        self.driver.title.return_value = 'Title'
        self.driver.links.return_value = []
        self.driver.text.return_value = 'Chromium result'
        self.proto = operator.FakeProto()

    def execute(self, actions):
        return operator.run_actions(actions, self.driver, root='.', allowlist=['example.org'],
                                    proto=self.proto, session_ref='test-ref')

    def test_parallel_order_dedup_and_permissions(self):
        with patch.object(reader, 'one', side_effect=lambda url: 'document ' + url) as read:
            result = self.execute(pair(URL) + pair(OTHER) + pair(URL))
        self.assertEqual(self.proto.operations, ['browser.navigate', 'browser.read'] * 3)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(result['browser_sources'], [URL, OTHER])
        self.assertEqual(result['browser_ref'], 'test-ref')
        self.assertEqual(result['mode'], 'browser_read')
        self.driver.open.assert_not_called()

    def test_deny_read_before_any_network(self):
        self.proto.allow = {'browser.navigate'}
        with patch.object(reader, 'batch') as read:
            self.assertEqual(self.execute(pair(URL))['status'], 'error')
            read.assert_not_called()
        self.driver.open.assert_not_called()

    def test_strict_scope(self):
        for url in ('https://localhost/', 'https://127.0.0.1/', 'https://user@example.org/',
                    'https://example.org/?token=private', 'https://facebook.com/news',
                    'https://app.glofox.com/', 'http://example.org/', 'https://example.org:444/'):
            self.assertFalse(reader.candidates(pair(url), url, lambda _: True))
        self.assertFalse(reader.candidates(pair(URL), URL, lambda _: False))
        self.assertFalse(reader.candidates(pair(URL), '', lambda _: True))
        self.assertFalse(reader.candidates(pair(URL) * 5, URL, lambda _: True))
        self.assertFalse(reader.candidates(pair(URL) + [{'action': 'click'}], URL, lambda _: True))

    def test_mixed_private_dns_denied_without_fallback(self):
        with patch.object(socket, 'getaddrinfo', return_value=[
                (2, 1, 6, '', ('8.8.8.8', 443)), (2, 1, 6, '', ('10.0.0.2', 443))]):
            self.assertEqual(self.execute(pair(URL))['status'], 'error')
        self.driver.open.assert_not_called()

    def test_public_chromium_rejects_posts_and_foreign_requests(self):
        driver = operator.PlaywrightDriver('.', managed=True)
        driver._public_url = URL
        for method, url, navigation in [('POST', URL, False), ('GET', 'https://example.net/', False),
                                        ('GET', OTHER, True), ('GET', 'http://example.org/news', False)]:
            route = Mock()
            route.request.method = method
            route.request.url = url
            route.request.is_navigation_request.return_value = navigation
            with patch.object(reader, 'resource') as fetch:
                driver._public_request(route)
                route.abort.assert_called_once()
                fetch.assert_not_called()

    def test_disabled_or_unlisted_reads_stay_on_original_driver(self):
        for configured in ('', OTHER):
            with patch.dict(operator.os.environ, {'KYREX_BLOOD_PUBLIC_URLS': configured}), patch.object(
                    reader, 'batch') as batch:
                result = self.execute(pair(URL))
                self.assertEqual(result['status'], 'no_changes')
                batch.assert_not_called()
                self.assertFalse(getattr(self.driver, 'public_research', False))

    def test_no_redirect_or_cookie_forwarding(self):
        with patch.object(reader.http.client, 'HTTPSConnection') as cls, patch.object(
                socket, 'getaddrinfo', return_value=[(2, 1, 6, '', ('8.8.8.8', 443))]):
            cls.return_value.getresponse.return_value.status = 302
            self.assertEqual(self.execute(pair(URL))['status'], 'error')
            request = cls.return_value.request
            self.assertEqual(request.call_args.args, ('GET', '/news'))
            self.assertEqual(set(request.call_args.kwargs['headers']), {'Accept', 'User-Agent'})
        self.driver.open.assert_not_called()

    def test_missing_renderer_or_thin_text_falls_back_without_profile(self):
        for outcome in ('short', TimeoutError(), 'enable javascript' * 40):
            with patch.object(reader, 'fetch', return_value=b'<p>Static</p>'), patch.object(
                    reader, 'render', side_effect=[outcome]), patch('sys.stderr', new_callable=io.StringIO) as log:
                result = self.execute(pair(URL))
                self.assertIn('Chromium result', result['final_response'])
                self.assertTrue(self.driver.public_research)
                self.assertNotIn('example.org', log.getvalue())
        self.assertEqual(self.driver.close.call_count, 3)

    def test_public_result_keeps_text_bounded(self):
        with patch.object(reader, 'fetch', return_value=b'page'), patch.object(
                reader, 'render', return_value='evidence ' * 3000):
            result = self.execute(pair(URL) + pair(OTHER))
        self.assertLessEqual(len(result['final_response']), operator.MAX_TEXT)
        self.assertIn(OTHER, result['final_response'])
        self.driver.open.assert_not_called()


if __name__ == '__main__':
    unittest.main()
