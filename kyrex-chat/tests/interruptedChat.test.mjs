import assert from 'node:assert/strict';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { useChat } from '../src/hooks/useChat.js';
import { consumeStream } from '../src/lib/streaming.js';
import Message from '../src/components/Message.jsx';

let latest, requestId;
let frames = [], requests = 0, mode = 'before-headers', offline = false;
const stored = [];
function Probe() { latest = useChat(); return null; }
const response = body => ({ ok: true, status: 200, json: async () => body });
const frame = value => new TextEncoder().encode('data: ' + JSON.stringify(value) + '\n\n');
const assistantId = () => `turn-${requestId}-assistant`;
const saveReply = content => stored.push({ id: assistantId(), role: 'assistant', content });

globalThis.fetch = async (url, options) => {
  if (url === '/api/chat') {
    requests++;
    const request = JSON.parse(options.body);
    requestId = request.request_id;
    if (mode === 'before-headers') throw new TypeError('Failed to fetch');
    if (mode === 'http-error') {
      return { ok: false, status: 503, json: async () => ({ detail: 'Chat is unavailable.' }) };
    }
    stored.push({ id: `turn-${requestId}-user`, role: 'user', content: request.message });
    let sent = false;
    return { ok: true, body: new ReadableStream({ pull(controller) {
      if (!sent && frames.length) {
        sent = true;
        for (const value of frames) controller.enqueue(frame(value));
      } else if (mode === 'network') {
        // Keep the delta in a separate read from the transport failure.
        controller.error(new TypeError('network error'));
      } else controller.close();
    } }) };
  }
  if (url === '/api/conversations/c1') {
    if (offline) throw new TypeError('Failed to fetch');
    return response({ conversation_id: 'c1', bot_id: 'overwatcher', messages: [...stored] });
  }
  if (url === '/api/conversations') return response({ conversations: [{ conversation_id: 'c1' }] });
  if (url === '/api/bots') return response({ bots: [] });
  return response({});
};

Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
const root = createRoot(document.body.appendChild(document.createElement('div')));
await act(async () => root.render(React.createElement(Probe)));
await act(async () => latest.loadConversation('c1'));
await act(async () => latest.send('An unconfirmed request'));
assert.match(latest.messages.at(-1).reply_recovery, /lost the connection/);
assert.equal(latest.isGenerating, false);
await act(async () => latest.retry());
assert.equal(requests, 1, 'Connection recovery cannot POST a second action, even before headers.');

mode = 'network';
offline = true;
frames = [{ type: 'delta', content: 'Partial reply' }];
await act(async () => latest.send('Show my messages'));
const interruptedId = assistantId();
const interrupted = latest.messages.at(-1);
assert.equal(interrupted.content, 'Partial reply');
assert.match(interrupted.reply_recovery, /lost the connection/);
assert.equal(interrupted.streaming, false);
assert.equal(interrupted.cancelled, undefined);
assert.equal(latest.error, null, 'The raw browser error stays out of the banner.');
assert.equal(latest.isGenerating, false);

const view = document.body.appendChild(document.createElement('div'));
const messageRoot = createRoot(view);
await act(async () => messageRoot.render(React.createElement(Message, {
  message: interrupted, isLastAssistant: true, onRetry: latest.retry,
})));
assert.equal(view.querySelector('button').textContent.trim(), 'Check for reply');

offline = false;
stored.push({ id: 'other-result', role: 'assistant', content: 'Partial reply' });
await act(async () => latest.retry());
assert.ok(latest.messages.find(message => message.id === interruptedId).reply_recovery,
  'An identical reply from a different request cannot resolve the disconnected turn.');
saveReply('Saved reply with the result');
await act(async () => window.dispatchEvent(new Event('online')));
const recovered = latest.messages.find(message => message.id === interruptedId);
assert.equal(recovered.content, 'Saved reply with the result');
assert.equal(recovered.reply_recovery, undefined);
assert.equal(latest.messages.filter(message => message.id === interruptedId).length, 1);
assert.equal(requests, 2);

mode = 'quiet';
frames = [];
await act(async () => latest.send('Another interrupted request'));
assert.match(latest.messages.at(-1).reply_recovery, /lost the connection/);
saveReply('Reply saved even though the stream ended');
await act(async () => latest.retry());
assert.equal(latest.messages.at(-1).content, 'Reply saved even though the stream ended');
assert.equal(requests, 3);

frames = [{ type: 'error', message: 'The model timed out.' }];
await act(async () => latest.send('Provider error'));
assert.equal(latest.error, 'The model timed out.');
assert.equal(latest.messages.at(-1).reply_recovery, undefined);
mode = 'http-error';
await act(async () => latest.send('HTTP error'));
assert.equal(latest.error, 'Chat is unavailable.');
assert.equal(latest.messages.at(-1).reply_recovery, undefined);
mode = 'quiet';
frames = [{ type: 'done', content: '' }];
await act(async () => latest.send('Empty response'));
assert.match(latest.error, /finished without a reply/);
frames = [{ type: 'delta', content: 'draft' }, { type: 'done', content: 'Complete reply' }];
await act(async () => latest.send('Working response'));
assert.equal(latest.messages.at(-1).content, 'Complete reply');
assert.equal(latest.error, null);
assert.equal(requests, 7);
await act(async () => messageRoot.unmount());
await act(async () => root.unmount());

async function* cancelled() {
  yield { type: 'delta', content: 'partial' };
  throw Object.assign(new Error('Stopped'), { name: 'AbortError' });
}
assert.equal((await consumeStream(cancelled())).terminal.kind, 'aborted');
async function* card() {
  yield { type: 'message_send', send_id: 's1' };
  yield { type: 'done', content: '' };
}
assert.equal((await consumeStream(card())).terminal.kind, 'done',
  'A send card is a valid result even without reply text.');
