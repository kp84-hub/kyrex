import React, { useEffect, useState } from 'react';
import { accountRequest } from '../lib/api.js';

const base = '/api/local-projects';

export function LocalProjectsSettings() {
  const [name, setName] = useState('');
  const [projects, setProjects] = useState([]);
  const [code, setCode] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function refresh() {
    try {
      const data = await accountRequest(base);
      setProjects(data.projects);
      setError('');
    } catch (err) { setError(err.message); }
  }

  async function pair(event) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      const result = await accountRequest(base + '/pairing', 'POST', { name });
      setCode(result);
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  async function disconnect(project) {
    setBusy(true);
    setError('');
    try {
      const data = await accountRequest(base + '/projects/' + encodeURIComponent(project.id) + '/disconnect', 'POST', {});
      setProjects(data.projects);
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  return <details className="connection-card" aria-label="Local Projects"
    onToggle={event => { if (event.currentTarget.open) refresh(); }}>
    <summary>Local Projects</summary>
    <p>Pair one folder at a time with the Kyrex runner in WSL. The folder path stays on your PC. Requests to explain or edit a file share its text with your selected Chat model.</p>
    <form onSubmit={pair} className="voice-settings">
      <label>Project name<input value={name} maxLength={48} required onChange={event => setName(event.target.value)}
        placeholder="Harper AI" /></label>
      <div className="connection-actions">
        <button className="connection-btn" type="submit" disabled={busy || !name.trim()}>Create pairing code</button>
        <button className="connection-btn secondary" type="button" onClick={refresh}>Refresh projects</button>
      </div>
    </form>
    {code && <section aria-label="Pairing code">
      <p>Enter this code at the runner’s prompt within 10 minutes.</p>
      <code style={{ overflowWrap: 'anywhere' }}>{code.code}</code>
      <p>From the Kyrex checkout on your PC, run <code>python3 kyrex-cloud/local_project_agent.py /path/to/project --pair</code>. Add <code>--allow-edits</code> for changes you approve in Chat.</p>
      <button type="button" className="connection-btn secondary" onClick={() => setCode(null)}>Hide pairing code</button>
    </section>}
    {projects.map(project => <article className="email-account-row" key={project.id}>
      <strong>{project.name}</strong>
      <span>{project.online ? (project.allow_edits ? 'Online · reviewed edits' : 'Online · read only') : 'Offline'}</span>
      <p><code>Local project {project.name}: read index.html</code></p>
      <button type="button" className="connection-btn secondary" disabled={busy}
        onClick={() => disconnect(project)}>Disconnect {project.name}</button>
    </article>)}
    {error && <p role="alert" className="message-error">{error}</p>}
  </details>;
}

const descriptions = {
  queued: 'Waiting for your PC to apply the edit.',
  running: 'Your PC is processing the approved edit.',
  unknown: 'The PC could not confirm the write. Read the current file before requesting another change.',
  expired: 'This local file request expired. Prepare a fresh read or edit.',
  failed: 'The local file request ended. Check the project connection.',
  cancelled: 'This local file request was cancelled.',
};

export function LocalProjectCard({ id }) {
  const [view, setView] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const path = base + '/reviews/' + encodeURIComponent(id);

  useEffect(() => {
    let live = true;
    let timeout;
    async function load() {
      try {
        const value = await accountRequest(path);
        if (!live) return;
        setView(value);
        if (['queued', 'running'].includes(value.state)) timeout = setTimeout(load, 1400);
      } catch (err) {
        if (live) setError(err.message);
      }
    }
    load();
    return () => { live = false; clearTimeout(timeout); };
  }, [path, refresh]);

  async function approve() {
    if (busy || !view?.revision) return;
    setBusy(true);
    setError('');
    try {
      setView(await accountRequest(path + '/approve', 'POST', { revision: view.revision }));
      setRefresh(value => value + 1);
    } catch (err) {
      setError(err.message);
      setRefresh(value => value + 1);
    } finally { setBusy(false); }
  }

  return <div className="approval-card" aria-label="Local project file" style={{ overflowWrap: 'anywhere' }}>
    {view && <>
      <strong>{view.project} · {view.path}</strong>
      {view.state === 'read' && <details>
        <summary>View file</summary>
        <pre style={{ maxHeight: 320, overflow: 'auto' }} aria-label="File contents">{view.text}</pre>
      </details>}
      {view.state === 'review' && <>
        <p>{view.summary}</p>
        <pre style={{ maxHeight: 340, overflow: 'auto' }} aria-label="Proposed change">{view.diff}</pre>
        <div className="approval-actions">
          <button type="button" className="approval-btn approve" disabled={busy} onClick={approve}>Apply reviewed edit</button>
        </div>
      </>}
      {(view.detail || descriptions[view.state]) && <p role="status">{view.detail || descriptions[view.state]}</p>}
    </>}
    {error && <>
      <p role="alert" className="message-error">{error}</p>
      <button type="button" className="approval-btn" onClick={() => { setError(''); setRefresh(value => value + 1); }}>Refresh request</button>
    </>}
  </div>;
}
