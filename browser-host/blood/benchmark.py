"""Offline extraction comparisons. Uses an already-running isolated renderer."""
import json
import os
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import blood_reader

FIXTURES = {
    'article': '<article><h1>Research notes</h1>' + '<p>Sample public article.</p>' * 60 + '</article>',
    'table': '<table>' + ''.join(f'<tr><td>Item {i}</td><td>Available</td></tr>' for i in range(100)) + '</table>',
    'unicode': '<p>Weather in København — café</p>' * 100,
}
MARKERS = ('Research notes', 'Item 99', 'København')


def benchmark(engine, read):
    for (label, source), marker in zip(FIXTURES.items(), MARKERS):
        times = []
        for _ in range(5):
            start = time.perf_counter()
            result = read(source)
            times.append((time.perf_counter() - start) * 1000)
            if marker not in result:
                raise RuntimeError(f'{engine} failed the {label} content check')
        print(json.dumps(dict(engine=engine, fixture=label, samples=len(times),
                              median_ms=round(statistics.median(times), 2))))


if __name__ == '__main__':
    from playwright.sync_api import sync_playwright
    if '--chromium-only' not in sys.argv:
        blood_reader.SOCKET = os.environ.get('BENCH_SOCKET', blood_reader.SOCKET)
        benchmark('blood-cli', lambda source: blood_reader.render(source.encode()))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get('CHROMIUM'), headless=True)
        page = browser.new_page(java_script_enabled=False, offline=True)

        def read(source):
            page.set_content(source)
            return page.locator('body').inner_text()

        benchmark('chromium-warm', read)
        browser.close()

    # Exercise the operator itself with one real offline renderer, one
    # JavaScript fallback, and a transport fixture in place of public DNS.
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'kyrex-cloud'))
    import browser_operator as operator

    urls = ['https://example.org/article', 'https://example.org/script']
    actions = [{'action': 'navigate', 'url': urls[0]}, {'action': 'read'},
               {'action': 'navigate', 'url': urls[1]}, {'action': 'read'}]
    docs = {urls[0]: FIXTURES['article'].encode(),
            urls[1]: b'<body>draft<script>document.body.innerText="Rendered fallback"</script></body>'}

    def resource(url, kind):
        return docs[url], 'text/html'

    if '--chromium-only' not in sys.argv:
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'KYREX_BROWSER_EXECUTABLE': os.environ['CHROMIUM'],
            'KYREX_BLOOD_PUBLIC_URLS': ','.join(urls),
        }), patch.object(blood_reader, 'resource', side_effect=resource):
            driver = operator.PlaywrightDriver(Path(tmp), managed=True)
            result = operator.run_actions(actions, driver, root=tmp, allowlist=['example.org'],
                                          proto=operator.FakeProto())
            assert result['status'] == 'no_changes', result
            assert result['browser_sources'] == urls
            assert 'Research notes' in result['final_response']
            assert 'Rendered fallback' in result['final_response']
            assert driver._session_cookies is None and not list(Path(tmp).iterdir())
            print('Mixed public read passed with an empty profile directory')
