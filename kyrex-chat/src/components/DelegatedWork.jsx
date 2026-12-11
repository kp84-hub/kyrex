import React, { useEffect, useRef, useState } from 'react';
import WorkResult from './WorkResult.jsx';
import { progressUpdates } from '../lib/progress.js';
import {
  delegationApprovalOf,
  hasDeveloperTarget,
  isTerminalDelegation,
  readDismissedDelegations,
  writeDismissedDelegations,
  withDismissedDelegation,
  visibleDelegations,
  taskReplyPending,
} from '../lib/delegations.js';

const STATUS_LABEL = {
  queued: 'Queued',
  running: 'Running',
  awaiting_approval: 'Awaiting approval',
  done: 'Done',
  failed: 'Failed',
  cancelled: 'Cancelled',
  rejected: 'Rejected',
};

function targetName(delegation) {
  return delegation.target_bot_name || delegation.target_bot_id || 'target Bot';
}

function TaskReplies({ task, onReply }) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const attempt = useRef(null);
  const replies = task.task_replies || [];
  const pending = replies.some(taskReplyPending);
  const submit = async event => {
    event.preventDefault();
    const message = text.trim();
    if (!message || busy || pending || !onReply) return;
    if (attempt.current?.text !== message) {
      attempt.current = { text: message, id: crypto.randomUUID().replaceAll('-', '') };
    }
    setBusy(true); setError('');
    try {
      await onReply(task.delegation_id, task.task_id, attempt.current.id, message);
      attempt.current = null;
      setText(''); setOpen(false);
    } catch (failure) {
      setError(failure.message || 'Could not save the reply.');
    } finally {
      setBusy(false);
    }
  };
  return <div className="delegated-task-replies">
    {replies.map(reply => <div key={reply.id} className="delegated-work-summary">
      <strong>You:</strong> {reply.text}
      {taskReplyPending(reply)
        ? <p role="status">{task.status === 'done' ? 'Preparing reply…' : 'Waiting for the selected research to finish…'}</p>
        : <p>{reply.answer || 'This reply could not finish.'}</p>}
    </div>)}
    {task.can_reply_to_task && onReply && !pending && !open &&
      <button type="button" className="approval-btn" onClick={() => setOpen(true)}>Reply to task</button>}
    {open && <form className="email-automation-form" onSubmit={submit}>
      <label>Reply to this research<textarea value={text} maxLength={2000} disabled={busy}
        onChange={event => setText(event.target.value)} /></label>
      <div className="approval-actions">
        <button type="submit" className="approval-btn" disabled={!text.trim() || busy || pending || !task.can_reply_to_task}>
          {busy ? 'Saving reply…' : 'Send reply'}</button>
        <button type="button" className="approval-btn" disabled={busy} onClick={() => setOpen(false)}>Cancel</button>
      </div>
      {error && <p role="alert">{error}</p>}
    </form>}
  </div>;
}

