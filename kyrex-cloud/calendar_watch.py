"""Calendar suggestions on the existing durable task lifecycle.

Tables below hold preferences, observations and drafts, never an execution queue.
CloudTaskStore/TaskWorker own every scan and every reviewed calendar write.
"""
from contextlib import contextmanager
import hashlib
import json
import sqlite3
import re
import calendar_invites as invites
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import cal_writer
import connectors
import calendar_watch_events as events
import calendar_watch_sources as sources

ACTIVE = {'queued', 'running', 'awaiting_approval'}
RESOLVED = {'added', 'dismissed', 'duplicate'}


def clear_notifications(owner, row):
    # Notification cleanup must never change a confirmed Calendar outcome.
    try:
        from chat_notifications import NotificationStore
        store = NotificationStore()
        ids = store.resolve(owner, source='calendar-suggestion:' + row['id'])
        if row.get('task_id'):
            ids += store.resolve(owner, task=row['task_id'])
        return ids
    except Exception:
        import logging
        logging.getLogger(__name__).warning('Reviewed Calendar alerts could not be cleared; notification reconciliation will retry.')
        return []


def conversation_id(owner):
    return hashlib.sha256(('calendar-suggestions:' + owner).encode()).hexdigest()[:32]


def context_bot(owner, bot_id, cfg=None, write=False, scan_only=False):
    import account_store
    if account_store.isolated(owner):
        account = account_store.get(owner)
        if not account_store.enabled() or not account or not account.get('active') or account.get('kind') == 'managed':
            raise ValueError('Event review requires an active account with personal connections.')
    import bots
    import policy
    bot = bots.load_bots().get(bot_id) or {}
    if bot.get('owner') != owner or not bots.is_running(bot):
        raise ValueError('Choose a running Bot owned by this account.')
    ops = [] if scan_only else ['cal:list'] + (['cal:create'] if write else [])
    if cfg:
        ops += (['gmail:read', 'mail:read'] if cfg['emails'] else [])
        ops += ['messages:read'] if cfg['messages'] else []
    rules = bot.get('policy')
    if not isinstance(rules, dict): raise ValueError('The selected Bot has an invalid policy.')
    for op in ops:
        verdict = policy.evaluate(rules, op, 0)
        # Connected owner grants remain the shared-tool authority. Preserve
        # explicit Bot restrictions, including read rules requiring review.
        if verdict['matched_rule'] and verdict['effective_tier'] != 0:
            raise ValueError('The selected Bot restricts ' + op + '. Choose an eligible Bot.')
    return bot


def destination(owner, *, write=True):
    conn = connectors.default_store()
    if (not conn.scope_granted(owner, connectors.GOOGLE_CALENDAR_READ_SCOPE)
            or (write and not conn.calendar_write_available(owner))):
        if not write:
            raise ValueError('Connect Google Calendar read access to check the result.')
        raise ValueError('Connect Google Calendar with read and write access before adding suggestions.')
    status = conn.status(owner)
    if not status.get('connected_at'):
        raise ValueError('Reconnect Google Calendar to verify its account.')
    return {'connected_at': status['connected_at'], 'calendar': conn.preferred_calendar(owner),
            'email': conn.account_view(owner).get('email') or 'Your connected Google account'}


class ScanStopped(ValueError):
    """A safe, owner-facing scan failure."""


LEGACY_SCAN_FAILURE = ('Event scan could not finish. Check source connections, Calendar access and the selected '
                       'Bot model. Unprocessed messages will be checked again.')
CALENDAR_UNVERIFIED = ('Calendar could not be verified for duplicate checking. '
                       'Check your Calendar connection before adding them.')


