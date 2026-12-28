import React, { useEffect, useState } from 'react';
import { eventReviewRequest } from '../lib/api.js';

const initial = { family_organizer: '', organizer_name: '', child_terms: '', trusted_sender: '', enabled: false, emails: true, messages: false, bot_id: '', interval_seconds: 3600 };
const sourceStatus = {
  checked: 'Checked',
  partial: 'Partially checked',
  retry: 'Will retry',
  reconnect: 'Reconnect needed',
  resave: 'Save settings again',
  sync: 'Sync needed',
};
export default function EventReviewSettings({ onOpenConversation }) {
  const [view, setView] = useState(null), [form, setForm] = useState(initial);
  const [busy, setBusy] = useState(false), [error, setError] = useState(''), [notice, setNotice] = useState('');
  const [reload, setReload] = useState(0);
  const accept = value => {
    const settings = { family_organizer: '', organizer_name: '', child_terms: '', trusted_sender: '', ...value?.settings };
    if (!settings || Object.keys(initial).some(key => typeof settings[key] !== typeof initial[key])
      || ![3600, 7200, 21600, 86400].includes(settings.interval_seconds)
      || !Array.isArray(value.bots) || value.bots.some(bot => !bot || typeof bot.id !== 'string' || typeof bot.name !== 'string')) {
      throw new Error('Event review settings could not be loaded. Try again.');
    }
    // Validate before storing either state value: a failed response must not
    // leave an invalid view that crashes the surrounding provider settings.
    const fields = Object.fromEntries(Object.keys(initial).map(key => [key, settings[key]]));
    setView(value);
    setForm(fields);
  };
  useEffect(() => {
    let alive = true;
    eventReviewRequest().then(value => { if (alive) accept(value); }).catch(e => { if (alive) setError(e.message); });
    return () => { alive = false; };
  }, [reload]);
  useEffect(() => {
    if (!view?.scan_pending) return;
    let active = true;
    const timer = setTimeout(() => {
      eventReviewRequest().then(value => { if (active) setView(value); })
        .catch(e => { if (active) { setError(e.message); setView(previous => ({ ...previous, scan_pending: false })); } });
    }, 3500);
    return () => { active = false; clearTimeout(timer); };
  }, [view]);
  const scanNow = async () => {
    if (busy || view?.scan_pending) return;
    setBusy(true); setError(''); setNotice('');
    try { setView(await eventReviewRequest('/scan', 'POST')); }
    catch (e) { setError(e.message); }
    finally { setBusy(false); }
  };
  const save = async event => {
    event.preventDefault(); if (busy) return;
    setBusy(true); setError(''); setNotice('');
    try { accept(await eventReviewRequest('', 'PUT', form)); setNotice(form.enabled ? 'Event review enabled. The first check will start shortly.' : 'Event review paused.'); }
    catch (e) { setError(e.message); }
    finally { setBusy(false); }
  };
  return <section className="email-automation-settings" aria-label="Calendar event review">
    <div className="email-automation-heading"><div><h3>Calendar event review</h3>
      <p>Find events in selected inboxes and synced phone messages, then review suggestions or set up automatic additions.</p>
    </div><span className="email-automation-status">{view ? (view.settings.enabled ? 'Enabled' : 'Paused') : error ? 'Unavailable' : 'Loading…'}</span></div>
    {view && <form className="email-automation-form" onSubmit={save}>
      <label><span><input type="checkbox" checked={form.enabled} disabled={busy} onChange={e => setForm({ ...form, enabled: e.target.checked })} /> Enable event review</span></label>
      <label><span><input type="checkbox" checked={form.emails} disabled={busy} onChange={e => setForm({ ...form, emails: e.target.checked })} /> Selected email accounts</span></label>
      <label><span><input type="checkbox" checked={form.messages} disabled={busy} onChange={e => setForm({ ...form, messages: e.target.checked })} /> Synced phone messages</span></label>
      <label>Review with<select value={form.bot_id} disabled={busy} onChange={e => setForm({ ...form, bot_id: e.target.value })}>
        <option value="">Choose a running Bot</option>{view.bots.map(bot => <option key={bot.id} value={bot.id}>{bot.name}</option>)}
      </select></label>
      {form.emails && <label>Automatically add forwarded invites from
        <input type="email" placeholder="Optional sender address" autoComplete="off" disabled={busy}
          value={form.trusted_sender || ''} onChange={e => setForm({ ...form, trusted_sender: e.target.value })} />
        <small>Saving an address authorizes new, verified forwards with a single supported calendar attachment in selected Gmail inboxes. Kyrex adds clear events to your selected calendar without asking and alerts you about additions and conflicts. Clear this field to turn it off.</small>
      </label>}
      <label>Family organizer email
        <input type="email" autoComplete="off" disabled={busy} placeholder="Optional Outlook address"
          value={form.family_organizer} onChange={e => setForm({ ...form, family_organizer: e.target.value })} />
        <small>Checks new or updated invitations on your primary Google calendar for the next 180 days. Alerts only. No RSVP or calendar changes. Leave inboxes and messages unchecked for calendar-only monitoring.</small>
      </label>
      {form.family_organizer && <>
        <label>🔴 Organizer name<input maxLength={30} disabled={busy} value={form.organizer_name}
          onChange={e => setForm({ ...form, organizer_name: e.target.value })} /></label>
        <label>🟣 Child name, then optional keywords<input maxLength={200} disabled={busy} value={form.child_terms}
          placeholder="Alex, dance, school" onChange={e => setForm({ ...form, child_terms: e.target.value })} />
          <small>Child terms take priority. Family, everyone or all of us in the title means 🟢 Family. Other invites use the organizer name. Conflicts are checked against busy events on your primary calendar.</small>
        </label>
      </>}
      <label>Check frequency<select value={form.interval_seconds} disabled={busy} onChange={e => setForm({ ...form, interval_seconds: Number(e.target.value) })}>
        <option value={3600}>Hourly</option><option value={7200}>Every 2 hours</option><option value={21600}>Every 6 hours</option><option value={86400}>Daily</option>
      </select></label>
      <p className="email-automation-note">The first scan checks messages received in the previous 24 hours. Later checks use recent content, without repeating dismissed suggestions. Scans use your selected Bot’s model.</p>
      <p className="email-automation-note">Phone coverage is limited to synced text: up to 100 messages from 10 recent conversations. Attachments and browser-only Messages connections are excluded. Keep your phone synced.</p>
      <p className="email-automation-note">Times use {view.timezone}. Missing times need your input. If you switch inboxes or calendars, save these settings again.</p>
      <button type="submit" className="send-btn" disabled={busy}>{busy ? 'Saving…' : 'Save event review'}</button>
    </form>}
    {view?.settings.enabled && (view.settings.emails || view.settings.messages) && !view.calendar_bound && <p>Connect Google Calendar and save Event Review again before approving additions. Inbox scanning is available.</p>}
    {view?.settings.enabled && <button type="button" disabled={busy || view.scan_pending} onClick={scanNow}>
      {view.scan_pending ? 'Scan queued or running…' : 'Scan now'}
    </button>}
    {view?.last_attempt
      ? <p>Last source check: {new Date(view.last_attempt * 1000).toLocaleString()}</p>
      : view?.settings.last_scan && <p>Last completed scan: {new Date(view.settings.last_scan * 1000).toLocaleString()}</p>}
    {view?.settings.detail && <p role="status">{view.settings.detail}</p>}
    {Array.isArray(view?.source_checks) && view.source_checks.length > 0 &&
      <ul aria-label="Event Review source status">
        {view.source_checks.map((source, index) =>
          <li key={index}><strong>{source.label}</strong> · {sourceStatus[source.status]}
            {source.new_suggestions > 0 && <> · {source.new_suggestions} to review</>}
            {source.detail && <div>{source.detail}</div>}
          </li>)}
      </ul>}
    {view?.configured && onOpenConversation && <button type="button" disabled={busy} onClick={() => onOpenConversation(view.conversation_id)}>Open Calendar suggestions</button>}
    {notice && <p role="status">{notice}</p>}{error && <div role="alert" className="message-error"><p>{error}</p>
      <button type="button" disabled={busy} onClick={() => { setError(''); setReload(value => value + 1); }}>Retry event review</button></div>}
  </section>;
}
