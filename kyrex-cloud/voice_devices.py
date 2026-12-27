"""Owner-scoped voice clients and one explicit, renewable listening lease."""
import hashlib
import secrets
import sqlite3
import time
from pathlib import Path
from paths import data_dir


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class VoiceLeaseError(ValueError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


class VoiceTurnBusy(VoiceLeaseError):
    def __init__(self, request_id, lease_digest):
        super().__init__('turn_busy', 'A voice request is still running. Check the voice chat before switching devices.')
        self.request_id = request_id
        self.lease_digest = lease_digest


class VoiceDevices:
    LEASE_SECONDS = 45
    COOLDOWN_SECONDS = 2
    # A delayed heartbeat may renew only the exact, unchanged lease. A new
    # claim, explicit Stop or revoked pairing still prevents recovery.
    RECOVERY_SECONDS = 90

    def __init__(self, path=None):
        self.path = Path(path) if path else data_dir() / 'voice_devices.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS codes (owner TEXT PRIMARY KEY, code TEXT UNIQUE, conversation TEXT, expires REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS voice_clients (id TEXT PRIMARY KEY, owner TEXT, token TEXT UNIQUE, conversation TEXT, expires REAL, name TEXT, platform TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS voice_threads (owner TEXT PRIMARY KEY, conversation TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS voice_leases (owner TEXT PRIMARY KEY, client TEXT, secret TEXT, name TEXT, expires REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS voice_turns (owner TEXT PRIMARY KEY, request TEXT, until REAL)')
            db.execute('''CREATE TABLE IF NOT EXISTS voice_approval_reviews
                (owner TEXT PRIMARY KEY, lease TEXT, conversation TEXT, task TEXT, approval TEXT, expires REAL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS voice_approval_replies
                (owner TEXT, request TEXT, PRIMARY KEY (owner, request))''')
            if 'state' not in {row[1] for row in db.execute('PRAGMA table_info(voice_turns)')}:
                # Existing reservations remain conservative until their deadline.
                db.execute("ALTER TABLE voice_turns ADD COLUMN state TEXT NOT NULL DEFAULT 'running'")
            db.execute('CREATE TABLE IF NOT EXISTS voice_code_labels (owner TEXT PRIMARY KEY, name TEXT, platform TEXT)')
            # Preserve v0.1–v0.3 credentials, moving plaintext-free hashes once.
            if db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='devices'").fetchone():
                for owner, token, cid, expiry in db.execute('SELECT * FROM devices').fetchall():
                    db.execute('INSERT OR IGNORE INTO voice_clients VALUES (?,?,?,?,?,?,?)',
                               (secrets.token_hex(16), owner, token, cid, expiry, 'Android phone', 'android'))
                    db.execute('INSERT OR IGNORE INTO voice_threads VALUES (?,?)', (owner, cid))
                db.execute('DROP TABLE devices')
        self.path.chmod(0o600)

    def db(self):
        return sqlite3.connect(self.path, timeout=10)

    def remember(self, owner, conversation):
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO voice_threads VALUES (?,?)', (owner, conversation))
            db.execute('UPDATE voice_clients SET conversation=? WHERE owner=?', (conversation, owner))

    def begin(self, owner, conversation, name='Android phone', platform='android'):
        if platform not in ('android', 'windows') or not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
            raise ValueError('Choose Android or Windows and a device name of up to 60 characters.')
        code = secrets.token_urlsafe(24)
        expiry = time.time() + 600
        with self.db() as db:
            db.execute('DELETE FROM codes WHERE expires <= ?', (time.time(),))
            db.execute('INSERT OR REPLACE INTO codes VALUES (?,?,?,?)', (owner, digest(code), conversation, expiry))
            db.execute('INSERT OR REPLACE INTO voice_code_labels VALUES (?,?,?)', (owner, name.strip(), platform))
            db.execute('INSERT OR REPLACE INTO voice_threads VALUES (?,?)', (owner, conversation))
        return {'pairing_code': code, 'expires_at': expiry}

    def redeem(self, code, *, native=False):
        if not isinstance(code, str) or not 20 <= len(code) <= 100:
            raise ValueError('Invalid or expired voice pairing code.')
        token = ('kyrex_native_v1_' if native else '') + secrets.token_urlsafe(32)
        device_id = secrets.token_hex(16)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT owner, conversation, expires FROM codes WHERE code=?', (digest(code),)).fetchone()
            if not row or row[2] <= time.time():
                raise ValueError('Invalid or expired voice pairing code.')
            label = db.execute('SELECT name, platform FROM voice_code_labels WHERE owner=?', (row[0],)).fetchone() or ('Android phone', 'android')
            db.execute('DELETE FROM codes WHERE owner=?', (row[0],))
            if db.execute('SELECT COUNT(*) FROM voice_clients WHERE owner=? AND expires>?', (row[0], time.time())).fetchone()[0] >= 12:
                raise ValueError('Disconnect an old voice device before pairing another.')
            db.execute('INSERT INTO voice_clients VALUES (?,?,?,?,?,?,?)',
                       (device_id, row[0], digest(token), row[1], time.time() + 365 * 86400, *label))
        return {'device_token': token, 'device_id': device_id, 'conversation_id': row[1]}

    def resolve_device(self, token):
        if not isinstance(token, str) or not 30 <= len(token) <= 100:
            raise ValueError('Voice device is not paired.')
        with self.db() as db:
            row = db.execute('SELECT owner, conversation, id, expires FROM voice_clients WHERE token=?', (digest(token),)).fetchone()
        if not row or row[3] <= time.time():
            raise ValueError('Voice pairing expired or was revoked. Pair again.')
        return row[:3]

    def resolve(self, token):
        return self.resolve_device(token)[:2]

    def view(self, owner):
        with self.db() as db:
            clients = db.execute('SELECT id, name, platform, expires FROM voice_clients WHERE owner=? AND expires>?', (owner, time.time())).fetchall()
            row = db.execute('SELECT conversation FROM voice_threads WHERE owner=?', (owner,)).fetchone()
            pending = db.execute('SELECT conversation FROM codes WHERE owner=? AND expires>?', (owner, time.time())).fetchone()
            active = db.execute('SELECT name, expires FROM voice_leases WHERE owner=? AND expires>?', (owner, time.time())).fetchone()
        return {'paired': bool(clients), 'conversation_id': row[0] if row else pending[0] if pending else None,
                'devices': [dict(zip(('id', 'name', 'platform', 'expires_at'), client)) for client in clients],
                'active_device': {'name': active[0], 'expires_at': active[1]} if active else None}

    def revoke(self, owner, device_id=None):
        with self.db() as db:
            if device_id:
                db.execute('DELETE FROM voice_clients WHERE owner=? AND id=?', (owner, device_id))
                db.execute('DELETE FROM voice_leases WHERE owner=? AND client=?', (owner, 'device:' + device_id))
            else:
                db.execute('DELETE FROM voice_clients WHERE owner=?', (owner,))
                db.execute('DELETE FROM codes WHERE owner=?', (owner,))
                db.execute('DELETE FROM voice_leases WHERE owner=?', (owner,))

    def claim(self, owner, client, name, takeover=False, *, replace=False, previous=None):
        secret = secrets.token_urlsafe(32)
        now = time.time()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT client, name, expires, secret FROM voice_leases WHERE owner=?', (owner,)).fetchone()
            if previous is not None and (not row or row[0] != client or row[3] != digest(previous)):
                raise VoiceLeaseError('moved', 'Another listener started while waiting. Start again to switch.')
            if row and row[2] > now and row[0] != client and not takeover:
                raise VoiceLeaseError('active', f'Voice is listening on {row[1]}. Select Use this browser to switch.')
            busy = db.execute('SELECT until, state, request FROM voice_turns WHERE owner=?', (owner,)).fetchone()
            if busy and busy[0] > now and busy[1] != 'cooldown':
                if not replace:
                    raise VoiceTurnBusy(busy[2], row[3] if row else None)
                # Rotate the lease and detach only the observed reservation in
                # one transaction. Late finish() calls match by request ID.
                db.execute('DELETE FROM voice_turns WHERE owner=?', (owner,))
                db.execute('DELETE FROM voice_approval_reviews WHERE owner=?', (owner,))
            else:
                busy = None
            # A deliberate new claim fences the previous lease. Its completed
            # turn's wake debounce must not prevent starting voice again.
            db.execute("DELETE FROM voice_turns WHERE owner=? AND state='cooldown'", (owner,))
            db.execute('INSERT OR REPLACE INTO voice_leases VALUES (?,?,?,?,?)',
                       (owner, client, digest(secret), name[:60], now + self.LEASE_SECONDS))
        result = {'lease': secret, 'expires_at': now + self.LEASE_SECONDS}
        if busy:
            result['_replaced'] = busy[2]
        return result

    def check(self, owner, client, secret, *, renew=False):
        now = time.time()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT client, secret, expires FROM voice_leases WHERE owner=?', (owner,)).fetchone()
            if not row:
                raise VoiceLeaseError('stopped', 'Voice listening was stopped. Start listening again.')
            if row[0] != client or not secret or row[1] != digest(secret):
                raise VoiceLeaseError('moved', 'Voice listening moved to another session or device. Start listening again.')
            deadline = row[2] + self.RECOVERY_SECONDS if renew else row[2]
            if deadline <= now:
                raise VoiceLeaseError('expired', 'The voice listening session expired. Start listening again.')
            if renew:
                db.execute('UPDATE voice_leases SET expires=? WHERE owner=?', (now + self.LEASE_SECONDS, owner))
        return {'expires_at': now + self.LEASE_SECONDS if renew else row[2]}

    def release(self, owner, client, secret):
        with self.db() as db:
            db.execute('DELETE FROM voice_leases WHERE owner=? AND client=? AND secret=?', (owner, client, digest(secret)))

    def reserve(self, owner, client, secret, request_id, conversation=None, *, approval_reply=False):
        # Authorization and the single in-flight turn are checked atomically.
        now = time.time()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT client, secret, expires FROM voice_leases WHERE owner=?', (owner,)).fetchone()
            if not row or row[0] != client or not secret or row[1] != digest(secret) or row[2] <= now:
                raise ValueError('Voice session expired or moved to another device.')
            busy = db.execute('SELECT request, until FROM voice_turns WHERE owner=?', (owner,)).fetchone()
            if busy and busy[1] > now:
                raise ValueError('A voice request is already running. Check your voice chat.')
            if approval_reply:
                recorded = db.execute('INSERT OR IGNORE INTO voice_approval_replies VALUES (?,?)', (owner, request_id))
                if not recorded.rowcount:
                    raise ValueError('This voice approval reply was already handled. Check your voice chat.')
            db.execute("INSERT OR REPLACE INTO voice_turns (owner, request, until, state) VALUES (?,?,?,'running')", (owner, request_id, now + 330))
            review = db.execute('''SELECT task, approval FROM voice_approval_reviews
                WHERE owner=? AND lease=? AND conversation=? AND expires>?''',
                (owner, row[1], conversation, now)).fetchone()
            db.execute('DELETE FROM voice_approval_reviews WHERE owner=?', (owner,))
            return review

    def remember_approval(self, owner, secret, conversation, request_id, task_id, approval_id):
        now = time.time()
        with self.db() as db:
            result = db.execute('''INSERT OR REPLACE INTO voice_approval_reviews
                SELECT l.owner, l.secret, ?, ?, ?, ? FROM voice_leases l JOIN voice_turns t ON t.owner=l.owner
                WHERE l.owner=? AND l.secret=? AND l.expires>? AND t.request=? AND t.state='running' AND t.until>?''',
                (conversation, task_id, approval_id, now + 90, owner, digest(secret), now, request_id, now))
            return result.rowcount == 1

    def interrupt_turn(self, owner, client, secret, request_id):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM voice_leases WHERE owner=? AND client=? AND secret=? AND expires>?',
                              (owner, client, digest(secret), time.time())).fetchone():
                raise ValueError('Voice session expired or moved to another device.')
            row = db.execute('SELECT request FROM voice_turns WHERE owner=?', (owner,)).fetchone()
            if row and row[0] != request_id:
                raise ValueError('A newer voice request has started.')
            db.execute('DELETE FROM voice_turns WHERE owner=? AND request=?', (owner, request_id))
            db.execute('DELETE FROM voice_approval_reviews WHERE owner=?', (owner,))

    def finish(self, owner, request_id):
        # A short cooldown also excludes simultaneous wakes from a second client.
        with self.db() as db:
            db.execute("UPDATE voice_turns SET until=?, state='cooldown' WHERE owner=? AND request=?", (time.time() + self.COOLDOWN_SECONDS, owner, request_id))

    def turn_remaining(self, owner, request_id):
        """Do not let an interrupted or stale viewer overlap another voice turn."""
        with self.db() as db:
            row = db.execute('SELECT request, until FROM voice_turns WHERE owner=?', (owner,)).fetchone()
        remaining = max(0, row[1] - time.time()) if row else 0
        if remaining and row[0] != request_id:
            raise ValueError('Another voice request is still running. Check your voice chat.')
        return remaining
