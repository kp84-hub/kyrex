import React, { useEffect, useState } from 'react';
import { accountRequest } from '../lib/api.js';
import { reserveConsentWindow, consentUrl, navigateConsentWindow, closeConsentWindow } from '../lib/consentWindow.js';

const base = '/api/gmail-forwarding';

export function GmailForwardingSettings() {
  const [view, setView] = useState(null);
  const [consent, setConsent] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function refresh() {
    setError('');
    try {
      const next = await accountRequest(base);
      setView(next);
      setConsent(current => current && next.revision === current.revision ? current : null);
    } catch (err) {
      setError(err.message);
    }
  }

  useEffect(() => {
    window.addEventListener('focus', refresh);
    return () => window.removeEventListener('focus', refresh);
  }, []);

  async function connect() {
    const popup = reserveConsentWindow();
    setBusy(true);
    setError('');
    try {
      const next = await accountRequest(base + '/connect', 'POST', {});
      const url = consentUrl(next.authorization_url);
      navigateConsentWindow(popup, url);
      setConsent({ url, revision: view?.revision });
    } catch (err) {
      closeConsentWindow(popup);
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function disconnect() {
    setBusy(true);
    setError('');
    try {
      setView(await accountRequest(base + '/disconnect', 'POST', {}));
      setConsent(null);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return <details className="connection-card" aria-label="Gmail forwarding"
    onToggle={event => { if (event.currentTarget.open) refresh(); }}>
    <summary>Gmail forwarding{view?.connected ? ` · ${view.mailbox}` : ''}</summary>
    <p>Authorize Gmail filter settings separately. Kyrex checks the mailbox identity and creates forwarding rules after your approval.</p>
    {view?.connected ? <>
      <p>Connected as <strong>{view.mailbox}</strong>.</p>
      {view.destinations.length > 0 ?
        <ul aria-label="Verified forwarding addresses">{view.destinations.map(address => <li key={address}>{address}</li>)}</ul> :
        <p>Verify a forwarding address in Gmail to get started.</p>}
    </> : view && <p>Gmail forwarding is disconnected.</p>}
    <p>In Gmail settings, add and verify your destination under Forwarding and POP/IMAP. Keep inbox-wide forwarding off for sender-specific rules. <a href="https://support.google.com/mail/answer/10957" target="_blank" rel="noreferrer">Gmail forwarding setup</a></p>
    <div className="connection-actions">
      <button type="button" className="connection-btn secondary" disabled={busy} onClick={connect}>
        {view?.connected ? 'Reconnect Gmail forwarding' : 'Connect Gmail forwarding'}
      </button>
      <button type="button" className="connection-btn secondary" disabled={busy} onClick={refresh}>Refresh status</button>
      {view?.connected && <button type="button" className="connection-btn secondary" disabled={busy} onClick={disconnect}>Disconnect Kyrex</button>}
    </div>
    {consent && <p>Finish authorizing, then refresh status. <a href={consent.url} target="_blank" rel="noreferrer">Continue with Google</a></p>}
    <p>Try “Forward new emails from sender@example.com to destination@example.com.” Manage active rules under Filters and Blocked Addresses in Gmail. They continue to run after Kyrex disconnects.</p>
    {error && <p role="alert" className="message-error">{error}</p>}
  </details>;
}

const pending = new Set(['queued', 'running', 'awaiting_approval']);
const messages = {
  queued: 'Preparing the rule.',
  running: 'Checking the rule with Gmail.',
  awaiting_approval: 'Only new mail matching this sender will be forwarded. Gmail keeps the original.',
  cancelled: 'The forwarding review was cancelled.',
  failed: 'The forwarding review ended before Gmail confirmed a filter.',
  unknown: 'Gmail may have received the rule. Check Filters and Blocked Addresses before trying again.',
};

export function GmailForwardingCard({ id }) {
  const [view, setView] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const path = base + '/reviews/' + encodeURIComponent(id);
  const state = view?.state;

  useEffect(() => {
    let active = true;
    let timer;
    async function load() {
      try {
        const next = await accountRequest(path);
        if (!active) return;
        setView(next);
        if (pending.has(next.state)) timer = setTimeout(load, 1800);
      } catch (err) {
        if (active) setError(err.message);
      }
    }
    load();
    return () => { active = false; clearTimeout(timer); };
  }, [path, refresh]);

  async function decide(approve) {
    if (busy || !view?.approval_id) return;
    setBusy(true);
    setError('');
    try {
      const next = await accountRequest(path + '/decision', 'POST', {
        approval_id: view.approval_id,
        approve,
      });
      setView(next);
      setRefresh(value => value + 1);
    } catch (err) {
      setError(err.message);
      setRefresh(value => value + 1);
    } finally {
      setBusy(false);
    }
  }

  return <div className="approval-card" aria-label="Gmail forwarding review" style={{ overflowWrap: 'anywhere' }}>
    <strong>Gmail forwarding rule</strong>
    {view && <>
      <dl>
        <dt>Gmail mailbox</dt><dd>{view.mailbox}</dd>
        <dt>Sender to match</dt><dd>{view.sender}</dd>
        <dt>Forward to</dt><dd>{view.destination}</dd>
      </dl>
      <p role="status">{view.detail || messages[state]}</p>
      {state === 'awaiting_approval' && view.approval_id && <div className="approval-actions">
        <button type="button" className="approval-btn approve" disabled={busy} onClick={() => decide(true)}>Create forwarding filter</button>
        <button type="button" className="approval-btn deny" disabled={busy} onClick={() => decide(false)}>Cancel</button>
      </div>}
    </>}
    {error && <>
      <p role="alert" className="message-error">{error}</p>
      <button type="button" className="approval-btn" onClick={() => { setError(''); setRefresh(value => value + 1); }}>Refresh review</button>
    </>}
  </div>;
}
