import assert from 'node:assert/strict';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import Message from '../src/components/Message.jsx';
import { consentUrl } from '../src/lib/consentWindow.js';
import { consumeStream } from '../src/lib/streaming.js';

const authorization = 'https://www.linkedin.com/oauth/v2/authorization?state=fixture';
assert.equal(consentUrl(authorization), authorization);
assert.throws(() => consentUrl('https://www.linkedin.com.invalid/oauth/v2/authorization'));
assert.throws(() => consentUrl('https://www.linkedin.com/oauth/v2/other'));

const review = { id: 'post-review' };
async function* stream() {
  yield { type: 'done', content: 'Review the post.', linkedin_post: review };
}
const { terminal } = await consumeStream(stream());
assert.deepEqual(terminal.linkedin_post, review);

const node = document.body.appendChild(document.createElement('div'));
const root = createRoot(node);
const decisions = [];
let post = { revision: 'review-one', state: 'draft', body: 'One project update.',
  account: 'Test Member', audience: 'connections' };
globalThis.fetch = async (url, init = {}) => {
  assert.equal(url, '/api/linkedin-posts/post-review' + (init.method === 'POST' ? '/decision' : ''));
  if (init.method === 'POST') {
    decisions.push(JSON.parse(init.body));
    post = { ...post, state: 'published', url: 'https://www.linkedin.com/feed/update/urn:li:share:123/' };
  }
  return { ok: true, json: async () => post };
};
await act(async () => root.render(React.createElement(Message, {
  message: { id: 'message', role: 'assistant', content: terminal.content, linkedin_post: terminal.linkedin_post },
})));
assert.match(node.textContent, /Test Member · Connections only/);
assert.equal(node.querySelector('textarea').value, 'One project update.');
assert.equal(node.querySelector('textarea').readOnly, true);
assert.deepEqual(decisions, []);
const publish = [...node.querySelectorAll('button')].find(button => button.textContent === 'Publish to LinkedIn');
await act(async () => publish.click());
assert.deepEqual(decisions, [{ revision: 'review-one', decision: 'publish' }]);
assert.match(node.textContent, /LinkedIn confirmed your post/);
assert.equal(node.querySelector('a[href="' + post.url + '"]')?.textContent, 'View LinkedIn post');
assert.ok(!node.textContent.includes('Publish to LinkedIn'));
await act(async () => root.unmount());
