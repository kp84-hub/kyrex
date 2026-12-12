"""Prepare a Gmail forwarding review from the owner's current Chat request."""

import asyncio
import re
import uuid

import gmail_forwarding as forwarding

EXAMPLE = "Forward new emails from sender@example.com to my Zoho inbox."
PREFIX = re.compile(
    r"^(?:please\s+)?(?:(?:can|could|would) you\s+)?"
    r"(?:(?:set up|create|add)\s+(?:a\s+)?(?:gmail\s+)?(?:filter|rule)\s+to\s+)?"
    r"(?:automatically\s+)?forward\s+(?:(?:matching|incoming|new|future)\s+)*"
    r"(?:e-?mails|messages|mail)\s+from\s+", re.I)
DETAIL = re.compile(
    r"(.+?)\s+to\s+(.+?)(?:\s+and\s+keep\s+(?:a\s+)?copy\s+in\s+gmail)?[.!?]?",
    re.I)


def intent(text):
    """Return the requested pair, or empty fields for a targeted clarification."""
    text = str(text or "").strip()
    if len(text) > 600 or "\n" in text or "\r" in text:
        return None
    prefix = PREFIX.match(text)
    if not prefix:
        return None
    fields = DETAIL.fullmatch(text[prefix.end():])
    if not fields:
        return "", ""
    sender, destination = (value.strip() for value in fields.groups())
    if re.fullmatch(r"(?:(?:my|the)\s+)?zoho(?:\s+(?:mail|inbox|email))?", destination, re.I):
        destination = "zoho"
    try:
        return forwarding.email_address(sender), (
            destination if destination == "zoho" else forwarding.email_address(destination))
    except ValueError:
        return "", ""


async def stream(chat, owner, conv, text, fields, request_id, cancel_event, workspace_id):
    task_id = None
    turn_id = request_id or uuid.uuid4().hex
    try:
        if workspace_id not in (chat._WORKSPACE_UNSET, None, ""):
            raise ValueError("Open your regular Kyrex Chat to set up Gmail forwarding.")
        bot_id = conv.get("bot_id") or ""
        if bot_id:
            chat.resolve_bot_for_user(owner, bot_id)
        if not all(fields):
            raise ValueError(f"Name the sender and the destination. For example, “{EXAMPLE}”")
        if cancel_event is not None and cancel_event.is_set():
            yield {"type": "status", "status": "cancelled", "content": ""}
            return
        store = forwarding.ForwardingStore(chat._task_store())
        task_id = await asyncio.to_thread(store.prepare, owner, conv["conversation_id"], bot_id,
                                           *fields, turn_id)
        answer = "Review the Gmail mailbox, sender and destination before creating the forwarding filter."
    except (ValueError, forwarding.connectors.ConnectorError) as exc:
        answer = str(exc)
    except Exception:
        answer = "Gmail forwarding could not be prepared. Check the connection and try again."

    metadata = {"gmail_forwarding": {"id": task_id}} if task_id else {}
    conv = chat.get_conversation(owner, conv["conversation_id"]) or conv
    chat._append_message(owner, conv, "user", text, identity=f"turn-{turn_id}-user")
    reply = chat._append_message(owner, conv, "assistant", answer, identity=f"turn-{turn_id}-assistant")
    reply.update(metadata)
    chat._write(owner, conv)
    yield {"type": "conversation", "conversation_id": conv["conversation_id"]}
    yield {"type": "status", "status": "complete", "content": answer, **metadata}
