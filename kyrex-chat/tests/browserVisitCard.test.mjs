import assert from 'node:assert/strict';
import {test} from 'node:test';
import React, {act} from 'react';
import {createRoot} from 'react-dom/client';
import BrowserVisitCard from '../src/components/BrowserVisitCard.jsx';

test('visit shows observed links and hands back only its private viewer', async () => {
  const ref = 'bv-' + 'a'.repeat(24);
  const calls = [];
  const nodes = document.createElement('div');
  document.body.appendChild(nodes);
  const root = createRoot(nodes);
  globalThis.fetch = async (url, options = {}) => {
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({url, body});
    const result = url.endsWith('/viewer')
      ? body?.action === 'start' ? {state: 'ready', lease: 'a'.repeat(32), viewer_url: 'https://fixture.ts.net/vnc.html'}
        : body?.action === 'end' ? {state: 'ended'} : {state: 'idle'}
      : {status: 'done', url: 'https://example.com', bot_id: 'browser-a', viewer_available: true,
        page: {url: 'https://example.com', title: 'Example', links: [{url: 'https://example.com/next', label: '<script>Next</script>'}]}};
    return {ok: true, json: async () => result};
  };
  try {
    await act(async () => root.render(React.createElement(BrowserVisitCard, {reference: ref})));
    assert.match(nodes.textContent, /<script>Next<\/script>/);
    assert.equal(nodes.querySelector('script'), null);
    assert.equal(nodes.querySelector('a'), null);
    assert.equal(calls.filter(call => call.body).length, 0);
    await act(async () => nodes.querySelector('button').click());
    assert.equal(nodes.querySelector('a').href, 'https://fixture.ts.net/vnc.html');
    await act(async () => nodes.querySelector('button').click());
    const actions = calls.filter(call => call.body);
    assert.deepEqual(actions.map(call => call.body.action), ['start', 'end']);
    assert.ok(actions.every(call => call.url.endsWith(`/${ref}/viewer`)));
    assert.ok(actions.every(call => !Object.hasOwn(call.body, 'url') && !Object.hasOwn(call.body, 'bot_id')));
    assert.equal(actions[1].body.lease, 'a'.repeat(32));
  } finally {
    await act(async () => root.unmount());
    nodes.remove();
  }
});
