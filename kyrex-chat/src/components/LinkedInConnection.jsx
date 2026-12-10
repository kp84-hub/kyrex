import React, { useEffect, useState } from 'react';
import { accountRequest } from '../lib/api.js';
import { reserveConsentWindow, consentUrl, navigateConsentWindow, closeConsentWindow } from '../lib/consentWindow.js';

const path = '/api/connections/linkedin';

export default function LinkedInConnection() {
  const [view, setView] = useState(null);
  const [busy, setBusy] = useState(false);
  const [authorize, setAuthorize] = useState('');
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    const refresh = () => accountRequest(path).then(value => {
      if (!active) return;
      setView(value);
      if (value.connected) setAuthorize('');
    }).catch(() => {});
    refresh();
    window.addEventListener('focus', refresh);
    return () => { active = false; window.removeEventListener('focus', refresh); };
  }, []);
  async function change(connection) {
    if (busy) return;
    const popup = connection ? reserveConsentWindow() : null;
    setBusy(true);
    setError('');
    setAuthorize('');
    try {
      const result = await accountRequest(path + (connection ? '/connect' : '/disconnect'), 'POST', {});
      if (connection) {
        const url = consentUrl(result.authorization_url);
        if (!navigateConsentWindow(popup, url)) setAuthorize(url);
      } else {
        setView(result);
      }
    } catch (e) {
      closeConsentWindow(popup);
      setError(e.message || 'Could not update LinkedIn.');
    } finally { setBusy(false); }
  }
  if (typeof view?.configured !== 'boolean') return null;
  if (!view.configured) return <details className="connection-card">
    <summary>LinkedIn · Setup required</summary>
    <p>Configure a LinkedIn OAuth app on Kyrex Cloud to enable posting.</p>
  </details>;
  return <details className="connection-card">
    <summary>LinkedIn · {view.connected ? 'Connected' : 'Connect to post'}</summary>
    {view.connected && <p>Posting account {view.account}</p>}
    <p>Start a review in Chat with <code>Draft a LinkedIn post:</code> followed by your post text.</p>
    <button type="button" disabled={busy} onClick={() => change(!view.connected)}>
      {view.connected ? 'Disconnect LinkedIn' : 'Connect LinkedIn'}
    </button>
    {authorize && <p><a href={authorize} target="_blank" rel="noopener noreferrer">Continue to LinkedIn</a></p>}
    {error && <p className="message-error" role="alert">{error}</p>}
  </details>;
}
