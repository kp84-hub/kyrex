"""Record an accepted Overwatcher turn independently of its Chat viewer."""

import asyncio
import json
import sqlite3
import uuid
from contextlib import aclosing

import chat_service as chat


WORKER_ID = f"chat-web-{uuid.uuid4().hex}"
INTERRUPTED = "The Overwatcher reply was interrupted. Check this chat and its delegated work for any saved results."
REPLY_CARDS = ('email_draft', 'workout_report', 'sleep_report', 'gmail_cleanup', 'gmail_forwarding', 'local_project',
               'maps_route', 'budget_worksheet', 'browser_visit')
_running = {}


def task_id_for(owner, request_id):
    return 'chat-' + uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([owner, request_id])).hex


def cancel(store, task_id):
    requested = store.request_cancel(task_id)
    if requested and task_id in _running:
        _running[task_id][1].set()
    return requested


def _reply_index(messages, assistant_id, user_id, terminal):
    exact = next((i for i, m in enumerate(messages) if m.get('id') == assistant_id), None)
    if exact is not None:
        return exact
    start = next((i for i, m in enumerate(messages) if m.get('id') == user_id), None)
    if start is None:
        return None
    content = chat.sanitize_assistant_text(terminal.get('content') or '')
    for i in range(start + 1, len(messages)):
        m = messages[i]
        if m.get('role') == 'user':
            break
        if m.get('role') == 'assistant' and (m['id'] == terminal.get('message_id')
                or (content and chat.sanitize_assistant_text(m.get('content') or '') == content)):
            return i
    return None


def _save_reply(owner, cid, request_id, terminal):
    """Link to the router's saved reply, or save its terminal reply once in Chat."""
    conv = chat.get_conversation(owner, cid)
    if not conv:
        return None
    aid, uid = f'turn-{request_id}-assistant', f'turn-{request_id}-user'
    index = _reply_index(conv['messages'], aid, uid, terminal)
    if index is not None:
        return conv['messages'][index]['id']
    cards = {key: terminal[key] for key in REPLY_CARDS if terminal.get(key)}
    content = terminal.get('content') or ''
    if (content or cards) and terminal['type'] == 'done':
        reply = chat._append_message(owner, conv, 'assistant', content, identity=aid)
        reply.update(cards)
        chat._write(owner, conv)
        return aid
    return None


async def replay(owner, cid, task):
    """Return a finished turn's saved reply without starting the router again."""
    if task['status'] == 'cancelled':
        yield {'type': 'status', 'status': 'cancelled'}
    elif task['status'] == 'failed':
        yield {'type': 'status', 'status': 'error', 'message': INTERRUPTED}
    elif task['status'] == 'done':
        conv = chat.get_conversation(owner, cid) or {}
        result = task['result'] if isinstance(task['result'], dict) else {}
        reply_id = result.get('reply_id')
        reply = next((m for m in conv.get('messages', []) if reply_id and m.get('id') == reply_id), None)
        if not reply:
            yield {'type': 'status', 'status': 'error', 'message': INTERRUPTED}
            return
        if reply.get('maps_route'):
            import chat_maps
            chat.resolve_bot_for_user(owner, conv['bot_id'])
            if not chat_maps.bot_allowed(owner, conv['bot_id']):
                raise chat.ChatUnavailable('Maps reads are not available for this Bot or conversation.')
        yield {'type': 'status', 'status': 'complete', 'content': reply['content'],
               **{key: reply[key] for key in REPLY_CARDS if reply.get(key)},
               **({'message_draft': reply['message_draft'], 'message_id': reply_id}
                  if reply.get('message_draft') else {})}


