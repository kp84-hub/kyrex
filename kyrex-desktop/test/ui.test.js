import assert from 'node:assert/strict';
import { test } from 'node:test';
import { JSDOM } from 'jsdom';
import { render } from '../src/ui.js';

function fixture(mode) {
  const dom = new JSDOM('<div id="app"></div>');
  const root = dom.window.document.querySelector('#app'), calls = [], handlers = new Map();
  let options = { build: '12345678' + 'a'.repeat(32), account: 'Signed in', unread: 4, pinned: false, autostart: false, alerts: false, roaming: true };
  const media = new dom.window.EventTarget(); media.matches = false;
  dom.window.matchMedia = () => media;
  const dispose = render(root, { mode,
    invoke: async (name, data) => { calls.push([name, data]); return options; },
    listen: async (name, fn) => { handlers.set(name, fn); return () => handlers.delete(name); },
  });
  return { dom, root, calls, handlers, dispose, media, setOptions: value => { options = value; } };
}
const tick = () => new Promise(resolve => setTimeout(resolve, 0));

test('launcher opens once; dragging never opens Chat; keyboard activation works', async () => {
  const f = fixture('launcher'); await tick();
  const orb = f.root.querySelector('button');
  orb.click(); assert.equal(f.calls.at(-1)[0], 'toggle_chat');
  orb.dispatchEvent(new f.dom.window.MouseEvent('pointerdown', { button: 0, screenX: 20, screenY: 20 }));
  orb.dispatchEvent(new f.dom.window.MouseEvent('pointermove', { screenX: 40, screenY: 25 }));
  assert.equal(f.calls.at(-1)[0], 'drag_launcher');
  const before = f.calls.length; orb.click(); assert.equal(f.calls.length, before);
  orb.click(); assert.equal(f.calls.at(-1)[0], 'toggle_chat');
  orb.dispatchEvent(new f.dom.window.MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
  assert.equal(f.calls.at(-1)[0], 'show_settings'); f.dispose();
});

test('badge is bounded, accessible, and removed on sign-out without remote HTML', async () => {
  const f = fixture('launcher'); await tick();
  assert.match(f.root.querySelector('button').getAttribute('aria-label'), /4 unread/);
  f.handlers.get('companion-unread')({ payload: 150 });
  assert.equal(f.root.querySelector('.badge').textContent, '99+');
  f.handlers.get('companion-unread')({ payload: '<img onerror=alert(1)>' });
  assert.equal(f.root.querySelector('.badge').hidden, true);
  assert.equal(f.root.querySelectorAll('img').length, 1);
  f.dispose(); assert.equal(f.handlers.size, 0);
});

test('settings leave startup and toasts off until explicit user choice', async () => {
  const f = fixture('settings'); await tick();
  assert.equal(f.root.querySelector('#autostart').checked, false);
  assert.equal(f.root.querySelector('#alerts').checked, false);
  assert.deepEqual(f.calls.map(([name]) => name), ['companion_status']);
  const input = f.root.querySelector('#autostart'); input.checked = true;
  input.dispatchEvent(new f.dom.window.Event('change')); await tick();
  assert.deepEqual(f.calls.at(-1), ['set_option', { name: 'autostart', enabled: true }]);
  f.root.querySelector('#signin').click(); await tick();
  assert.equal(f.calls.at(-1)[0], 'start_login');
  assert.match(f.root.querySelector('[role=status]').textContent, /browser/);
  f.dispose();
});


test('Kbot accepts only fixed animation phases and retains one accessible launcher', async () => {
  const f = fixture('launcher'); await tick();
  const orb = f.root.querySelector('button');
  assert.match(orb.getAttribute('aria-label'), /Kbot/);
  for (const phase of ['listening', 'thinking', 'replying', 'speaking', 'idle']) {
    f.handlers.get('companion-phase')({ payload: phase });
    assert.equal(orb.dataset.phase, phase);
  }
  f.handlers.get('companion-phase')({ payload: '<img onerror=alert(1)>' });
  assert.equal(orb.dataset.phase, 'idle');
  assert.equal(f.root.querySelectorAll('button').length, 1);
  assert.equal(f.root.querySelectorAll('.mascot-jet').length, 4);
  assert.equal(f.root.querySelector('.mascot-mouth').closest('[aria-hidden]').getAttribute('aria-hidden'), 'true');
  f.dispose();
});

test('holding Kbot opens the inbox once; release never toggles it closed', async t => {
  const f = fixture('launcher'); await tick();
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const orb = f.root.querySelector('button');
  orb.dispatchEvent(new f.dom.window.MouseEvent('pointerdown', { button: 0, screenX: 20, screenY: 20 }));
  t.mock.timers.tick(599);
  assert.deepEqual(f.calls.map(([name]) => name), ['companion_status', 'launcher_activity']);
  t.mock.timers.tick(1);
  assert.deepEqual(f.calls.at(-1), ['open_chat', { view: 'notifications' }]);
  const count = f.calls.length;
  t.mock.timers.tick(1000);
  orb.dispatchEvent(new f.dom.window.MouseEvent('pointerup'));
  orb.click();
  assert.equal(f.calls.length, count);
  orb.dispatchEvent(new f.dom.window.MouseEvent('pointerdown', { button: 0 }));
  orb.dispatchEvent(new f.dom.window.MouseEvent('pointerup'));
  orb.click();
  assert.equal(f.calls.at(-1)[0], 'toggle_chat', 'A fresh short click still chats');
  orb.dispatchEvent(new f.dom.window.KeyboardEvent('keydown', { key: 'n' }));
  assert.deepEqual(f.calls.at(-1), ['open_chat', { view: 'notifications' }]);
  f.dispose();
});

test('hover, focus and reduced motion pause flight; fixed poses and cleanup stay local', async () => {
  const f = fixture('launcher'); await tick();
  const orb = f.root.querySelector('button');
  const snapshot = (hovered, focused, reducedMotion) => ['launcher_activity', { hovered, focused, reducedMotion }];
  assert.deepEqual(f.calls.at(-1), snapshot(false, false, false));
  f.handlers.get('companion-motion')({ payload: 'sleeping' });
  assert.equal(orb.dataset.motion, 'sleeping');
  orb.dispatchEvent(new f.dom.window.Event('pointerenter'));
  assert.deepEqual(f.calls.at(-1), snapshot(true, false, false));
  f.handlers.get('companion-motion')({ payload: 'waking' });
  assert.equal(orb.dataset.motion, 'waking');
  orb.focus();
  assert.deepEqual(f.calls.at(-1), snapshot(true, true, false));
  orb.dispatchEvent(new f.dom.window.Event('pointerleave'));
  assert.deepEqual(f.calls.at(-1), snapshot(false, true, false));
  f.dom.window.dispatchEvent(new f.dom.window.Event('blur'));
  assert.deepEqual(f.calls.at(-1), snapshot(false, false, false));
  f.media.matches = true; f.media.dispatchEvent(new f.dom.window.Event('change'));
  assert.deepEqual(f.calls.at(-1), snapshot(false, false, true));
  for (const mood of ['idle', 'flying-left', 'flying-right', 'boost', 'bonk']) {
    f.handlers.get('companion-motion')({ payload: mood }); assert.equal(orb.dataset.motion, mood);
  }
  f.handlers.get('companion-motion')({ payload: 'javascript:alert(1)' });
  assert.equal(orb.dataset.motion, 'bonk');
  const count = f.calls.length;
  f.dispose();
  orb.dispatchEvent(new f.dom.window.Event('pointerenter'));
  f.media.dispatchEvent(new f.dom.window.Event('change'));
  assert.equal(f.calls.length, count);
  assert.equal(f.handlers.size, 0);
});

test('Fly around is visible and can be switched off without a new header control', async () => {
  const f = fixture('settings'); await tick();
  const input = f.root.querySelector('#roaming');
  assert.equal(input.checked, true);
  input.checked = false;
  input.dispatchEvent(new f.dom.window.Event('change')); await tick();
  assert.deepEqual(f.calls.at(-1), ['set_option', { name: 'roaming', enabled: false }]);
  f.dispose();
});

test('dragging, cancelling, leaving, losing focus and disposal cancel the hold', async t => {
  const fixtures = Array.from({ length: 5 }, () => fixture('launcher')); await tick();
  t.mock.timers.enable({ apis: ['setTimeout'] });
  fixtures.forEach((f, i) => {
    const orb = f.root.querySelector('button');
    orb.dispatchEvent(new f.dom.window.MouseEvent('pointerdown', { button: 0, screenX: 20, screenY: 20 }));
    if (i === 0) orb.dispatchEvent(new f.dom.window.MouseEvent('pointermove', { screenX: 40, screenY: 20 }));
    if (i === 1) orb.dispatchEvent(new f.dom.window.MouseEvent('pointercancel'));
    if (i === 2) orb.dispatchEvent(new f.dom.window.MouseEvent('pointerleave'));
    if (i === 3) f.dom.window.dispatchEvent(new f.dom.window.Event('blur'));
    if (i === 4) f.dispose();
    t.mock.timers.tick(1000);
    assert.ok(!f.calls.some(([name]) => name === 'open_chat'));
    if (i === 0) { orb.click(); assert.equal(f.calls.at(-1)[0], 'drag_launcher'); }
    f.dispose();
  });
});

test('background voice is opt-in and shows only known native activity', async () => {
  const settings = fixture('settings'), mascot = fixture('launcher');
  await tick();
  assert.equal(settings.calls.some(([name]) => name === 'background_voice'), false);
  for (const [id, enabled] of [['desktop', true], ['silence', false]]) {
    const control = settings.root.querySelector('#desktop-actions');
    if (enabled) { assert.equal(control.checked, false); control.click(); }
    settings.root.querySelector('#' + id).click();
    assert.deepEqual(settings.calls.at(-1), ['background_voice', { enabled, desktop: enabled, control: enabled }]);
  }
  for (const payload of ['listening', 'review', 'looking', 'speaking', 'off', 'unexpected']) {
    for (const f of [settings, mascot]) f.handlers.get('native-voice')({ payload });
  }
  assert.equal(mascot.root.querySelector('.orb').dataset.voice, 'off');
  assert.equal(settings.root.querySelector('#voice-state').textContent, 'Background voice off');
  settings.dispose(); mascot.dispose();
});

test('worker failures identify the step and allow another start', async () => {
  const f = fixture('settings'); await tick();
  const state = f.root.querySelector('#voice-state');
  const event = payload => f.handlers.get('native-voice')({ payload });
  event('connecting');
  for (const code of ['connecting', 'pipe_ready', 'audio_start', 'settings_start', 'lease_start', 'wake_start', 'mic_start']) {
    event(code);
    assert.equal(f.root.querySelector('#desktop-actions').disabled, true);
    event(code + '_timeout_error');
    assert.match(state.textContent, /timed out while/);
    assert.equal(f.root.querySelector('#desktop-actions').disabled, false);
  }
  event('lease_error');
  assert.match(state.textContent, /could not start listening/);
  assert.doesNotMatch(state.textContent, /other devices/);
  event('turn_busy_error');
  assert.match(state.textContent, /previous voice request/);
  assert.doesNotMatch(state.textContent, /microphone/);
  assert.equal(f.root.querySelector('#desktop-actions').disabled, false);
  event('mic_error');
  assert.match(state.textContent, /microphone/);
  event('private_error');
  assert.match(state.textContent, /microphone/);
  f.dispose();
});

test('Kbot Control is explicit and chat cannot inherit PC control', async () => {
  const f = fixture('settings'), bot = fixture('launcher'); await tick();
  const click = id => f.root.querySelector('#' + id).click();
  assert.equal(f.root.querySelector('#desktop').textContent, 'Kbot Control');
  click('desktop');
  assert.deepEqual(f.calls.at(-1)[1], { enabled: true, desktop: true, control: false });
  click('desktop-actions');
  click('wake');
  assert.deepEqual(f.calls.at(-1)[1], { enabled: true, desktop: false, control: false });
  for (const view of [f, bot]) {
    view.handlers.get('native-mode')({ payload: 'control' });
    view.handlers.get('native-voice')({ payload: 'listening' });
  }
  assert.match(f.root.querySelector('#voice-mode').textContent, /PC control on/);
  assert.equal(bot.root.querySelector('.orb').dataset.mode, 'control');
  assert.equal(f.root.querySelector('#wake').disabled, true);
  assert.equal(f.root.querySelector('#desktop').disabled, false);
  click('desktop');
  assert.deepEqual(f.calls.at(-1)[1], { enabled: true, desktop: true, control: true });
  for (const view of [f, bot]) view.handlers.get('native-voice')({ payload: 'off' });
  assert.equal(f.root.querySelector('#desktop-actions').checked, false);
  assert.equal(bot.root.querySelector('.orb').dataset.mode, undefined);
  f.dispose(); bot.dispose();
});

test('tray opens Kbot Control without starting voice or granting access', async () => {
  const f = fixture('settings'); await tick();
  f.handlers.get('show-kbot-control')({ payload: null });
  assert.equal(f.dom.window.document.activeElement.id, 'desktop');
  assert.equal(f.root.querySelector('#desktop-actions').checked, false);
  assert.equal(f.calls.some(([name]) => name === 'background_voice'), false);
  f.dispose();
});

test('floating shortcut requires a local choice and returns to Chat with voice stopped', async () => {
  const f = fixture('speech'); await tick();
  const emit = (name, payload) => f.handlers.get(name)({ payload });
  emit('choose-control');
  assert.deepEqual(f.calls, [['speech_visible', { visible: true }]]);
  f.root.querySelector('#grant').click();
  assert.deepEqual(f.calls.at(-1), ['background_voice', { enabled: true, desktop: true, control: true }]);
  emit('native-mode', 'control');
  emit('native-voice', 'listening');
  emit('launcher-hover', true);
  assert.equal(f.root.querySelector('#mute').hidden, false);
  emit('spoken-reply', '<img> Hello');
  emit('native-voice', 'speaking');
  assert.equal(f.root.querySelector('[role=status]').textContent, '<img>');
  assert.equal(f.root.querySelector('img'), null);
  await new Promise(resolve => setTimeout(resolve, 300));
  assert.match(f.root.textContent, /Hello/);
  f.root.querySelector('#return').click();
  emit('native-voice', 'off'); await tick();
  assert.doesNotMatch(f.root.textContent, /Hello/);
  assert.deepEqual(f.calls.filter(([name]) => name !== 'speech_visible').slice(-2),
    [['background_voice', { enabled: false, desktop: false, control: false }], ['open_chat', undefined]]);
  f.dispose();
});

test('floating captions ignore Chat only, stop and stale replies', async () => {
  const f = fixture('speech'); await tick();
  const emit = (name, payload) => f.handlers.get(name)({ payload });
  emit('native-mode', 'chat');
  emit('spoken-reply', 'private');
  assert.doesNotMatch(f.root.textContent, /private/);
  emit('native-voice', 'off');
  emit('choose-control');
  f.root.querySelector('#review').click();
  assert.deepEqual(f.calls.at(-1)[1], { enabled: true, desktop: true, control: false });
  emit('native-mode', 'review');
  emit('launcher-hover', true);
  f.root.querySelector('#mute').click();
  emit('native-voice', 'off');
  emit('spoken-reply', 'stale');
  assert.match(f.root.textContent, /Mic off/);
  assert.doesNotMatch(f.root.textContent, /stale/);
  f.dispose();
});

test('settings identify the installed companion commit', async () => {
  const f = fixture('settings');
  await tick();
  assert.equal(f.root.querySelector('#build').textContent, 'Desktop build · 12345678');
  f.dispose();
});

test('text planning belongs only to the explicitly enabled PC session', async () => {
  for (const view of ['settings', 'speech']) {
    const f = fixture(view);
    await tick();
    const click = id => f.root.querySelector('#' + id).click();
    const plan = f.root.querySelector('#plan-text');
    assert.equal(plan.checked, false);
    if (view === 'settings') {
      assert.ok(plan.disabled);
      click('desktop-actions');
    } else f.handlers.get('choose-control')({ payload: null });
    click('plan-text');
    click(view === 'settings' ? 'desktop' : 'grant');
    assert.deepEqual(f.calls.at(-1)[1], { enabled: true, desktop: true, control: true, planning: true });
    f.handlers.get('native-mode')({ payload: 'control' });
    f.handlers.get('native-voice')({ payload: 'off' });
    assert.equal(plan.checked, false);
    f.dispose();
  }
});

test('PC control shows the live mic and the spoken stop command', async () => {
  for (const view of ['settings', 'launcher', 'speech']) {
    const f = fixture(view);
    await tick();
    const show = mode => {
      f.handlers.get('native-mode')({ payload: mode });
      f.handlers.get('native-voice')({ payload: 'listening' });
      if (view === 'speech') f.handlers.get('launcher-hover')({ payload: true });
      return view === 'launcher' ? f.root.querySelector('.orb').title :
        f.root.querySelector(view === 'settings' ? '#voice-state' : '[role=status]').textContent;
    };
    assert.match(show('control'), /Stop listening/);
    f.handlers.get('native-voice')({ payload: 'off' });
    assert.match(show('review'), /Listening for Kyrex/);
    f.dispose();
  }
});

test('approval mic has a separate state and clears on Stop', async () => {
  const f = fixture('launcher');
  await tick();
  f.handlers.get('native-mode')({ payload: 'control' });
  f.handlers.get('native-voice')({ payload: 'approval' });
  const icon = f.root.querySelector('.orb');
  assert.equal(icon.dataset.voice, 'approval');
  assert.match(icon.title, /Approve or cancel/);
  f.handlers.get('native-voice')({ payload: 'off' });
  assert.equal(icon.dataset.mode, undefined);
  assert.doesNotMatch(icon.title, /Approve or cancel/);
  f.dispose();
});

test('window watch status is visible and clears on session exit', async () => {
  const f = fixture('launcher'); await tick();
  const status = f.root.querySelector('.watch-light');
  assert.equal(status.hidden, true);
  f.handlers.get('watch-state')({ payload: 'on' });
  assert.equal(status.hidden, false);
  assert.equal(status.textContent, 'Watching');
  f.handlers.get('watch-state')({ payload: 'changed' });
  assert.equal(status.textContent, 'Changed');
  f.handlers.get('watch-state')({ payload: 'cloud' });
  assert.equal(status.textContent, 'Cloud');
  f.handlers.get('native-voice')({ payload: 'off' });
  assert.equal(status.hidden, true);
  f.handlers.get('watch-state')({ payload: '<img>' });
  assert.equal(status.textContent, '');
  f.dispose();
});
