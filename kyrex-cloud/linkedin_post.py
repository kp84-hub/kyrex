"""Owner-scoped LinkedIn OAuth and exact, single-use post reviews."""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import requests

import connectors
from paths import data_dir


AUTH = 'https://www.linkedin.com/oauth/v2/authorization'
TOKEN = 'https://www.linkedin.com/oauth/v2/accessToken'
USERINFO = 'https://api.linkedin.com/v2/userinfo'
POSTS = 'https://api.linkedin.com/v2/ugcPosts'
SCOPES = {'openid', 'profile', 'w_member_social'}
CALLBACK = '/api/connections/linkedin/callback'
REVIEW_TTL = 86400
SUBMISSION_TIMEOUT = 90
MEMBER = re.compile(r'[A-Za-z0-9_-]{1,120}')
RECEIPT = re.compile(r'urn:li:(?:share|ugcPost|activity):[0-9]{1,30}')


class LinkedInError(connectors.ConnectorError):
    pass


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _config():
    client, secret, redirect = (os.environ.get('KYREX_LINKEDIN_' + key, '').strip()
                                for key in ('CLIENT_ID', 'CLIENT_SECRET', 'REDIRECT_URI'))
    try:
        target = urlsplit(redirect)
        valid = (target.scheme == 'https' and target.hostname and target.username is None
                 and target.path == CALLBACK and not target.query and not target.fragment)
    except ValueError:
        valid = False
    if not (client and secret and valid):
        raise LinkedInError('LinkedIn posting needs a LinkedIn OAuth app configured on Kyrex Cloud.')
    return {'client_id': client, 'client_secret': secret, 'redirect_uri': redirect}


def _app(config):
    return _digest(json.dumps([config['client_id'], config['redirect_uri']]))


