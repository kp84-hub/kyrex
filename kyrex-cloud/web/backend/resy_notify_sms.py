"""Owner-authorized Resy alerts on the existing phone snapshot upload."""
import hashlib
import json
import re
import time
from contextlib import closing
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import bots
import device_messages
import resy_notify
import serve


def sender_number(value):
    number = re.sub(r"[\s().-]", "", value)
    if re.fullmatch(r"\d{5,6}", number):
        return number
    if re.fullmatch(r"\+?1?\d{10}", number):
        # Google Messages may supply a US number without its country code.
        return "+1" + number[-10:]
    if re.fullmatch(r"\+[1-9]\d{7,14}", number):
        return number
    return ""


def save(owner, conversation_id, bot_id, sender, watch):
    store = device_messages.MessagesStore()
    expires = datetime.fromisoformat(watch["date_to"] + "T" + watch["time_to"]).replace(
        tzinfo=ZoneInfo(watch["timezone"])).timestamp()
    now = time.time()
    if expires <= now:
        raise ValueError("Choose a Resy alert time window that is still upcoming.")
    settings = dict(owner=owner, bot=bot_id, sender=sender, watch=watch)
    key = device_messages._owner(owner)
    with closing(store._db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT credential, synced_at FROM devices WHERE owner=?", (key,)).fetchone()
        if not current or not current[1]:
            raise ValueError("Connect and sync Messages on your phone to set up this Resy text alert.")
        db.execute("DELETE FROM resy_text_watches WHERE owner=? AND expires<=?", (key, now))
        prior = db.execute("""SELECT credential, settings FROM resy_text_watches
            WHERE owner=? AND conversation=?""", (key, conversation_id)).fetchone()
        if prior and prior[0] == current[0] and device_messages.unseal_tokens(prior[1]) == settings:
            return
        if not prior and db.execute("SELECT count(*) FROM resy_text_watches WHERE owner=?", (key,)).fetchone()[0] >= 10:
            raise ValueError("You have 10 active Resy text alerts. Stop one before adding another.")
        db.execute("INSERT OR REPLACE INTO resy_text_watches VALUES (?, ?, ?, ?, ?, ?)",
                   (key, current[0], conversation_id, device_messages.seal_tokens(settings), now, expires))


def stop(owner, conversation_id, bot_id):
    store = device_messages.MessagesStore()
    with closing(store._db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        key = device_messages._owner(owner)
        row = db.execute("""SELECT settings FROM resy_text_watches WHERE owner=?
            AND conversation=? AND expires>?""", (key, conversation_id, time.time())).fetchone()
        if not row or (device_messages.unseal_tokens(row[0]) or {}).get("bot") != bot_id:
            return False
        db.execute("DELETE FROM resy_text_watches WHERE owner=? AND conversation=?", (key, conversation_id))
        return True


def _destination(chat, settings, conversation_id, registry):
    owner, bot_id = settings["owner"], settings["bot"]
    bot = registry.get(bot_id) or {}
    if bot.get("owner") != owner or not bots.is_running(bot) or not serve.coordinator_granted(bot):
        return False
    try:
        conversation = json.loads(chat._conv_path(owner, conversation_id).read_text())
    except (OSError, ValueError):
        return False
    return (conversation.get("conversation_id") == conversation_id
            and conversation.get("bot_id") == bot_id and not conversation.get("workspace_id"))


def _match_uploaded(settings, message, starts, synced_at, now):
    if (message["direction"] != "incoming" or message["kind"] not in {"SMS", "RCS"}
            or not message["id"] or not message["conversation_id"]
            or sender_number(message["number"]) != settings["sender"]):
        return None
    try:
        received = datetime.fromisoformat(message["received"])
    except ValueError:
        return None
    if not received.tzinfo or not starts <= received.timestamp() <= synced_at + 300:
        return None
    return resy_notify.match(settings["watch"], message["body"], now=now)


def observe_sync(store, credential, snapshot, synced_at):
    import chat_service

    # Pin the active device revision and rule through the durable task insert.
    # Disconnects, re-pairing and cancellations use the same SQLite write lock.
    with closing(store._db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = datetime.now(timezone.utc)
        rows = db.execute("""SELECT w.conversation, w.settings, w.starts
            FROM resy_text_watches w JOIN devices d ON d.owner=w.owner AND d.credential=w.credential
            WHERE d.credential=? AND w.starts<=? AND w.expires>?""",
            (device_messages._hash(credential), synced_at, now.timestamp())).fetchall()
        if not rows:
            return
        registry = bots.load_bots()
        for conversation_id, encrypted, starts in rows:
            settings = device_messages.unseal_tokens(encrypted)
            if not settings or not _destination(chat_service, settings, conversation_id, registry):
                continue
            for message in snapshot:
                response = _match_uploaded(settings, message, starts, synced_at, now)
                if response:
                    identity = [settings["owner"], conversation_id, message["conversation_id"], message["id"]]
                    task_id = "resy-sms-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                    chat_service._task_store().save_resy_alert(
                        settings["owner"], settings["bot"], conversation_id, task_id, response)
