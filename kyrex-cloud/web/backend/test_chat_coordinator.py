"""Kyrex Chat coordinator awareness — Chat system context, all non-Bot modes.

Proves that Kyrex Chat injects a dynamic, per-turn system context:

  1. ordinary (pure) Chat — asserted against the ACTUAL provider message list
     (`messages[0]`), not only the context helper;
  2. workspace-attached read-only Chat — asserted against the ACTUAL engine
     frame (`surfaceContext`) run_turn sends AND the engine-side refresh
     (core_bridge._apply_surface_context), including the REUSED-session case:
     a Bot status change is reflected on the next turn of the SAME engine
     process;

and that the context:
  * identifies Kyrex Chat and states its capability limits,
  * lists the Bots visible to the authenticated user (UI-safe metadata only),
  * never leaks another user's Bot or any sensitive field,
  * renders the workspace read-only wording, and
  * leaves Bot prompts, Bot routing, provider selection, and tool permissions
    unchanged (a Bot-bound session receives bounded persisted dialogue but
    never the generic Kyrex Chat system context).

Run: python3 -m pytest test_chat_coordinator.py
"""

import asyncio
import json
import os
import queue as _q
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("GITHUB_CLIENT_ID", "test-client")
os.environ.setdefault("GITHUB_CLIENT_SECRET", "test-secret")
os.environ.setdefault("WEB_ALLOWED_GITHUB_USERNAME", "allowed-user")
os.environ.setdefault("KYREX_DATA_DIR", "/tmp/kyrex-chat-coordinator-tests")
os.environ.setdefault("KYREX_PROVIDER", "openai")
os.environ.setdefault("KYREX_MODEL", "gpt-test")
os.environ.setdefault("KYREX_API_KEY", "sk-test")
# Fernet key material for the encrypted per-user provider-profile store.
os.environ.setdefault("WEB_SESSION_SECRET", "chat-coordinator-test-secret")

_BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.dirname(_BACKEND))

# repo root = .../kyrex  (backend = kyrex-cloud/web/backend)
_REPO = Path(__file__).resolve().parents[3]
_ENGINE_DIR = _REPO / "kyrex_engine"

import chat_service  # noqa: E402
import bots  # noqa: E402  — the authoritative registry under test
import provider_profiles  # noqa: E402


# ── helpers ────────────────────────────────────────────────────────

def _reset():
    root = chat_service._chat_root()
    for p in root.rglob("*.json"):
        p.unlink()
    for p in root.rglob("*.json.tmp"):
        p.unlink()
    bots.save_bots({})
    chat_service._engine_sessions.clear()


def setup_function():
    _reset()


def teardown_function():
    _reset()


def _rift_dir() -> str:
    return tempfile.mkdtemp(prefix="kyrex-bot-rift-")


# A single owner-scoped provider profile every test Bot references. Per-Bot
# LLM configuration: a Bot runs on its owner's encrypted profile, so a Bot
# with no profile now fails closed. The fixture attaches a resolvable one.
_PROFILE_ID = "test-bot-profile"


def _ensure_profile(owner, model="anthropic:claude-test"):
    provider = "anthropic" if str(model).startswith("anthropic") else "openai"
    bare = str(model).split(":", 1)[1] if ":" in str(model) else str(model)
    existing = provider_profiles.get_profile(owner, _PROFILE_ID)
    models = list(existing["models"]) if existing else []
    if bare not in models:
        models.append(bare)
    provider_profiles.save_profile(owner, {
        "id": _PROFILE_ID,
        "name": "Test Profile",
        "provider": provider,
        "base_url": ("https://api.anthropic.com" if provider == "anthropic"
                     else "https://api.openai.com/v1"),
        "api_key": os.environ.get("KYREX_API_KEY") or "sk-test",
        "models": models,
    })
    return _PROFILE_ID


def _bot(bot_id="qa", owner="", status="running", rift=None,
         model="anthropic:claude-test", policy=None, system_prompt=""):
    # Running by default: a Bot must be started to be bound or to serve a turn.
    return bots.add_bot(
        bot_id, f"Bot {bot_id}", model, rift or _rift_dir(),
        policy=policy, status=status, owner=owner, system_prompt=system_prompt,
        provider_profile_id=_ensure_profile(owner, model),
    )


async def _frames(agen):
    out = []
    async for f in agen:
        out.append(f)
    return out


def _terminal(frames):
    status = [f for f in frames if f.get("type") == "status"]
    return status[-1] if status else None


class _CapturingProvider:
    """Provider stub that records the exact message list it receives."""

    def __init__(self):
        self.messages = None

    async def chat(self, model, messages, tools=None, stream_callback=None,
                   interrupt_event=None, **kw):
        self.messages = messages
        if stream_callback:
            stream_callback("ok")
        return {"role": "assistant", "content": "ok"}


def _ordinary_system_prompt(user="alice"):
    """Run one ordinary turn and return the system message content sent."""
    prov = _CapturingProvider()
    with patch("chat_service.get_provider", return_value=prov):
        frames = asyncio.run(_frames(chat_service.stream_chat(user, "", "hi")))
    assert _terminal(frames)["status"] == "complete", frames
    assert prov.messages and prov.messages[0]["role"] == "system"
    return prov.messages[0]["content"]


class _StubSession:
    """No-spawn EngineSession substitute that IS reused across turns (the real
    _get_engine_session cache path) and records the surface context stream_chat
    hands it for each turn."""

    instances = []

    def __init__(self, ws, cfg, bot_cfg=None):
        self.workspace = Path(ws)
        self.bot_id = (bot_cfg or {}).get("bot_id")
        self.allowed_tools = chat_service._effective_caps(bot_cfg or {})
        self._closed = False
        self._proc = MagicMock()
        self._proc.poll.return_value = None          # process alive
        self.surface_context = None
        self.turns = []
        _StubSession.instances.append(self)

    def run_turn(self, text, on_token, cancel_check=None):
        self.turns.append(self.surface_context)
        on_token("ok")
        return "ok", None

    def interrupt(self):
        pass

    def close(self):
        self._closed = True


