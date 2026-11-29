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

    frames = run_command(cid)
    assert "prioritized" in frames[-1]["content"]
    response = chat.sync_delegated_work("alice", cid)
    assert [(row["task_id"], row["taken_over"]) for row in response["delegations"]] == [(task_id, True)]
    complete()
    if delegated:
        chat.sync_delegated_work("alice", cid)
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


def test_takeover_is_scoped_to_the_current_owner(setup):
    store, registry, cid = setup
    send = submit(store, cid, text=serve.LEVEL6_MESSAGE_REQUEST)
    other_owner = submit(store, cid, owner="bob")
    assert "couldn't find" in run_command(cid, f"Take over task {other_owner}")[-1]["content"]
    registry["calendar"]["owner"] = "bob"
    assert "couldn't find" in run_command(cid, f"Take over task {send}", "changed")[-1]["content"]
    assert all(not store.get(task_id)["takeover_by"] for task_id in (send, other_owner))


def test_takeover_prioritizes_any_queued_task_without_overlapping_effects(setup):
    store, _, cid = setup
    other_chat = chat.create_conversation("alice", bot_id="calendar")["conversation_id"]
    blocker = submit(store, other_chat, executor="cal_edit", text="first edit")
    store.claim_next("worker-one")
    ordinary = submit(store, other_chat, executor="cal_edit", text="second edit")
    takeover = submit(store, other_chat, executor="cal_edit", text="third edit")

    choice = run_command(cid, "Take over", "select")[-1]["content"]
    assert all(task_id in choice for task_id in (blocker, ordinary, takeover))
    assert not store.get(takeover)["takeover_by"]
    assert "prioritized" in run_command(cid, f"Take over task {takeover}")[-1]["content"]
    assert not store.claim_next("worker-two")
    assert store.get(blocker)["claimed_by"] == "worker-one"
    assert store.get(takeover)["conversation_id"] == other_chat
    store.fail(blocker, "test finished")
    assert store.claim_next("worker-two")["task_id"] == takeover
    assert store.status(ordinary) == "queued"
    row = chat.sync_delegated_work("alice", cid)["delegations"][0]
    assert row["status"] == "running"
    assert row["target_conversation_id"] == other_chat
    assert not chat.sync_delegated_work("bob", cid)["delegations"]


def test_takeover_follows_current_claim_pending_approval_and_terminal_receipt(setup):
    store, _, cid = setup
    task_id = submit(store, "original-thread", executor="cal_edit", text="delete event")
    claim = store.claim_next("original-worker")
    assert "running task" in run_command(cid, "Take over")[-1]["content"]
    approval_id = store.persist_approval_request(
        task_id, "calendar", "message", 2, "test-token", "Delete event", "Review exact event")
    store.set_status(task_id, "awaiting_approval")

    row = chat.sync_delegated_work("alice", cid)["delegations"][0]
    assert row["approval"]["approval_id"] == approval_id
    assert "test-token" not in str(row)
    assert store.get(task_id)["run_id"] == claim["run_id"]
    assert not chat.approve_delegated_task("alice", task_id, approval_id="stale")[0]
    assert store.get_pending_approval(task_id)["operator_reply"] is None
    assert chat.approve_delegated_task("alice", task_id, approval_id=approval_id)[0]
    assert chat.sync_delegated_work("alice", cid)["delegations"][0]["approval"] is None
    store.resolve_approval_request(task_id, "message", "approved")
    store.complete(task_id, {"status": "done", "final_response": "Original receipt"})
    rows = chat.sync_delegated_work("alice", cid)["delegations"]
    assert [(row["task_id"], row["status"]) for row in rows] == [(task_id, "done")]
    assert "Original receipt" in rows[0]["result_summary"]


def test_takeover_respects_active_reads_and_rechecks_coordinator(setup):
    store, registry, cid = setup
    original = submit(store, cid)
    store.claim_next("worker-one")
    waiting = submit(store, cid)
    task = store.get(waiting)
    assert store.take_over_task(task, "alice", "chief", cid)
    assert not store.take_over_task(task, "alice", "chief", cid)
    assert store.claim_next("worker-two") is None
    store.fail(original, "test")
    registry["chief"]["policy"] = {}
    worker = TaskWorker(store, executor=lambda **kwargs: pytest.fail("Unauthorized read ran"))
    worker.execute_task(store.claim_next("worker-two"))
    assert store.status(waiting) == "failed"
    assert "no longer authorized" in store.get(waiting)["error"]