def start(store, task_id, owner, cid, request_id, cancel_event, frames):
    """Keep draining the existing router even if its SSE response is closed."""
    queue = asyncio.Queue(maxsize=128)
    attached = True

    def publish(frame):
        nonlocal attached
        if not attached:
            return
        if queue.full():
            # A frozen mobile viewer must not backpressure the producer. End
            # this stream so it can recover the saved answer instead.
            attached = False
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(None)
        else:
            queue.put_nowait(frame)

    async def heartbeat():
        while True:
            if store.is_cancel_requested(task_id):
                cancel_event.set()
            store.heartbeat_worker(WORKER_ID)
            if not store.renew_task_lease(task_id, WORKER_ID):
                cancel_event.set()
                return
            await asyncio.sleep(3)

    async def run():
        lease = asyncio.create_task(heartbeat())
        terminal = {'type': 'error', 'message': INTERRUPTED}
        try:
            async with aclosing(frames):
                async for frame in frames:
                    event = json.loads(frame.removeprefix('data: '))
                    if event['type'] == 'conversation' and event['conversation_id'] == cid:
                        continue  # The accepting response already emitted this identity.
                    if event['type'] in ('done', 'error', 'cancelled'):
                        terminal = event
                        break
                    publish(frame)
            if terminal['type'] == 'cancelled':
                store.cancel_effective(task_id)
            else:
                reply_id = (_save_reply(owner, cid, request_id, terminal)
                            if terminal['type'] == 'done' else None)
                if terminal['type'] == 'done' and not reply_id:
                    terminal = {'type': 'error', 'message': INTERRUPTED}
                status = store.complete(task_id, {
                    'status': 'error' if terminal['type'] == 'error' else 'done',
                    'reply_id': reply_id,
                })
                if status == 'cancelled':
                    terminal = {'type': 'cancelled', 'content': terminal.get('content', '')}
        except Exception:
            store.complete(task_id, {'status': 'error'})
            terminal = {'type': 'error', 'message': INTERRUPTED}
        finally:
            lease.cancel()
            await asyncio.gather(lease, return_exceptions=True)
            _running.pop(task_id, None)
            publish(f'data: {json.dumps(terminal)}\n\n')
            publish(None)

    _running[task_id] = (asyncio.create_task(run()), cancel_event)

    async def view():
        nonlocal attached
        try:
            while (frame := await queue.get()) is not None:
                yield frame
        finally:
            attached = False

    return view()


def project(owner, conv):
    """Expose status from the same accepted turn on a fresh Chat read."""
    if not conv.get('bot_id'):
        return conv
    try:
        tasks = chat._task_store().tasks_for_conversation(conv['conversation_id'], owner, coordinator_turns=True)
    except sqlite3.Error:
        return conv
    messages = list(conv.get('messages') or [])
    unlinked = []
    for task in tasks:
        request_id = task['run_id']
        aid, uid = f'turn-{request_id}-assistant', f'turn-{request_id}-user'
        result = task['result'] if isinstance(task['result'], dict) else {}
        saved_id = result.get('reply_id') or aid
        index = next((i for i, m in enumerate(messages) if m.get('id') == saved_id), None)
        status = task['status']
        if index is None and status == 'done':
            continue
        reply = ({**messages[index]} if index is not None else {
            'id': aid, 'role': 'assistant', 'content': '', 'created_at': task['created_at'],
        })
        reply.update(coordinator_turn=task['task_id'], turn_user_id=uid,
                     coordinator_status=status)
        if status == 'running':
            reply['task'] = {'taskId': task['task_id'], 'status': status}
        elif status == 'failed':
            reply['error'] = INTERRUPTED
        elif status == 'cancelled':
            reply['cancelled'] = True
        if index is not None:
            messages[index] = reply
        else:
            after_user = next((i + 1 for i, m in enumerate(messages) if m.get('id') == uid), None)
            if after_user is None and status == 'failed':
                unlinked.append(reply)
                continue
            messages.insert(len(messages) if after_user is None else after_user, reply)

    # A preflight failure can precede persistence of the user message. Never
    # append historical failures to the latest successful turn on every reload.
    gaps = {}
    for reply in unlinked:
        stamp = reply['created_at'][:19]
        slot = next((i for i, m in enumerate(messages)
                     if m.get('role') == 'user' and (m.get('created_at') or '')[:19] >= stamp),
                    len(messages))
        gaps.setdefault(slot, []).append(reply)
    for slot in sorted(gaps, reverse=True):
        group = gaps[slot]
        notice = max(group, key=lambda item: item['created_at'])
        if len(group) > 1:
            notice['error'] = (f'{len(group)} Overwatcher requests were interrupted. '
                               'Check delegated work for saved results.')
        messages.insert(slot, notice)
    return {**conv, 'messages': messages}
