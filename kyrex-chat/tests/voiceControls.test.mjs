import assert from 'node:assert/strict';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import VoiceControls from '../src/components/VoiceControls.jsx';
import { VoiceClient } from '../src/lib/voiceClient.js';

const div = document.body.appendChild(document.createElement('div'));
const root = createRoot(div), calls = [];
let microphoneRequests = 0;
globalThis.fetch = async (url, init) => {
  calls.push([url, init]);
  return { ok: true, json: async () => ({ conversation_id: 'voice-alice',
    active_device: { name: 'Android phone' }, settings: { configured: true } }) };
};
Object.defineProperty(navigator, 'mediaDevices', { configurable: true,
  value: { getUserMedia: async () => { microphoneRequests++; throw new DOMException('Permission denied', 'NotAllowedError'); } } });
const openModes = async () => act(async () => document.querySelector('button[aria-label="Choose voice mode"]').click());
const button = text => [...document.querySelectorAll('button')].find(item => item.textContent === text);
await act(async () => root.render(React.createElement(VoiceControls)));
assert.equal(calls.length, 0, 'Opening Chat never changes a listening session');
assert.equal(document.querySelector('[role=dialog]'), null, 'Voice options are collapsed on arrival');
await act(async () => div.querySelector('[aria-label="Voice controls"]').click());
assert.equal(calls.length, 0, 'Opening voice options never starts the microphone or changes another device');
const dialog = document.querySelector('[role=dialog]');
assert.equal(dialog.getAttribute('aria-modal'), 'true');
assert.equal(document.body.style.overflow, 'hidden');
assert.equal(document.activeElement, document.querySelector('button[aria-label="Choose voice mode"]'));
assert.doesNotMatch(document.body.textContent, /less typing|conversation, out loud|The Overwatcher/);
await openModes();
document.querySelector('[aria-label="Minimize voice"]').focus();
await act(async () => document.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true })));
assert.equal(document.activeElement, document.querySelector('button[aria-label="Choose voice mode"]'), 'Keyboard focus wraps within the voice surface');
await act(async () => button('Listen for Kyrex').dispatchEvent(new Event('pointerdown', { bubbles: true })));
assert.ok(document.querySelector('[role=dialog]'), 'Portal controls do not count as outside clicks');
await act(async () => button('Listen for Kyrex').click());
assert.match(div.querySelector('[role=status]').textContent, /Android phone/);
assert.match(document.body.textContent, /Switching will stop listening/);
assert.equal(microphoneRequests, 0); assert.equal(button('Stop voice'), undefined);
assert.ok(button('Use this browser'));
await act(async () => button('Use this browser').click());
assert.equal(microphoneRequests, 1, 'Only an explicit switch attempts browser microphone access');
assert.match(document.querySelector('[role=alert]').textContent, /Allow microphone access/);
assert.ok(calls.every(([url]) => url.endsWith('/session')), 'Failed browser startup never claims or stops companion listening');
await act(async () => root.unmount());
assert.equal(document.querySelector('[role=dialog]'), null, 'Unmount removes the portaled voice surface');
assert.equal(document.body.style.overflow, '', 'Closing the voice surface restores page scrolling');

// Permission prompts can remove focus while the document remains visible.
// Explicit wake mode survives tab changes; Talk keeps its stop-on-hide behavior.
const originalStart = VoiceClient.prototype.start, originalStop = VoiceClient.prototype.stop;
let stops = 0;
VoiceClient.prototype.start = async function(wake) { this.wake = wake; this.state('listening'); };
VoiceClient.prototype.stop = async function() { stops++; this.state('stopped'); };
Object.defineProperty(document, 'hidden', { configurable: true, value: false });
const focusRoot = createRoot(div);
try {
  await act(async () => focusRoot.render(React.createElement(VoiceControls)));
  const initialStops = stops;
  await act(async () => div.querySelector('[aria-label="Voice controls"]').click());
  await openModes();
  await act(async () => button('Listen for Kyrex').click());
  await act(async () => document.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true })));
  assert.equal(document.querySelector('[role=dialog]'), null);
  assert.equal(document.activeElement, div.querySelector('[aria-label="Voice controls"]'));
  assert.equal(stops, initialStops, 'Closing options does not stop an active voice session');
  await act(async () => document.dispatchEvent(new Event('visibilitychange')));
  assert.equal(stops, initialStops, 'A visible page does not stop merely because focus is elsewhere');
  Object.defineProperty(document, 'hidden', { configurable: true, value: true });
  await act(async () => document.dispatchEvent(new Event('visibilitychange')));
  assert.equal(stops, initialStops); assert.match(div.querySelector('[role=status]').textContent, /Listening for Kyrex/);
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
  await act(async () => document.dispatchEvent(new Event('visibilitychange')));
  assert.equal(stops, initialStops, 'A wake session stays enabled when returning to Chat');
  await act(async () => div.querySelector('[aria-label="Voice controls"]').click());
  await act(async () => button('Stop voice').click());
  assert.equal(stops, initialStops + 1);
  await openModes();
  await act(async () => button('Talk now').click());
  Object.defineProperty(document, 'hidden', { configurable: true, value: true });
  await act(async () => document.dispatchEvent(new Event('visibilitychange')));
  assert.equal(stops, initialStops + 2); assert.match(div.textContent, /Voice off/);
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
  await act(async () => document.dispatchEvent(new Event('visibilitychange')));
  assert.equal(stops, initialStops + 2, 'Visibility never starts a stopped session');
  await act(async () => focusRoot.unmount());
} finally {
  VoiceClient.prototype.start = originalStart; VoiceClient.prototype.stop = originalStop;
  delete document.hidden;
}
console.log('Chat companion status, explicit browser switch and visible-page permission handling: passed');

