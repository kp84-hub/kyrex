"""Prepare a LinkedIn review from owner-authored text in Chat."""
import asyncio
import re
import uuid

import connectors
import linkedin_post


REQUEST = re.compile(r'\A(?:draft|prepare) (?:a )?(?:(public|connections[ -]only) )?(?:linkedin post|post (?:on|to) linkedin)\s*:\s*([\s\S]*)\Z', re.I)


async def stream(chat, user, conv, text, request_id, cancel, workspace_id, match):
    if workspace_id not in (None, '', chat._WORKSPACE_UNSET) or conv.get('workspace_id'):
        raise chat.ChatUnavailable('Prepare LinkedIn posts in a Chat conversation without a workspace.')
    if conv.get('bot_id'):
        try:
            bot = chat.resolve_bot_for_user(user, conv['bot_id'])
        except (chat.BotUnavailable, chat.BotRegistryError) as exc:
            raise chat.ChatUnavailable(str(exc)) from None
        if bot.get('owner') != user or not chat.serve.coordinator_granted(bot):
            raise chat.ChatUnavailable('Open your Overwatcher to prepare a LinkedIn post.')
    if cancel is not None and cancel.is_set():
        yield {'type': 'status', 'status': 'cancelled', 'content': ''}
        return
    cid = conv['conversation_id']
    turn = request_id or uuid.uuid4().hex
    owner_id, assistant_id = f'turn-{turn}-user', f'turn-{turn}-assistant'
    previous = next((m for m in conv['messages'] if m.get('id') == owner_id), None)
    if previous and previous['content'] != text:
        raise chat.ChatUnavailable('This request ID already belongs to another message.')
    existing = next((m for m in conv['messages'] if m.get('id') == assistant_id), None)
    if not existing:
        audience = 'connections' if (match[1] or '').casefold().startswith('connections') else 'public'
        try:
            post_id = await asyncio.to_thread(
                lambda: linkedin_post.PostStore().prepare(user, cid, turn, match[2], audience))
            answer = 'Review the account, audience and exact text. Use Publish to post it on LinkedIn.'
        except connectors.ConnectorError as exc:
            post_id, answer = None, str(exc)
        chat._append_message(user, conv, 'user', text, identity=owner_id)
        existing = chat._append_message(user, conv, 'assistant', answer, identity=assistant_id)
        if post_id:
            existing['linkedin_post'] = {'id': post_id}
        chat._write(user, conv)
    yield {'type': 'conversation', 'conversation_id': cid}
    yield {'type': 'status', 'status': 'complete', 'content': existing['content'],
           'linkedin_post': existing.get('linkedin_post')}
