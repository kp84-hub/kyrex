"""Exercise the shipped WASM engine and visible voice controls in Chromium."""
import functools
import http.server
import io
import json
import os
from pathlib import Path
import runpy
import sys
import threading
import wave
from playwright.sync_api import sync_playwright
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'kyrex-voice-android'))


def main():
    cases = runpy.run_path(str(ROOT / 'kyrex-voice-android/validate_wake.py'))['fixtures']
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT / 'kyrex-chat/dist'))
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get('KYREX_TEST_BROWSER_EXECUTABLE'),
            args=['--no-sandbox', '--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream']
                 + json.loads(os.environ.get('KYREX_TEST_BROWSER_ARGS', '[]')))
        context = browser.new_context(permissions=['microphone'], service_workers='block')
        # Exercise the existing voice surface with the account rollout disabled,
        # matching the deployment default. Account onboarding has separate tests.
        context.route('**/auth/options', lambda route: route.fulfill(
            status=200, content_type='application/json', body=json.dumps({'enabled': False})))
        page = context.new_page()
        browser_errors = []
        page.on('pageerror', lambda error: browser_errors.append(str(error)))
        page.goto(f'http://127.0.0.1:{server.server_port}')
        page.evaluate('''async () => {
          window.wakeEvents = [];
          window.kwsWorker = new Worker('/voice-wake-worker.js');
          await new Promise((resolve, reject) => {
            const timer = setTimeout(() => reject(new Error('WASM did not initialize')), 60000);
            kwsWorker.onmessage = event => { wakeEvents.push(event.data); if (event.data.type === 'ready') { clearTimeout(timer); resolve(); } else if (event.data.type === 'error') reject(new Error(event.data.error)); };
          });
        }''')
        for phrase, speed, samples, expected in cases:
            actual = page.evaluate('''async samples => {
              kwsWorker.postMessage({ type: 'resume' }); let matched = false;
              for (let offset = 0; offset < samples.length; offset += 1600) {
                const pcm = Float32Array.from(samples.slice(offset, offset + 1600));
                await new Promise((resolve, reject) => {
                  const timer = setTimeout(() => reject(new Error('WASM decode did not return')), 10000);
                  kwsWorker.onmessage = event => {
                    if (event.data.type === 'wake') matched = true;
                    if (event.data.type === 'accepted') { clearTimeout(timer); resolve(); }
                    if (event.data.type === 'error') reject(new Error(event.data.error));
                  };
                  kwsWorker.postMessage({ type: 'samples', samples: pcm }, [pcm.buffer]);
                });
                if (matched) break;
              }
              return matched;
            }''', samples.tolist())
            label = f'{phrase!r} (length_scale={speed})'
            if expected is not None:
                assert actual is expected, (label, actual, expected)
            print(f'WASM synthetic case {label}: wake={actual}, expected={expected}', flush=True)
        page.evaluate('kwsWorker.terminate()')
        # UI boot does not request microphone access or start a voice session.
        requested = []
        companion_active = False
        cloud_speech = False
        spoken_reply = ('This is a longer spoken reply with several complete sentences. ' * 24).strip()
        speech_requests = []
        chat_requests = []
        claims = []
        interrupts = []
        def mock(route):
            requested.append(route.request.url)
            url = route.request.url
            if url.endswith('/api/chat/onboarding'):
                data = {'required': False, 'step': 'ready'}
            elif url.endswith('/api/voice/session'):
                data = {'conversation_id': 'voice-browser-test', 'settings': {'configured': True,
                        'engine': 'openai' if cloud_speech else 'device', 'voice': 'cedar', 'follow_up_seconds': 0},
                        'active_device': {'name': 'Android phone'} if companion_active else None}
            elif url.endswith('/api/voice/listen'):
                claims.append(route.request.post_data_json)
                data = {'lease': 'test-only-browser-lease'}
            elif url.endswith('/api/voice/transcribe'):
                data = {'text': 'Explain the result'}
            elif url.endswith('/api/voice/interrupt'):
                interrupts.append(route.request.post_data_json)
                data = {'cancelled': False, 'ready': True}
            elif url.endswith('/api/voice/chat'):
                chat_requests.append(route.request.post_data_json)
                route.fulfill(status=200, content_type='text/event-stream',
                              body='data: ' + json.dumps({'type': 'done', 'content': spoken_reply}) + '\n\n')
                return
            elif url.endswith('/api/voice/speech'):
                text = route.request.post_data_json['text']
                speech_requests.append(text)
                # Real 24-kHz PCM WAV: the whole reply exceeds the deployed
                # 4-MB guard; its individual pieces fit without raising limits.
                audio = io.BytesIO()
                with wave.open(audio, 'wb') as wav:
                    wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(24000)
                    wav.writeframes(b'\0\0' * int(len(text) * .075 * 24000))
                if len(audio.getvalue()) > 4 * 1024 * 1024:
                    route.fulfill(status=400, content_type='application/json',
                                  body=json.dumps({'detail': 'The speech response exceeded its limit.'}))
                else:
                    route.fulfill(status=200, content_type='audio/wav', body=audio.getvalue())
                return
            else:
                data = {'conversations': [], 'bots': [], 'providers': [], 'workspaces': [], 'messages': []}
            route.fulfill(status=200, content_type='application/json', body=json.dumps(data))
        page.route('**/api/**', mock)
        # Isolate browser media hardware for this transport/UI regression.
        # Native Window.fetch and the shipped controls stay unmodified.
        page.add_init_script('''
          window.voiceTestMedia = { opened: 0, stopped: 0, worklets: [], played: [], decoded: 0, audioStops: 0, holdPlayback: false };
          const NativeAudioContext = window.AudioContext;
          const node = () => ({ connect() {}, disconnect() {} });
          Object.defineProperty(navigator.mediaDevices, 'getUserMedia', { value: async () => {
            voiceTestMedia.opened++;
            const track = { addEventListener() {}, stop() { voiceTestMedia.stopped++; } };
            return { getAudioTracks: () => [track], getTracks: () => [track] };
          }});
          window.AudioContext = class {
            constructor() {
              this.decoder = new NativeAudioContext();
              this.sampleRate = 48000; this.destination = {};
              this.audioWorklet = { addModule: async url => { voiceTestMedia.worklets.push(url); } };
            }
            get currentTime() { return this.decoder.currentTime; }
            async resume() { await this.decoder.resume(); }
            async close() { await this.decoder.close(); }
            async decodeAudioData(data) {
              const result = await this.decoder.decodeAudioData(data);
              voiceTestMedia.decoded++;
              return result;
            }
            createBufferSource() {
              return { ...node(), start() {
                voiceTestMedia.played.push(this.buffer.duration);
                if (!voiceTestMedia.holdPlayback) queueMicrotask(() => this.onended?.());
              }, stop() { voiceTestMedia.audioStops++; this.onended?.(); } };
            }
            createMediaStreamSource() { return node(); }
            createGain() { return { ...node(), gain: { value: 0,
              setValueAtTime() {}, linearRampToValueAtTime() {}, exponentialRampToValueAtTime() {} } }; }
            createOscillator() {
              return { ...node(), frequency: { value: 0 }, start() {},
                stop() { queueMicrotask(() => this.onended?.()); } };
            }
          };
          window.AudioWorkletNode = class {
            constructor() { this.port = { onmessage: null }; voiceTestMedia.port = this.port; }
            connect() {}
            disconnect() {}
          };
        ''')
        page.reload()
        page.get_by_role('button', name='Voice controls', exact=True).wait_for(state='visible')
        assert not page.get_by_role('button', name='Talk to Kyrex', exact=True).count()
        page.get_by_role('button', name='Voice controls', exact=True).click()
        assert page.get_by_role('button', name='Choose voice mode', exact=True).is_visible()
        assert not page.get_by_role('button', name='Talk to Kyrex', exact=True).count()
        assert 'A little less typing' not in page.locator('.voice-panel').inner_text()
        assert 'Your conversation, out loud.' not in page.locator('.voice-panel').inner_text()
        # The voice surface is independent of header clipping and stays inside
        # a small phone viewport. Opening or minimizing never opens the mic.
        dialog = page.get_by_role('dialog', name='Voice options', exact=True)
        assert dialog.get_attribute('aria-modal') == 'true'
        for width, height in ((1280, 900), (390, 844), (320, 568)):
            page.set_viewport_size({'width': width, 'height': height})
            dialog.evaluate('el => Promise.all(el.getAnimations().filter(a => a.effect.getTiming().iterations !== Infinity).map(a => a.finished))')
            bounds = dialog.bounding_box()
            assert bounds and bounds['x'] >= 0 and bounds['y'] >= 0
            assert bounds['x'] + bounds['width'] <= width
            assert bounds['y'] + bounds['height'] <= height
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            primary = page.get_by_role('button', name='Choose voice mode', exact=True).bounding_box()
            assert primary['y'] + primary['height'] <= height
            screenshot_dir = os.environ.get('KYREX_VOICE_SCREENSHOTS')
            if screenshot_dir:
                Path(screenshot_dir).mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(Path(screenshot_dir) / f'voice-{width}.png'))
        page.set_viewport_size({'width': 390, 'height': 844})
        page.get_by_role('button', name='Minimize voice', exact=True).click()
        assert not dialog.count()
        page.get_by_role('button', name='Voice controls', exact=True).click()
        assert page.evaluate('voiceTestMedia.opened') == 0
        assert not any('/api/voice/' in url for url in requested), 'Opening voice options must not start a session'
        def choose_mode(name):
            page.get_by_role('button', name='Choose voice mode', exact=True).click()
            page.get_by_role('button', name=name, exact=True).click()

        touch = context.new_cdp_session(page)
        def swipe_mode(right=False, cancel=False):
            box = page.get_by_role('button', name='Choose voice mode', exact=True).bounding_box()
            x, y = box['x'] + box['width']/2, box['y'] + box['height']/2
            touch.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': x, 'y': y}]})
            page.get_by_role('group', name='Choose voice mode', exact=True).wait_for()
            touch.send('Input.dispatchTouchEvent', {'type': 'touchMove', 'touchPoints': [{'x': x + (65 if right else -65), 'y': y - 85}]})
            selected = page.locator('.voice-mode-options [data-selected]')
            assert selected.get_attribute('data-mode') == ('wake' if right else 'talk')
            if os.environ.get('KYREX_VOICE_SCREENSHOTS'):
                page.screenshot(path=str(Path(os.environ['KYREX_VOICE_SCREENSHOTS']) / 'voice-choosing-390.png'))
            if cancel:
                touch.send('Input.dispatchTouchEvent', {'type': 'touchCancel', 'touchPoints': []})
            else:
                touch.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})

        swipe_mode(cancel=True)
        assert page.evaluate('voiceTestMedia.opened') == 0
        assert not page.get_by_role('group', name='Choose voice mode', exact=True).count()
        # Escape dismisses the mode choices first and keeps the popup open.
        page.get_by_role('button', name='Choose voice mode', exact=True).click()
        page.keyboard.press('Escape')
        assert dialog.count() and not page.get_by_role('group', name='Choose voice mode', exact=True).count()
        # Real Window.fetch, mocked media APIs, no provider calls: actually
        # start/stop the shipped controls, rather than checking visibility alone.
        swipe_mode()
        try:
            page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Speak after the tone'", timeout=15000)
        except Exception:
            print({'voice_controls': page.locator('.voice-controls').inner_text(),
                   'requests': requested, 'browser_errors': browser_errors}, flush=True)
            raise
        assert any('/api/voice/session' in url for url in requested)
        assert any('/api/voice/listen' in url for url in requested)
        assert not page.locator('.voice-panel [role=alert]').count()
        page.keyboard.press('Escape')
        assert not page.get_by_role('dialog', name='Voice options', exact=True).count()
        assert page.evaluate('voiceTestMedia.stopped') == 0, 'Closing options must not stop an active microphone'
        page.get_by_role('button', name='Voice controls', exact=True).click()
        with page.expect_response(lambda response: response.url.endswith('/api/voice/stop')):
            page.get_by_role('button', name='Stop voice', exact=True).click()
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Voice off'", timeout=5000)
        assert any('/api/voice/stop' in url for url in requested)
        assert not any('/api/voice/chat' in url for url in requested)
        assert page.evaluate('voiceTestMedia.opened') == 1
        assert page.evaluate('voiceTestMedia.stopped') == 1
        assert page.evaluate('voiceTestMedia.worklets') == ['/voice-pcm-worklet.js']
        assert claims == [{'name': 'PC browser', 'takeover': False}]
        # Chat preserves a listening phone until an explicit switch; exercise
        # the real compiled wake worker before the browser claims its lease.
        companion_active = True
        requested.clear(); claims.clear(); page.reload()
        page.get_by_role('button', name='Voice controls', exact=True).click()
        swipe_mode(right=True)
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent.includes('Android phone')", timeout=15000)
        assert page.evaluate('voiceTestMedia.opened') == 0
        assert not any('/api/voice/listen' in url or '/api/voice/stop' in url for url in requested)
        page.get_by_role('button', name='Use this browser', exact=True).click()
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Listening for Kyrex'", timeout=65000)
        assert claims == [{'name': 'PC browser', 'takeover': True}]
        assert page.evaluate('voiceTestMedia.opened') == 1
        assert not page.locator('.voice-panel [role=alert]').count()
        if os.environ.get('KYREX_VOICE_SCREENSHOTS'):
            page.screenshot(path=str(Path(os.environ['KYREX_VOICE_SCREENSHOTS']) / 'voice-listening-390.png'))
        # The touch fallback captures on the current wake mic/lease. No second
        # session and no model call are needed, even if the wake word missed.
        choose_mode('Talk to Kyrex')
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Speak after the tone'")
        assert claims == [{'name': 'PC browser', 'takeover': True}]
        assert page.evaluate('voiceTestMedia.opened') == 1
        if os.environ.get('KYREX_VOICE_SCREENSHOTS'):
            page.screenshot(path=str(Path(os.environ['KYREX_VOICE_SCREENSHOTS']) / 'voice-recording-390.png'))
        page.evaluate('voiceTestMedia.port.onmessage({ data: new Float32Array(384006) })')
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Listening for Kyrex'")
        assert not any('/api/voice/transcribe' in url for url in requested)
        # Tab visibility no longer destroys an explicitly enabled wake session.
        # Simulate only the browser visibility signal; use the shipped listener,
        # real worker and native fetch. Returning renews the same lease.
        page.evaluate("""() => {
          Object.defineProperty(document, 'hidden', { configurable: true, value: true });
          document.dispatchEvent(new Event('visibilitychange'));
        }""")
        assert page.evaluate('voiceTestMedia.stopped') == 0
        with page.expect_response(lambda response: response.url.endswith('/api/voice/heartbeat')):
            page.evaluate("""() => {
              Object.defineProperty(document, 'hidden', { configurable: true, value: false });
              document.dispatchEvent(new Event('visibilitychange'));
            }""")
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Listening for Kyrex'")
        assert claims == [{'name': 'PC browser', 'takeover': True}]
        assert page.evaluate('voiceTestMedia.opened') == 1
        assert page.evaluate('voiceTestMedia.stopped') == 0
        with page.expect_response(lambda response: response.url.endswith('/api/voice/stop')):
            page.get_by_role('button', name='Stop voice', exact=True).click()
        assert page.evaluate('voiceTestMedia.stopped') == 1
        assert not any('/api/voice/chat' in url for url in requested)
        # Exercise the shipped VoiceClient, native fetch and Chromium's actual
        # WAV decoder. Only recording, synthesis and playback timing are faked.
        cloud_speech = True
        companion_active = False
        requested.clear(); claims.clear(); page.reload()
        page.get_by_role('button', name='Voice controls', exact=True).click()
        choose_mode('Talk to Kyrex')
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Speak after the tone'")
        page.evaluate('''() => {
          voiceTestMedia.port.onmessage({ data: new Float32Array(9600).fill(.1) });
          voiceTestMedia.port.onmessage({ data: new Float32Array(57606) });
        }''')
        page.wait_for_function("voiceTestMedia.played.length > 1 && document.querySelector('.voice-controls [role=status]')?.textContent === 'Voice off'", timeout=15000)
        assert len(chat_requests) == 1, chat_requests
        assert len(speech_requests) > 1
        assert ' '.join(speech_requests) == spoken_reply
        assert len(page.evaluate('voiceTestMedia.played')) == len(speech_requests)
        assert not page.locator('.voice-panel [role=alert]').count()
        # Interrupt a real decoded WAV through the shipped control. The next
        # tone must keep the microphone/lease and must not submit a new turn.
        chat_requests.clear(); speech_requests.clear(); claims.clear()
        page.reload()
        page.evaluate('voiceTestMedia.holdPlayback = true')
        page.get_by_role('button', name='Voice controls', exact=True).click()
        choose_mode('Talk to Kyrex')
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Speak after the tone'")
        page.evaluate('''() => {
          voiceTestMedia.port.onmessage({ data: new Float32Array(9600).fill(.1) });
          voiceTestMedia.port.onmessage({ data: new Float32Array(57606) });
        }''')
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Speaking the reply'")
        # The playing segment may prepare exactly one next segment. Holding
        # playback must not synthesize the remainder or submit another turn.
        page.wait_for_function("voiceTestMedia.played.length === 1 && voiceTestMedia.decoded === 2")
        assert len(speech_requests) == 2, speech_requests
        assert len(speech_requests[0]) <= 180
        # Full-size Voice uses an animated SVG during playback. Check the
        # rendered transform, not just the presence of an animation class.
        ribbon = page.locator('.voice-panel .kyrex-wave .wave-thread').first
        assert ribbon.is_visible()
        page.evaluate("""window.waveTransform = () => getComputedStyle(
            document.querySelector('.voice-panel .kyrex-wave .wave-thread')).transform;
            window.beforeSpeechFrame = waveTransform()""")
        page.wait_for_function("waveTransform() !== beforeSpeechFrame")
        def assert_wave_still():
            assert ribbon.is_visible()
            assert ribbon.evaluate("""async el => {
              await new Promise(requestAnimationFrame);
              const before = waveTransform();
              await new Promise(resolve => setTimeout(resolve, 120));
              return before === waveTransform() && !el.getAnimations().length;
            }""")
        if os.environ.get('KYREX_VOICE_SCREENSHOTS'):
            page.screenshot(path=str(Path(os.environ['KYREX_VOICE_SCREENSHOTS']) / 'voice-speaking-390.png'))
        page.emulate_media(reduced_motion='reduce')
        assert_wave_still()
        page.emulate_media(reduced_motion='no-preference')
        assert page.locator('.voice-status').inner_text() == 'Speaking'
        interrupt = page.get_by_role('button', name='Interrupt reply', exact=True)
        assert interrupt.evaluate("""el => {
            const box = el.getBoundingClientRect();
            return box.width === box.height && box.width >= 44 &&
              getComputedStyle(el).borderRadius === '50%' && box.right <= innerWidth;
        }""")
        interrupt.click()
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Speak after the tone'")
        assert len(chat_requests) == len(interrupts) == len(claims) == 1
        assert len(speech_requests) == 2, 'Interruption must not start a third speech segment'
        assert len(page.evaluate('voiceTestMedia.played')) == 1, 'Prefetched audio cannot play after interruption'
        assert interrupts[0]['request_id'] == chat_requests[0]['request_id']
        assert page.evaluate('voiceTestMedia.audioStops') == 1
        assert page.evaluate('voiceTestMedia.opened') == 1
        assert page.evaluate('voiceTestMedia.stopped') == 0
        assert not page.locator('.voice-panel [role=alert]').count()
        page.get_by_role('button', name='Stop voice', exact=True).click()
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Voice off'")
        assert_wave_still()
        # Compact Kbot uses the same voice surface without clipping controls
        # outside its 320x300 WebView. Reduced motion suppresses orb animation.
        page.set_viewport_size({'width': 320, 'height': 300})
        page.emulate_media(reduced_motion='reduce')
        page.goto(f'http://127.0.0.1:{server.server_port}/?surface=kbot')
        page.get_by_role('button', name='Talk to Kbot', exact=True).click()
        page.wait_for_function("document.querySelector('.voice-controls [role=status]')?.textContent === 'Speak after the tone'")
        dialog = page.get_by_role('dialog', name='Voice options', exact=True)
        bounds = dialog.bounding_box()
        assert bounds and bounds['x'] >= 0 and bounds['y'] >= 0
        assert bounds['x'] + bounds['width'] <= 320 and bounds['y'] + bounds['height'] <= 300
        stop = page.get_by_role('button', name='Stop voice', exact=True).bounding_box()
        assert stop['y'] + stop['height'] <= 300
        page.evaluate('''async () => {
          await new Promise(requestAnimationFrame);
          window.coreStill = document.querySelector('.voice-core-canvas').toDataURL();
          await new Promise(resolve => setTimeout(resolve, 120));
        }''')
        assert page.locator('.voice-core-canvas').evaluate('el => el.toDataURL()') == page.evaluate('coreStill')
        if os.environ.get('KYREX_VOICE_SCREENSHOTS'):
            page.screenshot(path=str(Path(os.environ['KYREX_VOICE_SCREENSHOTS']) / 'voice-kbot-320.png'))
        page.get_by_role('button', name='Stop voice', exact=True).click()
        assert browser_errors == [], browser_errors
        browser.close()
    server.shutdown()
    print('Shipped browser WASM and voice controls passed; real microphone/device tests remain required.')


if __name__ == '__main__': main()