// Native Talk is explicit input to the existing voice UI, never a second
// session or a silent takeover. A second shortcut cannot restart active work.
let desktopStarts = 0;
VoiceClient.prototype.start = async function(wake, takeover) {
  desktopStarts++; assert.equal(wake, false); assert.equal(takeover, undefined);
  this.state('starting');
};
VoiceClient.prototype.stop = async function() { this.state('stopped'); };
const desktopRoot = createRoot(div);
const desktopTalk = () => { window.__kyrexDesktopTalkPending = Date.now(); window.dispatchEvent(new Event('kyrex-desktop-talk')); };
Object.defineProperty(document, 'hidden', { configurable: true, value: false });
try {
  await act(async () => desktopRoot.render(React.createElement(VoiceControls, { disabled: true })));
  await act(async () => desktopTalk());
  assert.equal(desktopStarts, 0, 'Signed-out Chat cannot activate voice');
  await act(async () => desktopRoot.render(React.createElement(VoiceControls, { disabled: false })));
  await act(async () => desktopTalk());
  assert.equal(desktopStarts, 1); assert.ok(document.querySelector('[role=dialog]'));
  await act(async () => desktopTalk());
  assert.equal(desktopStarts, 1, 'Repeated Talk leaves an active session intact');
  await act(async () => desktopRoot.unmount());
  await act(async () => desktopTalk());
  assert.equal(desktopStarts, 1, 'Unmount removes the native input listener');
} finally {
  VoiceClient.prototype.start = originalStart; VoiceClient.prototype.stop = originalStop;
  delete window.__kyrexDesktopTalkPending;
  delete document.hidden;
}

const originalInterrupt = VoiceClient.prototype.interrupt;
let interrupts = 0;
VoiceClient.prototype.start = async function() { this.wake = true; this.state('speaking'); };
VoiceClient.prototype.interrupt = async function() { interrupts++; this.state('interrupting'); };
VoiceClient.prototype.stop = async function() { this.state('stopped'); };
const interruptRoot = createRoot(div);
try {
  await act(async () => interruptRoot.render(React.createElement(VoiceControls)));
  await act(async () => div.querySelector('[aria-label="Voice controls"]').click());
  await openModes();
  await act(async () => button('Listen for Kyrex').click());
  assert.match(document.body.textContent, /Speaking the reply/);
  assert.equal(document.querySelector('.voice-status').textContent, 'Speaking');
  assert.ok(document.querySelector('.voice-interrupt[aria-label="Interrupt reply"]'));
  assert.ok(button('Stop voice'));
  await act(async () => button('Interrupt reply').click());
  assert.equal(interrupts, 1); assert.match(document.body.textContent, /Interrupting the reply/);
  assert.equal(button('Interrupt reply'), undefined);
  assert.ok(button('Stop voice'), 'Stop remains available while interruption is pending');
  await act(async () => button('Stop voice').click());
  assert.match(div.textContent, /Voice off/);
  await act(async () => interruptRoot.unmount());
} finally {
  VoiceClient.prototype.start = originalStart; VoiceClient.prototype.stop = originalStop;
  VoiceClient.prototype.interrupt = originalInterrupt;
}


const waveRoot = createRoot(div);
const track = { enabled: true };
let session;
VoiceClient.prototype.start = async function() {
  session = this;
  this.mic = { stream: { getAudioTracks: () => [track] } };
  this.recording = { push: () => assert.fail('paused audio entered capture') };
  this.state('recording');
};
VoiceClient.prototype.stop = async function() { this.state('stopped'); };
try {
  await act(async () => waveRoot.render(React.createElement(VoiceControls)));
  const control = label => document.querySelector('button[aria-label="' + label + '"]');
  await act(async () => control('Start voice conversation').click());
  assert.ok(document.querySelector('.voice-panel .kyrex-wave'));
  assert.equal(document.querySelector('.voice-status').textContent, 'Listening');
  await act(async () => control('Pause recording').click());
  assert.equal(track.enabled, false);
  session.samples(new Float32Array([.5]));
  await act(async () => control('Resume recording').click());
  assert.equal(track.enabled, true);
  await act(async () => session.state('working', { transcript: 'What is on my calendar?' }));
  assert.equal(document.querySelector('.voice-caption').textContent, 'What is on my calendar?');
  assert.equal(document.querySelector('.voice-status').textContent, 'Thinking');
  await act(async () => session.state('synthesizing'));
  assert.equal(document.querySelector('.voice-status').textContent, 'Thinking');
  await act(async () => control('Switch to keyboard').click());
  assert.equal(document.querySelector('.voice-panel'), null);
  assert.equal(session.phase, 'stopped');
} finally {
  await act(async () => waveRoot.unmount());
  VoiceClient.prototype.start = originalStart; VoiceClient.prototype.stop = originalStop;
}
