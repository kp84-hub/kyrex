import React, { useEffect, useState } from 'react';
import { accountRequest } from '../lib/api.js';

const details = {
  draft: 'Review this LinkedIn post before publishing.',
  sending: 'Publishing to LinkedIn…',
  published: 'LinkedIn confirmed your post.',
  discarded: 'Post discarded.',
  rejected: 'LinkedIn rejected the post or the connection changed. Prepare a new review when ready.',
  expired: 'This review expired or the LinkedIn connection changed.',
  unknown: 'LinkedIn did not return a verified result. Check your LinkedIn activity before preparing another post.',
};

export default function LinkedInPostCard({ id }) {
  const path = '/api/linkedin-posts/' + encodeURIComponent(id);
  const [post, setPost] = useState(null);
  const [busy, setBusy] = useState(false);
  const [tick, setTick] = useState(0);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    accountRequest(path).then(value => {
      if (active) { setPost(value); setError(''); }
    }).catch(e => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [path, tick]);
  useEffect(() => {
    if (post?.state !== 'sending' || busy || error) return;
    const timer = setTimeout(() => setTick(t => t + 1), 2500);
    return () => clearTimeout(timer);
  }, [post, busy, error, tick]);
  async function decide(decision) {
    if (busy || post?.state !== 'draft') return;
    setBusy(true);
    setError('');
    if (decision === 'publish') setPost({ ...post, state: 'sending' });
    try {
      setPost(await accountRequest(path + '/decision', 'POST', { revision: post.revision, decision }));
    } catch (e) {
      setError(e.message || 'Check the post status.');
    } finally { setBusy(false); }
  }
  return <div className="approval-card email-draft-card" aria-label="LinkedIn post review">
    <p role="status">{post ? details[post.state] : 'Loading LinkedIn review…'}</p>
    {post && <>
      <p><strong>{post.account}</strong> · {post.audience === 'connections' ? 'Connections only' : 'Public'}</p>
      <label>Post text<textarea value={post.body} readOnly rows={6} /></label>
      {post.state === 'draft' && <div className="approval-actions">
        <button className="approval-btn approve" disabled={busy} onClick={() => decide('publish')}>Publish to LinkedIn</button>
        <button className="approval-btn deny" disabled={busy} onClick={() => decide('discard')}>Discard</button>
      </div>}
      {post.url && <a href={post.url} target="_blank" rel="noopener noreferrer">View LinkedIn post</a>}
    </>}
    {error && <p className="message-error" role="alert">{error}</p>}
    {(!post || error || post.state === 'unknown') && <button className="approval-btn" disabled={busy}
      onClick={() => setTick(t => t + 1)}>Refresh status</button>}
  </div>;
}