# ── 1. ordinary chat: identity + limits ────────────────────────────

def test_ordinary_turn_system_message_identifies_kyrex_chat_and_limits():
    text = _ordinary_system_prompt()
    assert "You are Kyrex Chat" in text
    low = text.lower()
    assert "ordinary chat" in low
    assert "cannot" in low
    for limit in ("edit files", "execute tasks", "approve"):
        assert limit in low, limit


def test_build_messages_defaults_to_static_prompt_unchanged():
    msgs = chat_service.build_messages([], "hi")
    assert msgs[0] == {"role": "system",
                       "content": chat_service.CHAT_SYSTEM_PROMPT}
    # The pre-existing history handling is untouched.
    msgs2 = chat_service.build_messages(
        [{"role": "user", "content": "a"},
         {"role": "assistant", "content": "b"}], "c")
    assert [m["role"] for m in msgs2] == ["system", "user", "assistant", "user"]


def test_voice_style_reaches_provider_only_for_the_voice_turn():
    provider = _CapturingProvider()
    conv = chat_service.create_conversation('alice')
    with patch('chat_service.get_provider', return_value=provider):
        frames = asyncio.run(_frames(chat_service.stream_chat(
            'alice', conv['conversation_id'], 'Explain the result', voice_reply=True)))
        assert _terminal(frames)['status'] == 'complete'
        assert chat_service.VOICE_REPLY_CONTEXT in provider.messages[0]['content']
        assert provider.messages[-1] == {'role': 'user', 'content': 'Explain the result'}
        frames = asyncio.run(_frames(chat_service.stream_chat(
            'alice', conv['conversation_id'], 'Show the details')))
        assert _terminal(frames)['status'] == 'complete'
        assert chat_service.VOICE_REPLY_CONTEXT not in provider.messages[0]['content']


def test_voice_style_is_cleared_on_the_next_turn_of_a_reused_engine(monkeypatch, tmp_path):
    workspace = tmp_path / 'voice-workspace'; workspace.mkdir()
    monkeypatch.setenv('KYREX_CHAT_WORKSPACE', str(workspace))
    _StubSession.instances.clear()
    conv = chat_service.create_conversation('alice')
    with patch.object(chat_service, 'EngineSession', _StubSession):
        frames = asyncio.run(_frames(chat_service.stream_chat(
            'alice', conv['conversation_id'], 'Explain the result', workspace_id='default', voice_reply=True)))
        assert _terminal(frames)['status'] == 'complete'
        frames = asyncio.run(_frames(chat_service.stream_chat(
            'alice', conv['conversation_id'], 'Show the details')))
        assert _terminal(frames)['status'] == 'complete'
    assert len(_StubSession.instances) == 1
    first, second = _StubSession.instances[0].turns
    assert chat_service.VOICE_REPLY_CONTEXT in first
    assert chat_service.VOICE_REPLY_CONTEXT not in second


# ── 2. visible Bot metadata appears ────────────────────────────────

def test_visible_bot_metadata_appears_in_ordinary_context():
    _bot("qa", owner="alice", status="running", model="anthropic:claude-qa",
         policy={"fs:read": 0})
    text = _ordinary_system_prompt()
    assert "qa" in text
    assert "Bot qa" in text                        # name
    assert "status: running" in text               # status
    assert "anthropic:claude-qa" in text           # model display metadata
    assert "available: yes" in text                # availability
    assert "writable developer bot: no" in text    # fs:read only -> read-only


def test_operator_created_bot_is_visible_to_every_user():
    _bot("shared", owner="", policy={"fs:read": 0})
    assert "shared" in _ordinary_system_prompt("alice")
    assert "shared" in _ordinary_system_prompt("bob")


def test_writable_developer_bot_is_flagged():
    _bot("dev", owner="alice", policy={"fs:read": 0, "fs:write": 1})
    text = chat_service.build_system_context("alice")
    assert "dev" in text
    assert "writable developer bot: yes" in text


def test_no_bots_states_that_none_are_available():
    text = chat_service.build_system_context("alice")
    assert "No Bots are currently available" in text


# ── 3. no leaks ────────────────────────────────────────────────────

def test_inaccessible_bots_and_sensitive_fields_never_appear():
    alice_rift = _rift_dir()
    bots.add_bot(
        "qa", "Alice QA", "anthropic:claude-secret-model", alice_rift,
        policy={"fs:read": 0}, status="running", owner="alice",
        system_prompt="SUPER SECRET PROMPT",
        provider_profile_id=_ensure_profile("alice", "anthropic:claude-secret-model"))
    _bot("bobs", owner="bob", system_prompt="BOB SECRET")

    text = chat_service.build_system_context("alice")
    low = text.lower()

    # Alice's own Bot is present (with safe metadata only).
    assert "qa" in text and "Alice QA" in text

    # Another user's Bot is invisible.
    assert "bobs" not in low
    assert "bob secret" not in low

    # Sensitive fields never appear.
    assert alice_rift not in text
    assert "SUPER SECRET PROMPT" not in text
    for needle in ("rift", "policy", "system_prompt", "api_key", "token",
                   "credential"):
        assert needle not in low, needle

    # ...and the safe model string DOES appear (it is already public).
    assert "anthropic:claude-secret-model" in text


