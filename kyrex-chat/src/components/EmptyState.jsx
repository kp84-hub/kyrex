import React, { useContext } from 'react';
import { AccountProfile, preferredName } from '../lib/accountProfile.js';
import Wave from './Wave.jsx';

export default function EmptyState({ onPrompt, agent, hour = new Date().getHours() }) {
  const first = preferredName(useContext(AccountProfile)?.account).split(/\s+/)[0];
  const name = first && first.length <= 24 && !first.includes('@') ? first : '';
  const greeting = hour < 12 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening';
  const actions = agent === 'developer' ? [
    ['Review changes', 'Review the current changes and flag any risks.'],
    ['Plan a task', 'Help me plan the following change: '],
  ] : agent === 'budget' ? [
    ['Recent spending', 'Summarize my recent spending by category.'],
    ['Check budget', 'How am I doing against my budget this month?'],
  ] : agent === 'custom' ? [
    ['Get started', 'What can you help me with?'],
    ['Plan a task', 'Help me plan this task: '],
  ] : [
    ['Plan my day', 'What’s on my calendar today? Help me plan my day.'],
    ['Check messages', 'Show my latest 5 text conversations.'],
  ];
  return (
    <div className="empty-state chat-welcome">
      <Wave quiet />
      <h1 className="empty-title">{name ? greeting + ', ' + name : 'How can I help?'}</h1>
      <p className="empty-sub">What’s on your mind?</p>
      {onPrompt && <div className="starter-actions">{actions.map(([label, prompt], i) =>
        <button key={label} type="button" onClick={() => onPrompt(prompt)}
          title={agent ? undefined : 'Run with the Overwatcher'}>
          <svg width="18" height="18" viewBox="0 0 24 24" stroke="currentColor" strokeWidth="1.7" fill="none" strokeLinecap="round" aria-hidden="true">
            {agent ? <path d={i ? 'M5 6h14M5 12h14M5 18h9' : 'M3 18l6-7 4 4 8-10M15 5h6v6'} />
              : i ? <><rect x="2" y="5" width="20" height="14" rx="3"/><path d="m3 6 9 7 9-7"/></>
              : <><rect x="3" y="5" width="18" height="16" rx="3"/><path d="M3 10h18M8 3v4m8-4v4"/></>}
          </svg>{label}
        </button>
      )}</div>}
    </div>
  );
}
