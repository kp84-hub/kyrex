import assert from 'node:assert/strict';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import DelegatedWork from '../src/components/DelegatedWork.jsx';
const div = document.createElement('div'); document.body.append(div);
const root = createRoot(div);
await act(async () => root.render(React.createElement(DelegatedWork, {
  conversationId: 'research-test', bots: [], delegations: [{
    delegation_id: 'research', target_bot_id: 'browser', executor_prefix: 'browser',
    status: 'done', text: '{"actions":[{"action":"read"}]}',
    result_summary: 'Event evidence and site footer',
  }, { delegation_id: 'calendar', target_bot_id: 'calendar', status: 'done',
    text: 'calendar: today', result_summary: 'Two calendar events' }],
})));
const [finished, research] = div.querySelectorAll('.delegated-work > details');
assert.equal(finished.open, false);
assert.equal(finished.querySelector('summary').textContent, 'Delegated activity · 1 finished');
assert.match(finished.textContent, /Two calendar events/);
assert.equal(research.open, false);
assert.equal(research.querySelector('summary').textContent, 'Research activity · 1 check');
const details = research.querySelector('details');
assert.equal(details.querySelector('summary').textContent, 'Research details');
assert.match(details.textContent, /Event evidence/);
assert.ok(details.querySelector('.delegated-work-task'));
await act(async () => root.unmount());
console.log('Research details and finished Calendar receipts remain available in collapsed activity: passed');
