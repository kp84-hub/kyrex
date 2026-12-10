import React, {useEffect, useState} from 'react';
import {getBrowserVisit} from '../lib/api.js';
import PrivateBrowserReconnect from './PrivateBrowserReconnect.jsx';

export default function BrowserVisitCard({reference}) {
  const [visit, setVisit] = useState(null);
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    let timer;
    setVisit(null);
    setError('');
    async function check() {
      try {
        const next = await getBrowserVisit(reference);
        if (!active) return;
        setVisit(next);
        setError('');
        if (['pending', 'executing'].includes(next.status)) timer = setTimeout(check, 1800);
      } catch (err) {
        if (!active) return;
        setError(err.message || 'Could not load this browser page.');
        if (!err.status || err.status >= 500) timer = setTimeout(check, 5000);
      }
    }
    check();
    return () => { active = false; clearTimeout(timer); };
  }, [reference]);

  if (error) return <p role="alert" className="message-error">{error}</p>;
  if (!visit) return <p role="status">Loading browser page…</p>;
  const waiting = ['pending', 'executing'].includes(visit.status);
  const page = visit.page;
  return <section className="browser-visit-card" aria-label="Browser page">
    <p><strong>{page?.title || 'Website'}</strong><br />{page?.url || visit.url}</p>
    {visit.message && <p role="status">{visit.message}</p>}
    {page?.excerpt ? <details>
      <summary>Read page text</summary>
      <p style={{whiteSpace: 'pre-wrap'}}>{page.excerpt}</p>
      <p>Say “Summarize this page” or “Ask this page: your question”.</p>
    </details> : null}
    {page?.links.length ? <>
      <ol>{page.links.map(link => <li key={link.url}>
        <span>{link.label || link.url}</span>{link.label ? <small>{link.url}</small> : null}
      </li>)}</ol>
      <p>To follow a link on your latest browser page, say “Follow browser link 1” with its number.</p>
    </> : null}
    {!waiting && visit.viewer_available ? <PrivateBrowserReconnect
      botId={visit.bot_id} url={visit.url} available visitReference={reference} /> : null}
  </section>;
}
