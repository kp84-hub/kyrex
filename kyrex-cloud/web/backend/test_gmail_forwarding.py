"""Exercise Chat through the durable worker against a fake Gmail API."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import bots
import chat_service
import connectors
import gmail_forwarding as forwarding
import gmail_forwarding_api as api
from gmail_forwarding_chat import intent
import task_store

MAILBOX = "alice@gmail.com"
SENDER = "recruiter@example.com"
DESTINATION = "alice@example.net"
COMMAND = f"Forward new emails from {SENDER} to {DESTINATION}."


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setenv("KYREX_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WEB_SESSION_SECRET", "gmail-forwarding-test")
    monkeypatch.setattr(task_store, "DATA_DIR", tmp_path)
    tasks = task_store.CloudTaskStore()
    monkeypatch.setattr(chat_service, "_task_store", lambda: tasks)
    bot = {"id": "assistant", "owner": "alice", "status": "running", "rift": str(tmp_path), "policy": {}}
    monkeypatch.setattr(bots, "load_bots", lambda: {"assistant": bot})

    grant = SimpleNamespace(
        revision=1.0, mailbox=MAILBOX, scopes=list(forwarding.SCOPES),
        status=lambda owner: {"connected_at": grant.revision, "scopes": grant.scopes},
        scope_granted=lambda owner, scope: scope in grant.scopes,
        access_token=lambda owner: "provider-token",
    )
    monkeypatch.setattr(forwarding, "locked_grant", lambda: nullcontext(grant))

    provider = SimpleNamespace(
        verified=[{"forwardingEmail": DESTINATION, "verificationStatus": "accepted"},
                  {"forwardingEmail": "pending@example.net", "verificationStatus": "pending"}],
        writes=[], filters=[], lose_response=False, apply_before_timeout=False, reject=False,
    )

    def request(token, path, *, rule=None):
        assert token == "provider-token"
        if path == forwarding.PROFILE:
            assert rule is None
            return {"emailAddress": grant.mailbox}
        if path == forwarding.DESTINATIONS:
            assert rule is None
            return {"forwardingAddresses": provider.verified}
        assert path == forwarding.FILTERS
        if rule is None:
            return {"filter": provider.filters}
        provider.writes.append(rule)
        if provider.reject:
            raise forwarding.RejectedWrite("Gmail rejected the filter.")
        saved = {"id": "gmail-filter-one", **rule}
        if not provider.lose_response or provider.apply_before_timeout:
            provider.filters.append(saved)
        if provider.lose_response:
            raise ValueError("The provider response was lost.")
        return saved

    monkeypatch.setattr(forwarding, "request", request)
    store = forwarding.ForwardingStore(tasks)
    worker = task_store.TaskWorker(tasks, worker_id="forwarding-worker")
    import connections_api
    from fastapi import HTTPException
    def require_user(request):
        user = request.headers.get("x-test-user")
        if not user:
            raise HTTPException(401)
        return user
    monkeypatch.setattr(connections_api, "_require_user", require_user)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app, base_url="https://chat.example.com", headers={"x-test-user": "alice"})
    return SimpleNamespace(**locals())


def prepare(world, request_id="first"):
    return world.store.prepare("alice", "conversation", "assistant", SENDER, DESTINATION, request_id)


def await_approval(world, identity):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        view = world.store.view("alice", identity)
        if view["approval_id"]:
            return view
        if view["state"] not in {"queued", "running", "awaiting_approval"}:
            pytest.fail(view)
        time.sleep(.01)
    pytest.fail("The durable worker did not produce a forwarding approval")


def run_review(world, identity, approval=True, before_decision=None):
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(world.worker.claim_and_execute_once)
        view = await_approval(world, identity)
        if before_decision:
            before_decision(view)
        response = world.client.post(f"/api/gmail-forwarding/reviews/{identity}/decision",
                                     json={"approval_id": view["approval_id"], "approve": approval})
        assert response.status_code == 200, response.text
        assert world.tasks.deliver_operator_replies() == 1
        assert future.result(timeout=5)
    return world.store.view("alice", identity)


def test_chat_prepares_one_durable_review_and_never_calls_the_model(world, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Gmail forwarding should be prepared directly from owner input")
    monkeypatch.setattr(chat_service, "_get_engine_session", forbidden)
    conv = chat_service.create_conversation("alice", bot_id="assistant")
    async def submit():
        return [frame async for frame in chat_service.stream_chat(
            "alice", conv["conversation_id"], COMMAND, request_id="send-one")]
    first, second = asyncio.run(submit()), asyncio.run(submit())
    identity = first[-1]["gmail_forwarding"]["id"]
    assert second[-1]["gmail_forwarding"]["id"] == identity
    assert len(world.tasks.list_tasks()) == 1
    persisted = chat_service.get_conversation("alice", conv["conversation_id"])
    assert [m["gmail_forwarding"]["id"] for m in persisted["messages"] if "gmail_forwarding" in m] == [identity]
    persisted["messages"] = [m for m in persisted["messages"] if "gmail_forwarding" not in m]
    chat_service._write("alice", persisted)
    reopened = chat_service.get_conversation("alice", conv["conversation_id"])
    assert any(m.get("gmail_forwarding", {}).get("id") == identity for m in reopened["messages"])
    assert not world.provider.writes


def test_real_worker_approval_binds_owner_rule_and_verifies_receipt(world):
    identity = prepare(world)
    endpoint = f"/api/gmail-forwarding/reviews/{identity}/decision"
    def check(view):
        assert view["mailbox"] == MAILBOX and view["sender"] == SENDER and view["destination"] == DESTINATION
        assert not world.provider.writes
        approved = {"approval_id": view["approval_id"], "approve": True}
        assert world.client.post(endpoint, json=approved, headers={"x-test-user": "bob"}).status_code == 409
        assert world.client.post(endpoint, json=approved, headers={"origin": "https://other.example.com"}).status_code == 403
        assert world.client.post(endpoint, json={**approved, "approval_id": "stale"}).status_code == 409
        assert world.client.post(endpoint, json={**approved, "destination": "other@example.com"}).status_code == 422
    result = run_review(world, identity, before_decision=check)
    assert result["state"] == "active" and result["filter_id"] == "gmail-filter-one"
    assert world.provider.writes == [{"criteria": {"from": SENDER}, "action": {"forward": DESTINATION}}]
    assert world.client.post(endpoint, json={"approval_id": "repeat", "approve": True}).status_code == 409
    next_identity = prepare(world, "new-request")
    assert world.worker.claim_and_execute_once()
    assert world.store.view("alice", next_identity)["state"] == "active"
    assert len(world.provider.writes) == 1


@pytest.mark.parametrize("change", ["decline", "reconnect", "destination", "scope", "bot"])
def test_changed_authorization_or_decline_prevents_submission(world, change):
    identity = prepare(world)
    def update(_):
        if change == "reconnect":
            world.grant.revision = 2.0
        elif change == "destination":
            world.provider.verified.clear()
        elif change == "scope":
            world.grant.scopes.remove(forwarding.SETTINGS)
    if change == "bot":
        world.bot["policy"] = {"mail:forward": "deny"}
        assert world.worker.claim_and_execute_once()
        result = world.store.view("alice", identity)
    else:
        result = run_review(world, identity, approval=change != "decline", before_decision=update)
    assert result["state"] == ("cancelled" if change == "decline" else "blocked")
    assert not world.provider.writes


def test_unverified_destination_requires_gmail_setup(world):
    with pytest.raises(ValueError, match="Verify pending@example.net"):
        world.store.prepare("alice", "conversation", "assistant", SENDER, "pending@example.net", "pending")
    assert not world.tasks.list_tasks() and not world.provider.writes


def test_lost_provider_response_is_not_replayed(world):
    world.provider.lose_response = True
    first = prepare(world)
    assert run_review(world, first)["state"] == "unknown"
    second = prepare(world, "retry")
    outcome = run_review(world, second)
    assert outcome["state"] == "blocked" and "unresolved attempt" in outcome["detail"]
    assert len(world.provider.writes) == 1


def test_lost_response_with_matching_gmail_filter_is_reconciled(world):
    world.provider.lose_response = world.provider.apply_before_timeout = True
    assert run_review(world, prepare(world))["state"] == "active"
    assert len(world.provider.writes) == 1


def test_forwarding_uses_separate_pkce_grant(tmp_path, monkeypatch):
    monkeypatch.setenv("KYREX_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WEB_SESSION_SECRET", "forwarding-oauth-fixture")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "oauth-client")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "oauth-secret")
    redirect = "https://chat.example.com/api/connections/google/callback"
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", redirect)
    def identity_request(token, path):
        assert token == "provider-token"
        if path == forwarding.PROFILE:
            return {"emailAddress": MAILBOX}
        assert path == forwarding.DESTINATIONS
        return {"forwardingAddresses": []}
    monkeypatch.setattr(forwarding, "request", identity_request)
    started = forwarding.begin("alice", redirect)
    query = parse_qs(urlsplit(started["authorization_url"]).query)
    state = query["state"][0]
    assert state.startswith("forward_") and query["code_challenge_method"] == ["S256"]
    assert set(query["scope"][0].split()) == set(forwarding.SCOPES)
    assert query["include_granted_scopes"] == ["false"]
    def exchange(*args):
        return {"access_token": "provider-token", "expires_in": 3600}
    forwarding.complete(state, "oauth-code", redirect, exchange)
    assert forwarding.status("alice")["mailbox"] == MAILBOX
    with pytest.raises(connectors.OAuthStateError):
        forwarding.complete(state, "oauth-code", redirect, exchange)
    assert not connectors.ConnectorStore().status("alice")["connected"]
    forwarding.disconnect("alice")
    assert not forwarding.status("alice")["connected"]


@pytest.mark.parametrize("text, expected", [
    (COMMAND, (SENDER, DESTINATION)),
    (f"Could you set up a filter to forward incoming messages from {SENDER} to my Zoho inbox?", (SENDER, "zoho")),
    (f"Forward emails from {SENDER} to {DESTINATION} and keep a copy in Gmail", (SENDER, DESTINATION)),
    (f"Forward emails from this sender to {DESTINATION}", ("", "")),
    (f"Forward emails from {SENDER} OR from:anyone to {DESTINATION}", ("", "")),
    ("Forward everything to my Zoho inbox", None),
    (f"Don't forward new emails from {SENDER} to {DESTINATION}", None),
    ("What is a Gmail forwarding filter?", None),
])
def test_chat_recognizes_specific_forwarding_intent(text, expected):
    assert intent(text) == expected
