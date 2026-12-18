"""Owner-only Kbot inference accounting. Never store prompts, pictures or API keys."""
from datetime import datetime, timezone
import time

from fastapi import HTTPException
from voice_speech import VoiceSpeech

# Nano-USD per token (input, output). Published list prices, before provider fees.
RATES = {'groq': (800, 4000), 'opencode': (113, 382)}
MODEL = 'qwen3.8-omni-flash'
BASE = 'https://opencode.ai/inference/openai/v1'
DEFAULT_CENTS = 500
CENT = 10_000_000
MAX_OUTPUT = 768


def connection(owner):
    """Only use an explicitly saved paid Console connection. Never borrow Go keys."""
    import provider_profiles
    options = [p for p in provider_profiles.list_profiles(owner)
               if p.get('provider') in ('opencode', 'openai', 'openai-compatible')
               and p.get('has_api_key') and str(p.get('base_url')).rstrip('/') == BASE]
    if len(options) != 1:
        return None
    profile = provider_profiles.get_profile(owner, options[0]['id'])
    if (not profile or not profile.get('api_key') or profile.get('provider') != options[0]['provider']
            or str(profile.get('base_url')).rstrip('/') != BASE):
        return None
    return {'provider':'opencode', 'base_url':BASE, 'model':MODEL,
            'api_key':profile['api_key'], 'headers':{}}


def begin(db):
    db.execute('BEGIN IMMEDIATE')
    db.execute('CREATE TABLE IF NOT EXISTS kbot_limits (owner TEXT PRIMARY KEY, cents INTEGER NOT NULL)')
    db.execute('''CREATE TABLE IF NOT EXISTS kbot_cost (
        id INTEGER PRIMARY KEY, owner TEXT, month TEXT, at REAL, command TEXT,
        provider TEXT, task TEXT, amount INTEGER, estimated INTEGER)''')
    db.execute('CREATE INDEX IF NOT EXISTS kbot_month ON kbot_cost(owner, month, at)')
    return datetime.now(timezone.utc).strftime('%Y-%m')


def amount(db, owner, month):
    row = db.execute('SELECT cents FROM kbot_limits WHERE owner=?', (owner,)).fetchone()
    used = db.execute('SELECT COALESCE(SUM(amount),0) FROM kbot_cost WHERE owner=? AND month=?',
                      (owner, month)).fetchone()[0]
    return (row[0] if row else DEFAULT_CENTS), used


def status(owner, change=None):
    if change is not None and (type(change) is not int or not 0 <= change <= 5000):
        raise HTTPException(400, 'Choose a vision budget from zero to fifty dollars.')
    with VoiceSpeech().db() as db:
        month = begin(db)
        if change is not None:
            db.execute('INSERT OR REPLACE INTO kbot_limits VALUES (?,?)', (owner, change))
        cents, used = amount(db, owner, month)
        last = db.execute('''SELECT SUM(amount),COUNT(*),MAX(estimated) FROM kbot_cost
            WHERE owner=? AND month=? GROUP BY command ORDER BY MAX(id) DESC LIMIT 1''',
            (owner, month)).fetchone()
    try:
        available = connection(owner) is not None
    except Exception:
        available = False
    return {'month':month, 'budget_cents':cents, 'used_nano':used,
            'last_nano':last[0] if last else 0, 'last_calls':last[1] if last else 0,
            'opencode':available}


def reserve(owner, command, provider, task):
    # Conservative estimate for bounded short prompts + one downscaled JPEG.
    # If a call times out or omits usage the reservation remains charged.
    incoming, outgoing = RATES[provider]
    maximum = 8192 * incoming + MAX_OUTPUT * outgoing
    with VoiceSpeech().db() as db:
        month = begin(db)
        cents, used = amount(db, owner, month)
        if used + maximum > cents * CENT:
            raise HTTPException(402, 'Kbot vision budget reached.')
        if db.execute('SELECT COUNT(*) FROM kbot_cost WHERE owner=? AND at>?',
                      (owner, time.time()-60)).fetchone()[0] >= 15:
            raise HTTPException(429, 'Kbot vision is busy.')
        return db.execute('INSERT INTO kbot_cost VALUES(NULL,?,?,?,?,?,?,?,1)',
                          (owner, month, time.time(), command, provider, task, maximum)).lastrowid


def settle(owner, ticket, provider, usage):
    if not isinstance(usage, dict):
        return
    inputs, outputs = usage.get('prompt_tokens'), usage.get('completion_tokens')
    if not (type(inputs) is int and 0 < inputs <= 2_000_000
            and type(outputs) is int and 0 <= outputs <= 2_000_000):
        return
    incoming, outgoing = RATES[provider]
    with VoiceSpeech().db() as db:
        db.execute('UPDATE kbot_cost SET amount=?, estimated=0 WHERE owner=? AND id=? AND provider=? AND estimated=1',
                   (inputs * incoming + outputs * outgoing, owner, ticket, provider))
