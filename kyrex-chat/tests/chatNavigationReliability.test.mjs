import assert from 'node:assert/strict';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { useChat } from '../src/hooks/useChat.js';

globalThis.localStorage = window.localStorage;
localStorage.setItem('kyrex-chat.activeConversationId', 'original');
const response = (body, status = 200) => ({
  ok: status === 200, status, async json() { return body; },
});
const original = { conversation_id: 'original', messages: [] };
const botChat = { conversation_id: 'bot-thread', bot_id: 'calendar', messages: [
  { id: 'saved', role: 'assistant', content: 'Saved Calendar history.' },
] };
let releaseList, releaseDelete, listCalls = 0, deleteCalls = 0, transcriptCalls = 0;
globalThis.fetch = async (url, options = {}) => {
  if (url === '/api/conversations') {
    listCalls++;
    if (listCalls === 1) return new Promise(resolve => { releaseList = resolve; });
    return response({ conversations: listCalls === 2 ? [original, botChat] : [original] });
  }
  if (url === '/api/conversations/original') return response(original);
  if (url === '/api/bots/calendar/conversation') return response(botChat);
  if (url === '/api/conversations/bot-thread') {
    if (options.method === 'DELETE') {
      deleteCalls++;
      return new Promise(resolve => { releaseDelete = resolve; });
    }
    transcriptCalls++;
    return response(botChat);
  }
  return response({});
};

let chat;
function Harness() {
  chat = useChat();
  return null;
}
const element = document.body.appendChild(document.createElement('div'));
const root = createRoot(element);
try {
  await act(async () => root.render(React.createElement(Harness)));
  let boot;
  await act(async () => { boot = chat.bootstrap(); });
  assert.equal(chat.activeId, 'original', 'the saved chat opens while the sidebar is still loading');
  await act(async () => { releaseList(response({ conversations: [original] })); await boot; });

  await act(async () => chat.openBot('calendar'));
  assert.equal(chat.activeId, 'bot-thread');
  assert.equal(chat.messages[0].content, 'Saved Calendar history.');
  assert.equal(transcriptCalls, 0, 'the Bot open response already includes the transcript');

  let deletion;
  await act(async () => {
    deletion = chat.removeConversation('bot-thread');
    await chat.removeConversation('bot-thread');
  });
  assert.equal(deleteCalls, 1, 'rapid taps share the original delete request');
  await act(async () => {
    releaseDelete(response({ detail: 'Conversation not found' }, 404));
    await deletion;
  });
  assert.equal(chat.activeId, null);
  assert.equal(chat.error, null);
  assert.equal(chat.conversations.some(c => c.conversation_id === 'bot-thread'), false);
} finally {
  await act(async () => root.unmount());
}
