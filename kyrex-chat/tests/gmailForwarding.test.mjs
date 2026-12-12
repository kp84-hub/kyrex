import assert from 'node:assert/strict';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import Message from '../src/components/Message.jsx';
import { consumeStream } from '../src/lib/streaming.js';

const node = document.body.appendChild(document.createElement('div'));
const changes = [];
let state = {
  state: 'awaiting_approval',
  mailbox: 'owner@gmail.com',
  sender: 'recruiter@example.com',
  destination: 'owner@example.net',
  approval_id: 'current-review',
};
const originalFetch = globalThis.fetch;
globalThis.fetch = async (url, init) => {
  if (init.method === 'POST') {
    changes.push({ url, body: JSON.parse(init.body) });
    state = { ...state, state: 'active', approval_id: null, detail: 'Gmail confirmed the forwarding filter.' };
  }
  return { ok: true, json: async () => state };
};
const id = 'gmail-forwarding-' + 'a'.repeat(32);
const render = root => act(async () => root.render(React.createElement(Message, {
  message: { id: 'message', role: 'assistant', content: 'Review forwarding', gmail_forwarding: { id } },
})));

try {
  let root = createRoot(node);
  await render(root);
  for (const address of [state.mailbox, state.sender, state.destination]) {
    assert.ok(node.textContent.includes(address));
  }
  assert.deepEqual(changes, []);
  const confirm = [...node.querySelectorAll('button')].find(button => button.textContent === 'Create forwarding filter');
  assert.ok(confirm);
  await act(async () => confirm.click());
  assert.deepEqual(changes, [{
    url: `/api/gmail-forwarding/reviews/${id}/decision`,
    body: { approval_id: 'current-review', approve: true },
  }]);
  assert.match(node.textContent, /Gmail confirmed the forwarding filter/);
  await act(async () => root.unmount());
  root = createRoot(node);
  await render(root);
  assert.equal(changes.length, 1);
  assert.doesNotMatch(node.textContent, /Create forwarding filter/);
  await act(async () => root.unmount());

  async function* frames() {
    yield { type: 'done', content: 'Review forwarding', gmail_forwarding: { id } };
  }
  assert.deepEqual((await consumeStream(frames())).terminal.gmail_forwarding, { id });
} finally {
  globalThis.fetch = originalFetch;
  node.remove();
}