class WatchStore:
    def __init__(self, tasks=None):
        from task_store import CloudTaskStore
        self.tasks = tasks or CloudTaskStore()
        self.path = self.tasks.db_path
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS calendar_watch_settings (
                    owner TEXT PRIMARY KEY, revision TEXT NOT NULL, enabled INTEGER NOT NULL,
                    data TEXT NOT NULL, next_scan REAL NOT NULL, last_scan REAL, detail TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS calendar_watch_seen (
                    owner TEXT NOT NULL, source TEXT NOT NULL, created REAL NOT NULL,
                    PRIMARY KEY(owner,source));
                CREATE TABLE IF NOT EXISTS calendar_suggestions (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    revision TEXT NOT NULL, state TEXT NOT NULL, data TEXT NOT NULL,
                    task_id TEXT, attempted INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
                    UNIQUE(owner,fingerprint));
            ''')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db: yield db
        finally: db.close()

    def settings(self, owner):
        with self.db() as db:
            row = db.execute('SELECT * FROM calendar_watch_settings WHERE owner=?', (owner,)).fetchone()
        if not row:
            return {'owner': owner, 'enabled': False, 'revision': '', 'emails': True,
                    'messages': False, 'bot_id': '', 'interval_seconds': 3600,
                    'next_scan': None, 'last_scan': None, 'detail': ''}
        # SQLite persists booleans as integers. Keep the same typed settings
        # contract as an unconfigured owner, including after save/restart.
        return {**dict(row), **connectors.unseal_tokens(row['data']), 'enabled': bool(row['enabled'])}

    def configure(self, owner, *, enabled, emails, messages, bot_id, interval_seconds, trusted_sender='',
                  family_organizer='', organizer_name='', child_terms=''):
        family_organizer = family_organizer.strip().lower() if enabled else ''
        if family_organizer:
            if not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", family_organizer):
                raise ValueError('Enter one family organizer email address.')
            if not organizer_name.strip() or not child_terms.split(',')[0].strip():
                raise ValueError('Enter the organizer and child names.')
        trusted_sender = trusted_sender.strip().lower() if enabled and emails else ''
        if trusted_sender and not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", trusted_sender):
            raise ValueError('Enter one sender email address.')
        if interval_seconds not in (3600, 7200, 21600, 86400):
            raise ValueError('Choose hourly, every 2 hours, every 6 hours, or daily.')
        if enabled and not (emails or messages or family_organizer): raise ValueError('Choose email, messages, or a family organizer.')
        old = self.settings(owner)
        cfg = {'emails': emails, 'messages': messages, 'bot_id': bot_id,
               'interval_seconds': interval_seconds, 'since': old.get('since', time.time() - 86400)}
        if enabled:
            bot = context_bot(owner, bot_id, cfg, scan_only=True)
            import bot_provider
            try:
                bot_provider.resolve_bot_provider(owner, bot)
            except bot_provider.BotProviderError:
                raise ValueError('Set up the selected Bot in Bots, then save Event Review again.') from None
            cfg['binding'] = sources.binding(owner, emails, messages)
            try:
                context_bot(owner, bot_id, cfg)
                cfg['destination'] = destination(owner)
            except (ValueError, connectors.ConnectorError, OSError):
                cfg['destination'] = None
        else:
            cfg['binding'] = old.get('binding', {})
            cfg['destination'] = old.get('destination', {})
        if family_organizer:
            context_bot(owner, bot_id, cfg)
            binding = destination(owner, write=False)
            same = old.get('family_binding') == binding and old.get('family_organizer') == family_organizer
            cfg.update(family_binding=binding, family_since=old['family_since'] if same else time.time(),
                       family_organizer=family_organizer, organizer_name=organizer_name.strip(),
                       child_terms=child_terms.strip())
        if trusted_sender:
            context_bot(owner, bot_id, cfg, write=True)
            if not cfg['destination']:
                raise ValueError('Connect a writable calendar before enabling automatic additions.')
            cfg.update(trusted_sender=trusted_sender, trusted_since=time.time())
        with self.db() as db:
            db.execute('INSERT INTO calendar_watch_settings(owner,revision,enabled,data,next_scan) VALUES (?,?,?,?,?) '
                'ON CONFLICT(owner) DO UPDATE SET revision=excluded.revision,enabled=excluded.enabled, '
                'data=excluded.data,next_scan=excluded.next_scan,detail=\'\'',
                (owner, uuid.uuid4().hex, int(enabled), connectors.seal_tokens(cfg), time.time()))
        return self.settings(owner)

    def enabled_settings(self, owner, revision):
        cfg = self.settings(owner)
        if not cfg['enabled'] or cfg['revision'] != revision:
            raise ScanStopped('Event Review was paused or its settings changed.')
        return cfg

    def save_scan(self, owner, revision, reports, detail, checked_at, *, completed=False):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            args = (owner, revision)
            row = db.execute('SELECT data FROM calendar_watch_settings WHERE owner=? AND revision=? AND enabled=1',
                             args).fetchone()
            if row:
                cfg = connectors.unseal_tokens(row['data'])
                cfg.update(source_checks=list(reports.values()), last_attempt=checked_at)
                db.execute('UPDATE calendar_watch_settings SET data=?,detail=?,last_scan=coalesce(?,last_scan) '
                           'WHERE owner=? AND revision=? AND enabled=1',
                           (connectors.seal_tokens(cfg), detail, checked_at if completed else None, *args))

    def valid(self, owner, revision, source_kind=None):
        cfg = self.enabled_settings(owner, revision)
        context_bot(owner, cfg['bot_id'], cfg)
        if source_kind:
            sources.check_source(owner, cfg, source_kind)
        else:
            sources.check(owner, cfg)
        if not cfg['destination'] or destination(owner) != cfg['destination']:
            raise ValueError('Calendar account or destination changed. Save event review settings again.')
        return cfg

    def scan_pending(self, owner):
        with self.db() as db:
            return bool(db.execute("""SELECT 1 FROM calendar_watch_settings AS settings
                WHERE owner=? AND enabled=1 AND (next_scan<=? OR detail=? OR EXISTS (
                    SELECT 1 FROM tasks WHERE chat_id=settings.owner AND executor_prefix='calendar_watch'
                    AND status IN ('queued','running')))""", (owner, time.time(), LEGACY_SCAN_FAILURE)).fetchone())

    def request_scan(self, owner):
        now = time.time()
        with self.db() as db:
            changed = db.execute("""UPDATE calendar_watch_settings AS settings SET next_scan=min(next_scan,?)
                WHERE owner=? AND enabled=1 AND NOT EXISTS (
                    SELECT 1 FROM tasks WHERE chat_id=settings.owner AND executor_prefix='calendar_watch'
                    AND status IN ('queued','running'))""", (now, owner)).rowcount
            if not changed and not db.execute('SELECT 1 FROM calendar_watch_settings WHERE owner=? AND enabled=1',
                                              (owner,)).fetchone():
                raise ValueError('Enable and save Event Review before scanning.')

    def seen(self, owner, key):
        with self.db() as db:
            return db.execute('SELECT 1 FROM calendar_watch_seen WHERE owner=? AND source=?', (owner, key)).fetchone() is not None

    def observe(self, owner, revision, scanned, drafts, now, reports=None):
        cfg = self.enabled_settings(owner, revision)
        context_bot(owner, cfg['bot_id'], cfg, scan_only=True)
        # The read and inference can take time. Revalidate just the sources
        # actually used so an unrelated disconnected source cannot block saving.
        for kind in {source['ref']['kind'] for source in scanned}:
            sources.check_source(owner, cfg, kind)
        created = 0
        counts = {}
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT revision FROM calendar_watch_settings WHERE owner=? AND enabled=1', (owner,)).fetchone()
            if not current or current[0] != revision:
                raise ValueError('Event review settings changed.')
            for source, draft in drafts:
                # Suppress old events, but keep incomplete candidates for details.
                day = draft['fields']['date']
                if day and day < datetime.fromtimestamp(now, ZoneInfo(cal_writer.TIMEZONE)).date().isoformat(): continue
                signature = {'fields': {**draft['fields'], 'title': ' '.join(draft['fields']['title'].casefold().split())}, 'kind': draft['kind']}
                if draft['needs']: signature['source'] = source['key']
                fingerprint = sources.digest(signature)
                data = {**draft, 'source': source, 'settings_revision': revision,
                        'destination': cfg['destination'], 'detail': draft.get('detail', '')}
                if data.get('automatic'):
                    # Serialize competing scans on this owner's saved suggestions.
                    prior = db.execute("SELECT data,state FROM calendar_suggestions WHERE owner=? AND state != 'dismissed'", (owner,))
                    for previous in prior:
                        other = connectors.unseal_tokens(previous['data'])
                        if (other.get('uid') == data['uid'] or
                                (previous['state'] in ('reviewing','unknown') and other.get('intent') and
                                 invites.conflict(cal_writer.to_google_event(data['intent']), [cal_writer.to_google_event(other['intent'])]))):
                            data.update(automatic=False, detail=CONFLICT)
                            break
                inserted = db.execute('INSERT OR IGNORE INTO calendar_suggestions VALUES (?,?,?,?,?,?,NULL,0,?)',
                    (uuid.uuid4().hex, owner, fingerprint, uuid.uuid4().hex, 'pending', connectors.seal_tokens(data), now)).rowcount
                if inserted:
                    created += 1
                    key = sources.report_key(source)
                    counts[key] = counts.get(key, 0) + 1
                if draft['kind'] in {'change', 'cancel'}:
                    # A later correction must not leave an earlier same-title
                    # create ready to approve. Blocking is conservative.
                    for row in db.execute("SELECT id,data FROM calendar_suggestions WHERE owner=? AND state IN ('pending','reviewing') AND attempted=0", (owner,)).fetchall():
                        old = connectors.unseal_tokens(row['data'])
                        if old.get('kind') == 'create' and old['fields']['title'].casefold() == draft['fields']['title'].casefold():
                            old['detail'] = 'A newer change or cancellation mentions this event. Check the source before adding it.'
                            db.execute("UPDATE calendar_suggestions SET state='blocked',data=? WHERE owner=? AND id=?", (connectors.seal_tokens(old), owner, row['id']))
            for source in scanned:
                db.execute('INSERT OR IGNORE INTO calendar_watch_seen VALUES (?,?,?)', (owner, source['key'], now))
            db.execute('DELETE FROM calendar_watch_seen WHERE created<?', (now - 30 * 86400,))
        if reports:
            for key, count in counts.items():
                if key in reports:
                    reports[key]['new_suggestions'] = count
        return created

    def rows(self, owner, *, active_only=False):
        with self.db() as db:
            query = 'SELECT * FROM calendar_suggestions WHERE owner=?'
            if active_only: query += " AND state NOT IN ('added','dismissed','duplicate')"
            return [dict(row) for row in db.execute(query + ' ORDER BY created DESC,id DESC LIMIT 100', (owner,))]

    def get(self, owner, identity):
        with self.db() as db:
            row = db.execute('SELECT * FROM calendar_suggestions WHERE owner=? AND id=?', (owner, identity)).fetchone()
        if not row: raise LookupError('Calendar suggestion not found.')
        return {**dict(row), **connectors.unseal_tokens(row['data'])}

    def view(self, owner, identity):
        row = self.get(owner, identity)
        task = self.tasks.get(row['task_id']) if row['task_id'] else None
        approval = self.tasks.get_pending_approval(row['task_id']) if task and task['status'] == 'awaiting_approval' else None
        state = row['state']
        detail = row.get('detail') or ''
        if task and state == 'reviewing' and task['status'] not in ACTIVE:
            state = 'ended'
            detail = 'This review ended without a confirmed calendar addition. Edit the suggestion to prepare a fresh review.'
        notification_ids = clear_notifications(owner, row) if state in RESOLVED else []
        return {'id': row['id'], 'revision': row['revision'], 'state': state, 'notification_ids': notification_ids,
                'kind': row['kind'], 'fields': row['fields'], 'needs': row['needs'],
                'source': {k: row['source'].get(k) for k in ('label','received','coverage','synced_at')},
                'evidence': row['evidence'], 'destination': row['destination'],
                'timezone': cal_writer.TIMEZONE, 'detail': detail,
                'task': {'task_id': task['task_id'], 'status': task['status']} if task else None,
                'approval': {k: approval[k] for k in ('approval_id','summary','detail')} if approval else None,
                'can_edit': not row['attempted'] and state in {'pending','ended'},
                'can_check': bool(row['attempted'] and state == 'unknown' and task and task['status'] not in ACTIVE),
                'recovered': bool(row.get('verified_event_id'))}

    def source_message(self, owner, identity):
        row = self.get(owner, identity)
        cfg = self.enabled_settings(owner, row['settings_revision'])
        context_bot(owner, cfg['bot_id'], cfg, scan_only=True)
        try:
            message = sources.reread(owner, cfg, row['source'])
        except (connectors.ConnectorError, OSError):
            raise ValueError('The source message could not be read. Check its connection and try again.') from None
        self.enabled_settings(owner, row['settings_revision'])
        return {'text': message['text']}

    def edit(self, owner, identity, revision, fields):
        intent = events.intent_from_fields(fields)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self.get(owner, identity)
            if row['revision'] != revision or row['attempted'] or row['kind'] != 'create':
                raise ValueError('This suggestion changed or cannot be edited. Reload its status.')
            task = self.tasks.get(row['task_id']) if row['task_id'] else None
            if row['state'] not in {'pending','reviewing'} or task and task['status'] in ACTIVE:
                raise ValueError('Finish the current review before editing.')
            cfg = self.valid(owner, self.settings(owner)['revision'], row['source']['ref']['kind'])
            data = connectors.unseal_tokens(row['data'])
            data.update(automatic=False, fields=fields, intent=intent, needs=[], settings_revision=cfg['revision'],
                        destination=cfg['destination'], detail='Details edited by you; review the saved event before approving.')
            db.execute("UPDATE calendar_suggestions SET revision=?,data=?,state='pending',task_id=NULL WHERE owner=? AND id=?",
                (uuid.uuid4().hex, connectors.seal_tokens(data), owner, identity))
        return self.view(owner, identity)

    def dismiss(self, owner, identity, revision):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self.get(owner, identity)
            if row['revision'] != revision or row['attempted'] or row['state'] not in {'pending','blocked'}:
                raise ValueError('Finish the current review before dismissing this suggestion.')
            db.execute("UPDATE calendar_suggestions SET state='dismissed' WHERE owner=? AND id=?", (owner, identity))
        return self.view(owner, identity)

    def review(self, owner, identity, revision):
        from task_store import DuplicateTaskId
        row = self.get(owner, identity)
        if row['revision'] != revision: raise ValueError('The suggestion changed; reload it before reviewing.')
        if row['task_id'] and self.tasks.get(row['task_id']): return self.view(owner, identity)
        cfg = self.valid(owner, row['settings_revision'], row['source']['ref']['kind'])
        if row['state'] not in {'pending','reviewing'} or row['kind'] != 'create' or row['needs'] or not row['intent']:
            raise ValueError('Complete the missing event details before opening a calendar review.')
        sources.reread(owner, cfg, row['source'])
        text = json.dumps({'suggestion': identity, 'revision': revision}, sort_keys=True)
        task_id = 'event-calendar-' + sources.digest([owner, identity, revision])
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute("UPDATE calendar_suggestions SET task_id=?,state='reviewing' WHERE owner=? AND id=? AND revision=? AND state='pending' AND task_id IS NULL",
                (task_id, owner, identity, revision)).rowcount
            # A concurrent click may have linked the task after our initial
            # read but not yet submitted it. Repair only that exact active
            # link; CloudTaskStore deduplicates its deterministic task ID.
            linked = db.execute('SELECT task_id,state,attempted FROM calendar_suggestions WHERE owner=? AND id=? AND revision=?',
                (owner, identity, revision)).fetchone()
        if changed or (linked and linked['task_id'] == task_id and linked['state'] == 'reviewing' and not linked['attempted']):
            try:
                self.tasks.submit(session_key=cfg['bot_id'], bot_id=cfg['bot_id'], chat_id=owner,
                    conversation_id=conversation_id(owner), executor_prefix='event_calendar', task_text=text,
                    task_id=task_id, resolve_bot=True)
            except DuplicateTaskId: pass
            except Exception:
                # A later click can repair the durable link if submit failed
                # before acknowledgement; it never substitutes a new identity.
                raise ValueError('The review could not be queued. Reload its status.') from None
        return self.view(owner, identity)

    def check_calendar(self, owner, identity, revision):
        row = self.get(owner, identity)
        if row['revision'] != revision:
            raise ValueError('The suggestion changed. Reload it before checking Calendar.')
        if row['state'] == 'added':
            return self.view(owner, identity)
        task = self.tasks.get(row['task_id']) if row['task_id'] else None
        if (row['state'] != 'unknown' or not row['attempted'] or not task or task['status'] in ACTIVE
                or task['chat_id'] != owner or task['executor_prefix'] != 'event_calendar'
                or task['conversation_id'] != conversation_id(owner)
                or json.loads(task['task_text']) != {'suggestion': identity, 'revision': revision}):
            raise ValueError('There is no completed Calendar attempt to check yet. Reload its status.')
        self._recover_event(owner, row, task['bot_id'])
        view = self.view(owner, identity)
        if view['state'] == 'unknown':
            view['detail'] = 'Kyrex could not verify this event in the original calendar. The result is still unknown.'
        return view

    def _recover_event(self, owner, row, bot_id):
        """Verify the consumed attempt without calling the writer or making a new task."""
        binding = row['destination']
        if row['state'] != 'unknown' or not row['attempted'] or not binding:
            return None
        try:
            context_bot(owner, bot_id)
            if destination(owner, write=False) != binding:
                return None
            expected = suggestion_event(owner, row)
            receipt = connectors.default_store().calendar(owner).confirm_created_event(expected, binding=binding)
            if not receipt or receipt.get('id') != expected['id'] or destination(owner, write=False) != binding:
                return None
        except Exception:
            # Failed reads, including revoked or unavailable connections, leave the attempt unknown.
            return None
        self.outcome(owner, row['id'], row['revision'], 'added', 'Verified the approved event in your calendar.',
            verified_event_id=receipt['id'])
        return receipt

    def announce_added(self, owner, row):
        if row.get('addition_announced'):
            return
        announce(owner, row, added=True)
        with self.db() as db:
            data = connectors.unseal_tokens(row['data'])
            data['addition_announced'] = True
            db.execute("UPDATE calendar_suggestions SET data=? WHERE owner=? AND id=? AND state='added' AND data=?",
                       (connectors.seal_tokens(data), owner, row['id'], row['data']))

    def hold(self, owner, row, detail):
        data = connectors.unseal_tokens(row['data'])
        data.update(automatic=False, detail=detail)
        with self.db() as db:
            changed = db.execute("UPDATE calendar_suggestions SET state='pending',revision=?,data=?,task_id=NULL "
                "WHERE owner=? AND id=? AND revision=? AND attempted=0 AND state IN ('pending','reviewing')",
                (uuid.uuid4().hex, connectors.seal_tokens(data), owner, row['id'], row['revision'])).rowcount
        if changed:
            announce(owner, self.get(owner, row['id']))

    def outcome(self, owner, identity, revision, state, detail, *, attempt=False, verified_event_id=None):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self.get(owner, identity)
            if row['revision'] != revision: raise ValueError('Event review changed.')
            if attempt and (row['attempted'] or row['state'] != 'reviewing'):
                raise ValueError('This calendar attempt was already claimed.')
            if verified_event_id and (row['state'] != 'unknown' or not row['attempted']):
                return  # A concurrent read already resolved this attempt.
            data = connectors.unseal_tokens(row['data']); data['detail'] = detail
            if verified_event_id:
                data['verified_event_id'] = verified_event_id
            changed = db.execute('UPDATE calendar_suggestions SET state=?,data=?,attempted=max(attempted,?) WHERE owner=? AND id=? AND revision=?',
                (state, connectors.seal_tokens(data), int(attempt), owner, identity, revision)).rowcount
            if not changed: raise ValueError('Event review changed.')
        if state in RESOLVED:
            clear_notifications(owner, row)
            if state == 'added' and row.get('automatic'):
                try:
                    self.announce_added(owner, self.get(owner, identity))
                except Exception:
                    pass  # Replayed from confirmed rows on the next scan.


CONFLICT = 'Calendar conflict. Review this invitation before adding it.'
UNVERIFIED = 'Could not verify this invitation or calendar. Review before adding.'


def announce(owner, row, added=False):
    from chat_notifications import NotificationStore
    fields = row['fields']
    label = 'Added' if added else 'Conflict' if row.get('detail') == CONFLICT else 'Review'
    title = f"{label} · {fields['date']} {fields['start']} · {fields['title']}"
    key = 'calendar-added:' if added else 'calendar-suggestion:'
    NotificationStore().record(owner, key + row['id'], 'automation', title, conversation_id(owner))


def submit_due(tasks, now=None):
    """Called by the existing worker poller. No reads, inference or writes here."""
    from task_store import DuplicateTaskId
    now = time.time() if now is None else now
    store = WatchStore(tasks)
    with store.db() as db:
        # Retry a scan left failed by the previous implementation once after
        # rollout. Its ordinary schedule takes over as soon as it is queued.
        rows = db.execute('SELECT owner FROM calendar_watch_settings WHERE enabled=1 AND (next_scan<=? OR detail=?)',
                          (now, LEGACY_SCAN_FAILURE)).fetchall()
    for row in rows:
        cfg = store.settings(row['owner'])
        if not cfg['enabled'] or (cfg['next_scan'] > now and cfg['detail'] != LEGACY_SCAN_FAILURE):
            continue
        # Do not fill the task queue while a previous scan is waiting/running.
        task_id = 'event-scan-' + sources.digest([cfg['owner'], cfg['revision'], cfg['next_scan']])
        with store.db() as db:
            active = db.execute("SELECT 1 FROM tasks WHERE chat_id=? AND executor_prefix='calendar_watch' AND status IN ('queued','running','awaiting_approval')", (cfg['owner'],)).fetchone()
        if active: continue
        try:
            tasks.submit(session_key=cfg['bot_id'], bot_id=cfg['bot_id'], chat_id=cfg['owner'],
                executor_prefix='calendar_watch', task_text=json.dumps({'revision':cfg['revision']}),
                conversation_id=None, task_id=task_id, resolve_bot=True)
        except DuplicateTaskId: pass
        with store.db() as db:
            db.execute("""UPDATE calendar_watch_settings SET next_scan=?,
                detail=CASE WHEN detail=? THEN '' ELSE detail END WHERE owner=? AND revision=? AND next_scan=?""",
                (now + cfg['interval_seconds'], LEGACY_SCAN_FAILURE, cfg['owner'], cfg['revision'], cfg['next_scan']))


def suggestion_event(owner, row):
    event = cal_writer.to_google_event(row['intent'])
    event['id'] = sources.digest([owner, row['destination'], row['fingerprint']])
    return event


def pending_event(owner, row, *, check_overlap=False):
    """Complete lookup in the exact selected calendar; errors block creation."""
    intent = cal_writer.load_intent(row['intent'])
    zone = ZoneInfo(cal_writer.TIMEZONE)
    start = datetime.fromisoformat(intent['start']).replace(tzinfo=zone)
    end = datetime.fromisoformat(intent['end']).replace(tzinfo=zone)
    low = start.replace(hour=0, minute=0, second=0)
    high = max(end, low + timedelta(days=1))
    existing = connectors.default_store().calendar(owner).events(time_min=low.isoformat(),
        time_max=high.isoformat(), max_results=100, calendar_id=row['destination']['calendar'], require_complete=True)
    event = suggestion_event(owner, row)
    def when(value):
        if not isinstance(value, dict): return None
        if value.get('date'): return ('date', value['date'])
        try:
            parsed = datetime.fromisoformat(value['dateTime'].replace('Z', '+00:00'))
            if parsed.tzinfo is None: parsed = parsed.replace(tzinfo=ZoneInfo(value.get('timeZone', cal_writer.TIMEZONE)))
            return ('time', parsed.timestamp())
        except (ValueError, TypeError, KeyError): return None
    matches = [old for old in existing if old.get('status') != 'cancelled' and
        (old.get('id') == event['id'] or
         (' '.join(str(old.get('summary') or '').casefold().split()) == ' '.join(intent['title'].casefold().split())
          and when(old.get('start')) == when(event['start']) and when(old.get('end')) == when(event['end'])))]
    if check_overlap:
        return event, matches, invites.conflict(event, existing)
    return event, matches


def check_family(owner, cfg, now, active):
    from chat_notifications import NotificationStore

    def verify():
        active()
        context_bot(owner, cfg['bot_id'], cfg)
        if destination(owner, write=False) != cfg['family_binding']:
            raise ScanStopped('Calendar connection changed. Save Event Review again.')

    verify()
    low = datetime.fromtimestamp(now, ZoneInfo(cal_writer.TIMEZONE))
    items = connectors.default_store().calendar(owner)._family_window(
        low.isoformat(), (low + timedelta(days=180)).isoformat())
    alerts = list(invites.family_alerts(items, cfg))
    verify()
    inbox = NotificationStore()
    count = 0
    for uid, clash, text in alerts:
        key = 'family-invite:' + sources.digest([cfg['family_organizer'], uid])
        verify()
        if inbox.record(owner, key, 'automation', 'On calendar · ' + text, conversation_id(owner)):
            count += 1
        if clash and inbox.record(owner, key + ':conflict', 'automation', '⚠️ Conflict · ' + text,
                                  conversation_id(owner)):
            count += 1
    return f'Family calendar checked. New alerts: {count}.'


def run_scan(ctx, owner, text, task_id, send, *, on_result=None, on_progress=None):
    import asyncio
    import sys
    from pathlib import Path
    backend = str(Path(__file__).parent / 'web' / 'backend')
    if backend not in sys.path: sys.path.insert(0, backend)
    store = WatchStore()
    revision = json.loads(text)['revision']
    task = store.tasks.get(task_id) or {}
    def active():
        if store.tasks.is_cancel_requested(task_id):
            raise ScanStopped('Event scan was cancelled.')
        return store.enabled_settings(owner, revision)

    now = time.time()
    stage = 'settings'
    reports = {}
    try:
        cfg = active()
        if (task.get('status') != 'running' or task.get('chat_id') != owner
                or task.get('bot_id') != cfg['bot_id'] or task.get('task_text') != text
                or task.get('executor_prefix') != 'calendar_watch'
                or ctx.bot_owner != owner or ctx.bot_id != cfg['bot_id']):
            raise ScanStopped('The scheduled scan no longer matches the saved Bot. Save Event Review settings again.')
        try:
            bot = context_bot(owner, cfg['bot_id'], cfg, scan_only=True)
        except ValueError as exc:
            raise ScanStopped(str(exc)) from None

        stage = 'sources'
        if on_progress:
            on_progress({'message':'Checking selected sources for events.'})
        family_note = ''
        if cfg.get('family_organizer'):
            try:
                family_note = check_family(owner, cfg, now, active)
            except ScanStopped:
                raise
            except Exception:
                family_note = 'Family calendar check incomplete. Check Google Calendar access and retry.'
                if not (cfg['emails'] or cfg['messages']):
                    raise ScanStopped(family_note) from None
        found, notes = [], []
        if cfg['emails'] or cfg['messages']:
            found, notes = sources.collect(owner, cfg, lambda key: store.seen(owner, key), now, reports)
        if family_note:
            notes.append(family_note)
        batch, scanned = [], []
        characters = 0
        for index, source in enumerate(found):
            content = source['text']
            if source.get('invite'):
                scanned.append(source)
                continue
            if events.eventlike(content):
                if len(batch) >= 20 or characters + len(content) > 60000:
                    detail = 'More possible event messages remain for the next scan.'
                    notes.append(detail)
                    for deferred in found[index:]:
                        sources.mark_unprocessed(reports, deferred, detail)
                    break
                batch.append(source)
                characters += len(content)
            scanned.append(source)

        stage = 'extraction'
        active()
        rejected = set()
        drafts = asyncio.run(events.extract(owner, bot, batch, rejected)) if batch else []
        drafts.extend((s, dict(s['invite'])) for s in scanned if s.get('invite'))
        if rejected:
            detail = 'Some messages could not be interpreted and will be retried.'
            for source in batch:
                if source['key'] in rejected:
                    sources.mark_unprocessed(reports, source, detail)
            scanned = [source for source in scanned if source['key'] not in rejected]
            notes.append(detail)

        stage = 'calendar'
        active()
        can_compare = False
        if any(draft['intent'] for _, draft in drafts):
            try:
                context_bot(owner, cfg['bot_id'], cfg)
                can_compare = bool(cfg['destination'] and destination(owner) == cfg['destination'])
            except (ValueError, connectors.ConnectorError, OSError):
                pass
            if not can_compare:
                notes.append(CALENDAR_UNVERIFIED)
        filtered = []
        for source, draft in drafts:
            if can_compare and draft['intent']:
                try:
                    candidate, matches, overlap = pending_event(owner, {**draft, 'destination':cfg['destination'], 'fingerprint':''}, check_overlap=True)
                except (connectors.ConnectorError, OSError):
                    can_compare = False
                    notes.append(CALENDAR_UNVERIFIED)
                else:
                    if matches:
                        continue
                    if source.get('invite') and draft.get('uid'):
                        collision = any(other is not draft and other.get('intent') and other['intent'] != draft['intent']
                            and (other.get('uid') == draft['uid'] or invites.conflict(candidate, [cal_writer.to_google_event(other['intent'])]))
                            for _, other in drafts)
                        if overlap or collision:
                            draft['detail'] = CONFLICT
                        else:
                            draft['automatic'] = True
            if source.get('invite') and not can_compare:
                draft['detail'] = UNVERIFIED
            filtered.append((source, draft))
        stage = 'saving'
        active()
        created = store.observe(owner, revision, scanned, filtered, now, reports)
        # Replayable delivery. The same suggestion is announced once.
        stage = 'notifications'
        pending = []
        for item in (store.rows(owner) if cfg['emails'] or cfg['messages'] else []):
            row = {**item, **connectors.unseal_tokens(item['data'])}
            if row['state'] == 'added' and row.get('automatic'):
                store.announce_added(owner, row)
            elif row['state'] == 'pending' or (row['state'] == 'reviewing' and row.get('automatic') and not store.tasks.get(row['task_id'])):
                pending.append(row)
        if pending:
            from chat_service import ensure_calendar_suggestions_conversation
            ensure_calendar_suggestions_conversation(owner)
            for row in pending:
                if row.get('automatic'):
                    try:
                        store.review(owner, row['id'], row['revision'])
                    except Exception:
                        store.hold(owner, row, UNVERIFIED)
                else:
                    announce(owner, row)
        if created:
            count_note = f'{created} new Calendar suggestion' + ('.' if created == 1 else 's.')
        elif any(row['status'] != 'checked' for row in reports.values()):
            count_note = 'No new Calendar suggestions in the sources Kyrex could check.'
        else:
            count_note = 'Checked selected sources. No new Calendar suggestions.'
        detail = ' '.join(dict.fromkeys([count_note, *notes]))
        store.save_scan(owner, revision, reports, detail, now, completed=True)
        result = {'mode':'calendar_watch', 'status':'no_changes', 'count':len(filtered),
                  'final_response': 'Event scan completed. ' + detail}
    except Exception as exc:
        # Provider errors can include credentials or message content. Only
        # workflow-authored diagnostics cross the settings/log boundary.
        if isinstance(exc, (ScanStopped, sources.SourceUnavailable)):
            detail = str(exc)
        elif isinstance(exc, events.ExtractionError):
            detail = str(exc)
        else:
            details = {
                'settings': 'Saved Event Review settings could not be checked. Save them again.',
                'sources': 'Selected sources could not be scanned. Check Connections.',
                'extraction': 'Kyrex could not extract events with the selected Bot. Check its setup in Bots.',
                'calendar': 'Calendar verification could not finish. Check Connections → Calendar.',
                'saving': 'Event suggestions could not be saved. The scan will retry.',
                'notifications': 'Suggestions were saved. Their notifications will be retried.',
            }
            detail = details[stage]
        if stage in {'extraction', 'calendar', 'saving'}:
            for source in batch:
                sources.mark_unprocessed(reports, source, 'Event review did not finish. Kyrex will retry.')
        store.save_scan(owner, revision, reports, detail, now)
        raise ValueError(f'Event scan stopped during {stage}. {detail}') from None
    if on_result:
        on_result(result)
    print(f'[calendar-watch] Scan completed. New suggestions: {created}.', flush=True)
    send(owner, result['final_response'])


def run_review(ctx, owner, text, task_id, cid, send, *, on_result=None,
               on_approval=None, on_approval_resolved=None, on_progress=None):
    import serve
    store = WatchStore()
    value = json.loads(text)
    identity, revision = value['suggestion'], value['revision']
    def active():
        row = store.get(owner, identity)
        cfg = store.valid(owner, row['settings_revision'], row['source']['ref']['kind'])
        task = store.tasks.get(task_id) or {}
        if (ctx.bot_owner != owner or ctx.bot_id != cfg['bot_id'] or row['revision'] != revision
                or row['task_id'] != task_id or row['state'] != 'reviewing' or row['attempted']
                or task.get('status') != 'running' or task.get('cancel_requested')
                or task.get('chat_id') != owner or task.get('bot_id') != cfg['bot_id']
                or task.get('conversation_id') != conversation_id(owner) or cid != conversation_id(owner)
                or task.get('executor_prefix') != 'event_calendar' or task.get('task_text') != text):
            raise ValueError('Calendar suggestion or its task changed. Open a fresh review.')
        context_bot(owner, cfg['bot_id'], cfg, write=True)
        current = sources.reread(owner, cfg, row['source'])
        if row.get('automatic'):
            invite = current.get('invite') or {}
            if (not cfg.get('trusted_sender') or not invite.get('uid') or invite['uid'] != row.get('uid')
                    or invite['intent'] != row['intent'] or invite['fields'] != row['fields']):
                raise ValueError(UNVERIFIED)
        if destination(owner) != row['destination']:
            raise ValueError('The calendar account or destination changed. Save event review settings again.')
        return row
    def reply(message, event_id=None):
        if on_result:
            result = {'status':'no_changes','count':0,'final_response':message}
            if event_id:
                result.update(count=1, event_id=event_id)
            on_result(result)
        send(owner, message)
    try:
        row = active()
        event, matches, overlap = pending_event(owner, row, check_overlap=True)
        if matches:
            store.outcome(owner, identity, revision, 'duplicate', 'This event is already on your calendar.')
            reply('This event is already on your calendar. No duplicate was added.'); return
        detail = json.dumps({'account':row['destination']['email'], 'calendar':row['destination']['calendar'],
            'timezone':cal_writer.TIMEZONE, 'event':{k:v for k,v in event.items() if k != 'id'},
            'source':row['source']['label'], 'evidence':row['evidence']}, ensure_ascii=False, indent=2)
        automatic = row.get('automatic', False)
        if automatic and overlap:
            store.hold(owner, row, CONFLICT)
            reply(CONFLICT); return
        approved = automatic or serve._request_in_process_approval(ctx, owner, send, tier=1,
            summary=cal_writer.summary_line(row['intent']), detail=detail,
            on_approval=on_approval, on_approval_resolved=on_approval_resolved)
        if not approved:
            reply('Calendar review declined or expired. No event was added.'); return
        row = active()
        fresh, matches, overlap = pending_event(owner, row, check_overlap=True)
        if automatic and overlap:
            store.hold(owner, row, CONFLICT)
            reply(CONFLICT); return
        if matches or fresh != event:
            raise ValueError('The calendar changed during review. Check it before opening a new review.')
        active()
        # Persist uncertain BEFORE the provider request. A lost response or a
        # process restart can never re-enable this card's write attempt.
        store.outcome(owner, identity, revision, 'unknown',
            'Calendar has not confirmed this event. Check Calendar from this review before trying again.', attempt=True)
        try:
            receipt = connectors.default_store().calendar_writer(owner).create_event(event, expected_binding=row['destination'])
            if receipt.get('id') != event['id']:
                raise ValueError('Calendar returned an unexpected event reference.')
        except Exception:
            receipt = store._recover_event(owner, store.get(owner, identity), ctx.bot_id)
            if receipt is None:
                raise
        else:
            store.outcome(owner, identity, revision, 'added', 'Added from a verified forward.' if automatic else 'Added to your calendar after your approval.')
        reply(cal_writer.format_receipt(row['intent'], receipt), event_id=receipt['id'])
    except Exception as exc:
        # Never disclose provider response text, source bodies or credentials.
        row = store.get(owner, identity)
        if (row.get('automatic') and not row['attempted'] and row['revision'] == revision
                and row['task_id'] == task_id and row['state'] == 'reviewing'):
            store.hold(owner, row, UNVERIFIED)
            reply(UNVERIFIED)
        elif row['attempted']:
            reply('The calendar result is unknown. Check Calendar before trying again. This event will not be automatically retried.')
        else:
            detail = str(exc) if isinstance(exc, ValueError) else 'The connected calendar or source could not be verified.'
            store.outcome(owner, identity, revision, 'blocked', detail + ' No calendar write was attempted.')
            reply(detail + ' No calendar write was attempted.')
