"""Submit one explicit Chat request through the existing durable worker."""

import contextlib
import uuid

import home_assistant


def requested(owner, text):
    return home_assistant.requested(text, home_assistant.owner_label(owner)) is not None


async def stream(chat, owner, conv, text, request_id, cancel, workspace_id):
    if workspace_id not in (chat._WORKSPACE_UNSET, None, '') or not conv.get('bot_id'):
        raise chat.ChatUnavailable('Open the Overwatcher linked to your Home Assistant switch.')
    if cancel is not None and cancel.is_set():
        yield {'type': 'status', 'status': 'cancelled', 'content': ''}
        return
    cid = conv['conversation_id']
    identity = f'turn-{request_id or uuid.uuid4().hex}-user'
    store = chat._task_store()
    with chat._bot_conversation_lock(owner, 'home-assistant:' + cid):
        current = chat.get_conversation(owner, cid)
        if not current or current.get('bot_id') != conv['bot_id'] or current.get('workspace_id'):
            raise chat.ChatUnavailable('Reopen the Overwatcher linked to Home Assistant and try again.')
        previous = next((m for m in current['messages'] if m.get('id') == identity), None)
        if previous and previous.get('content') != text:
            raise chat.ChatUnavailable('This request ID already belongs to a different message.')
        try:
            bot = chat.resolve_bot_for_user(owner, current['bot_id'])
            task_id = home_assistant.submit(owner, bot, cid, text, identity, store)
        except (chat.BotUnavailable, chat.BotRegistryError, home_assistant.HomeAssistantError) as exc:
            raise chat.ChatUnavailable(str(exc)) from None
        if not previous:
            chat._append_message(owner, current, 'user', text, identity=identity)
            chat._write(owner, current)
    async with contextlib.aclosing(chat._stream_existing_bot_task(
            owner, current, store, task_id, cancel, conversation_id=cid)) as frames:
        async for frame in frames:
            yield frame
