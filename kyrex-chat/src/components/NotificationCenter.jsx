import React, { useCallback, useEffect, useId, useRef, useState } from 'react';
import { disablePush, enablePush, notificationDeviceId, notificationRequest, pushSupported } from '../lib/notifications.js';
import '../Notifications.css';

export default function NotificationCenter({ onOpenConversation, compact = false }) {
  const [open, setOpen] = useState(false), [items, setItems] = useState([]), [unread, setUnread] = useState(0);
  const [error, setError] = useState(''), [busy, setBusy] = useState(false), [notice, setNotice] = useState('');
  const [settings, setSettings] = useState(null), [enabled, setEnabled] = useState(false), [deliveryError, setDeliveryError] = useState('');
  const [loading, setLoading] = useState(true);
  const [incoming, setIncoming] = useState(null);
  const observed = useRef(null), newest = useRef(0);
  const panelId = useId(), trigger = useRef(null), container = useRef(null), panel = useRef(null);
  const onOpen = useRef(onOpenConversation); onOpen.current = onOpenConversation;
  const alive = useRef(true), sequence = useRef(0);
  const restoreFocus = useCallback(() => {
    const target = trigger.current || (compact ? document.querySelector('.kbot-app .composer-input') : null);
    target?.focus();
  }, [compact]);
  const load = useCallback(async () => {
    const token = ++sequence.current;
    try {
      const data = await notificationRequest();
      if (!alive.current || token !== sequence.current) return;
      const next = data.notifications || [];
      if (observed.current !== null) {
        const fresh = next.filter(item => !item.read && !observed.current.has(item.id)
          && Number(item.created) >= newest.current);
        if (fresh.length) setIncoming(fresh[0]);
      }
      observed.current = new Set(next.map(item => item.id));
      newest.current = Math.max(newest.current, ...next.map(item => Number(item.created) || 0));
      setIncoming(current => current && !next.some(item => item.id === current.id && !item.read) ? null : current);
      setItems(data.notifications || []); setUnread(data.unread || 0); setError('');
    } catch (failure) {
      if (!alive.current || token !== sequence.current) return;
      if (failure.status === 401) { setItems([]); setUnread(0); setEnabled(false); setIncoming(null); observed.current = null; newest.current = 0; }
      setError(failure.message);
    } finally { if (alive.current && token === sequence.current) setLoading(false); }
  }, []);
  const openNotification = useCallback(async identity => {
    setBusy(true); setError(''); setNotice('');
    try {
      // Resolve again under the CURRENT authenticated account, not from a
      // stale row or an untrusted push deep link. A click grants no approval.
      const item = await notificationRequest('/' + encodeURIComponent(identity));
      await notificationRequest('/read', 'POST', { ids: [item.id] });
      if (!alive.current) return;
      setIncoming(null);
      if (item.conversation) {
        if (item.calendar_suggestion_id) {
          await onOpen.current?.(item.conversation, item.calendar_suggestion_id);
        } else {
          await onOpen.current?.(item.conversation);
        }
        setOpen(false);
      }
      await load();
    } catch (failure) { if (alive.current) { setOpen(true); setError(failure.message); } }
    finally { if (alive.current) setBusy(false); }
  }, [load]);
  useEffect(() => {
    alive.current = true;
    let timer, cancelled = false;
    let tab, presenceSequence = 0;
    const reportPresence = (visible = !document.hidden && document.hasFocus()) => {
      if (!visible && !tab) return;
      tab ||= crypto.randomUUID().replaceAll('-', '');
      fetch('/api/notifications/presence', { method: 'POST', credentials: 'same-origin', keepalive: true,
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ tab, sequence: ++presenceSequence, visible })
      }).catch(() => {}); // A missed update expires on the server.
      if (!visible) tab = undefined;
    };
    const showPresence = () => reportPresence();
    const hidePresence = () => reportPresence(false);
    const poll = async () => {
      reportPresence();
      if (!cancelled && !document.hidden) await load();
      if (!cancelled) timer = setTimeout(poll, 20000);
    };
    poll();
    const refresh = () => { if (!document.hidden) load(); };
    const pushed = event => { if (event.data?.type === 'kyrex-notifications') refresh(); };
    window.addEventListener('focus', refresh); document.addEventListener('visibilitychange', refresh);
    window.addEventListener('focus', showPresence); window.addEventListener('blur', hidePresence);
    window.addEventListener('pageshow', showPresence); window.addEventListener('pagehide', hidePresence);
    document.addEventListener('visibilitychange', showPresence);
    window.addEventListener('kyrex-notifications-changed', refresh);
    navigator.serviceWorker?.addEventListener?.('message', pushed);
    return () => {
      cancelled = true; alive.current = false; ++sequence.current; clearTimeout(timer);
      hidePresence();
      window.removeEventListener('focus', refresh); document.removeEventListener('visibilitychange', refresh);
      window.removeEventListener('focus', showPresence); window.removeEventListener('blur', hidePresence);
      window.removeEventListener('pageshow', showPresence); window.removeEventListener('pagehide', hidePresence);
      document.removeEventListener('visibilitychange', showPresence);
      window.removeEventListener('kyrex-notifications-changed', refresh);
      navigator.serviceWorker?.removeEventListener?.('message', pushed);
    };
  }, [load]);
  useEffect(() => {
    const url = new URL(window.location.href), identity = url.searchParams.get('notification');
    if (!identity) return;
    url.searchParams.delete('notification'); window.history.replaceState({}, '', url);
    if (/^[a-f0-9]{32}$/.test(identity)) openNotification(identity);
  }, [openNotification]);
  useEffect(() => {
    if (!compact) return undefined;
    const show = () => {
      const requested = window.__kyrexKbotNotificationsPending;
      if (typeof requested !== 'number') return;
      const age = Date.now() - requested;
      if (age < 0 || age > 15000) { window.__kyrexKbotNotificationsPending = false; return; }
      if (document.hidden) return;
      window.__kyrexKbotNotificationsPending = false;
      setOpen(true); load();
    };
    window.addEventListener('kyrex-kbot-notifications', show);
    document.addEventListener('visibilitychange', show);
    show();
    return () => {
      window.removeEventListener('kyrex-kbot-notifications', show);
      document.removeEventListener('visibilitychange', show);
    };
  }, [compact, load]);
  useEffect(() => {
    if (!open) return undefined;
    let cancelled = false;
    panel.current?.querySelector('button:not(:disabled)')?.focus();
    const close = event => {
      if (compact && event.type === 'keydown' && event.key === 'Tab') {
        const buttons = [...(panel.current?.querySelectorAll('button:not(:disabled)') || [])];
        const first = buttons[0], last = buttons.at(-1);
        if (first && (event.shiftKey ? document.activeElement === first : document.activeElement === last)) {
          event.preventDefault(); (event.shiftKey ? last : first).focus();
        }
        return;
      }
      if (event.type === 'keydown' && event.key !== 'Escape') return;
      if (event.type === 'pointerdown' && container.current?.contains(event.target)) return;
      setOpen(false);
      if (event.type === 'keydown') { event.preventDefault(); restoreFocus(); }
    };
    const configure = async () => {
      try {
        const config = await notificationRequest('/settings');
        let status = { enabled: false };
        if (pushSupported()) status = await notificationRequest('/devices/' + notificationDeviceId());
        if (!cancelled) {
          setSettings(config); setEnabled(status.enabled && window.Notification.permission === 'granted');
          setDeliveryError(status.error || '');
        }
      } catch (failure) { if (!cancelled) setError(failure.message); }
    };
    if (!compact) configure();
    document.addEventListener('pointerdown', close); document.addEventListener('keydown', close);
    return () => { cancelled = true; document.removeEventListener('pointerdown', close); document.removeEventListener('keydown', close); };
  }, [open, compact, restoreFocus]);
  const changePush = async () => {
    setBusy(true); setError(''); setNotice('');
    try {
      if (enabled) await disablePush(); else await enablePush(settings);
      if (alive.current) { setEnabled(!enabled); setDeliveryError(''); }
    } catch (failure) { if (alive.current) setError(failure.message); }
    finally { if (alive.current) setBusy(false); }
  };
  const markAll = async () => {
    setBusy(true); setError('');
    try { await notificationRequest('/read', 'POST', { ids: items.filter(item => !item.read).map(item => item.id) }); await load(); }
    catch (failure) { if (alive.current) setError(failure.message); }
    finally { if (alive.current) setBusy(false); }
  };
  const test = async () => {
    setBusy(true); setError(''); setNotice('');
    try { await notificationRequest('/devices/' + notificationDeviceId() + '/test', 'POST'); setNotice('Test queued. It should appear shortly.'); await load(); }
    catch (failure) { if (alive.current) setError(failure.message); }
    finally { if (alive.current) setBusy(false); }
  };
  return <div ref={container} className={`notification-center${compact ? ' compact' : ''}`}>
    {!compact && <button ref={trigger} type="button" className="notification-trigger" aria-label={`Notifications${unread ? `, ${unread} unread` : ''}`}
      aria-haspopup="dialog" aria-expanded={open} aria-controls={panelId} onClick={() => { setIncoming(null); setOpen(value => !value); load(); }}>
      <svg viewBox="0 0 24 24" width="21" height="21" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4" /></svg>
      {unread > 0 && <span className="notification-count" aria-hidden="true">{unread > 99 ? '99+' : unread}</span>}
    </button>}
    {incoming && !open && <div className="notification-toast" role="status" aria-live="polite">
      <strong>{incoming.title}</strong>
      <div><button type="button" disabled={busy} onClick={() => openNotification(incoming.id)}>Open update</button>
        <button type="button" aria-label="Dismiss update notice" onClick={() => setIncoming(null)}>×</button></div>
    </div>}
    {open && <section ref={panel} id={panelId} className="notification-panel" role="dialog" aria-label="Notifications" aria-modal={compact || undefined}>
      <div className="notification-heading"><h2>Notifications</h2><button type="button" aria-label="Close notifications" onClick={() => { setOpen(false); restoreFocus(); }}>×</button></div>
      {!compact && <p>Task results, reviews, and automation alerts.</p>}
      {!compact && <div className="notification-device">
        {settings?.coordinator && <p>{settings.coordinator.state === 'selected'
          ? `Bot alert destination: ${settings.coordinator.bot_name}.`
          : settings.coordinator.message}</p>}
        <p>{enabled ? 'Device notifications are on for this browser.' : 'Enable device notifications to receive alerts when Chat is closed.'}</p>
        {pushSupported() ? <button type="button" disabled={busy || (!enabled && !settings?.available)} onClick={changePush}>
          {enabled ? 'Disable on this device' : 'Enable device notifications'}</button>
          : <p>Device notifications are unavailable in this browser. Your inbox still works.</p>}
        {settings && !settings.available && <p>{settings.message}</p>}
        {enabled && <button type="button" disabled={busy} onClick={test}>Send test notification</button>}
        {deliveryError && <p role="status">{deliveryError}</p>}
      </div>}
      <div className="notification-heading"><span>{unread} unread</span><button type="button" disabled={busy || !items.some(item => !item.read)} onClick={markAll}>Mark shown as read</button></div>
      {loading && <p role="status">Loading notifications…</p>}
      {!loading && !items.length && !error && <p>No notifications yet.</p>}
      <ul>{items.map(item => <li key={item.id}><button type="button" className={`notification-item${item.read ? '' : ' unread'}`} disabled={busy} onClick={() => openNotification(item.id)}>
        <strong>{item.title}</strong><time dateTime={new Date(item.created * 1000).toISOString()}>{new Date(item.created * 1000).toLocaleString()}</time>
        <span>{['awaiting_approval', 'awaiting_review'].includes(item.kind) ? 'Open Chat to review this task.' : 'Open Chat to review the update.'}</span>
      </button></li>)}</ul>
      {notice && <p role="status">{notice}</p>}
      {error && <div role="alert"><p>{error}</p><button type="button" onClick={load}>Retry notifications</button></div>}
    </section>}
  </div>;
}
