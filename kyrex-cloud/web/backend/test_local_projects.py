"""Pair a scoped runner and exercise the same Chat review and device API used on a PC."""

import asyncio
import os

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

import chat_service
import connections_api
import local_project_chat
import local_projects_api as api
from local_project_agent import Workspace
from local_project_protocol import ProjectError
from local_projects import LocalProjects
from task_store import CloudTaskStore


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("KYREX_DATA_DIR", str(tmp_path / "cloud"))
    monkeypatch.setenv("WEB_SESSION_SECRET", "local-projects-test-only")
    tasks = CloudTaskStore(db_path=tmp_path / "tasks.sqlite3")
    monkeypatch.setattr(chat_service, "_task_store", lambda: tasks)
    def authenticate(request):
        if not (user := request.headers.get("x-test-user")):
            raise HTTPException(401)
        return user
    monkeypatch.setattr(connections_api, "_require_user", authenticate)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app, base_url="https://chat.example.test")
    owner = {"x-test-user": "alice"}
    folder = tmp_path / "Harper_ai"
    folder.mkdir()
    file = folder / "index.html"
    file.write_text("<button>Talk</button>\n", encoding="utf-8")
    workspace = Workspace(folder, allow_edits=True)
    try:
        yield (client, owner, tasks, workspace, file)
    finally:
        workspace.close()


def pair(client, owner, name="Harper AI"):
    start = client.post("/api/local-projects/pairing", headers=owner, json={"name": name})
    assert start.status_code == 200, start.text
    code = start.json()["code"]
    connected = client.post("/api/local-projects/device/pair", json={"code": code})
    assert connected.status_code == 200, connected.text
    assert client.post("/api/local-projects/device/pair", json={"code": code}).status_code == 401
    return {"Authorization": "Bearer " + connected.json()["token"]}, connected.json()["id"]


def poll(client, device, *, edit=True):
    result = client.post("/api/local-projects/device/poll", headers=device, json={"allow_edits": edit})
    assert result.status_code == 200, result.text
    return result.json()["job"]


def finish(client, device, job, result):
    return client.post("/api/local-projects/device/result", headers=device, json={
        "task_id": job["task_id"], "run_id": job["run_id"], "result": result,
    })


def test_real_read_and_reviewed_write_are_owner_scoped_and_idempotent(rig):
    client, owner, tasks, workspace, file = rig
    device, project = pair(client, owner)
    other, _ = pair(client, {"x-test-user": "bob"}, "Other project")
    assert poll(client, device) is None
    store = LocalProjects(tasks)
    identity = store.read("alice", "chat", "", "Harper AI", "index.html", "request-one", "edit")
    assert tasks.claim_next("cloud-worker") is None
    assert poll(client, other) is None
    job = poll(client, device)
    assert job["project"] == project and job["operation"] == "read"
    result = workspace.execute(job)
    assert finish(client, other, job, result).status_code == 409
    assert finish(client, device, job, result).status_code == 200
    assert tasks.get(identity)["result"]["local_state"] == "read"
    assert "button" not in str(tasks.get(identity)["result"])

    view = store.prepare_review("alice", identity, "Talk", "Speak now", "Clarify the microphone button.")
    assert view["state"] == "review" and "Speak now" in view["diff"]
    assert file.read_text() == "<button>Talk</button>\n"
    assert poll(client, device) is None
    endpoint = f"/api/local-projects/reviews/{identity}"
    assert client.get(endpoint).status_code == 401
    assert client.get(endpoint, headers={"x-test-user": "bob"}).status_code == 409
    assert client.post(endpoint + "/approve", headers=owner, json={"revision": "0"*64}).status_code == 409
    assert client.post(endpoint + "/approve", headers={**owner, "Origin": "https://other.example.test"},
                       json={"revision": view["revision"]}).status_code == 403

    for _ in range(2):
        answer = client.post(endpoint + "/approve", headers=owner, json={"revision": view["revision"]})
        assert answer.status_code == 200 and answer.json()["state"] == "queued"
    assert file.read_text() == "<button>Talk</button>\n"
    job = poll(client, device)
    assert job["operation"] == "apply" and tasks.claim_next("cloud-worker") is None
    outcome = workspace.execute(job)
    assert outcome["status"] == "applied"
    assert finish(client, device, job, outcome).status_code == 200
    assert finish(client, device, job, outcome).status_code == 409
    assert poll(client, device) is None
    assert file.read_text() == "<button>Speak now</button>\n"
    assert client.get(endpoint, headers=owner).json()["state"] == "applied"
    assert len(tasks.list_tasks()) == 2