def _request(method, url, *, token=None, form=None, body=None):
    # Callers use fixed LinkedIn endpoints. No user input can select a host.
    headers = {'Accept': 'application/json', 'X-Restli-Protocol-Version': '2.0.0'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    with requests.request(method, url, headers=headers, data=form, json=body,
                          allow_redirects=False, timeout=(5, 15), stream=True) as result:
        if url == POSTS:
            return result.status_code, result.headers.get('X-RestLi-Id', ''), {}
        raw = bytearray()
        deadline = time.monotonic() + 25
        for chunk in result.iter_content(8192):
            raw.extend(chunk)
            if len(raw) > 65536 or time.monotonic() > deadline:
                raise LinkedInError('LinkedIn returned an invalid authorization response.')
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            value = {}
        return result.status_code, '', value if isinstance(value, dict) else {}


def validate_post(body, audience):
    if (not isinstance(body, str) or not body.strip() or len(body) > 3000
            or any(ord(c) < 32 and c not in '\n\t' for c in body)):
        raise LinkedInError('Provide LinkedIn post text between 1 and 3,000 characters.')
    if audience not in ('public', 'connections'):
        raise LinkedInError('Choose Public or Connections only.')


class PostStore:
    def __init__(self, path=None, request=None):
        self.path = Path(path) if path is not None else data_dir() / 'linkedin_posts.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        self.request = request or _request
        with self.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS grants (
                owner TEXT PRIMARY KEY, revision TEXT NOT NULL, app TEXT NOT NULL,
                expires REAL NOT NULL, sealed TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS oauth (
                owner TEXT PRIMARY KEY, state TEXT NOT NULL, app TEXT NOT NULL,
                expires REAL NOT NULL, claimed INTEGER NOT NULL DEFAULT 0)''')
            db.execute('''CREATE TABLE IF NOT EXISTS posts (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, revision TEXT NOT NULL,
                grant_revision TEXT NOT NULL, sealed TEXT NOT NULL,
                state TEXT NOT NULL, expires REAL NOT NULL, updated REAL NOT NULL,
                receipt TEXT NOT NULL DEFAULT '')''')

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=20)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def _grant(self, db, owner):
        try:
            app = _app(_config())
        except LinkedInError:
            return None, {}
        row = db.execute('SELECT * FROM grants WHERE owner=? AND app=? AND expires>?',
                         (owner, app, time.time() + 25)).fetchone()
        return row, connectors.unseal_tokens(row['sealed']) if row else {}

    def status(self, owner):
        try:
            _config()
        except LinkedInError:
            return {'configured': False, 'connected': False}
        with self.db() as db:
            _, grant = self._grant(db, owner)
        return {'configured': True, 'connected': bool(grant), 'account': grant.get('name', '')}

    def begin(self, owner):
        config = _config()
        state = secrets.token_urlsafe(32)
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO oauth VALUES (?,?,?,?,0)',
                       (owner, _digest(state), _app(config), time.time() + 600))
        return {'authorization_url': AUTH + '?' + urlencode({
            'client_id': config['client_id'], 'redirect_uri': config['redirect_uri'],
            'response_type': 'code', 'scope': ' '.join(sorted(SCOPES)), 'state': state,
        })}

    def connect(self, owner, state, code):
        config = _config()
        if not state or len(state) > 128 or not code or len(code) > 2048:
            raise LinkedInError('Start LinkedIn authorization again in Connections.')
        binding = (owner, _digest(state), _app(config))
        with self.db() as db:
            changed = db.execute('''UPDATE oauth SET claimed=1
                WHERE owner=? AND state=? AND app=? AND claimed=0 AND expires>?''',
                (*binding, time.time())).rowcount
        if not changed:
            raise LinkedInError('This LinkedIn authorization expired or belongs to another account.')
        status, _, value = self.request('POST', TOKEN, form={
            **config, 'code': code, 'grant_type': 'authorization_code',
        })
        token = value.get('access_token')
        lifetime = value.get('expires_in')
        returned = value.get('scope')
        if (status != 200 or not isinstance(token, str) or not re.fullmatch(r'[!-~]{1,4096}', token)
                or type(lifetime) is not int or lifetime <= 25
                or (returned is not None and (not isinstance(returned, str)
                                              or not SCOPES <= set(returned.replace(',', ' ').split())))):
            raise LinkedInError('LinkedIn did not grant posting access. Reconnect from Connections.')
        status, _, profile = self.request('GET', USERINFO, token=token)
        sub, name = profile.get('sub'), profile.get('name')
        if (status != 200 or not isinstance(sub, str) or not MEMBER.fullmatch(sub)
                or not isinstance(name, str) or not name.strip()):
            raise LinkedInError('LinkedIn did not identify the member account.')
        grant = connectors.seal_tokens({'member': sub, 'name': ' '.join(name.split())[:120], 'token': token})
        with self.db() as db:
            if not db.execute('DELETE FROM oauth WHERE owner=? AND state=? AND app=? AND claimed=1 AND expires>?',
                              (*binding, time.time())).rowcount:
                raise LinkedInError('This LinkedIn authorization was replaced or expired.')
            db.execute('INSERT OR REPLACE INTO grants VALUES (?,?,?,?,?)',
                       (owner, secrets.token_hex(16), binding[2], time.time() + lifetime, grant))

    def disconnect(self, owner):
        with self.db() as db:
            db.execute('DELETE FROM oauth WHERE owner=?', (owner,))
            db.execute('DELETE FROM grants WHERE owner=?', (owner,))
        return self.status(owner)

    def prepare(self, owner, conversation, turn, body, audience):
        validate_post(body, audience)
        identity = _digest(json.dumps([owner, conversation, turn]))
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = self._row(db, owner, identity, required=False)
            if previous:
                document = connectors.unseal_tokens(previous['sealed'])
                if (document['body'], document['audience']) != (body, audience):
                    raise LinkedInError('This request ID already belongs to another post.')
                return identity
            _config()
            row, grant = self._grant(db, owner)
            if not grant:
                raise LinkedInError('Connect your LinkedIn account under Connections before preparing a post.')
            sealed = connectors.seal_tokens({'body': body, 'audience': audience, 'account': grant['name']})
            now = time.time()
            db.execute('''INSERT INTO posts (id,owner,revision,grant_revision,sealed,state,expires,updated)
                          VALUES (?,?,?,?,?,'draft',?,?)''',
                       (identity, owner, secrets.token_hex(16), row['revision'], sealed, now + REVIEW_TTL, now))
        return identity

    @staticmethod
    def _row(db, owner, identity, *, required=True):
        row = db.execute('SELECT * FROM posts WHERE id=? AND owner=?', (identity, owner)).fetchone()
        if not row and required:
            raise LinkedInError('LinkedIn post review is unavailable.')
        return row

    def view(self, owner, identity):
        with self.db() as db:
            row = self._row(db, owner, identity)
            connection, grant = self._grant(db, owner)
        state = row['state']
        if state == 'sending' and time.time() - row['updated'] >= SUBMISSION_TIMEOUT:
            state = 'unknown'
        if state == 'draft' and (row['expires'] <= time.time()
                                or not grant or connection['revision'] != row['grant_revision']):
            state = 'expired'
        return {**connectors.unseal_tokens(row['sealed']), 'state': state, 'revision': row['revision'],
                'url': 'https://www.linkedin.com/feed/update/' + row['receipt'] + '/' if row['receipt'] else ''}

    def decide(self, owner, identity, revision, decision):
        if decision not in ('publish', 'discard'):
            raise LinkedInError('Choose Publish or Discard.')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._row(db, owner, identity)
            if row['revision'] != revision:
                raise LinkedInError('Reload the current post review before continuing.')
            claimed = row['state'] == 'draft'
            if claimed and decision == 'publish':
                connection, grant = self._grant(db, owner)
                if row['expires'] <= time.time() or not grant or connection['revision'] != row['grant_revision']:
                    raise LinkedInError('The LinkedIn connection or review expired. Prepare a new post.')
            if claimed:
                db.execute('UPDATE posts SET state=?, updated=? WHERE id=? AND owner=?',
                           ('sending' if decision == 'publish' else 'discarded', time.time(), identity, owner))
        if claimed and decision == 'publish':
            self._publish(owner, identity)
        return self.view(owner, identity)

    def _publish(self, owner, identity):
        # The sending state is already durable. Recheck the grant under the
        # same lock used for disconnect and replacement before starting POST.
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._row(db, owner, identity)
            connection, grant = self._grant(db, owner)
            state, receipt = 'rejected', ''
            if grant and row['grant_revision'] == connection['revision'] and row['expires'] > time.time():
                post = connectors.unseal_tokens(row['sealed'])
                body = _post_body(grant['member'], post)
                try:
                    status, value, _ = self.request('POST', POSTS, token=grant['token'], body=body)
                except (requests.RequestException, OSError, LinkedInError):
                    status, value = 0, ''
                if status == 201 and isinstance(value, str) and RECEIPT.fullmatch(value):
                    state, receipt = 'published', value
                elif status == 401:
                    db.execute('UPDATE grants SET expires=? WHERE owner=? AND revision=?',
                               (time.time(), owner, connection['revision']))
                elif status not in (400, 401, 403, 404, 429):
                    state = 'unknown'
            db.execute('UPDATE posts SET state=?, receipt=?, updated=? WHERE id=? AND owner=?',
                       (state, receipt, time.time(), identity, owner))


def _post_body(member, post):
    validate_post(post['body'], post['audience'])
    return {
        'author': 'urn:li:person:' + member,
        'lifecycleState': 'PUBLISHED',
        'specificContent': {'com.linkedin.ugc.ShareContent': {
            'shareCommentary': {'text': post['body']}, 'shareMediaCategory': 'NONE',
        }},
        'visibility': {'com.linkedin.ugc.MemberNetworkVisibility':
                       'PUBLIC' if post['audience'] == 'public' else 'CONNECTIONS'},
    }
