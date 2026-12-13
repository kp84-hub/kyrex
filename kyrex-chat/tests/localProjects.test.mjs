import assert from 'node:assert/strict';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import Message from '../src/components/Message.jsx';
import { consumeStream } from '../src/lib/streaming.js';

const node = document.body.appendChild(document.createElement('div'));
const id = 'local-read-' + 'a'.repeat(32);
const requests = [];
const oldFetch = globalThis.fetch;
let view = {
  id, state: 'review', project: 'Harper AI', path: 'index.html',
  revision: 'b'.repeat(64), summary: 'Rename the mic button',
  diff: '-<button>Talk</button>\n+<button>Speak now</button>',
};
globalThis.fetch = async (url, options) => {
  requests.push({ url, method: options.method, body: options.body });
  if (options.method === 'POST') {
    view = { ...view, state: 'applied', detail: 'The PC confirmed the reviewed edit was applied.' };
  }
  return { ok: true, json: async () => view };
};
let root = createRoot(node);
try {
  const message = { role: 'assistant', id: 'reply', content: 'Review this local edit', local_project: { id } };
  await act(async () => root.render(React.createElement(Message, { message })));
  assert.deepEqual(requests.map(row => row.method), ['GET']);
  assert.match(node.textContent, /Harper AI/);
  assert.equal(node.querySelector('pre').textContent, view.diff);
  assert.equal(node.querySelectorAll('button').length >= 1, true);
  const approve = [...node.querySelectorAll('button')].find(button => button.textContent === 'Apply reviewed edit');
  assert.ok(approve);
  await act(async () => approve.click());
  const writes = requests.filter(row => row.method === 'POST');
  assert.equal(writes.length, 1);
  assert.deepEqual(JSON.parse(writes[0].body), { revision: view.revision });
  assert.match(node.textContent, /PC confirmed/);
  assert.doesNotMatch(node.textContent, /Apply reviewed edit/);

  async function* frames() {
    yield { type: 'done', content: 'Review this local edit', local_project: { id } };
  }
  assert.deepEqual((await consumeStream(frames())).terminal.local_project, { id });
} finally {
  await act(async () => root.unmount());
  globalThis.fetch = oldFetch;
  node.remove();
}
