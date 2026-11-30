import assert from 'node:assert/strict';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import Message from '../src/components/Message.jsx';
import MessageList from '../src/components/MessageList.jsx';
import EventReviewSettings from '../src/components/EventReviewSettings.jsx';

const node = document.body.appendChild(document.createElement('div'));
let root = createRoot(node), requests = [], eventFound = false;
const suggestionId = 'e'.repeat(32);
const cleared = [], notificationId = 'c'.repeat(32);
let refreshes = 0;
const refreshed = () => { refreshes++; };
window.addEventListener('kyrex-notifications-changed', refreshed);
Object.defineProperty(navigator, 'serviceWorker', { configurable: true, value: {
  getRegistration: async () => ({ getNotifications: async ({ tag }) => {
    assert.equal(tag, 'kyrex-' + notificationId);
    return [{ close: () => cleared.push(tag) }];
  } }),
} });
let job = { id:'event-one',revision:'a'.repeat(32),state:'pending',kind:'create',
  fields:{title:'Science fair',date:'2027-02-04',start:'09:00',end:'10:00',all_day:false,location:'Hall 4'},
  source:{label:'School · parent@example.test',received:'2026-10-27T14:00:00Z',coverage:'Synced text only.'},
  evidence:'Science fair February 4, 2027 from 9am to 10am at Hall 4.',
  destination:{calendar:'family@example.test',email:'parent@example.test'},timezone:'America/New_York',
  needs:[],detail:'',can_edit:true,task:null,approval:null,notification_ids:[notificationId] };
const response = data => ({ok:true,json:async()=>data});
globalThis.fetch = async (url, init = {}) => {
  if (url.endsWith('/source')) {
    assert.equal(init.method, 'GET');
    return response({text: 'Original email body, including the full Science fair announcement.'});
  }
  const data = init.body ? JSON.parse(init.body) : undefined;
  if (init.method === 'POST') {
    requests.push({url,data});
    assert.equal(data.revision,job.revision);
    if (url.endsWith('/edit')) job = {...job,fields:data.fields,revision:'b'.repeat(32)};
    if (url.endsWith('/review')) job = {...job,state:'reviewing',can_edit:false,
      task:{task_id:'task-one',status:'awaiting_approval'},approval:{approval_id:'approval-one',detail:'Exact Science fair payload · family@example.test'}};
    if (url.endsWith('/decision')) {
      assert.equal(data.approval_id,'approval-one');
      job = {...job,state:'added',task:{task_id:'task-one',status:'done'},approval:null,detail:'Added after your approval.'};
    }
    if (url.endsWith('/dismiss')) job = {...job,state:'dismissed'};
    if (url.endsWith('/check-calendar') && eventFound) {
      job = {...job,state:'added',recovered:true,can_check:false,detail:'Verified the approved event in your calendar.'};
    }
  }
  return response(job);
};
const render = () => act(async () => root.render(React.createElement(Message,{
  conversationId:'c1',message:{id:'suggestion',role:'assistant',content:'Calendar suggestion',calendar_suggestion:{id:suggestionId}}})));
const button = name => [...node.querySelectorAll('button')].find(b=>b.textContent===name);
await render();
assert.equal(requests.length,0,'opening a suggestion never queues or approves a write');
assert.match(node.textContent,/parent@example.test/);
assert.match(node.querySelector('blockquote').textContent,/9am to 10am/);
await act(async()=>button('View source message').click());
assert.match(node.textContent,/Original email body/);
assert.equal(requests.length,0,'opening the source is read-only');
await act(async()=>button('Hide source message').click());
assert.doesNotMatch(node.textContent,/Original email body/);
await act(async()=>button('Edit').click());
const input = node.querySelector('input');
await act(async()=>{
  Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set.call(input,'Science fair and awards');
  input.dispatchEvent(new Event('input',{bubbles:true}));
});
assert.equal(button('Review calendar event'),undefined,'unsaved edits cannot open an approval');
await act(async()=>button('Save event details').click());
assert.equal(requests.length,1); assert.ok(requests[0].url.endsWith('/edit'));
await act(async()=>button('Review calendar event').click());
assert.equal(requests.length,2,'preparing the review still does not approve it');
assert.equal(requests[1].data.revision,'b'.repeat(32));
assert.match(node.querySelector('pre').textContent,/family@example.test/);
assert.equal(refreshes,0,'preparing and reading an approval never clears an unresolved suggestion');
await act(async()=>button('Approve').click());
assert.deepEqual(requests.at(-1).data,{revision:'b'.repeat(32),approval_id:'approval-one',decision:'approve'});
assert.equal(node.querySelector('.message'),null,'the complete card and its heading disappear after confirmed success');
assert.ok(cleared.length > 0,'matching browser notifications close after resolution');
assert.ok(refreshes > 0,'the inbox badge refreshes immediately');
assert.equal(button('Approve'),undefined);
await act(async()=>root.unmount()); root = createRoot(node);
await render();
assert.equal(requests.length,3,'reopening an added event never retries the write');
assert.equal(node.querySelector('.message'),null);
await act(async()=>root.unmount()); root = createRoot(node);
job = {...job,state:'pending',task:null,can_edit:true,needs:['end time']};
await render();
assert.equal(button('Review calendar event').disabled,true);
await act(async()=>button('Dismiss').click());
assert.equal(node.querySelector('.message'),null,'dismissed suggestions disappear immediately');
assert.equal(button('Review calendar event'),undefined);
await act(async()=>root.unmount()); root = createRoot(node);
job = {...job,state:'unknown',can_check:true,can_edit:false,needs:[],detail:'Check Calendar before trying again.'};
await render();
assert.equal(button('Edit'),undefined); assert.equal(button('Approve'),undefined);
await act(async()=>button('Check Calendar').click());
assert.ok(requests.at(-1).url.endsWith('/check-calendar'));
assert.deepEqual(requests.at(-1).data,{revision:job.revision});
assert.ok(button('Check Calendar'),'an inconclusive read can be checked again');
eventFound = true;
await act(async()=>button('Check Calendar').click());
assert.match(node.textContent,/Added to Calendar/);
assert.equal(button('Check Calendar'),undefined);
await act(async()=>root.unmount()); root = createRoot(node);
const countAfterCheck = requests.length;
await render();
assert.match(node.textContent,/Added to Calendar/);
assert.equal(requests.length,countAfterCheck,'reopening a recovered card makes no write request');
await act(async()=>root.unmount()); root = createRoot(node);
for (const state of ['dismissed','duplicate']) {
  job = {...job,state,recovered:false};
  const count = requests.length;
  await render();
  assert.equal(node.querySelector('.message'),null,'handled suggestions stay hidden when reopened');
  assert.equal(requests.length,count,'hiding handled suggestions never replays a Calendar action');
  await act(async()=>root.unmount()); root = createRoot(node);
}
job = {...job,state:'pending'};
const otherId = 'f'.repeat(32);
await act(async()=>root.render(React.createElement(MessageList, {
  conversationId: 'c1', suggestionFocus: { cid: 'c1', id: suggestionId },
  messages: [otherId, suggestionId].map(id => ({
    id, role: 'assistant', content: 'Calendar suggestion', calendar_suggestion: { id },
  })),
})));
assert.equal(document.activeElement.dataset.calendarSuggestion, suggestionId,
  'a notification target focuses its exact review card');
