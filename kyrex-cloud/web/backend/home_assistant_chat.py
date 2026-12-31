"""Submit one explicit Chat request through the existing durable worker."""

import asyncio
import contextlib
import re
import uuid

import home_assistant


# Match setup questions only. Actual device requests must still pass the
# explicit switch grammar and all of the normal worker checks.
_SUBJECT = r'(?:(?:our|my|the|a|an|any) )?home assistant(?: (?:connection|integration|support|setup))?'
_SETUP = re.compile(
    r'(?:(?:um+|uh+|hey kyrex|kyrex)[, ]+)*'
    r'(?:(?:what(?:ever)? happened to|what about|what is the status of|'
    r"what(?: is|[’']s) going on with|check the status of) " + _SUBJECT +
    r'|(?:do (?:we|you) |does kyrex |we |you )(?:(?:still )?have|support) '
    r'(?:(?:any |a |an )?home (?:integrate|integration|assistant) )?' + _SUBJECT + r'(?: in (?:your|the) code)?'
    r'|is ' + _SUBJECT + r' (?:still )?(?:connected|set up|configured|available|working|enabled|supported|in your code)'
    r'|(?:can (?:you|kyrex)|do you) (?:use|connect to|control|integrate with) home assistant'
    r"|why (?:isn['’]t " + _SUBJECT + r' |is ' + _SUBJECT + r' not )(?:working|connected|available)'
    r'|how (?:do i|can i|do we) (?:connect|set up|enable) ' + _SUBJECT +
    r'|what can (?:you|kyrex) do with ' + _SUBJECT +
    r'|(?:is (?:my |our |the )?(?:home assistant|homeclaw)(?: setup)? ready'
    r'|is kyrex ready for (?:my |our |the )?(?:homeclaw|home assistant)'
    r'|what (?:do (?:i|we) need|is missing) (?:to set up|for) (?:homeclaw|home assistant)'
    r'|(?:check )?(?:home assistant|homeclaw) (?:setup|prerequisites|readiness|status|integration status)))'
)


def setup_question(text):
    if not isinstance(text, str) or len(text) > 240 or '\n' in text or '\r' in text:
        return False
    return bool(_SETUP.fullmatch(' '.join(text.casefold().split()).rstrip('.!?')))


def setup_reply(owner, bot):
    return home_assistant.setup_summary(owner, bot)


def requested(owner, text):
    return (home_assistant.announcement_request(owner, text)
            or home_assistant.rule_request(owner, text) is not None
            or home_assistant.requested(text, home_assistant.owner_label(owner)) is not None
            or home_assistant.discovery_request(owner, text) is not None)


async def stream(chat, owner, conv, text, request_id, cancel, workspace_id):
    if workspace_id not in (chat._WORKSPACE_UNSET, None, '') or not conv.get('bot_id'):
        raise chat.ChatUnavailable('Open the Overwatcher linked to your Home Assistant switch.')
    if cancel is not None and cancel.is_set():
        yield {'type': 'status', 'status': 'cancelled', 'content': ''}
        return
    cid = conv['conversation_id']
    identity = f'turn-{request_id or uuid.uuid4().hex}-user'
    store = chat._task_store()
    prepared = blocked = None
    request = None
    if not home_assistant.announcement_request(owner, text) and not home_assistant.rule_request(owner, text):
        request = home_assistant.discovery_request(owner, text)
    if request and request[0] != 'read':
        try:
            bot = chat.resolve_bot_for_user(owner, conv['bot_id'])
            prepared = await asyncio.to_thread(home_assistant.prepare, owner, bot, text)
        except home_assistant.HomeRequestBlocked as exc:
            blocked = str(exc)
        except (chat.BotUnavailable, chat.BotRegistryError, home_assistant.HomeAssistantError) as exc:
            raise chat.ChatUnavailable(str(exc)) from None
        if cancel is not None and cancel.is_set():
            yield {'type': 'status', 'status': 'cancelled', 'content': ''}
            return
    reply = None
    with chat._bot_conversation_lock(owner, 'home-assistant:' + cid):
        current = chat.get_conversation(owner, cid)
        if not current or current.get('bot_id') != conv['bot_id'] or current.get('workspace_id'):
            raise chat.ChatUnavailable('Reopen the Overwatcher linked to Home Assistant and try again.')
        previous = next((m for m in current['messages'] if m.get('id') == identity), None)
        if previous and previous.get('content') != text:
            raise chat.ChatUnavailable('This request ID already belongs to a different message.')
        try:
            bot = chat.resolve_bot_for_user(owner, current['bot_id'])
            refusal_id = identity + '-home-blocked'
            reply = next((m for m in current['messages'] if m.get('id') == refusal_id), None)
            if blocked and not previous:
                chat._append_message(owner, current, 'user', text, identity=identity)
                reply = chat._append_message(owner, current, 'assistant', blocked, identity=refusal_id)
                chat._write(owner, current)
            if not reply:
                task_id = home_assistant.submit(owner, bot, cid, text, identity, store, prepared=prepared)
        except (chat.BotUnavailable, chat.BotRegistryError, home_assistant.HomeAssistantError) as exc:
            raise chat.ChatUnavailable(str(exc)) from None
        if not previous and not reply:
            chat._append_message(owner, current, 'user', text, identity=identity)
            chat._write(owner, current)
    if reply:
        yield {'type': 'conversation', 'conversation_id': cid}
        yield {'type': 'status', 'status': 'complete', 'content': reply['content']}
        return
    async with contextlib.aclosing(chat._stream_existing_bot_task(
            owner, current, store, task_id, cancel, conversation_id=cid)) as frames:
        async for frame in frames:
            yield frame
