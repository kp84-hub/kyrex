"""Durable owner-scoped email automation rules shared by Chat and the VPS gateway."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

_TABLE = """CREATE TABLE IF NOT EXISTS email_automation_rules (
    rule_id TEXT PRIMARY KEY, owner TEXT NOT NULL, sender TEXT NOT NULL,
    bot_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, resy_notify TEXT
)"""


def _connect():
    from paths import data_dir
    path = data_dir() / "email_automations.sqlite3"
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("BEGIN IMMEDIATE")
    db.execute(_TABLE)
    if not any(row["name"] == "resy_notify" for row in db.execute("PRAGMA table_info(email_automation_rules)")):
        # Preserve existing IDs and watcher receipts while allowing separately
        # configured filters for a sender in the same conversation.
        db.execute("ALTER TABLE email_automation_rules RENAME TO old_email_automation_rules")
        db.execute(_TABLE)
        db.execute("""INSERT INTO email_automation_rules
            (rule_id, owner, sender, bot_id, conversation_id, enabled, created_at, updated_at)
            SELECT rule_id, owner, sender, bot_id, conversation_id, enabled, created_at, updated_at
            FROM old_email_automation_rules""")
        db.execute("DROP TABLE old_email_automation_rules")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS unique_email_automation_scope
        ON email_automation_rules (owner, sender, bot_id, conversation_id, coalesce(resy_notify, ''))""")
    db.commit()
    for protected_path in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            os.chmod(protected_path, 0o600)
        except OSError:
            pass
    return db


def list_rules(owner: str) -> list[dict]:
    with _connect() as db:
        rows = db.execute(
            "SELECT rule_id, owner, sender, bot_id, conversation_id, enabled, resy_notify "
            "FROM email_automation_rules WHERE owner=? ORDER BY created_at, rule_id",
            (owner,)).fetchall()
    rules = []
    for row in rows:
        rule = dict(row)
        config = rule.pop("resy_notify")
        if config is not None:
            rule["resy_notify"] = json.loads(config)
        rules.append(rule)
    return rules


def create_rule(owner: str, sender: str, bot_id: str, conversation_id: str, *, resy_notify=None) -> dict:
    import uuid
    from datetime import datetime, timezone
    owner = str(owner or "").strip()
    now = datetime.now(timezone.utc).isoformat()
    rule_id = uuid.uuid4().hex
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        count = db.execute(
            "SELECT count(*) FROM email_automation_rules WHERE owner=?", (owner,)
        ).fetchone()[0]
        if count >= 20:
            raise ValueError("At most 20 email rules are supported")
        db.execute("""INSERT INTO email_automation_rules
            (rule_id, owner, sender, bot_id, conversation_id, enabled, created_at, updated_at, resy_notify)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)""",
                   (rule_id, owner, sender.lower(), bot_id, conversation_id, now, now,
                    json.dumps(resy_notify, sort_keys=True) if resy_notify is not None else None))
    return next(rule for rule in list_rules(owner) if rule["rule_id"] == rule_id)


def set_enabled(owner: str, rule_id: str, enabled: bool) -> bool:
    from datetime import datetime, timezone
    with _connect() as db:
        changed = db.execute(
            "UPDATE email_automation_rules SET enabled=?, updated_at=? "
            "WHERE owner=? AND rule_id=?",
            (int(bool(enabled)), datetime.now(timezone.utc).isoformat(), owner, rule_id),
        ).rowcount
    return bool(changed)


def delete_rule(owner: str, rule_id: str) -> bool:
    with _connect() as db:
        changed = db.execute(
            "DELETE FROM email_automation_rules WHERE owner=? AND rule_id=?",
            (owner, rule_id)).rowcount
    return bool(changed)
