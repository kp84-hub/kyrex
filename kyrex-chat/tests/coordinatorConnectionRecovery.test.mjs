import assert from 'node:assert/strict';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { useChat } from '../src/hooks/useChat.js';

const conversation = { conversation_id: 'overwatcher', bot_id: 'overwatcher', messages: [] };
const response = body => ({ ok: true, status: 200, json: async () => structuredClone(body) });
const show = visibility => {
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: visibility });
  document.dispatchEvent(new Event('visibilitychange'));
};
let chat, scenario, pending, posts = 0, stops = 0, detached = 0;
function Probe() { chat = useChat(); return null; }

globalThis.fetch = async (url, options = {}) => {
  if (url === '/api/chat') {
    posts++;
    const request = JSON.parse(options.body);
    const prefix = `turn-${request.request_id}`;
    pending = { id: `${prefix}-assistant`, role: 'assistant', content: '',
      coordinator_turn: `job-${posts}`, coordinator_status: 'running', turn_user_id: `${prefix}-user` };
    conversation.messages.push({ id: pending.turn_user_id, role: 'user', content: request.message }, pending);
    return { ok: true, body: new ReadableStream({ start(controller) {
      options.signal.addEventListener('abort', () => {
        detached++;
        controller.error(new DOMException('Viewer closed', 'AbortError'));
      }, { once: true });
      if (scenario !== 'before-ack') controller.enqueue(new TextEncoder().encode(
        `data: ${JSON.stringify({ type: 'coordinator_turn', task_id: pending.coordinator_turn })}\n\n`));
      if (scenario === 'network') queueMicrotask(() => controller.error(new TypeError('network error')));
    } }) };
  }
  if (url === `/api/task/${pending?.coordinator_turn}/cancel`) {
    stops++;
    pending.coordinator_status = 'cancelled';
    pending.cancelled = true;
    return response({ requested: true });
  }
  if (url === '/api/chat/cancel') throw new Error('Leaving the page must never send Stop');
  if (url === '/api/conversations/overwatcher') return response(conversation);
  return response({});
};

show('visible');
const root = createRoot(document.body.appendChild(document.createElement('div')));
try {
  await act(async () => root.render(React.createElement(Probe)));
  await act(async () => chat.loadConversation('overwatcher'));
  for (const mode of ['sleep', 'before-ack', 'network']) {
    scenario = mode;
    let send;
    const before = posts;
    await act(async () => { send = chat.send('Check my inbox'); });
    if (mode !== 'network') {
      const beforeDetach = detached;
      await act(async () => show('hidden'));
      assert.equal(detached, beforeDetach);
      await act(async () => show('visible'));
      assert.equal(detached, beforeDetach + 1, 'Return from sleep releases the stalled transport');
    }
    await act(async () => { await send; });
    assert.equal(chat.error, null);
    assert.equal(chat.isGenerating, false);
    assert.equal(chat.pendingCoordinator, true);
    await act(async () => chat.send('A second request'));
    assert.equal(posts, before + 1);
    const bubble = pending.id;
    // Some routes already persist their final answer under a different ID.
    pending.id = `saved-${posts}`;
    pending.content = 'I checked your inbox.';
    pending.coordinator_status = 'done';
    await act(async () => window.dispatchEvent(new Event('online')));
    assert.equal(chat.pendingCoordinator, false);
    assert.equal(chat.messages.at(-1).id, bubble);
    assert.equal(chat.messages.at(-1).content, pending.content);
    assert.equal(chat.messages.filter(m => m.turn_user_id === pending.turn_user_id).length, 1);
  }

  // A fresh viewer can see and stop the same server turn without its SSE response.
  pending = { id: 'turn-reload-assistant', role: 'assistant', content: '',
    coordinator_turn: 'job-reload', coordinator_status: 'running', turn_user_id: 'turn-reload-user' };
  conversation.messages.push({ id: 'turn-reload-user', role: 'user', content: 'Read my email' }, pending);
  await act(async () => chat.loadConversation('overwatcher'));
  assert.equal(chat.pendingCoordinator, true);
  assert.equal(stops, 0);
  await act(async () => chat.stop());
  await act(async () => window.dispatchEvent(new Event('online')));
  assert.equal(stops, 1);
  assert.equal(chat.pendingCoordinator, false);
  assert.equal(chat.messages.at(-1).cancelled, true);
  assert.equal(posts, 3);
} finally {
  await act(async () => root.unmount());
}