def test_registry_fault_does_not_break_an_ordinary_turn():
    # A corrupt registry must not raise into a chat turn; the roster is
    # simply omitted (the /api/bots surface still reports the fault).
    with open(bots.BOTS_FILE, "w") as f:
        f.write("{ not valid json ")
    text = _ordinary_system_prompt()
    assert "You are Kyrex Chat" in text
    assert "No Bots are currently available" in text


# ── 4. workspace mode: wording + roster ────────────────────────────

def test_workspace_mode_states_read_only_boundary():
    text = chat_service.build_system_context(
        "alice", mode=chat_service.MODE_WORKSPACE)
    low = text.lower()
    assert "You are Kyrex Chat" in text
    assert "workspace-attached read-only chat" in low
    assert "read-only" in low
    assert "cannot edit files" in low


def test_workspace_mode_includes_visible_bot_roster():
    _bot("qa", owner="alice", status="running", policy={"fs:read": 0})
    text = chat_service.build_system_context(
        "alice", mode=chat_service.MODE_WORKSPACE)
    assert "Available Bots for this user" in text
    assert "qa" in text and "Bot qa" in text


def test_bot_mode_omits_roster_and_states_bot_boundary():
    _bot("qa", owner="alice")
    text = chat_service.build_system_context(
        "alice", mode=chat_service.MODE_BOT)
    assert "Bot-bound chat" in text
    assert "Available Bots" not in text


# ── 5. per-turn refresh across a REUSED engine session ─────────────

