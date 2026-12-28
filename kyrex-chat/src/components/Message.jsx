import { workoutCopy } from '../lib/workoutCopy.js';
import PlaceParagraph, { PlaceList } from './PlaceParagraph.jsx';
import WorkResult from './WorkResult.jsx';
import React, { useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { sanitizeAssistantText } from '../lib/sanitize.js';
import BrowserVisitCard from './BrowserVisitCard.jsx';
import MessageSendCard from './MessageSendCard.jsx';
import EmailDraftCard from './EmailDraftCard.jsx';
import { GmailCleanupCard } from './GmailCleanup.jsx';
import { GmailForwardingCard } from './GmailForwarding.jsx';
import { LocalProjectCard } from './LocalProjects.jsx';
import EventSuggestionCard from './EventSuggestionCard.jsx';
import MessageDraftCard from './MessageDraftCard.jsx';
import DeveloperActivity from './DeveloperActivity.jsx';
import WorkoutReport from './WorkoutReport.jsx';
import SleepReport from './SleepReport.jsx';
import MapsLocation from './MapsLocation.jsx';
import { progressUpdates } from '../lib/progress.js';

// Flatten a react-markdown node tree into plain text (for copy buttons).
function nodeText(node) {
  if (node == null) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join('');
  if (node.props && node.props.children) return nodeText(node.props.children);
  return '';
}

// Fenced code block: language label + copy button, styled body.
function CodeBlock({ lang, className, text }) {
  const [copied, setCopied] = useState(false);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(schedule ? workoutCopy(text) : text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      /* clipboard unavailable — non-fatal */
    }
  };

  const schedule = /^(?:#L6Workout|Level 6 — (?:Visual|Incomplete) workout preview)/.test(text)
    && /^Monday \d{4}-\d{2}-\d{2} — /m.test(text);
  const differences = /^\d{4}-\d{2}-\d{2} · Weekly Six:/m.test(text);
  if (schedule || differences) {
    const rows = text.split('\n').filter(line => line.trim() && !/^(#L6Workout|🏋️ Level 6 — Workout Week)$/.test(line));
    return (
      <section aria-label="Level 6 schedule" style={{ minWidth: 0, overflowWrap: 'anywhere', whiteSpace: 'normal' }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
          <strong>{differences ? 'Source differences' : 'Level 6 · Workout week'}</strong>
          <button type="button" className="code-block-copy" onClick={copy}>
            {copied ? 'Copied' : 'Copy'}
          </button>
        </div>
        {rows.map((line, index) => {
          const day = line.match(/^(\w+) (\d{4}-\d{2}-\d{2}) — (.+)$/);
          if (!day) return <div key={index} style={{ fontSize: '0.92em' }}>{line}</div>;
          const [title, ...notes] = day[3].split(' · ');
          return (
            <div key={index} style={{ marginTop: 12, paddingTop: 10, borderTop: '1px solid #8885' }}>
              <strong>{day[1]}</strong> <time dateTime={day[2]}>{day[2]}</time>
              <div>{title}</div>
              {notes.map((note, i) => <div key={i} style={{ fontWeight: /Conflict:|no classes/i.test(note) ? 700 : 400 }}>{note}</div>)}
            </div>
          );
        })}
      </section>
    );
  }

  return (
    <div className="code-block">
      <div className="code-block-bar">
        <span className="code-block-lang">{lang || 'code'}</span>
        <button
          type="button"
          className="code-block-copy"
          onClick={copy}
          aria-label={copied ? 'Copied' : 'Copy code'}
        >
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
      <pre>
        <code className={className}>{text}</code>
      </pre>
    </div>
  );
}

const markdownComponents = {
  a: ({ node, href, children, ...props }) => {
    const external = /^https?:\/\//i.test(href || '');
    return <a {...props} href={href} target={external ? '_blank' : undefined}
      rel={external ? 'noopener noreferrer' : undefined}>{children}</a>;
  },
  pre: ({ children }) => {
    const child = Array.isArray(children) ? children[0] : children;
    const className = child?.props?.className || '';
    const match = /language-([\w-]+)/.exec(className);
    const text = nodeText(child?.props?.children);
    return (
      <CodeBlock lang={match ? match[1] : ''} className={className} text={text} />
    );
  },
};

const answerComponents = { ...markdownComponents, p: PlaceParagraph, ul: PlaceList, ol: PlaceList };

// Inline approval prompt for a Bot task's pending approval. T1 is y/n; T2
// requires the exact token (timeout otherwise denies). The reply is sent to
// the task-scoped respond endpoint, never to a global approval handler.
function ApprovalPrompt({ approval, onRespond, onApprove }) {
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  if (!approval || !approval.task_id) return null;

  const send = (text) => {
    if (!text) return;
    onRespond(approval.task_id, text);
    setValue('');
  };

  return (
    <div className="approval-card" role="status">
      <div className="approval-summary">
        <span className="approval-badge">T{approval.tier}</span>
        <span>{approval.summary || 'Approval required'}</span>
        {approval.detail ? <span className="approval-detail">{approval.detail}</span> : null}
      </div>
      {approval.tier === 2 && onApprove ? (
        <div className="approval-actions">
          <button type="button" className="approval-btn approve" disabled={busy}
            onClick={async () => {
              setBusy(true); setError('');
              try { await onApprove(approval.task_id); }
              catch (e) { setError(e.message || 'Could not approve'); }
              finally { setBusy(false); }
            }}>Approve</button>
        </div>
      ) : approval.tier === 2 ? (
        <div className="approval-actions">
          <input
            className="approval-input"
            value={value}
            onChange={(e) => setValue(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') send(value.trim());
            }}
            placeholder="Type the exact token to approve"
            aria-label="Approval token"
          />
          <button
            type="button"
            className="approval-btn approve"
            disabled={!value.trim()}
            onClick={() => send(value.trim())}
          >
            Approve
          </button>
        </div>
      ) : (
        <div className="approval-actions">
          <button
            type="button"
            className="approval-btn approve"
            onClick={() => send('y')}
          >
            Approve (y)
          </button>
          <button
            type="button"
            className="approval-btn deny"
            onClick={() => send('n')}
          >
            Deny (n)
          </button>
        </div>
      )}
      {error ? <div className="message-error">{error}</div> : null}
      <div className="approval-hint">Approvals are scoped to this task only.</div>
    </div>
  );
}

export default function Message({ message, conversationId, onRetry, isLastAssistant, onRespondApproval, onOpenConversation, onOpenBudgetWorksheet, onApproveDelegated, onRouteFromHere, onReviewDeveloperChanges }) {
  const [resolvedSuggestion, setResolvedSuggestion] = useState(null);
  const isUser = message.role === 'user';
  // Render-time guard: assistant text NEVER renders internal engine control
  // markers ([Task Complete: …], [continue], loop-detector diagnostics) even
  // if a payload slips past the transport/load sanitizers. User text is shown
  // verbatim. Free text passthrough is otherwise unchanged.
  const assistantText = isUser ? '' : sanitizeAssistantText(message.content || '');
  const events = message.developer_result ? (message.events || []).filter(event => event.kind !== 'progress') : message.events;
  const updates = progressUpdates(events);
  const active = message.streaming || ['queued', 'running', 'awaiting_approval'].includes(message.task?.status);
  const approvalPrompt = message.approval && onRespondApproval && <ApprovalPrompt
    key={message.approval.task_id}
    approval={message.approval}
    onRespond={(taskId, text) => onRespondApproval(taskId, text, message.id)}
    onApprove={message.delegated_active ? onApproveDelegated : undefined}
  />;
  if (message.calendar_suggestion?.id && resolvedSuggestion === message.calendar_suggestion.id) return null;

  return (
    <div className={`message message-${message.role}`}>
      <div className="message-body">
        {isUser && message.images?.length > 0 && <div className="message-images">
          {message.images.filter(image => /^\/api\/conversations\/[a-f0-9]{32}\/images\/[a-f0-9]{32}$/.test(image.url || '')).map((image, index) =>
            <img key={image.id} src={image.url} alt={`Uploaded image ${index + 1}`} loading="lazy" />)}
        </div>}
        {!isUser && message.workout_report ? <WorkoutReport report={message.workout_report} /> : null}
        {!isUser && message.sleep_report ? <SleepReport report={message.sleep_report} /> : null}
        {isUser ? (
          <div className="message-content message-bubble" data-message-selection>{message.content}</div>
        ) : message.developer_result ? (
          <DeveloperActivity message={message} onReview={onReviewDeveloperChanges
            ? () => onReviewDeveloperChanges(assistantText) : undefined}>
            {assistantText && <div className="message-content markdown" data-message-selection>
              {message.streaming ? <span className="streaming-text">{assistantText}</span>
                : <WorkResult text={assistantText} components={markdownComponents} />}
            </div>}
            {approvalPrompt}
          </DeveloperActivity>
        ) : (
          <div className="message-content markdown" data-message-selection>
            {message.streaming ? (
              <span className="streaming-text">{assistantText}</span>
            ) : (
              <ReactMarkdown remarkPlugins={[remarkGfm]} components={answerComponents}>
                {assistantText}
              </ReactMarkdown>
            )}
          </div>
        )}
        {!isUser && /^bv-[a-f0-9]{24}$/.test(message.browser_visit || '')
          ? <BrowserVisitCard reference={message.browser_visit} /> : null}
        {!isUser && message.email_draft?.id ? <EmailDraftCard id={message.email_draft.id} /> : null}
        {!isUser && message.gmail_cleanup?.id ? <GmailCleanupCard id={message.gmail_cleanup.id} /> : null}
        {!isUser && message.gmail_forwarding?.id ? <GmailForwardingCard id={message.gmail_forwarding.id} /> : null}
        {!isUser && message.local_project?.id ? <LocalProjectCard id={message.local_project.id} /> : null}
        {!isUser && message.calendar_suggestion?.id ? <EventSuggestionCard id={message.calendar_suggestion.id} onResolved={setResolvedSuggestion} /> : null}
        {!isUser && !message.streaming && isLastAssistant && onRouteFromHere
          && message.maps_route?.status === 'needs_origin' && typeof message.maps_route.request === 'string'
          ? <MapsLocation request={message.maps_route.request} conversationId={conversationId} onRouteFromHere={onRouteFromHere} /> : null}
        {!isUser && message.message_draft
          ? <MessageDraftCard conversationId={conversationId} message={message} />
          : !isUser && message.message_send?.id ? <MessageSendCard id={message.message_send.id} /> : null}
        {!isUser && message.delegation_result?.conversation_id && onOpenConversation
          ? <button type="button" className="delegated-chat-link"
            onClick={() => onOpenConversation(message.delegation_result.conversation_id)}>
            Open {message.delegation_result.bot_name || 'Bot'} chat
          </button> : null}
        {!isUser && !message.streaming && onOpenBudgetWorksheet
          && /^[a-f0-9]{32}$/.test(message.budget_worksheet?.conversation_id || '')
          ? <button type="button" className="delegated-chat-link"
            onClick={() => onOpenBudgetWorksheet(message.budget_worksheet.conversation_id)}>
            Open budget worksheet
          </button> : null}
        {message.task && !message.developer_result && (
          <div className="message-task">
            <span className={`task-dot task-${message.task.status}`} aria-hidden="true" />
            <span>{message.coordinator_status === 'running' ? 'Kyrex is still working'
              : message.task.status === 'unknown' ? 'Task status unavailable' : `Task ${message.task.status}`}</span>
          </div>
        )}
        {events?.length > 0 && (
          <div className="message-events">
            {active && updates.length ? <div className="event-line event-progress" role="status" aria-live="polite">
              {message.task?.status === 'awaiting_approval' ? 'Waiting for your approval.' : updates.at(-1)}
            </div> : null}
            {updates.length ? <details className="message-activity">
              <summary>Activity ({updates.length})</summary>
              {updates.map((text, index) => <div key={index} className="event-line">{text}</div>)}
            </details> : null}
            {events.map((ev, i) => {
              if (ev.kind === 'progress') {
                return null;
              }
              if (ev.kind === 'approval_request' && !(message.developer_result && approvalPrompt)) {
                return (
                  <div key={i} className="event-line event-approval">
                    Approval requested (T{ev.tier}): {ev.summary}
                  </div>
                );
              }
              if (ev.kind === 'approval_result') {
                return (
                  <div key={i} className="event-line event-approval-result">
                    → {ev.decision}
                  </div>
                );
              }
              return null;
            })}
          </div>
        )}
        {!message.developer_result && approvalPrompt}
        {message.cancelled && (
          <div className="message-cancelled" role="status">
            Stopped — partial response kept
          </div>
        )}
        {message.error && <div className="message-error">{message.error}</div>}
        {message.connection_interrupted && <div className="message-cancelled" role="status">
          Chat stopped receiving updates. Checking the existing task; no new task will be started.
        </div>}
        {message.task_recovery && !message.connection_interrupted && <div className="message-cancelled" role="status">
          Checking the existing task’s saved result; no new task will be started.
        </div>}
        {(message.error || message.connection_interrupted || message.task_recovery) && isLastAssistant && !message.streaming && onRetry && (
          <button type="button" className="retry-btn" onClick={onRetry}>
            {message.coordinator_turn || message.connection_interrupted || message.task_recovery ? 'Check status' : 'Retry'}
          </button>
        )}
        {message.streaming && !message.content && !message.developer_result && (
          <span className="typing-dots" aria-label="Kyrex is responding">
            <span /><span /><span />
          </span>
        )}
      </div>
    </div>
  );
}