await act(async()=>root.unmount()); root = createRoot(node);
window.removeEventListener('kyrex-notifications-changed', refreshed);
let saves = [], savedSettings = {enabled:false,emails:true,messages:false,bot_id:'assistant',interval_seconds:3600};
globalThis.fetch = async (url,init={})=>{
  if (init.method==='PUT') { savedSettings = JSON.parse(init.body); saves.push(savedSettings); }
  return response({settings:savedSettings,
    last_attempt: 1780000000, source_checks: [
      {label:'working@example.test',status:'checked',detail:'',new_suggestions:1},
      {label:'expired@example.test',status:'reconnect',detail:'Reconnect this inbox.'},
      {label:'Phone messages',status:'sync',detail:'Sync your phone.'},
    ],
    configured:true,bots:[{id:'assistant',name:'Assistant'}],conversation_id:'c1',timezone:'America/New_York'});
};
await act(async()=>root.render(React.createElement(EventReviewSettings)));
assert.equal(saves.length,0,'settings never enable scans on mount');
const checks = node.querySelector('[aria-label="Event Review source status"]').textContent;
assert.match(checks,/working@example\.test · Checked · 1 to review/);
assert.match(checks,/expired@example\.test · Reconnect needed/);
assert.match(checks,/Phone messages · Sync needed/);
const checkbox = node.querySelector('input[type=checkbox]');
await act(async()=>checkbox.click());
await act(async()=>node.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true})));
assert.equal(saves.length,1); assert.equal(saves[0].enabled,true); assert.equal(saves[0].interval_seconds,3600);
assert.equal(node.querySelector('[role=alert]'),null);
assert.equal(node.querySelector('.email-automation-status').textContent,'Enabled');
assert.match(node.textContent,/Event review enabled/);
assert.match(node.textContent,/browser-only Messages connections are excluded/);
await act(async()=>root.unmount());
root = createRoot(node);
await act(async()=>root.render(React.createElement(EventReviewSettings)));
assert.equal(node.querySelector('input[type=checkbox]').checked,true,'saved settings survive reopening');
assert.equal(saves.length,1,'reopening preferences does not save again');
await act(async()=>node.querySelector('input[type=checkbox]').click());
await act(async()=>node.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true})));
assert.equal(saves.length,2); assert.equal(saves[1].enabled,false);
assert.equal(node.querySelector('[role=alert]'),null);
assert.equal(node.querySelector('.email-automation-status').textContent,'Paused');
assert.match(node.textContent,/Event review paused/);
await act(async()=>root.unmount());
root = createRoot(node);
await act(async()=>root.render(React.createElement(EventReviewSettings)));
assert.equal(node.querySelector('input[type=checkbox]').checked,false,'saved pause survives reopening');
assert.equal(saves.length,2);
await act(async()=>root.unmount());
for (const malformed of [null, {}, {settings:{}}, {settings:{enabled:true},bots:[]}]) {
  root = createRoot(node);
  let reads = 0;
  globalThis.fetch = async () => {
    reads++;
    return response(reads === 1 ? malformed : {
      settings:{enabled:false,emails:true,messages:false,bot_id:'assistant',interval_seconds:3600},
      bots:[{id:'assistant',name:'Assistant'}],timezone:'America/New_York'});
  };
  await act(async()=>root.render(React.createElement(EventReviewSettings)));
  assert.match(node.querySelector('[role=alert]').textContent,/could not be loaded/);
  assert.equal(node.querySelector('form'),null,'malformed settings cannot expose an enable form');
  assert.match(node.querySelector('.email-automation-status').textContent,/Unavailable/);
  await act(async()=>button('Retry event review').click());
  assert.ok(node.querySelector('form'),'a fresh valid read restores settings without remounting');
  assert.equal(node.querySelector('[role=alert]'),null);
  assert.equal(reads,2,'retry only reads preferences and never enables scanning');
  await act(async()=>root.unmount());
}
console.log('Event review: explicit setup, missing details, edits, exact approval, dismiss and unknown non-replay passed.');
