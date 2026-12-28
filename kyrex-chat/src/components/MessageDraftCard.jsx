import { workoutCopy } from '../lib/workoutCopy.js';
import React, { useState } from 'react';
import { preparePreviewMessage } from '../lib/api.js';
import MessageSendCard from './MessageSendCard.jsx';

function DraftHandoff({ draft, disabled }) {
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [sharing, setSharing] = useState(false);
  const [shareUnavailable, setShareUnavailable] = useState(false);
  const canShare = !shareUnavailable && typeof navigator.share === 'function';
  if (!draft.text) return null;

  const handoff = async () => {
    if (sharing) return;
    setSharing(true);
    setError('');
    setNotice('');
    try {
      if (canShare) {
        await navigator.share({ text: draft.text });
      } else {
        await navigator.clipboard.writeText(workoutCopy(draft.text));
        setNotice(`Draft copied. Paste it into ${draft.recipient} in Google Messages.`);
      }
    } catch (error) {
      if (canShare && error.name !== 'AbortError') {
        setShareUnavailable(true);
        setError('Sharing is unavailable here. Use Copy draft.');
      } else if (!canShare) {
        setError('Clipboard unavailable. Select and copy the draft text above.');
      }
    } finally {
      setSharing(false);
    }
  };

  return <>
    <button type="button" className="approval-btn" disabled={disabled || sharing} onClick={handoff}>
      {canShare ? 'Share draft' : 'Copy draft'}
    </button>
    {notice ? <p role="status">{notice}</p> : null}
    {error ? <p className="message-error" role="alert">{error}</p> : null}
  </>;
}

export default function MessageDraftCard({ conversationId, message }) {
  const [sendId, setSendId] = useState(message.message_send?.id || '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const prepare = async () => {
    if (busy) return;
    setBusy(true); setError('');
    try {
      const job = await preparePreviewMessage(conversationId, message.source_message_id || message.persisted_id || message.id);
      setSendId(job.id);
    } catch (e) {
      setError(e.message || 'Could not prepare this message.');
    } finally { setBusy(false); }
  };
  const draft = message.message_draft;
  const handoff = <DraftHandoff draft={draft} disabled={busy} />;
  return <div aria-label="Workout message preview">
    {sendId ? <MessageSendCard key={sendId} id={sendId} onPrepareAgain={prepare} draftHandoff={handoff} /> : <>
      <p>Draft for {draft.recipient}.</p>
      <div className="approval-actions message-draft-actions">
        <button className="approval-btn" disabled={busy || !conversationId} onClick={prepare}>
          {busy ? 'Preparing…' : `Prepare for ${draft.recipient}`}
        </button>
        {handoff}
      </div>
    </>}
    {error ? <p className="message-error" role="alert">{error}</p> : null}
  </div>;
}