export default function DelegatedWork({
  delegations,
  conversationId,
  onRespondApproval,
  onApproveDelegated,
  onCancelTask,
  onTakeOver,
  onReply,
  onOpenConversation,
}) {
  const rows = Array.isArray(delegations) ? delegations : [];
  const [busyTask, setBusyTask] = useState('');
  const [tokens, setTokens] = useState({});
  const [error, setError] = useState('');
  // Completed-work acknowledgements are persisted per conversation, so a
  // dismissal survives a browser refresh instead of resetting with the mount.
  const [dismissed, setDismissed] = useState(() =>
    readDismissedDelegations(conversationId)
  );

  // Each conversation keeps its own acknowledgement set: switching the active
  // conversation re-reads the store under THAT conversation's key.
  useEffect(() => {
    setDismissed(readDismissedDelegations(conversationId));
  }, [conversationId]);

  // Acknowledge a terminal row and persist it. Only terminal rows are ever
  // recorded (withDismissedDelegation enforces that), so live work can never
  // be hidden by acknowledgement.
  const dismiss = (delegation) => {
    const next = withDismissedDelegation(dismissed, delegation);
    if (next.size === dismissed.size) return;
    writeDismissedDelegations(conversationId, next);
    setDismissed(next);
  };

  const visibleRows = visibleDelegations(rows, dismissed);
  if (visibleRows.length === 0) return null;

  const respond = async (approval, text) => {
    if (!approval || !text || !onRespondApproval || busyTask) return;
    setBusyTask(approval.task_id);
    setError('');
    try {
      await onRespondApproval(approval.task_id, text,
        ...(approval.approval_id ? [approval.approval_id] : []));
    } catch (e) {
      setError(String((e && e.message) || 'Could not record approval'));
    } finally {
      setBusyTask('');
    }
  };

  // Delegated T2 Approve: name the ONE task; the backend resolves its stored
  // token host-side. The token is never typed here, sent, or rendered.
  const approve = async ({ task_id: taskId, approval_id: approvalId }) => {
    if (!taskId || !onApproveDelegated || busyTask) return;
    setBusyTask(taskId);
    setError('');
    try {
      await onApproveDelegated(taskId, ...(approvalId ? [approvalId] : []));
    } catch (e) {
      setError(String((e && e.message) || 'Could not approve'));
    } finally {
      setBusyTask('');
    }
  };


  const cancel = async (taskId) => {
    if (!taskId || !onCancelTask || busyTask) return;
    setBusyTask(taskId);
    setError('');
    try {
      await onCancelTask(taskId);
    } catch (e) {
      setError(String((e && e.message) || 'Could not cancel task'));
    } finally {
      setBusyTask('');
    }
  };

  // Routine read-only lookups share one collapsed disclosure. Work needing
  // action stays outside it so failures, approvals and other Bot work are visible.
  const isRoutine = (d) => ['gmail', 'browser'].includes(d.executor_prefix)
    && ['queued', 'running', 'done'].includes(d.status) && !d.error && !d.approval;
  const routineRows = visibleRows.filter(isRoutine);
  const isFinished = d => isTerminalDelegation(d.status) && !d.task_replies?.some(taskReplyPending);
  const finishedRows = visibleRows.filter(d => !isRoutine(d) && isFinished(d));
  const attentionRows = visibleRows.filter(d => !isRoutine(d) && !isFinished(d));
  const active = routineRows.some((d) => d.status !== 'done');
  const onlyEmail = routineRows.every((d) => d.executor_prefix === 'gmail');
  const activityLabel = active
    ? (onlyEmail ? 'Checking email…' : 'Checking sources…')
    : (onlyEmail ? 'Email activity' : 'Research activity');

  const renderRow = (d) => {
    const status = String(d.status || 'unknown');
    const label = STATUS_LABEL[status] || status;
    const approval = delegationApprovalOf(d);
    const updates = progressUpdates((d.progress || []).map(payload => ({ kind: 'progress', payload })));
    const token = approval ? (tokens[approval.task_id] || '') : '';
    const compactDeveloper = hasDeveloperTarget(d) && onOpenConversation;
    const terminal = isTerminalDelegation(status);
    const update = d.reply_pending ? 'Preparing the result…' : status === 'awaiting_approval' ? 'Waiting for your approval.'
      : status === 'running' ? updates.at(-1) || (compactDeveloper ? 'Working in the repository…' : 'Working…') : label;
    return (
      <li key={d.delegation_id} className="delegated-work-item">
        <div className={compactDeveloper ? 'developer-delegation-line' : 'delegated-work-head'}>
          {compactDeveloper ? (
            <>
              <span role={terminal && !d.reply_pending ? undefined : 'status'}>
                <strong>{d.target_bot_name || 'Developer Bot'}</strong> · {update}
              </span>
              <button type="button" className="delegated-chat-link"
                onClick={() => onOpenConversation(d.target_conversation_id)}>
                Open {d.target_bot_name || 'Developer Bot'}
              </button>
            </>
          ) : <span role={isFinished(d) ? undefined : 'status'}>
            <strong>{targetName(d)}</strong> · {update}
          </span>}
          {terminal ? (
            // Every terminal row (done / failed / cancelled / rejected)
            // carries an actionable Done/Close control so the owner can
            // acknowledge and persistently hide it. Only the persisted
            // localStorage acknowledgement is touched — the backend task
            // and audit history are never deleted.
            <button
              type="button"
              className={`delegated-work-status delegated-work-dismiss status-${status}`}
              aria-label={`Dismiss ${label.toLowerCase()} ${targetName(d)} delegation`}
              onClick={() => dismiss(d)}
            >{compactDeveloper ? 'Dismiss' : status === 'done' ? 'Done' : 'Close'}</button>
          ) : null}
        </div>
        {d.taken_over ? <div className="delegated-work-task">Managed by Overwatcher</div> : null}
        {!compactDeveloper && updates.length ? <details className="message-activity">
          <summary>Activity ({updates.length})</summary>
          {updates.map((text, index) => <div key={index} className="event-line">{text}</div>)}
        </details> : null}
        {!compactDeveloper && !['browser', 'gmail'].includes(d.executor_prefix) && d.text
          ? d.text.length > 160
            ? <details className="message-activity delegated-task-details">
              <summary>Task details</summary>
              <div className="delegated-work-task">{d.text}</div>
            </details>
            : <div className="delegated-work-task">{d.text}</div> : null}
        {['queued', 'running', 'awaiting_approval'].includes(status)
          && d.task_id
          && (onCancelTask || onTakeOver) ? (
          <div className="approval-actions delegated-work-cancel-actions">
            {onTakeOver && !d.taken_over ? <button
              type="button"
              className="approval-btn"
              disabled={Boolean(busyTask)}
              onClick={() => onTakeOver(d.task_id)}
            >Take over</button> : null}
            {onCancelTask ? <button
              type="button"
              className="approval-btn deny"
              disabled={busyTask === d.task_id}
              onClick={() => cancel(d.task_id)}
            >{busyTask === d.task_id ? 'Cancelling…' : 'Cancel task'}</button> : null}
          </div>
        ) : null}
        {approval && onRespondApproval ? (
          <div className="approval-card" role="status">
            <div className="approval-summary">
              <span className="approval-badge">T{approval.tier}</span>
              <span>{approval.summary || 'Approval required'}</span>
              {approval.detail
                ? <span className="approval-detail">{approval.detail}</span>
                : null}
            </div>
            {approval.tier === 2 ? (
              <div className="approval-actions">
                <input
                  className="approval-input"
                  value={token}
                  onChange={(e) => setTokens((old) => ({
                    ...old, [approval.task_id]: e.target.value,
                  }))}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') respond(approval, token.trim());
                  }}
                  placeholder="Optional: exact token, to reply manually"
                  aria-label="Delegated approval manual reply"
                />
                <button
                  type="button"
                  className="approval-btn approve"
                  disabled={busyTask === approval.task_id
                    || (!onApproveDelegated && !token.trim())}
                  onClick={() => (onApproveDelegated
                    ? approve(approval)
                    : respond(approval, token.trim()))}
                >Approve</button>
              </div>
            ) : (
              <div className="approval-actions">
                <button
                  type="button"
                  className="approval-btn approve"
                  disabled={busyTask === approval.task_id}
                  onClick={() => respond(approval, 'y')}
                >Approve (y)</button>
                <button
                  type="button"
                  className="approval-btn deny"
                  disabled={busyTask === approval.task_id}
                  onClick={() => respond(approval, 'n')}
                >Deny (n)</button>
              </div>
            )}
            <div className="approval-hint">
              Your reply is scoped to this delegated task only.
            </div>
          </div>
        ) : null}
        {compactDeveloper ? null : ['browser', 'gmail'].includes(d.executor_prefix) && (d.text || d.result_summary) ? (
          <details className="delegated-work-research">
            <summary>{d.executor_prefix === 'gmail' ? 'Email search details' : 'Research details'}</summary>
            {d.text ? <div className="delegated-work-task">{d.text}</div> : null}
            {d.result_summary ? <div className="delegated-work-summary">{d.result_summary}</div> : null}
          </details>
        ) : d.target_conversation_id && onOpenConversation
          ? <button type="button" className="delegated-chat-link"
            onClick={() => onOpenConversation(d.target_conversation_id)}>
            Open {d.target_bot_name || targetName(d)} chat
          </button>
          : d.result_summary
          ? <div className="delegated-work-summary">{['developer', 'repo'].includes(d.executor_prefix)
            ? <WorkResult text={d.result_summary} /> : d.result_summary}</div>
          : null}
        {(d.can_reply_to_task || d.task_replies?.length > 0) &&
          <TaskReplies key={d.task_id} task={d} onReply={onReply} />}
        {(status === 'rejected' || status === 'failed' || status === 'cancelled')
          && d.error
          ? <div className="delegated-work-error">{d.error}</div>
          : null}
      </li>
    );
  };

  return (
    <section className="delegated-work" aria-label="Delegated work">
      {attentionRows.length > 0 ? (
        <ul className="delegated-work-list">{attentionRows.map(renderRow)}</ul>
      ) : null}
      {finishedRows.length > 0 ? (
        <details key={`${conversationId}-finished`} className="delegated-work-research">
          <summary>Delegated activity · {finishedRows.length} finished</summary>
          <ul className="delegated-work-list">{finishedRows.map(renderRow)}</ul>
        </details>
      ) : null}
      {routineRows.length > 0 ? (
        <details key={conversationId} className="delegated-work-research">
          <summary>{activityLabel} · {routineRows.length} {routineRows.length === 1 ? 'check' : 'checks'}</summary>
          <ul className="delegated-work-list">{routineRows.map(renderRow)}</ul>
        </details>
      ) : null}
      {error ? <div className="delegated-work-error">{error}</div> : null}
    </section>
  );
}