def test_file_changed_after_review_and_repair_prevent_writes(rig):
    client, owner, tasks, workspace, file = rig
    device, old_project = pair(client, owner)
    poll(client, device)
    store = LocalProjects(tasks)
    identity = store.read("alice", "chat", "", "Harper AI", "index.html", "request-stale", "edit")
    read = poll(client, device)
    assert finish(client, device, read, workspace.execute(read)).status_code == 200
    review = store.prepare_review("alice", identity, "Talk", "Speak now", "Adjust label.")
    file.write_text("<button>Changed by Keith</button>\n")
    store.approve("alice", identity, review["revision"])
    edit = poll(client, device)
    assert workspace.execute(edit) == {"status": "changed"}
    assert "<button>Changed by Keith</button>" in file.read_text()
    assert finish(client, device, edit, workspace.execute(edit)).status_code == 200
    assert store.view("alice", identity)["state"] == "changed"
    _, new_project = pair(client, owner)
    assert old_project != new_project
    assert client.post("/api/local-projects/device/poll", headers=device, json={"allow_edits": True}).status_code == 401
    with pytest.raises(ProjectError):
        store.approve("alice", identity, review["revision"])


def test_agent_confines_paths_and_can_stay_read_only(rig, tmp_path):
    _, _, _, workspace, file = rig
    external = tmp_path / "private.html"
    external.write_text("private")
    (file.parent / "link.html").symlink_to(external)
    (file.parent / "link-directory").symlink_to(tmp_path, target_is_directory=True)
    os.link(external, file.parent / "hardlink.html")
    (file.parent / "credentials.json").write_text("protected")
    for path in ("../private.html", "link.html", "link-directory/private.html", "hardlink.html", ".env", "credentials.json"):
        with pytest.raises(ProjectError):
            workspace.execute({"operation": "read", "path": path})
    runner = Workspace(file.parent)
    try:
        with pytest.raises(ProjectError, match="read-only"):
            runner.execute({"operation": "apply", "path": file.name})
    finally:
        runner.close()


def test_chat_uses_local_route_and_review_for_an_explicit_edit(rig, monkeypatch):
    client, owner, tasks, workspace, file = rig
    device, _ = pair(client, owner)
    poll(client, device)
    conv = chat_service.create_conversation("alice")
    request = "Local project Harper AI: edit index.html -- Make the mic button say Speak now"
    observed = []
    async def fake_model(chat, user, conversation, operation, path, instruction, snapshot, cancel):
        observed.append((user, path, instruction, snapshot["text"]))
        return '{"before":"Talk","after":"Speak now","summary":"Change the microphone label."}'
    monkeypatch.setattr(local_project_chat, "ask_model", fake_model)

    async def scenario():
        generator = chat_service.stream_chat("alice", conv["conversation_id"], request, request_id="one")
        frames = [await anext(generator), await anext(generator)]
        assert frames[-1]["type"] == "progress"
        job = poll(client, device)
        assert finish(client, device, job, workspace.execute(job)).status_code == 200
        async for frame in generator:
            frames.append(frame)
        return frames
    frames = asyncio.run(scenario())
    assert ("alice", "index.html", "Make the mic button say Speak now", "<button>Talk</button>\n") in observed
    assert isinstance(frames[-1].get("local_project"), dict)
    attached = frames[-1]["local_project"]
    assert LocalProjects(tasks).view("alice", attached["id"])["state"] == "review"
    assert file.read_text() == "<button>Talk</button>\n"
    messages = chat_service.get_conversation("alice", conv["conversation_id"])["messages"]
    assert messages[-1]["local_project"] == attached and "button" not in messages[-1]["content"]


def test_unknown_apply_outcome_is_never_submitted_again(rig, monkeypatch):
    import local_projects

    client, owner, tasks, workspace, file = rig
    device, _ = pair(client, owner)
    poll(client, device)
    store = LocalProjects(tasks)
    identity = store.read("alice", "chat", "", "Harper AI", "index.html", "request-timeout", "edit")
    read = poll(client, device)
    finish(client, device, read, workspace.execute(read))
    review = store.prepare_review("alice", identity, "Talk", "Speak now", "Adjust label.")
    store.approve("alice", identity, review["revision"])
    job = poll(client, device)
    assert workspace.execute(job)["status"] == "applied"
    # Model a dropped transport result after the PC wrote the file.
    assert poll(client, device) is None
    assert len(tasks.list_tasks()) == 2
    now = local_projects.time.time()
    monkeypatch.setattr(local_projects.time, "time", lambda: now + 60)
    assert store.view("alice", identity)["state"] == "unknown"


@pytest.mark.parametrize("path", ["../../somewhere", "/tmp/file", "C:\\file", "src//file", "src/../file", "src/.git/config"])
def test_command_parser_rejects_escaping_paths(path):
    with pytest.raises(ProjectError):
        local_project_chat.parse(f"Local project Harper AI: read {path}")
