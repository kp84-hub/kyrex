"""Encrypted owner/conversation booking state and single-use browser authority."""
import hashlib
import json
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import booking_schema as schema
import workout_booking_schema as workout
import connectors
from paths import data_dir

class BookingError(Exception): pass

REVIEW_SECONDS = 600
AUTO_LEAD_SECONDS = 120


def workout_auto_scope(data):
    """Scope advance consent to the morning offer, a free class and one member."""
    morning = data.get('morning_offer') or {}
    details = data.get('details') or {}
    request = data.get('request') or {}
    body = request.get('body') or {}
    binding = data.get('browser_binding')
    snapshot = data.get('snapshot') or {}
    submit = data.get('submit') or {}
    class_text = snapshot.get('contexts', {}).get(submit.get('ref'), '')
    if (data.get('kind') != 'workout' or not morning.get('bot') or not binding
            or not request.get('identity') or not class_text
            or any(morning.get(key) != details.get(key) or not details.get(key) for key in ('date', 'time'))
            or body.get('charge', False) is not False or body.get('pay_gym', False) is not False
            or body.get('payment_method') in {'credit', 'credits'}
            or re.search(r'\b[1-9]\d*\s+credits?\b|\b(?:uses?|requires?)\s+(?:a|one)\s+credit\b', class_text, re.I)
            or not re.fullmatch(r'(?:(?:class|booking|price|cost)\s*:?\s*)?free|\$\s*0(?:\.00)?',
                                str(data.get('terms') or '').strip(), re.I)):
        return None
    try:
        if data.get('expected') != workout.review_hash(snapshot, submit, request, details):
            return None
    except (KeyError, ValueError, TypeError):
        return None
    return {'bot': morning['bot'], 'time': details['time'], 'session': request['identity'], 'browser': binding}


def cancellation_allowed(data, owner, browser):
    if data.get('kind') != 'workout_cancel': return
    import bots
    import member_bookings
    member_bookings.permitted(browser, 'browser:cancel_booking')
    if data.get('initiator'):
        origin = bots.get_bot(data['initiator'])
        if origin.get('owner') != owner or not bots.is_running(origin):
            raise BookingError('The cancellation Bot is no longer available.')
        member_bookings.permitted(origin, 'browser:read')
        member_bookings.permitted(origin, 'browser:cancel_booking')


def availability_allowed(data, owner):
    if data.get('kind') != schema.AVAILABILITY:
        return
    import bots
    import serve
    origin = bots.get_bot(data['initiator'])
    if origin.get('owner') != owner or not bots.is_running(origin) or not serve.coordinator_granted(origin):
        raise BookingError('The Overwatcher is no longer authorized to check availability.')


