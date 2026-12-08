import assert from 'node:assert/strict';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import EmailAutomationSettings from '../src/components/EmailAutomationSettings.jsx';

const endpoint = '/api/automations/email/managed';
const conversation = { conversation_id: 'a'.repeat(32), bot_id: 'email-bot', title: 'Inbox' };
const rule = {
  venue: 'Example Grill', url: 'https://resy.com/cities/new-york-ny/venues/example-grill',
  date_from: '2030-12-20', date_to: '2030-12-22', time_from: '17:00', time_to: '20:00',
  party_size: 3, timezone: 'America/New_York',
};
const posts = [];
globalThis.fetch = async (url, options = {}) => {
  let data;
  if (url === endpoint) {
    if (options.method === 'POST') posts.push(JSON.parse(options.body));
    data = { service_ready: true, rules: posts.map((post, index) => ({
      ...post, rule_id: String(index), enabled: true, conversation_title: 'Inbox', bot_name: 'Email Bot',
    })) };
  } else if (url === '/api/bots') {
    data = { bots: [{ id: 'email-bot', name: 'Email Bot', manageable: true, status: 'running' }] };
  } else if (url === '/api/conversations') {
    data = { conversations: [conversation] };
  } else {
    throw new Error('Unexpected request ' + url);
  }
  return { ok: true, status: 200, json: async () => data };
};

const node = document.body.appendChild(document.createElement('div'));
const root = createRoot(node);
await act(async () => root.render(React.createElement(EmailAutomationSettings)));
const field = (name) => [...node.querySelectorAll('label')].find(
  (label) => label.firstChild.textContent.trim() === name).querySelector('input, select');
const enter = (element, value) => {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), 'value').set.call(element, value);
  element.dispatchEvent(new Event('input', { bubbles: true }));
  element.dispatchEvent(new Event('change', { bubbles: true }));
};
const save = () => node.querySelector('form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
assert.equal(field('Conversation').value, conversation.conversation_id);
await act(async () => enter(field('Sender email'), 'alerts@example.com'));
await act(async () => save());
assert.deepEqual(posts[0], {
  sender: 'alerts@example.com', bot_id: 'email-bot', conversation_id: conversation.conversation_id,
});

await act(async () => enter(field('Rule type'), 'resy'));
await act(async () => {
  for (const [name, value] of Object.entries({
    'Sender email': 'alerts@resy.com', 'Restaurant name on Resy': rule.venue,
    'Resy restaurant URL': rule.url, 'First date': rule.date_from, 'Last date': rule.date_to,
    'Earliest time': rule.time_from, 'Latest time': rule.time_to, 'Party size': '3',
    'Restaurant time zone': rule.timezone,
  })) enter(field(name), value);
});
await act(async () => save());
assert.deepEqual(posts[1], {
  sender: 'alerts@resy.com', bot_id: 'email-bot', conversation_id: conversation.conversation_id, resy_notify: rule,
});
assert.match(node.textContent, /Resy Notify · Example Grill/);
assert.match(node.textContent, /Party of 3/);
await act(async () => root.unmount());
