"""Exercise Overwatcher takeovers through Chat and the durable worker queue."""
import asyncio

import pytest

import chat_service as chat
import serve
from task_store import CloudTaskStore, TaskWorker


@pytest.fixture
def setup(monkeypatch, tmp_path):
    store = CloudTaskStore(tmp_path / "tasks.db")
    registry = {
        "chief": {"id": "chief", "owner": "alice", "status": "running",
                  "policy": serve.COORDINATOR_PRESET},
        "calendar": {"id": "calendar", "owner": "alice", "status": "running",
                     "policy": serve.CALENDAR_PRESET},
    }
    monkeypatch.setattr(chat, "_task_store", lambda: store)
    monkeypatch.setattr(chat, "_chat_root", lambda: tmp_path)
    monkeypatch.setattr(chat.bots, "load_bots", lambda: registry)
    monkeypatch.setattr(chat, "resolve_bot_for_user", lambda owner, bot_id: registry[bot_id])
    conv = chat.create_conversation("alice", bot_id="chief")
    yield store, registry, conv["conversation_id"]
    store.close()


def submit(store, cid, *, text=serve.LEVEL6_MESSAGE_PREVIEW_REQUEST, executor="level6",
           owner="alice", parent=None):
    return store.submit(session_key="calendar", bot_id="calendar", chat_id=owner,
                        conversation_id=cid, task_text=text,
                        executor_prefix=executor, parent_delegation_id=parent)


def run_command(cid, text="Take over the workout preview", request_id="takeover"):
    async def run():
        return [frame async for frame in chat.stream_chat(
            "alice", cid, text, request_id=request_id)]
    return asyncio.run(run())


@pytest.mark.parametrize("delegated", [False, True])
def test_takeover_preserves_task_and_approval(setup, monkeypatch, delegated):
    store, _, cid = setup
    blocker = submit(store, cid, executor="cal_write", text="pending event")
    store.claim_next("worker-one")
    store.persist_approval_request(
        blocker, "calendar", "message", 2, "test-token", "Create event", "Review exact event")
    store.set_status(blocker, "awaiting_approval")
    approval = store.get_pending_approval(blocker)
    assert approval
    record = None
    if delegated:
        record = store.create_delegation(
            owner="alice", coordinator_bot_id="chief", target_bot_id="calendar",
            parent_conversation_id=cid, executor_prefix="level6",
            task_text=serve.LEVEL6_MESSAGE_PREVIEW_REQUEST,
        )
    task_id = submit(store, "calendar-thread" if delegated else cid, parent=record)
    if delegated:
        store.set_delegation_status(record, "queued", task_id=task_id)
    assert store.claim_next("worker-two") is None

    def execute(**kwargs):
        assert kwargs["session_key"] == "calendar"
        assert kwargs["chat_id"] == "alice"
        assert kwargs["task_id"] == task_id
        assert kwargs["task_text"] == serve.LEVEL6_MESSAGE_PREVIEW_REQUEST
        lines = ["Workout " + str(day) for day in range(6)]
        kwargs["on_result"]({
            "status": "no_changes", "mode": "level6_preview",
            "final_response": "Workout draft for this week", "count": 6, "lines": lines,
            "message_text": "#L6Workout\n" + "\n".join(lines), "preview_state": "ready",
        })

    def complete():
        claimed = store.claim_next("worker-two")
        assert claimed["task_id"] == task_id
        TaskWorker(store, executor=execute).execute_task(claimed)
        assert store.status(task_id) == "done"

    if not delegated:
        original_stream = chat._stream_existing_bot_task

        async def finish_then_watch(*args, **kwargs):
            complete()
            async for frame in original_stream(*args, **kwargs):
                yield frame

        monkeypatch.setattr(chat, "_stream_existing_bot_task", finish_then_watch)

    frames = run_command(cid)
    if delegated:
        assert frames[0]["delegation"]["task_id"] == task_id
        complete()
        chat.sync_delegated_work("alice", cid)
    else:
        assert "Workout draft for this week" in frames[-1]["content"]
    assert store.status(blocker) == "awaiting_approval"
    assert store.get_pending_approval(blocker) == approval
    assert len(store.list_tasks()) == 2
    assert store.get(task_id)["takeover_by"] == "chief"
    assert store.get(task_id)["parent_delegation_id"] == record
    assert store.pending_approvals_for_task(task_id) == []
    replay = run_command(cid)
    assert "taken over" in replay[-1]["content"]
    contents = [m["content"] for m in chat.get_conversation("alice", cid)["messages"]]
    assert sum("Workout draft for this week" in content for content in contents) == 1


def test_no_takeover_for_writes_other_owners_or_other_chats(setup):
    store, _, cid = setup
    send = submit(store, cid, text=serve.LEVEL6_MESSAGE_REQUEST)
    other_chat = submit(store, "different")
    other_owner = submit(store, cid, owner="bob")
    frames = run_command(cid)
    assert "couldn't find" in frames[-1]["content"]
    frames = run_command(cid, "Take over", "write")
    assert "available for queued workout previews" in frames[-1]["content"]
    assert all(not store.get(task_id)["takeover_by"] for task_id in (send, other_chat, other_owner))


def test_takeover_respects_active_reads_and_rechecks_coordinator(setup):
    store, registry, cid = setup
    original = submit(store, cid)
    store.claim_next("worker-one")
    waiting = submit(store, cid)
    task = store.get(waiting)
    assert store.take_over_queued_read(task, "alice", "chief")
    assert not store.take_over_queued_read(task, "alice", "chief")
    assert not store.take_over_queued_read(store.get(original), "alice", "chief")
    assert store.claim_next("worker-two") is None
    store.fail(original, "test")
    registry["chief"]["policy"] = {}
    worker = TaskWorker(store, executor=lambda **kwargs: pytest.fail("Unauthorized read ran"))
    worker.execute_task(store.claim_next("worker-two"))
    assert store.status(waiting) == "failed"
    assert "no longer authorized" in store.get(waiting)["error"]