class BookingStore:
    def __init__(self, path=None):
        self.path=Path(path) if path else data_dir()/'bookings.sqlite3'
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS bookings (id TEXT PRIMARY KEY,owner TEXT NOT NULL,conversation TEXT NOT NULL,revision TEXT NOT NULL,state TEXT NOT NULL,sealed TEXT NOT NULL,updated REAL NOT NULL,request_key TEXT)')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS booking_request ON bookings(owner,request_key) WHERE request_key IS NOT NULL')
            db.execute('CREATE TABLE IF NOT EXISTS booking_wires (nonce TEXT PRIMARY KEY,id TEXT NOT NULL,owner TEXT NOT NULL,bot TEXT NOT NULL,host TEXT NOT NULL,sha TEXT NOT NULL,stage TEXT NOT NULL,created REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0)')
            db.execute('CREATE TABLE IF NOT EXISTS workout_auto_policy (owner TEXT PRIMARY KEY, revision TEXT NOT NULL, sealed TEXT NOT NULL)')
            columns = {'auto_due': 'REAL', 'auto_policy': 'TEXT'}
            if not columns.keys() <= {col['name'] for col in db.execute('PRAGMA table_info(bookings)')}:
                db.execute('BEGIN IMMEDIATE')
                existing = {col['name'] for col in db.execute('PRAGMA table_info(bookings)')}
                for name, kind in columns.items():
                    if name not in existing:
                        db.execute(f'ALTER TABLE bookings ADD COLUMN {name} {kind}')
            db.execute("CREATE INDEX IF NOT EXISTS workout_due_review ON bookings(auto_due) WHERE state='proposed' AND auto_due IS NOT NULL")
        self.path.chmod(0o600)

    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=10);db.row_factory=sqlite3.Row
        try:
            with db: yield db
        finally: db.close()

    def get(self, owner, ident):
        with self.db() as db: row=db.execute('SELECT * FROM bookings WHERE owner=? AND id=?',(owner,ident)).fetchone()
        if not row: raise BookingError('Booking not found in your account.')
        value=dict(row);value['data']=connectors.unseal_tokens(value.pop('sealed'))
        return value

    def create(self, owner, conversation, request_key=None):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if request_key:
                old=db.execute('SELECT id FROM bookings WHERE owner=? AND request_key=?',(owner,request_key)).fetchone()
                if old: return self.get(owner,old['id'])
            ident=uuid.uuid4().hex
            db.execute('INSERT INTO bookings (id,owner,conversation,revision,state,sealed,updated,request_key) VALUES (?,?,?,?,?,?,?,?)',
                (ident,owner,conversation,uuid.uuid4().hex,'collecting',connectors.seal_tokens({'details':{},'messages':[],'steps':[]}),time.time(),request_key))
        return self.get(owner,ident)

    def update(self, row, data, state, *, preserve_review_time=False):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            updated = row['updated'] if preserve_review_time else time.time()
            changed=db.execute('UPDATE bookings SET sealed=?,state=?,revision=?,updated=?,auto_due=NULL,auto_policy=NULL WHERE owner=? AND id=? AND revision=?',
                (connectors.seal_tokens(data),state,uuid.uuid4().hex,updated,row['owner'],row['id'],row['revision'])).rowcount
            if changed!=1: raise BookingError('This booking changed in another request. Check the latest proposal.')
        return self.get(row['owner'],row['id'])

    def set_workout_auto(self, row):
        scope = workout_auto_scope(row['data'])
        if not scope or row['state'] != 'proposed' or row['updated'] + REVIEW_SECONDS <= time.time():
            raise BookingError('Use the current free Level 6 morning booking review to enable auto-yes.')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT id FROM bookings WHERE owner=? AND id=? AND revision=? AND state=?',
                (row['owner'], row['id'], row['revision'], 'proposed')).fetchone()
            if not current:
                raise BookingError('The booking review changed. Use the latest free morning review to enable auto-yes.')
            db.execute('UPDATE bookings SET auto_due=NULL,auto_policy=NULL WHERE owner=? AND auto_due IS NOT NULL', (row['owner'],))
            db.execute('INSERT OR REPLACE INTO workout_auto_policy VALUES (?,?,?)',
                (row['owner'], uuid.uuid4().hex, connectors.seal_tokens(scope)))

    def disable_workout_auto(self, owner):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM workout_auto_policy WHERE owner=?', (owner,))
            db.execute('UPDATE bookings SET auto_due=NULL,auto_policy=NULL WHERE owner=? AND auto_due IS NOT NULL', (owner,))

    def arm_workout_auto(self, row):
        scope = workout_auto_scope(row['data'])
        if not scope or row['state'] != 'proposed':
            return None
        due = min(row['updated'] + REVIEW_SECONDS, row['data']['details']['start']) - AUTO_LEAD_SECONDS
        if due < time.time() + 30:
            return None
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT id FROM bookings WHERE owner=? AND id=? AND revision=? AND state=?',
                (row['owner'], row['id'], row['revision'], 'proposed')).fetchone()
            policy = db.execute('SELECT * FROM workout_auto_policy WHERE owner=?', (row['owner'],)).fetchone()
            if not current or not policy or connectors.unseal_tokens(policy['sealed']) != scope:
                return None
            db.execute('UPDATE bookings SET auto_due=NULL,auto_policy=NULL WHERE owner=? AND auto_due IS NOT NULL', (row['owner'],))
            db.execute('UPDATE bookings SET auto_due=?,auto_policy=? WHERE id=? AND revision=?',
                (due, policy['revision'], row['id'], row['revision']))
        return due

    def due_workout_reviews(self):
        with self.db() as db:
            now = time.time()
            return [dict(row) for row in db.execute(
                """SELECT owner,id,revision,conversation FROM bookings
                   WHERE state='proposed' AND auto_due<=? AND updated>? ORDER BY auto_due LIMIT 100""",
                (now, now - REVIEW_SECONDS))]

    def discard_workout_auto(self, owner, ident, revision):
        with self.db() as db:
            db.execute('UPDATE bookings SET auto_due=NULL,auto_policy=NULL WHERE owner=? AND id=? AND revision=?',
                (owner, ident, revision))

    def claim(self, owner, ident, revision, conversation, assistant_id, *, automatic=False):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM bookings WHERE owner=? AND id=?',(owner,ident)).fetchone()
            if not row or row['conversation']!=conversation or row['revision']!=revision:
                raise BookingError('That booking proposal changed. Review the latest details before saying yes.')
            if row['state']!='proposed': raise BookingError('This booking has already been answered or submitted. It will not be submitted again.')
            data=connectors.unseal_tokens(row['sealed'])
            if data.get('kind') == schema.AVAILABILITY:
                raise BookingError('An availability lookup cannot submit a booking.')
            now = time.time()
            if now-row['updated']>REVIEW_SECONDS or data.get('assistant_id')!=assistant_id:
                raise BookingError('The booking review expired. Ask me to check availability again.')
            if automatic:
                policy = db.execute('SELECT * FROM workout_auto_policy WHERE owner=?', (owner,)).fetchone()
                scope = workout_auto_scope(data)
                if (row['auto_due'] is None or row['auto_due'] > now or not policy or row['auto_policy'] != policy['revision']
                        or not scope or connectors.unseal_tokens(policy['sealed']) != scope
                        or data['details']['start'] <= now):
                    raise BookingError('Auto-yes is no longer authorized for this class. Nothing was booked.')
                data['auto_policy'] = policy['revision']
            db.execute('UPDATE bookings SET state=?,updated=?,revision=?,sealed=?,auto_due=NULL,auto_policy=NULL WHERE id=?',
                ('submitting',now,uuid.uuid4().hex,connectors.seal_tokens(data),ident))
        return self.get(owner,ident)

    @staticmethod
    def auto_still_allowed(db, owner, data, stage):
        if stage != 'submit' or not data.get('auto_policy'):
            return True
        import bots
        import serve
        policy = db.execute('SELECT revision FROM workout_auto_policy WHERE owner=?', (owner,)).fetchone()
        origin = bots.get_bot(data['morning_offer']['bot'])
        return bool(policy and policy['revision'] == data['auto_policy'] and data['details']['start'] > time.time()
                    and origin.get('owner') == owner and bots.is_running(origin) and serve.coordinator_granted(origin))

    def wire(self, row, bot, host, stage):
        data=row['data']
        if (stage == schema.AVAILABILITY) != (data.get('kind') == schema.AVAILABILITY):
            raise BookingError('Availability can only read open times.')
        if stage == schema.AVAILABILITY and row['state'] != 'preparing':
            raise BookingError('The availability lookup is no longer active.')
        if stage=='submit' and row['state']!='submitting': raise BookingError('Only your confirmed proposal may be submitted.')
        if stage=='prepare' and row['state']!='preparing': raise BookingError('Booking preparation is not active.')
        if stage=='verify' and (data.get('kind')!='workout' or row['state']!='submitting' or data.get('cancel_requested')):
            raise BookingError('Only an existing workout submission can be verified.')
        nonce=secrets.token_hex(32)
        spec={'id':row['id'],'nonce':nonce,'stage':stage,'url':data['url'],'details':data['details'],'steps':data.get('steps',[])}
        if stage=='submit': spec.update(expected=data['expected'],submit=data['submit'])
        cancellation = data.get('kind') == 'workout_cancel'
        action = workout.ACTION if data.get('kind') in {'workout', 'workout_cancel'} else schema.ACTION
        if cancellation:
            spec.update(operation='cancel', window=data['window'], identity=data['identity'])
            if stage == 'submit': spec['terms'] = data['terms']
        if action == workout.ACTION:
            if stage in {'submit', 'verify'}: spec['request'] = data['request']
            if stage == 'verify': spec['steps'] = []
            workout.task(spec)
        else:
            schema.task(spec)
        text=json.dumps({action:spec},sort_keys=True)
        with self.db() as db:
            db.execute('INSERT INTO booking_wires (nonce,id,owner,bot,host,sha,stage,created) VALUES (?,?,?,?,?,?,?,?)',
                (hashlib.sha256(nonce.encode()).hexdigest(),row['id'],row['owner'],bot,host,hashlib.sha256(text.encode()).hexdigest(),stage,time.time()))
        return text

    def authorize(self, owner, bot, host, text):
        # Only immutable server-issued tasks get a task-local booking operation.
        try:
            action,spec=workout.wire(text)
        except Exception: raise BookingError('Invalid booking browser authority.') from None
        key=hashlib.sha256(spec['nonce'].encode()).hexdigest()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            wire=db.execute('SELECT * FROM booking_wires WHERE nonce=?',(key,)).fetchone()
            current=db.execute('SELECT state,sealed FROM bookings WHERE owner=? AND id=?',(owner,spec['id'])).fetchone()
            if (not wire or wire['owner']!=owner or wire['bot']!=bot or wire['host']!=host or wire['used']
                    or wire['sha']!=hashlib.sha256(text.encode()).hexdigest() or time.time()-wire['created']>120
                    or not current or current['state']!=('submitting' if spec['stage'] in {'submit', 'verify'} else 'preparing')):
                raise BookingError('This booking browser request is stale, foreign or already used.')
            import bots
            import browser_hosts
            import serve
            record = bots.get_bot(bot)
            data = connectors.unseal_tokens(current['sealed'])
            if not self.auto_still_allowed(db, owner, data, spec['stage']):
                raise BookingError('Auto-yes is no longer authorized for this class.')
            if (spec['stage'] == schema.AVAILABILITY) != (data.get('kind') == schema.AVAILABILITY):
                raise BookingError('The booking operation changed.')
            if spec['stage'] == schema.AVAILABILITY and data.get('cancel_requested'):
                raise BookingError('The availability lookup was stopped.')
            availability_allowed(data, owner)
            if (spec.get('operation') == 'cancel') != (data.get('kind') == 'workout_cancel'):
                raise BookingError('The reviewed workout operation changed.')
            try: cancellation_allowed(data, owner, record)
            except ValueError: raise BookingError('This Bot restricts class cancellation.') from None
            bound = browser_hosts.host_for(owner, bot)
            saved = data.get('browser_binding', {})
            if spec['stage'] == 'verify' and data.get('cancel_requested'):
                raise BookingError('Booking verification was stopped.')
            if (record.get('owner') != owner or record.get('status') != 'running' or not serve.browser_bot_granted(record)
                    or not bound or bound.host_id != host or not bound.is_available()
                    or saved != {'bot':bot,'host':host,'allowlist':record.get('browser_allowlist')}):
                raise BookingError('The booking Browser Bot or host changed.')
            db.execute('UPDATE booking_wires SET used=1 WHERE nonce=?',(key,))
        return True


    def request_cancel(self, owner, ident):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT sealed,state FROM bookings WHERE owner=? AND id=?',(owner,ident)).fetchone()
            if row and row['state'] in {'preparing','submitting'}:
                data=connectors.unseal_tokens(row['sealed']);data['cancel_requested']=True
                db.execute('UPDATE bookings SET sealed=? WHERE owner=? AND id=?',(connectors.seal_tokens(data),owner,ident))

    def active(self, owner, bot, host, text):
        try:
            action,spec=workout.wire(text)
            key=hashlib.sha256(spec['nonce'].encode()).hexdigest()
            row=self.get(owner,spec['id'])
            if (spec['stage'] == schema.AVAILABILITY) != (row['data'].get('kind') == schema.AVAILABILITY): return False
            if (spec.get('operation') == 'cancel') != (row['data'].get('kind') == 'workout_cancel'): return False
            with self.db() as db:
                wire=db.execute('SELECT * FROM booking_wires WHERE nonce=?',(key,)).fetchone()
                if not self.auto_still_allowed(db, owner, row['data'], spec['stage']): return False
            import bots
            import browser_hosts
            import serve
            live=bots.get_bot(bot);bound=browser_hosts.host_for(owner,bot)
            availability_allowed(row['data'], owner)
            cancellation_allowed(row['data'], owner, live)
            return bool(wire and wire['used']==1 and wire['owner']==owner and wire['bot']==bot and wire['host']==host
                and wire['sha']==hashlib.sha256(text.encode()).hexdigest()
                and row['state']==('submitting' if spec['stage'] in {'submit', 'verify'} else 'preparing')
                and not row['data'].get('cancel_requested')
                and live.get('owner')==owner and live.get('status')=='running' and serve.browser_bot_granted(live)
                and bound and bound.host_id==host and bound.is_available()
                and row['data'].get('browser_binding')=={'bot':bot,'host':host,'allowlist':live.get('browser_allowlist')})
        except Exception: return False
