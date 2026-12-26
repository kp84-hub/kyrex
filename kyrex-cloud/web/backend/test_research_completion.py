"""Durable, isolated final synthesis with real SQLite tasks and outbox recovery."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
import browser_diagnostics
import chat_service as production
import research_completion as completion
import serve
from task_store import CloudTaskStore


@pytest.fixture
def journey(tmp_path):
    tasks = CloudTaskStore(tmp_path / 'tasks.sqlite3')
    outbox = completion.CompletionStore(tmp_path / 'outbox.sqlite3')
    bot = dict(id='chief', owner='alice', status='running',
               policy=serve.COORDINATOR_PRESET, model='selected-model', provider_profile_id='p1')
    target = dict(id='browser', owner='alice')
    anchor = dict(id='u1', role='user', content='Find local events today',
                  created_at='2026-10-03T14:00:00+00:00')
    conv = dict(conversation_id='c1', bot_id='chief', messages=[anchor])
    task_text = json.dumps({'actions': [{'action': 'navigate', 'url': 'https://example.com/events'}, {'action': 'read'}]})
    did = tasks.create_delegation(owner='alice', coordinator_bot_id='chief', target_bot_id='browser',
        task_text=task_text, parent_conversation_id='c1', parent_task_id='u1', executor_prefix='browser')
    tid = tasks.submit('browser', task_text, executor_prefix='browser', bot_id='browser',
        chat_id='alice', parent_delegation_id=did, conversation_id='c1')
    tasks.set_delegation_status(did, 'queued', task_id=tid)
    calls = []
    state = {'response': {'content': '**Local festival**\n- Time: 10 AM–4 PM\n- Source: [Town](https://example.com/events)'}, 'after': None}

    class Provider:
        async def chat(self, **kw):
            calls.append(kw)
            if state['after']:
                state['after']()
            return state['response']

    def factory(name, key, **kw):
        assert (name, key, kw['base_url'], kw['extra_headers']) == (
            'openai', 'owner-secret', 'https://selected.example/v1', {'X-Owner': 'alice'})
        return Provider()

    chat = SimpleNamespace(
        get_conversation=lambda owner, cid: copy.deepcopy(conv) if (owner, cid) == ('alice', 'c1') else None,
        resolve_bot_for_user=lambda owner, bid: bot,
        bots=SimpleNamespace(load_bots=lambda: {'browser': target}, is_running=production.bots.is_running),
        serve=serve, overwatcher_workflow=production.overwatcher_workflow,
        _task_store=lambda: tasks, _safe_result_summary=production._safe_result_summary,
        bot_provider=SimpleNamespace(resolve_bot_provider=lambda owner, b: dict(
            provider='openai', api_key='owner-secret', base_url='https://selected.example/v1',
            headers={'X-Owner': 'alice'}, model='selected-model')),
        get_provider=factory, build_coordinator_context=lambda owner, b: 'Answer concisely with sources.',
        sanitize_assistant_text=production.sanitize_assistant_text,
        _provider_error_content=production._provider_error_content)
    identity = outbox.register('alice', 'c1', bot, anchor, [did], '2026-10-03')
    return SimpleNamespace(tasks=tasks, outbox=outbox, bot=bot, target=target, conv=conv,
        anchor=anchor, did=did, tid=tid, calls=calls, state=state, chat=chat, identity=identity)


def finish(j):
    j.tasks.complete(j.tid, {'status': 'no_changes', 'mode': 'browser_read',
        'final_response': 'Local festival, October 3, 10 AM–4 PM',
        'browser_sources': ['https://example.com/events'], 'api_key': 'PRIVATE'})


@pytest.mark.parametrize(('from_host', 'reason', 'code'), [
    (False, 'Browser task blocked: host is outside the allowlist', 'bot_site_permissions'),
    (True, 'blocked on host: host is outside the allowlist', 'host_site_permissions'),
    (False, 'Browser host connection lost', 'connection_lost'),
    (True, 'private or local network destinations are blocked', 'private_destination'),
    (True, 'Unexpected browser error', 'failed'),
])
def test_research_failure_includes_only_fixed_diagnostics(journey, from_host, reason, code):
    j = journey
    reason += ' private-account-value'
    if from_host:
        j.tasks.complete(j.tid, {'status': 'error', 'errors': [reason]})
    else:
        j.tasks.fail(j.tid, reason)

    row = {'owner': 'alice', 'bot': 'chief', 'conversation': 'c1',
           'delegations': json.dumps([j.did])}
    message = browser_diagnostics.FAILURES[code][1]
    assert completion.completed_evidence(j.chat, row) == [
        {'status': 'failed', 'evidence': message, 'excerpt_truncated': False}]
    assert production._reconcile_delegation(j.tasks, j.tasks.get_delegation(j.did))[
        'result_summary'] == message


def test_pending_then_restart_publishes_once(journey):
    j = journey
    completion.process_once(j.chat, j.outbox)
    assert j.calls == []
    finish(j)
    reopened = completion.CompletionStore(j.outbox.path)
    completion.process_once(j.chat, reopened)
    completion.process_once(j.chat, j.outbox)
    assert len(j.calls) == 1 and j.calls[0]['tools'] is None
    assert j.calls[0]['model'] == 'selected-model'
    payload = json.loads(j.calls[0]['messages'][1]['content'])
    assert payload['original_request'] == j.anchor['content']
    assert 'PRIVATE' not in str(payload) and 'owner-secret' not in str(payload)
    assert '2026-10-03' in j.calls[0]['messages'][0]['content']
    conv = completion.project_answers(reopened, 'alice', copy.deepcopy(j.conv))
    completion.project_answers(reopened, 'alice', conv)
    assert len(conv['messages']) == 2
    assert conv['messages'][-1]['id'] == 'research-' + j.identity + '-answer'
    assert not reopened.answers('bob', 'c1') and not reopened.answers('alice', 'c2')


def test_task_reply_waits_for_exact_read_and_survives_new_chat_turn(journey, monkeypatch):
    j = journey
    j.target['policy'] = serve.BROWSER_PRESET
    j.chat.bots.load_bots = lambda: {'chief': j.bot, 'browser': j.target}
    reply_store = completion.CompletionStore(j.outbox.path.parent / 'task-reply.sqlite3')
    monkeypatch.setattr(completion, 'default_store', lambda: reply_store)
    with j.tasks._lock:
        j.tasks._conn.execute('UPDATE delegations SET reply_context=? WHERE delegation_id=?',
                              (json.dumps({'user_message': j.anchor['id']}), j.did))
        j.tasks._conn.commit()
    args = (j.chat, 'alice', 'c1', j.did, j.tid, 'a'*32, 'Only Friday availability')
    submitted = completion.submit_task_reply(*args)
    assert submitted['state'] == 'waiting'
    assert completion.submit_task_reply(*args) == submitted
    with pytest.raises(ValueError, match='different details'):
        completion.submit_task_reply(*args[:-1], 'Different reply')
    with pytest.raises(ValueError, match='in progress'):
        completion.submit_task_reply(*args[:5], 'b'*32, 'Another reply')
    with pytest.raises(LookupError):
        completion.submit_task_reply(j.chat, 'bob', *args[2:])
    with pytest.raises(LookupError):
        completion.submit_task_reply(*args[:2], 'c2', *args[3:])
    with pytest.raises(LookupError):
        completion.submit_task_reply(*args[:4], 'unrelated-task', *args[5:])

    completion.process_once(j.chat, reply_store)
    assert not j.calls
    j.conv['messages'].append({'id': 'u2', 'role': 'user', 'content': 'Private unrelated question'})
    finish(j)
    reopened = completion.CompletionStore(reply_store.path)
    completion.process_once(j.chat, reopened)
    assert len(j.calls) == 1 and j.calls[0]['tools'] is None
    evidence = json.loads(j.calls[0]['messages'][-1]['content'])
    assert evidence['original_request'] == j.anchor['content']
    assert evidence['follow_up'] == 'Only Friday availability'
    assert 'Local festival' in str(evidence['research_evidence'])
    assert 'Private unrelated question' not in str(j.calls)
    assert 'PRIVATE' not in str(evidence)
    assert len(j.tasks.list_tasks()) == 1
    answer = reopened.task_replies('alice', 'c1')[j.tid][0]
    assert answer['id'] == submitted['id'] and answer['state'] == 'done'
    assert 'Local festival' in answer['answer']
    assert reopened.task_replies('bob', 'c1') == {}
    assert not reopened.answers('alice', 'c1'), 'task replies stay on the task card'

    completion.submit_task_reply(*args[:5], 'b'*32, 'Prefer afternoons')
    completion.process_once(j.chat, reopened)
    second = json.loads(j.calls[1]['messages'][-1]['content'])
    assert second['previous_follow_ups'] == ['Only Friday availability']
    assert second['follow_up'] == 'Prefer afternoons'


def test_task_reply_discards_evidence_if_the_link_changes(journey, monkeypatch):
    j = journey
    j.target['policy'] = serve.BROWSER_PRESET
    j.chat.bots.load_bots = lambda: {'chief': j.bot, 'browser': j.target}
    reply_store = completion.CompletionStore(j.outbox.path.parent / 'task-reply.sqlite3')
    monkeypatch.setattr(completion, 'default_store', lambda: reply_store)
    completion.submit_task_reply(j.chat, 'alice', 'c1', j.did, j.tid, 'a'*32, 'Summarize')
    finish(j)
    j.target['owner'] = 'bob'
    completion.process_once(j.chat, reply_store)
    assert not j.calls
    assert 'no longer available' in reply_store.task_replies('alice', 'c1')[j.tid][0]['answer']


def test_browser_return_keeps_the_coordinator_persona_and_conversation(journey):
    j = journey
    j.bot['system_prompt'] = 'Keep the friendly coworker personality from our conversation.'
    j.conv['messages'] = [dict(id='before', role='user', content='We are talking casually about local events.'), j.anchor]
    finish(j)
    completion.process_once(j.chat, j.outbox)
    messages = j.calls[0]['messages']
    assert 'friendly coworker personality' in messages[0]['content']
    assert messages[1]['content'] == 'We are talking casually about local events.'
    assert 'research_evidence' in messages[-1]['content'] and j.calls[0]['tools'] is None


def test_atomic_claim_and_expired_worker_cannot_finish(journey):
    j = journey
    old = j.outbox.claim(j.identity)
    other = completion.CompletionStore(j.outbox.path)
    assert other.claim(j.identity) is None
    with other.db() as db:
        db.execute('UPDATE research_completions SET lease=0 WHERE id=?', (j.identity,))
    other.waiting()
    new = other.claim(j.identity)
    assert not j.outbox.finish(old, 'stale answer')
    assert other.finish(new, 'current answer')
    assert j.outbox.answers('alice', 'c1')[0]['answer'] == 'current answer'


@pytest.mark.parametrize('change', ['new-request', 'paused', 'model', 'profile', 'owner', 'task-owner', 'target-owner', 'cancelled'])
def test_superseded_or_unowned_research_is_cancelled(journey, change):
    j = journey
    finish(j)
    if change == 'new-request': j.conv['messages'].append(dict(id='u2', role='user', content='Different request'))
    if change == 'paused': j.bot['status'] = 'paused'
    if change == 'model': j.bot['model'] = 'different-model'
    if change == 'profile': j.bot['provider_profile_id'] = 'p2'
    if change == 'owner': j.bot['owner'] = 'bob'
    if change == 'task-owner': j.tasks.set_status(j.tid, 'done', chat_id='bob')
    if change == 'target-owner': j.target['owner'] = 'bob'
    if change in {'cancelled', 'rejected'}: j.tasks.set_status(j.tid, change)
    completion.process_once(j.chat, j.outbox)
    assert not j.calls and not j.outbox.answers('alice', 'c1')
    assert j.outbox.waiting() == []


def test_approval_is_never_executed(journey):
    j = journey
    j.tasks.set_status(j.tid, 'awaiting_approval')
    completion.process_once(j.chat, j.outbox)
    assert not j.calls and len(j.outbox.waiting()) == 1
    assert j.tasks.get(j.tid)['status'] == 'awaiting_approval'


def test_new_request_during_provider_call_discards_answer(journey):
    j = journey
    finish(j)
    j.state['after'] = lambda: j.conv['messages'].append(dict(id='u2', role='user', content='Another request'))
    completion.process_once(j.chat, j.outbox)
    assert len(j.calls) == 1 and not j.outbox.answers('alice', 'c1')


def test_provider_failure_is_bounded_and_has_safe_final_message(journey):
    j = journey
    finish(j)
    j.state['response'] = {'error': 'secret traceback', 'content': ''}
    for _ in range(4): completion.process_once(j.chat, j.outbox)
    assert len(j.calls) == 2
    answer = j.outbox.answers('alice', 'c1')[0]['answer']
    assert 'could not generate' in answer and 'secret' not in answer


def test_only_pending_turn_is_registered(journey, monkeypatch):
    j = journey
    fresh = completion.CompletionStore(j.outbox.path.parent / 'registration.sqlite3')
    monkeypatch.setattr(completion, 'default_store', lambda: fresh)
    session = SimpleNamespace(_browser_research_ids=[j.did, j.did], delegation_ctx={'bot': j.bot})
    completion.register_pending(j.chat, 'alice', 'c1', session, 'wrong-anchor')
    assert not fresh.waiting()
    completion.register_pending(j.chat, 'alice', 'c1', session, 'u1')
    assert len(fresh.waiting()) == 1
    assert json.loads(fresh.waiting()[0]['delegations']) == [j.did]
    finish(j)
    another = completion.CompletionStore(j.outbox.path.parent / 'completed.sqlite3')
    monkeypatch.setattr(completion, 'default_store', lambda: another)
    completion.register_pending(j.chat, 'alice', 'c1', session, 'u1')
    assert not another.waiting()


def test_real_conversation_reads_and_sidebar_project_durable_answer(journey, monkeypatch, tmp_path):
    j = journey
    monkeypatch.setenv('KYREX_DATA_DIR', str(tmp_path / 'chat-data'))
    monkeypatch.setattr(completion, 'default_store', lambda: j.outbox)
    monkeypatch.setattr(production, '_task_store', lambda: j.tasks)
    production._write('alice', j.conv)
    finish(j)
    completion.process_once(j.chat, j.outbox)
    first = production.get_conversation('alice', 'c1')
    second = production.get_conversation('alice', 'c1')
    assert first['messages'] == second['messages']
    assert first['messages'][-1]['id'].startswith('research-')
    listed = production.list_conversations('alice')
    assert listed[0]['message_count'] == 2
    assert 'Local festival' in listed[0]['latest_update']
    assert production.get_conversation('bob', 'c1') is None


@pytest.mark.parametrize("code,expected", [
    ("location", "two possible locations"),
    ("details", "No event was submitted"),
    ("approval", "wasn't approved"),
    ("unconfirmed", "before retrying"),
])
def test_calendar_failure_reaches_coordinator_without_provider(journey, monkeypatch, code, expected):
    j = journey
    task = dict(task_id=j.tid, status='failed', executor_prefix='cal_write',
                bot_id='browser', chat_id='alice')
    rec = dict(task_id=j.tid, owner='alice', depth=1, executor_prefix='cal_write',
               coordinator_bot_id='chief', target_bot_id='browser', parent_conversation_id='c1',
               reply_context=dict(user_message='u1', model='selected-model', profile='p1'))
    j.chat.bots.load_bots = lambda: {'chief': j.bot, 'browser': j.target}
    monkeypatch.setattr(completion, '_save_specialist_report', lambda *args: 'report')
    store = SimpleNamespace(get=lambda tid: task, is_cancel_requested=lambda tid: False)
    result = dict(status='error', calendar_failure=code, errors=['private value'])
    shown = completion.present_delegation(j.chat, store, task, rec, result)
    assert expected in shown['coordinator_reply']
    assert 'private value' not in shown['coordinator_reply']
    assert shown['report_conversation_id'] == 'report'
    assert not j.calls


def recover(j):
    return asyncio.run(completion.recover_browser_answer(
        j.chat, 'alice', 'c1', j.bot, j.anchor, asyncio.Event()))


def test_finished_browser_read_recovers_without_replaying(journey):
    j = journey
    j.anchor['content'] = 'Look up the farm website and see what kind of flowers they sell.'
    finish(j)
    assert recover(j) == j.state['response']['content']
    assert len(j.calls) == 1 and j.calls[0]['tools'] is None
    body = json.loads(j.calls[0]['messages'][-1]['content'])
    assert body['original_request'] == j.anchor['content']
    assert 'Local festival' in body['research_evidence'][0]['evidence']
    assert 'PRIVATE' not in str(body)
    assert len(j.tasks.list_tasks()) == 1


def test_recovery_registers_once_even_if_browser_finishes_during_insert(journey, monkeypatch):
    j = journey
    fresh = completion.CompletionStore(j.outbox.path.parent / 'race.sqlite3')
    def outbox():
        finish(j)
        return fresh
    monkeypatch.setattr(completion, 'default_store', outbox)
    assert 'still gathering' in recover(j)
    assert not j.calls and len(fresh.waiting()) == 1
    completion.process_once(j.chat, fresh)
    completion.process_once(j.chat, fresh)
    assert len(j.calls) == 1 and len(fresh.answers('alice', 'c1')) == 1


def test_recovery_ignores_other_turns_and_mixed_work(journey):
    j = journey
    finish(j)
    assert not asyncio.run(completion.recover_browser_answer(
        j.chat, 'alice', 'c1', j.bot, dict(j.anchor, id='u2'), asyncio.Event()))
    j.tasks.create_delegation(owner='alice', coordinator_bot_id='chief', target_bot_id='calendar',
        task_text='write', parent_conversation_id='c1', parent_task_id='u1', executor_prefix='calendar')
    assert not recover(j)
    assert not j.calls


def test_recovery_does_not_publish_superseded_or_failed_synthesis(journey):
    j = journey
    finish(j)
    j.state['response'] = {'error': 'private failure'}
    assert 'Research activity' in recover(j)
    j.state['response'] = {'content': 'Old answer'}
    j.state['after'] = lambda: j.conv['messages'].append(dict(j.anchor, id='u2'))
    assert not recover(j)