def test_workspace_session_refreshes_context_on_every_turn(monkeypatch,
                                                           tmp_path):
    """The engine process is reused across turns; a safe Bot status change
    made after the session exists must appear on the NEXT turn (not only at
    spawn)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("KYREX_CHAT_WORKSPACE", str(ws))

    _StubSession.instances.clear()
    _bot("qa", owner="alice", status="stopped", policy={"fs:read": 0})
    conv = chat_service.create_conversation("alice", title="ws")
    cid = conv["conversation_id"]

    with patch.object(chat_service, "EngineSession", _StubSession):
        # Turn 1 — the Bot is "stopped".
        f1 = asyncio.run(_frames(chat_service.stream_chat(
            "alice", cid, "hi", workspace_id="default")))
        assert _terminal(f1)["status"] == "complete", f1

        # The Bot's SAFE status changes after the session already exists.
        bots.set_status("qa", "running")

        # Turn 2 — same conversation => the SAME engine process is reused.
        f2 = asyncio.run(_frames(chat_service.stream_chat(
            "alice", cid, "again")))
        assert _terminal(f2)["status"] == "complete", f2

    # One process, reused across both turns (this is the lifecycle under test).
    assert len(_StubSession.instances) == 1
    sess = _StubSession.instances[0]
    assert len(sess.turns) == 2

    ctx1, ctx2 = sess.turns
    # The context actually handed to the engine, per turn:
    assert "You are Kyrex Chat" in ctx1
    assert "read-only" in ctx1.lower()
    assert "status: stopped" in ctx1
    assert "status: running" not in ctx1
    # ...the second turn reflects the live, updated safe roster.
    assert "status: running" in ctx2
    assert "status: stopped" not in ctx2
    assert ctx1 != ctx2


def test_engine_run_turn_attaches_surface_context_to_frame():
    """The ACTUAL frame run_turn sends to the engine process carries the
    per-turn context — and omits it entirely when absent (Bot / pure)."""
    sent = []
    sess = chat_service.EngineSession.__new__(chat_service.EngineSession)
    sess._closed = False
    sess._turn_lock = threading.Lock()
    sess._stderr_lock = threading.Lock()
    sess.stderr_tail = []
    sess._proc = MagicMock()
    sess._proc.poll.return_value = None
    sess._send = lambda payload: sent.append(payload)
    frames = _q.Queue()
    sess._frames = frames

    def _drain():
        frames.put({"type": "chat_done", "content": "ok"})
        frames.put({"type": "phase", "value": "IDLE"})

    sess.surface_context = "CTX-NOW"
    sess.conversation_context = [{'role':'user', 'content':'Show my calendar'}]
    _drain()
    final, err = sess.run_turn("hi", lambda t: None)
    assert final == "ok" and err is None
    assert sent[0]["type"] == "chat"
    assert sent[0]["surfaceContext"] == "CTX-NOW"
    assert sent[0]['conversationContext'] == sess.conversation_context

    sent.clear()
    sess.surface_context = None
    sess.conversation_context = []
    _drain()
    sess.run_turn("hi", lambda t: None)
    assert "surfaceContext" not in sent[0]   # unchanged frame for Bot / pure
    assert sent[0]['conversationContext'] == [], 'An empty current dialogue clears the previous context'


def test_engine_refreshes_surface_context_in_place(monkeypatch):
    """The engine-side prompt path: exactly one surface-context system message,
    refreshed each turn; a no-op when absent; ignored for Bot sessions."""
    sys.path.insert(0, str(_ENGINE_DIR))
    import core_bridge  # the real engine bridge chat_service spawns

    class _Session:
        def __init__(self):
            self.history = []

        def append(self, m):
            self.history.append(m)

    class _Engine:
        def __init__(self):
            self.session = _Session()

    def _surface(eng):
        return [m for m in eng.session.history
                if str(m.get("content") or "").startswith(
                    core_bridge._SURFACE_MARKER)]

    monkeypatch.delenv("KYREX_CHAT_SYSTEM_PROMPT", raising=False)
    eng = _Engine()
    core_bridge._apply_surface_context(eng, "CTX ONE")
    core_bridge._apply_surface_context(eng, "CTX TWO")
    msgs = _surface(eng)
    assert len(msgs) == 1                                   # refreshed
    assert msgs[0]["content"] == "KYREX CHAT SURFACE CONTEXT: CTX TWO"

    # Empty / absent context is a no-op (never wipes, never appends).
    core_bridge._apply_surface_context(eng, None)
    core_bridge._apply_surface_context(eng, "   ")
    assert len(_surface(eng)) == 1

    # A Bot-bound session (Bot prompt env set) ignores it entirely.
    monkeypatch.setenv("KYREX_CHAT_SYSTEM_PROMPT", "BOT IDENTITY")
    eng2 = _Engine()
    core_bridge._apply_surface_context(eng2, "SHOULD NOT APPLY")
    assert eng2.session.history == []


# ── 6. Bot-bound behavior unchanged ────────────────────────────────

def test_bot_bound_system_prompt_and_routing_unchanged():
    _bot("qa", owner="alice", system_prompt="BOT IDENTITY",
         policy={"fs:read": 0})
    conv = chat_service.create_conversation("alice", bot_id="qa")

    calls = []
    seen_surface = []
    seen_dialogue = []

    class _Engine:
        def __init__(self, user, cid, workspace, bot_cfg=None):
            calls.append(dict(bot_cfg or {}))
            self.workspace = Path(workspace)
            self.bot_id = (bot_cfg or {}).get("bot_id")
            self.system_prompt = (bot_cfg or {}).get("system_prompt")
            self.allowed_tools = chat_service._effective_caps(bot_cfg or {})
            self.surface_context = None

        def run_turn(self, text, on_token, cancel_check=None):
            seen_surface.append(self.surface_context)
            seen_dialogue.append(self.conversation_context)
            on_token("bot reply")
            return "bot reply", None

        def interrupt(self):
            pass

        def close(self):
            pass

    def _boom(*args, **kwargs):
        raise AssertionError(
            "build_system_context must NOT be used for a Bot-bound turn")

    with patch("chat_service._get_engine_session", new=_Engine), \
         patch("chat_service.build_system_context", side_effect=_boom):
        frames = asyncio.run(_frames(
            chat_service.stream_chat("alice", conv["conversation_id"], "hi")))

    assert _terminal(frames)["status"] == "complete", frames
    assert len(calls) == 1
    # The Bot's own identity remains authoritative, with native account facts.
    assert calls[0]["bot_id"] == "qa"
    assert calls[0]["system_prompt"].startswith("BOT IDENTITY\n\n")
    assert "CURRENT KYREX EMAIL IDENTITY" in calls[0]["system_prompt"]
    # The generic Kyrex Chat context is still forbidden by _boom above.
    # The shared turn path does carry bounded persisted dialogue so follow-ups
    # can resolve references (including results from host-mediated tools).
    assert len(seen_surface) == 1
    assert not seen_surface[0]
    assert seen_dialogue == [[{'role': 'user', 'content': 'hi'}]]


@pytest.mark.parametrize('owner_request', [
    'Find the details in my email for the 4th grade field trip',
    'Read the October 1, 2026 email titled “Field Trip reminders for tomorrow” and show me its full contents, including the Google Form link.',
])
def test_natural_coordinator_mail_request_keeps_reasoning_path(owner_request, monkeypatch):
    _StubSession.instances.clear()
    _bot('chief', owner='alice', policy=chat_service.serve.COORDINATOR_PRESET)
    conv = chat_service.create_conversation('alice', bot_id='chief')
    monkeypatch.setattr(chat_service.dev_bot, 'gmail_route_ready', lambda bot: True)
    monkeypatch.setattr(chat_service.dev_bot, 'submit_gmail_task', lambda *a, **k: pytest.fail('Coordinator bypassed reasoning'))
    monkeypatch.setattr(chat_service, 'EngineSession', _StubSession)
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', conv['conversation_id'], owner_request)))
    assert _terminal(frames)['status'] == 'complete'
    assert len(_StubSession.instances) == 1
    assert _StubSession.instances[0].turns[0]


def test_reused_overwatcher_uses_fresh_owner_clock_across_local_midnight(monkeypatch):
    _StubSession.instances.clear()
    _bot('chief', owner='alice', policy=chat_service.serve.COORDINATOR_PRESET)
    conv = chat_service.create_conversation('alice', bot_id='chief')
    monkeypatch.setattr(chat_service, 'EngineSession', _StubSession)
    clock = [datetime(2026, 11, 12, 4, 59, tzinfo=timezone.utc)]

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    monkeypatch.setattr(chat_service, 'datetime', FixedClock)
    for hour, minute in ((4, 59), (12, 53)):
        clock[0] = clock[0].replace(hour=hour, minute=minute)
        frames = asyncio.run(_frames(chat_service.stream_chat(
            'alice', conv['conversation_id'], 'What day is it?', voice_reply=True)))
        assert _terminal(frames)['status'] == 'complete'
    assert len(_StubSession.instances) == 1
    first, second = _StubSession.instances[0].turns
    assert 'Wednesday, November 11, 2026 at 11:59 PM EST' in first
    assert 'Thursday, November 12, 2026 at 7:53 AM EST' in second
    assert 'Wednesday, November 11' not in second


@pytest.mark.parametrize('coordinator', [True, False])
@pytest.mark.parametrize('prose', [True, False])
def test_workout_calendar_followup_bypasses_email_selection(monkeypatch, coordinator, prose):
    from test_level6_calendar_batch import LINES, PROSE_PREVIEW
    policy = (chat_service.serve.COORDINATOR_PRESET if coordinator
              else chat_service.serve.calendar_preset_policy())
    _bot('workout-followup', owner='alice', policy=policy)
    if coordinator:
        _bot('calendar-target', owner='alice', policy=chat_service.serve.calendar_preset_policy())
    conv = chat_service.create_conversation('alice', bot_id='workout-followup')
    preview = '[Delegated to calendar] Preview only — nothing sent.\n\n' + (
        '#L6Workout\n🏋️ Level 6 — Workout Week\n' + '\n'.join(LINES))
    if prose:
        preview = PROSE_PREVIEW
    chat_service._append_message('alice', conv, 'assistant', preview)
    # Even a stale selected email must not capture the newer workout context.
    conv['gmail_selected'] = {'id': 'old-email', 'facts': {}}
    chat_service._write('alice', conv)
    monkeypatch.setattr(chat_service.dev_bot, 'email_calendar_route_ready', lambda b: True)
    calls = []

    class Engine(_StubSession):
        def run_turn(self, text, on_token, cancel_check=None):
            calls.append(('engine', text))
            return super().run_turn(text, on_token, cancel_check)

    async def batch_route(*args, **kwargs):
        calls.append(('batch', kwargs.get('mode')))
        yield {'type': 'status', 'status': 'complete', 'content': 'Approval required'}

    monkeypatch.setattr(chat_service, 'EngineSession', Engine)
    monkeypatch.setattr(chat_service, '_stream_writable_bot_task', batch_route)
    request = 'Add it to my calendar' if prose else 'Can you add these to my calendar'
    frames = asyncio.run(_frames(chat_service.stream_chat(
        'alice', conv['conversation_id'], request)))
    assert _terminal(frames)['status'] == 'complete'
    assert calls == [('batch', 'level6_calendar_batch')]
    saved = chat_service.get_conversation('alice', conv['conversation_id'])
    assert request in [m['content'] for m in saved['messages'] if m['role'] == 'user']


def test_old_delegation_frames_cannot_turn_an_empty_model_answer_into_success(monkeypatch):
    _bot('chief', owner='alice', policy=chat_service.serve.COORDINATOR_PRESET)
    conv = chat_service.create_conversation('alice', bot_id='chief')

    class EmptyEngine(_StubSession):
        def run_turn(self, text, on_token, cancel_check=None):
            return '', None

    async def old_work(*args):
        yield {'type': 'delegation', 'delegation': {'delegation_id': 'old', 'status': 'done'}}
        yield {'type': 'delegation_result', 'delegation_id': 'old', 'status': 'done',
               'summary': 'An earlier task finished.'}

    monkeypatch.setattr(chat_service, 'EngineSession', EmptyEngine)
    monkeypatch.setattr(chat_service, '_stream_delegated_work', old_work)
    frames = asyncio.run(_frames(chat_service.stream_chat(
        'alice', conv['conversation_id'], 'Hello again')))
    assert _terminal(frames)['status'] == 'error'
    assert 'without a visible answer' in _terminal(frames)['message']
    assert 'before retrying an action' in _terminal(frames)['message']
    assert any(f['type'] == 'delegation_result' for f in frames)
    saved = chat_service.get_conversation('alice', conv['conversation_id'])
    assert [m['role'] for m in saved['messages']] == ['user']


@pytest.mark.parametrize('request_text, message, error', [
    ('Hi', 'Hey! What can I help with?', None),
    ('I just check it thanks', 'You’re welcome.', 'network error'),
])
def test_short_coordinator_turn_has_a_saved_reply_when_model_returns_nothing(
        monkeypatch, request_text, message, error):
    _bot('chief', owner='alice', policy=chat_service.serve.COORDINATOR_PRESET)
    conv = chat_service.create_conversation('alice', bot_id='chief')

    class EmptyEngine(_StubSession):
        def run_turn(self, text, on_token, cancel_check=None):
            return '', error

    monkeypatch.setattr(chat_service, 'EngineSession', EmptyEngine)
    cid = conv['conversation_id']
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', cid, request_text)))
    assert _terminal(frames)['status'] == 'complete'
    assert _terminal(frames)['content'] == message
    assert chat_service.get_conversation('alice', cid)['messages'][-1]['content'] == message


def test_empty_coordinator_reply_delivers_only_this_turns_saved_calendar_result(monkeypatch):
    _bot('chief', owner='alice', policy=chat_service.serve.COORDINATOR_PRESET)
    cid = chat_service.create_conversation('alice', bot_id='chief')['conversation_id']
    store = chat_service._task_store()
    request_text = 'What time is dance over today'
    saved_tasks = []

    class EmptyEngine(_StubSession):
        def run_turn(self, text, on_token, cancel_check=None):
            for turn, end in [('previous', '6:00 PM'), ('turn-ask-user', '7:30 PM'),
                              ('turn-ask-user', '7:30 PM')]:
                did = store.create_delegation(owner='alice', coordinator_bot_id='chief',
                    target_bot_id='calendar-bot', parent_conversation_id=cid, parent_task_id=turn,
                    executor_prefix='calendar', task_text='calendar: today', status='queued')
                tid = store.submit('calendar-bot', 'calendar: today', executor_prefix='calendar',
                    bot_id='calendar-bot', chat_id='alice', conversation_id=cid, parent_delegation_id=did)
                store.set_delegation_status(did, 'queued', task_id=tid)
                store.complete(tid, {'status': 'no_changes', 'mode': 'calendar', 'window': 'today',
                    'count': 1, 'final_response': f'**Today** · 1 event\n\n- 6:45 PM–{end} — Dance'})
                if turn == 'turn-ask-user':
                    saved_tasks.append(did)
            return '', None

    monkeypatch.setattr(chat_service, 'EngineSession', EmptyEngine)
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', cid, request_text, request_id='ask')))
    assert _terminal(frames)['status'] == 'complete'
    assert _terminal(frames)['content'] == 'Dance ends at 7:30 PM.'
    assert all(store.get_delegation(did)['relayed_at'] for did in saved_tasks)
    chat_service.sync_delegated_work('alice', cid)
    messages = chat_service.get_conversation('alice', cid)['messages']
    assert [m['content'] for m in messages].count('Dance ends at 7:30 PM.') == 1


@pytest.mark.parametrize('status', ['queued', 'done', 'failed'])
def test_empty_coordinator_reply_reports_this_turns_email_status(monkeypatch, status):
    _bot('chief', owner='alice', policy=chat_service.serve.COORDINATOR_PRESET)
    conv = chat_service.create_conversation('alice', bot_id='chief')
    cid = conv['conversation_id']
    store = chat_service._task_store()

    class EmptyEngine(_StubSession):
        def run_turn(self, text, on_token, cancel_check=None):
            did = store.create_delegation(owner='alice', coordinator_bot_id='chief',
                target_bot_id='mail', parent_conversation_id=cid, parent_task_id='turn-email-user',
                executor_prefix='gmail', task_text='gmail: read launch', status='queued')
            tid = store.submit('mail', 'gmail: read launch', executor_prefix='gmail', bot_id='mail',
                rift='', chat_id='alice', conversation_id=cid, parent_delegation_id=did)
            store.set_delegation_status(did, 'queued', task_id=tid)
            if status == 'done':
                store.complete(tid, {'status': 'no_changes', 'count': 0,
                    'mode': 'read_query', 'query': 'launch', 'message_ids': [],
                    'final_response': 'No matching email.'})
            elif status == 'failed':
                store.set_status(tid, 'failed', error='The selected inbox needs to be reconnected.')
            return '', None

    monkeypatch.setattr(chat_service, 'EngineSession', EmptyEngine)
    frames = asyncio.run(_frames(chat_service.stream_chat(
        'alice', cid, 'Check my email about the launch', request_id='email')))
    expected = {'queued': 'still running', 'done': 'without a match', 'failed': 'needs to be reconnected'}
    assert _terminal(frames)['status'] == 'complete'
    assert expected[status] in _terminal(frames)['content']
    assert expected[status] in chat_service.get_conversation('alice', cid)['messages'][-1]['content']


@pytest.mark.parametrize('bot_id, previous, answer, followup', [
    ('mail-helper', 'Search my email for the invoice', 'Native email result', 'Try again'),
    ('calendar-helper', 'Show my calendar for Friday', 'Native calendar result', 'What about tomorrow?'),
    ('browser-helper', 'Find the official museum website', 'Native browser result', 'that one'),
    ('developer-helper', 'Explain the parser failure', 'Native task result', 'Can you explain that further?'),
])
def test_every_bot_receives_the_visible_previous_ask_and_native_reply(monkeypatch, bot_id, previous, answer, followup):
    _bot(bot_id, owner='alice', policy={'fs:read':0}, system_prompt='OWN BOT IDENTITY')
    conv = chat_service.create_conversation('alice', bot_id=bot_id)
    for role, content in [('user','An older unrelated task'), ('assistant','Old result'),
                          ('user',previous), ('assistant',answer)]:
        chat_service._append_message('alice', conv, role, content)
    chat_service._write('alice', conv)
    observed = []
    class Engine:
        def __init__(self, user, cid, workspace, bot_cfg=None):
            self.workspace = Path(workspace)
            self.allowed_tools = chat_service._effective_caps(bot_cfg or {})
            self.system_prompt = bot_cfg['system_prompt']
            self.surface_context = None
        def run_turn(self, text, on_token, cancel_check=None):
            observed.append((text, self.conversation_context, self.system_prompt))
            return 'Context-aware reply', None
        def interrupt(self): pass
        def close(self): pass
    monkeypatch.setattr(chat_service, '_get_engine_session', Engine)
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', conv['conversation_id'], followup)))
    assert _terminal(frames)['content'] == 'Context-aware reply'
    assert observed[0][0] == followup
    assert {'role':'user','content':previous} in observed[0][1]
    assert {'role':'assistant','content':answer} in observed[0][1]
    assert observed[0][2].startswith('OWN BOT IDENTITY')


def test_calendar_read_retry_uses_the_shared_reference_without_repeating_a_write(monkeypatch):
    _bot('calendar-helper', owner='alice', policy={'fs:read':0})
    conv = chat_service.create_conversation('alice', bot_id='calendar-helper')
    for role, content in [('user','check Zoho again'), ('assistant','Older mail result'),
                          ('user','Show my calendar for Friday'), ('assistant','Native calendar result')]:
        chat_service._append_message('alice', conv, role, content)
    chat_service._write('alice', conv)
    calls = []
    async def native(*args, **kwargs):
        calls.append((args[3], kwargs['mode']))
        yield {'type':'status','status':'complete','content':'Fresh calendar read'}
    monkeypatch.setattr(chat_service.dev_bot, 'calendar_route_ready', lambda bot: True)
    monkeypatch.setattr(chat_service, '_stream_writable_bot_task', native)
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', conv['conversation_id'], 'Try again')))
    assert _terminal(frames)['content'] == 'Fresh calendar read'
    assert calls == [('calendar: friday', 'calendar')]
    saved = chat_service.get_conversation('alice', conv['conversation_id'])
    assert [m['content'] for m in saved['messages'] if m['role'] == 'user'][-1] == 'Try again'
    # The shared repeat reference is data. A previous write cannot pass the
    # Calendar read contract and cause a new creation from this bare retry.
    from job_contracts import JobContractError, validate_request_route
    with pytest.raises(JobContractError):
        validate_request_route('Create a calendar event titled "Lunch" on 2026-11-08 at 12:00 for 30 minutes',
                               'calendar', 'calendar: 2026-11-08')


def test_browser_read_retry_uses_the_same_shared_reference(monkeypatch):
    _bot('browser-helper', owner='alice', policy={'fs:read':0})
    conv = chat_service.create_conversation('alice', bot_id='browser-helper')
    chat_service._append_message('alice', conv, 'user', 'read https://example.org/museum')
    chat_service._append_message('alice', conv, 'assistant', 'Earlier browser result')
    chat_service._write('alice', conv)
    calls = []
    async def native(*args, **kwargs):
        calls.append(kwargs['steps'])
        yield {'type':'status','status':'complete','content':'Fresh browser read'}
    monkeypatch.setattr(chat_service.dev_bot, 'browser_route_ready', lambda bot: True)
    monkeypatch.setattr(chat_service, '_stream_writable_bot_task', native)
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', conv['conversation_id'], 'Try again')))
    assert _terminal(frames)['content'] == 'Fresh browser read'
    assert calls == [[{'action':'navigate','url':'https://example.org/museum'}, {'action':'read'}]]


@pytest.mark.parametrize('owner_request', [
    'Search fuquay varina for any events today',
    'Show festivals in Fuquay-Varina this week',
])
def test_public_event_request_keeps_coordinator_reasoning(owner_request, monkeypatch):
    _StubSession.instances.clear()
    _bot('chief', owner='alice', policy=chat_service.serve.COORDINATOR_PRESET)
    conv = chat_service.create_conversation('alice', bot_id='chief')
    monkeypatch.setattr(chat_service.dev_bot, 'calendar_route_ready', lambda bot: True)
    monkeypatch.setattr(chat_service.dev_bot, 'calendar_bot_route_ready', lambda bot: False)
    monkeypatch.setattr(chat_service.dev_bot, 'submit_calendar_task',
                        lambda *a, **k: pytest.fail('Public events became personal calendar read'))
    monkeypatch.setattr(chat_service, 'EngineSession', _StubSession)
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', conv['conversation_id'], owner_request)))
    assert _terminal(frames)['status'] == 'complete'
    assert len(_StubSession.instances) == 1


def test_completed_coordinator_turn_hands_off_its_original_request_id(monkeypatch):
    _StubSession.instances.clear()
    _bot('chief', owner='alice', policy=chat_service.serve.COORDINATOR_PRESET)
    conv = chat_service.create_conversation('alice', bot_id='chief')
    monkeypatch.setattr(chat_service, 'EngineSession', _StubSession)
    registrations = []
    monkeypatch.setattr(chat_service.research_completion, 'register_pending',
        lambda chat, owner, cid, session, anchor: registrations.append((owner, cid, anchor)))
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', conv['conversation_id'],
        'Search Fuquay-Varina for events today', request_id='research-request')))
    assert _terminal(frames)['status'] == 'complete'
    saved = chat_service.get_conversation('alice', conv['conversation_id'])
    anchor = next(m for m in saved['messages'] if m['role'] == 'user')
    assert registrations == [('alice', conv['conversation_id'], anchor['id'])]
    prompt = _StubSession.instances[0].turns[0]
    assert 'independent community listing' in prompt
    assert 'Never substitute another town or date' in prompt


def test_social_cancellation_request_gets_discovery_and_evidence_guidance(monkeypatch):
    _StubSession.instances.clear()
    _bot('chief', owner='alice', policy=chat_service.serve.COORDINATOR_PRESET)
    conv = chat_service.create_conversation('alice', bot_id='chief')
    monkeypatch.setattr(chat_service, 'EngineSession', _StubSession)
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', conv['conversation_id'],
        'Check the Fuquay-Varina town Facebook page if the festival today is cancelled')))
    assert _terminal(frames)['status'] == 'complete'
    prompt = _StubSession.instances[0].turns[0]
    assert 'ask the owner for one' not in prompt
    assert 'discover it through the organization' in prompt
    assert 'attempt that page before substituting another source' in prompt
    assert 'only when the Browser result actually reports that denial' in prompt
    assert 'it does not confirm the event is still happening' in prompt
    assert 'an unrelated cancelled meeting is not evidence' in prompt


@pytest.mark.parametrize('kind', ['writer', 'calendar'])
@pytest.mark.parametrize('followup', ["Sure. What's up?", "Who changed?", "What does that mean?"])
def test_calendar_alert_reply_reaches_model_with_context_without_event_task(monkeypatch, kind, followup):
    import serve
    policy = serve.calendar_writer_preset_policy() if kind == 'writer' else serve.calendar_preset_policy()
    _bot('calendar-alerts', owner='alice', policy=policy, system_prompt='CALENDAR IDENTITY')
    conv = chat_service.create_conversation('alice', bot_id='calendar-alerts')
    alert = 'Saved trainer update: the Saturday morning class now lists Morgan. Checked today; this does not confirm any group delivery.'
    chat_service._append_message('alice', conv, 'assistant', alert)
    chat_service._write('alice', conv)
    seen = []
    class Engine:
        def __init__(self, user, cid, workspace, bot_cfg=None):
            self.workspace = Path(workspace)
            self.allowed_tools = chat_service._effective_caps(bot_cfg or {})
            self.surface_context = None
        def run_turn(self, text, on_token, cancel_check=None):
            seen.append((text, self.conversation_context))
            return 'The saved trainer update lists Morgan.', None
        def interrupt(self): pass
        def close(self): pass
    monkeypatch.setattr(chat_service, '_get_engine_session', Engine)
    def unexpected(*args, **kwargs):
        pytest.fail('An alert follow-up must not submit a Calendar event task')
    monkeypatch.setattr(chat_service.dev_bot, 'submit_calendar_writer_task', unexpected)
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', conv['conversation_id'], followup)))
    assert _terminal(frames)['content'] == 'The saved trainer update lists Morgan.'
    assert seen[0][0] == followup
    assert {'role': 'assistant', 'content': alert} in seen[0][1]
    assert chat_service.get_conversation('alice', conv['conversation_id'])['bot_id'] == 'calendar-alerts'


@pytest.mark.parametrize('kind', ['writer', 'calendar'])
def test_pending_event_duration_reply_still_uses_writer_after_conversation_routing(monkeypatch, kind):
    import serve
    import cal_writer
    policy = serve.calendar_writer_preset_policy() if kind == 'writer' else serve.calendar_preset_policy()
    _bot('event-helper', owner='alice', policy=policy)
    conv = chat_service.create_conversation('alice', bot_id='event-helper')
    with pytest.raises(cal_writer.CalendarClarification) as error:
        cal_writer.parse_create_request('create Meeting on 2026-11-09 at 9am')
    conv['calendar_create_draft'] = error.value.draft
    chat_service._write('alice', conv)
    seen = []
    async def writer(*args, **kwargs):
        seen.append(kwargs['calendar_intent'])
        yield {'type': 'status', 'status': 'complete', 'content': 'Event review ready'}
    monkeypatch.setattr(chat_service, '_stream_writable_bot_task', writer)
    frames = asyncio.run(_frames(chat_service.stream_chat('alice', conv['conversation_id'], '30 minutes')))
    assert _terminal(frames)['content'] == 'Event review ready'
    assert seen == [{'title': 'Meeting', 'start': '2026-11-09T09:00:00',
                     'end': '2026-11-09T09:30:00', 'all_day': False}]


def test_overwatcher_http_turn_outlives_viewer_and_is_never_resubmitted(monkeypatch, tmp_path):
    import chat_api
    from task_store import CloudTaskStore

    store = CloudTaskStore(tmp_path / 'tasks.db')
    owner = 'owner'
    conv = {'conversation_id': 'chat', 'bot_id': 'overwatcher', 'messages': []}
    monkeypatch.setattr(chat_api, '_require_user', lambda request: request.owner)
    monkeypatch.setattr(chat_service, '_task_store', lambda: store)
    monkeypatch.setattr(chat_service, 'get_conversation',
                        lambda user, cid: conv if (user, cid) == (owner, 'chat') else None)
    monkeypatch.setattr(chat_service, 'get_conversation_timeline', chat_service.get_conversation)
    monkeypatch.setattr(chat_service.bots, 'load_bots', lambda: {'overwatcher': {'owner': owner, 'status': 'running'}})
    monkeypatch.setattr(chat_service.serve, 'coordinator_granted', lambda bot: True)
    starts = []

    class Request:
        owner = 'owner'

        def __init__(self, request_id):
            self.request_id = request_id

        async def json(self):
            return {'conversation_id': 'chat', 'message': 'Check my inbox', 'request_id': self.request_id}

    async def exercise():
        release = asyncio.Event()

        async def stream(user, cid, message, cancel, *, request_id, **kwargs):
            starts.append(request_id)
            chat_service._append_message(user, conv, 'user', message, identity=f'turn-{request_id}-user')
            yield {'type': 'conversation', 'conversation_id': cid}
            yield {'type': 'delta', 'content': 'Checking'}
            if request_id == 'stop':
                await cancel.wait()
                yield {'type': 'status', 'status': 'cancelled'}
                return
            if request_id == 'error':
                yield {'type': 'status', 'status': 'error', 'message': 'provider failure'}
                return
            await release.wait()
            assert not cancel.is_set(), 'The SSE viewer must not cancel the reply.'
            chat_service._append_message(user, conv, 'assistant', 'Inbox checked', identity='saved-specialist-summary')
            yield {'type': 'status', 'status': 'complete', 'content': 'Inbox checked'}

        monkeypatch.setattr(chat_service, 'stream_chat', stream)

        async def accept(request):
            viewer = (await chat_api.chat(request)).body_iterator
            assert json.loads((await anext(viewer))[6:])['type'] == 'conversation'
            accepted = json.loads((await anext(viewer))[6:])
            assert accepted['type'] == 'coordinator_turn'
            return viewer, accepted['task_id']

        request = Request('leave')
        view, job = await accept(request)
        assert json.loads((await anext(view))[6:])['type'] == 'delta'
        pending_read = asyncio.create_task(anext(view))
        await asyncio.sleep(0)
        pending_read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending_read
        assert store.status(job) == 'running'
        assert chat_api.get_conversation('chat', request)['messages'][-1]['coordinator_status'] == 'running'
        assert not chat_api.cancel_request('other-owner', 'leave')
        duplicate, same_job = await accept(request)
        assert same_job == job
        assert [frame async for frame in duplicate] == []
        release.set()
        await asyncio.wait_for(chat_api.coordinator_turn._running[job][0], 2)
        assert store.status(job) == 'done'
        saved = chat_api.get_conversation('chat', request)['messages']
        assert [m['content'] for m in saved] == ['Check my inbox', 'Inbox checked']
        assert saved[-1]['coordinator_turn'] == job
        assert saved[-1]['id'] == 'saved-specialist-summary'
        replay, replay_job = await accept(request)
        assert replay_job == job
        assert [json.loads(frame[6:]) async for frame in replay] == [
            {'type': 'done', 'content': 'Inbox checked', 'conversation_id': 'chat'},
        ]
        assert starts == ['leave']

        view, job = await accept(Request('stop'))
        operation = chat_api.coordinator_turn._running[job][0]
        assert chat_api.cancel_request(owner, 'stop')
        terminal = [json.loads(frame[6:]) async for frame in view][-1]
        await asyncio.wait_for(operation, 2)
        assert terminal['type'] == store.status(job) == 'cancelled'
        assert chat_api.get_conversation('chat', request)['messages'][-1]['cancelled']

        view, job = await accept(Request('error'))
        terminal = [json.loads(frame[6:]) async for frame in view][-1]
        assert terminal['type'] == 'error'
        assert store.status(job) == 'failed'
        assert chat_api.get_conversation('chat', request)['messages'][-1]['error']

    asyncio.run(exercise())
