"""Agent-loop completion reliability tests.

Drive the real PlaneExecute.chat() loop with a stub provider and the real
ToolBox gate protocol (confirm_request / propose_edit) resolved the same way
core_bridge.stdin_thread resolves it — by writing to
toolbox._confirmation_results / _edit_results and signalling the pending
threading.Event.

Coverage required by the reliability fix approval:
- a PURE Q&A turn (no tool work) terminates naturally on its first meaningful
  tool-less response (no task_complete needed)
- explicit task_complete stays authoritative and immediately terminal
- a tool-less round followed by a real tool call continues normally and
  resets the fallback counter
- a TOOL-USING turn that stops on a tool-less round without task_complete is
  auto-continued (bounded) in the SAME turn — it never false-finishes and
  never requires the user to type "finish"; when the budget is exhausted it
  ends EXPLICITLY incomplete, and the bridge relays that as non-terminal
- the native fallback never fabricates a "[Task Complete: …]" summary and
  never shows a false "assumed complete" success marker
- a denied confirmation followed by tool-less rounds terminates naturally
  without falsely completing, and its gate lifecycle stays settled
- deletion confirmations always require an explicit decision (never auto)
- the existing propose_edit approval flow still works end-to-end
- the existing loop detector still aborts
- the existing circuit breaker still aborts
- the bridge emits exactly one chat_done per turn, fallback or not
"""

import asyncio
import importlib
import io
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

import kyrex.toolbox as toolbox
from kyrex.core import PlaneExecute, _content_is_meaningful
from kyrex.providers.base import BaseProvider


def _bridge():
    """Import the real core_bridge module (its dir path-inserted)."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if root not in sys.path:
        sys.path.insert(0, root)
    return importlib.import_module("core_bridge")


# ── protocol helpers ───────────────────────────────────────────────────


def _tool_call(name, args, call_id="call_1", n=1):
    """Build an assistant response carrying n tool calls for *name*."""
    calls = []
    raw = args if isinstance(args, str) else json.dumps(args)
    for i in range(n):
        calls.append({
            "id": f"{call_id}_{i}",
            "type": "function",
            "function": {"name": name, "arguments": raw},
        })
    return {"role": "assistant", "content": "", "tool_calls": calls}


def _text(content):
    return {"role": "assistant", "content": content}


class StubProvider(BaseProvider):
    """Provider that replays a fixed script; the last step repeats."""

    name = "stub"

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    async def chat(self, model, messages, tools=None, stream_callback=None,
                  reasoning_callback=None, interrupt_event=None,
                  final_round_callback=None):
        step = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        return step(messages) if callable(step) else step


@pytest.fixture(autouse=True)
def auto_approve_gates():
    """Override conftest.auto_approve_gates.

    The suite-level conftest fixture patches the three blocking gate
    methods and _is_interactive so ordinary tests never hang. This module
    deliberately exercises the REAL gate protocol (confirm_request /
    propose_edit resolved through the shared _confirmation_results /
    _edit_results + threading.Event — exactly what core_bridge.stdin_thread
    does), so the blanket mocks must not apply here. Every test installs a
    GateResponder before any gate can fire.
    """
    yield


class GateResponder:
    """Wraps sys.stdout, captures protocol messages, resolves gates.

    Mirrors core_bridge.stdin_thread: confirm_request is resolved via
    _confirmation_results + _pending_confirmations, propose_edit via
    _edit_results + _pending_edits.
    """

    def __init__(self, confirm_approved=False, edit_accepted=True):
        self.buffer = io.StringIO()
        self.messages = []
        self.confirm_approved = confirm_approved
        self.edit_accepted = edit_accepted

    def write(self, text):
        self.buffer.write(text)
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            self.messages.append(msg)
            mtype = msg.get("type")
            if mtype == "confirm_request":
                cid = msg.get("id")
                if cid is not None:
                    toolbox._confirmation_results[cid] = self.confirm_approved
                    event = toolbox._pending_confirmations.get(cid)
                    if event is not None:
                        event.set()
            elif mtype == "propose_edit":
                eid = msg.get("editId")
                if eid is not None:
                    toolbox._edit_results[eid] = self.edit_accepted
                    event = toolbox._pending_edits.get(eid)
                    if event is not None:
                        event.set()
        return len(text)

    def flush(self):
        pass

    def getvalue(self):
        return self.buffer.getvalue()

    def find(self, mtype):
        return [m for m in self.messages if m.get("type") == mtype]


# ── fixture ────────────────────────────────────────────────────────────


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """Real PlaneExecute with a stub-config env and no disk writes."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("KYREX_API_KEY", "test-api-key-000000000000000000000000")
    monkeypatch.setenv("KYREX_PROVIDER", "openai")
    monkeypatch.setenv("KYREX_MODEL", "test-model")
    monkeypatch.setenv("KYREX_BASE_URL", "https://api.example.invalid/v1")
    engine = PlaneExecute()
    engine.session.save = lambda *a, **k: None
    engine.audit = SimpleNamespace(
        record_tool_call=lambda *a, **k: None,
        start_block=lambda *a, **k: None,
        flush=lambda *a, **k: None,
    )
    engine._max_recursion = 10
    engine._stream_handler = lambda chunk: None
    engine._reasoning_handler = None
    engine._final_round_handler = None
    return engine


def _run(engine, prompt="complete the task"):
    return asyncio.run(engine.chat(prompt))


def test_steering_finishes_current_tool_and_skips_remaining_calls(engine, monkeypatch):
    bridge = _bridge()
    read_fd, write_fd = os.pipe()
    result = GateResponder()
    calls = []
    prompt = "Keep Gemini.\n  Use its existing stream."

    def send(kind, content):
        os.write(write_fd, (json.dumps({"type": kind, "content": content}) + "\n").encode())

    def read_file(path):
        calls.append(path)
        send("steer", prompt)
        deadline = time.monotonic() + 2
        while not engine._steering_pending() and time.monotonic() < deadline:
            time.sleep(0.01)
        return "completed read"

    def respond_to_update(messages):
        assert messages[-1] == {"role": "user", "content": prompt}
        assert any(m.get("content") == "completed read" for m in messages)
        assert any("Skipped to review" in (m.get("content") or "") for m in messages)
        return _text("I'll use the existing stream.")

    engine.provider = StubProvider([
        _tool_call("read_local_file", {"path": "index.html"}, n=2),
        respond_to_update,
    ])
    monkeypatch.setattr(engine.tools, "read_local_file", read_file)
    monkeypatch.setattr(sys, "stdout", result)
    with os.fdopen(read_fd) as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        send("chat", "Inspect the reply path.")

        async def run():
            listener = asyncio.create_task(bridge.listen_to_go(engine))
            try:
                while len(result.find("chat_done")) < 2 and not listener.done():
                    await asyncio.sleep(0.01)
            finally:
                os.close(write_fd)
                await listener

        asyncio.run(asyncio.wait_for(run(), timeout=5))

    assert calls == ["index.html"]
    assert [m["outcome"] for m in result.find("chat_done")] == ["redirected", "answered"]
    assert result.find("steer_started")[0]["content"] == prompt


# ── tests ──────────────────────────────────────────────────────────────


class TestNativeCompletionFallback:
    """Meaningful tool-less assistant content is a native terminal response."""

    def test_first_meaningful_toolless_round_terminates(self, engine, tmp_path, monkeypatch):
        provider = StubProvider([
            _text("The build is fixed and the tests pass."),
            _text("must never be requested"),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        assert provider.calls == 1
        assert "The build is fixed and the tests pass." in res
        assert "must never be requested" not in res
        assert "Max recursion" not in res

    def test_explicit_task_complete_terminates_immediately(self, engine, tmp_path, monkeypatch):
        provider = StubProvider([
            _tool_call("task_complete", {"summary": "immediate"}),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        assert provider.calls == 1
        assert "[Task Complete: immediate]" in res
        assert "Max recursion" not in res

    def test_tool_round_then_final_response_auto_continues_to_completion(
        self, engine, tmp_path, monkeypatch
    ):
        # A tool-using turn that stops on a tool-less round WITHOUT
        # task_complete is an unverified stop: the engine auto-continues the
        # SAME turn instead of returning to the prompt (the false finish that
        # forced the user to type "finish"), and ends on the real completion.
        provider = StubProvider([
            _tool_call("search", {"pattern": "zzz_none", "path": "."}),
            _text("Search complete; here is the final answer."),
            _tool_call("task_complete", {"summary": "verified"}),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        assert provider.calls == 3
        assert "Search complete; here is the final answer." in res
        assert "[Task Complete: verified]" in res
        assert engine.last_turn_outcome == "complete"

    def test_native_completion_shows_no_false_success_marker(self, engine, tmp_path, monkeypatch):
        provider = StubProvider([_text("All changes are in place.")])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        assert "[Task Complete:" not in res
        assert "[Task assumed complete" not in res
        assert "assumed complete" not in res

    def test_denied_confirmation_auto_continues_to_completion(self, engine, tmp_path, monkeypatch):
        # A denied write is real tool activity; the turn does not false-finish
        # on the model's narration. It auto-continues and completes.
        target = tmp_path / "out.txt"
        provider = StubProvider([
            _tool_call("write_file_with_gate", {
                "path": str(target), "content": "hello"}),
            _text("The write was denied; nothing was changed."),
            _tool_call("task_complete", {"summary": "reported denial"}),
        ])
        engine.provider = provider
        responder = GateResponder(confirm_approved=False)
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        assert not target.exists()
        assert responder.find("confirm_request")
        assert provider.calls == 3
        assert "The write was denied; nothing was changed." in res
        assert "[Task Complete: reported denial]" in res


class TestMeaningfulToolLessRound:
    """Only real user-facing content is a native terminal response."""

    @pytest.mark.parametrize("content,expected", [
        (None, False),
        ("", False),
        ("   ", False),
        ("\n\t  \n", False),
        ("[continue] No tool calls this round and task_complete was not called.", False),
        ("[Task Complete: done]", False),
        ("[called tools: delegation_status] [called tools: delegation_status", False),
        (r"&#91;called tools: delegation\_status&#93; " * 4, False),
        ("[Task assumed complete after 2 empty rounds]", False),
        ("[Model produced reasoning but no display content. Check above output.]", False),
        ("[!] Task not verified complete — loop detected: repeating identical tool calls.", False),
        ("[!] Max recursion depth reached.", False),
        ("\n\n[continue] nudge\n[Task Complete: x]\n\n", False),
        ("Here is the answer.", True),
        ("Here is the answer. [called tools: delegation_status]", True),
        ("\n  Real answer with surrounding whitespace.  \n", True),
        ("[continue] nudge\nHere is the answer.", True),
    ])
    def test_content_is_meaningful_predicate(self, content, expected):
        assert _content_is_meaningful(content) is expected

    def test_empty_round_does_not_finish_but_next_real_answer_does(
        self, engine, tmp_path, monkeypatch
    ):
        provider = StubProvider([_text(""), _text("real answer")])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        assert provider.calls == 2
        assert "real answer" in res

    def test_reasoning_only_round_does_not_finish(self, engine, tmp_path, monkeypatch):
        def reasoning_only(messages):
            return {
                "role": "assistant",
                "content": "",
                "reasoning_content": "thinking about it, no answer yet",
            }

        provider = StubProvider([reasoning_only, _text("final answer")])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        assert provider.calls == 2
        assert "final answer" in res

    def test_control_marker_only_round_does_not_finish(self, engine, tmp_path, monkeypatch):
        provider = StubProvider([
            _text("[continue] No tool calls this round and task_complete was not called."),
            _text("final answer"),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        assert provider.calls == 2
        assert "final answer" in res

    def test_consecutive_tools_continue_until_final_content(
        self, engine, tmp_path, monkeypatch
    ):
        provider = StubProvider([
            _tool_call("search", {"pattern": "s1", "path": "."}),
            _tool_call("search", {"pattern": "s2", "path": "."}),
            _text("final after tools"),
            _tool_call("task_complete", {"summary": "done"}),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        assert provider.calls == 4
        assert "final after tools" in res
        assert "[Task Complete: done]" in res


class TestExplicitApprovalOnly:
    """Deletions are never auto-approved; propose_edit still resolves."""

    def test_deletion_gate_requires_explicit_decision(self, engine, tmp_path, monkeypatch):
        victim = tmp_path / "victim.txt"
        victim.write_text("x")
        script = [
            _tool_call("run_command", {"command": f"rm {victim}"}),
            _text("deletion reviewed"),
            _tool_call("task_complete", {"summary": "done"}),
        ]
        engine.provider = StubProvider(script)
        responder = GateResponder(confirm_approved=False)  # DENY deletion
        monkeypatch.setattr(sys, "stdout", responder)
        monkeypatch.setattr("kyrex.toolbox._is_interactive", lambda: True)
        res, _ = _run(engine)
        # Denied deletion must never execute.
        assert victim.exists(), "denied deletion must not execute"
        deletions = [m for m in responder.find("confirm_request") if m.get("value") == "deletion"]
        assert deletions, "rm must emit a deletion confirm_request"
        assert deletions[0]["paths"] == [str(victim.resolve())]
        assert "[Task Complete: done]" in res
        assert "assumed complete" not in res

    def test_propose_edit_approval_still_works(self, engine, tmp_path, monkeypatch):
        target = tmp_path / "edited.txt"
        script = [
            _tool_call("write_file_with_gate", {"path": str(target), "content": "new content"}),
            _text("edit applied"),
            _tool_call("task_complete", {"summary": "done"}),
        ]
        engine.provider = StubProvider(script)
        responder = GateResponder(edit_accepted=True)  # accept the proposed edit
        monkeypatch.setenv("KYREX_VSCODE", "1")
        monkeypatch.setattr(sys, "stdout", responder)
        res, _ = _run(engine)
        assert target.read_text() == "new content", "accepted propose_edit must write the file"
        edits = responder.find("propose_edit")
        assert edits and edits[0]["type"] == "propose_edit"
        assert "[Task Complete: done]" in res


class TestSafeguards:
    """Existing hard guards still terminate the turn."""

    def test_loop_detector_still_aborts(self, engine, tmp_path, monkeypatch):
        repeated = _tool_call("search", {"pattern": "loop_zzz", "path": "."})

        def always_same(messages):
            return repeated

        engine.provider = StubProvider([always_same])
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)
        res, _ = _run(engine)
        assert "loop detected" in res
        assert "Task Complete" not in res

    def test_circuit_breaker_still_aborts(self, engine, tmp_path, monkeypatch):
        # One round with three tool calls, all with malformed args: the
        # circuit breaker fires inside that round.
        malformed = _tool_call("write_file_with_gate", "not-json{", n=3)
        engine.provider = StubProvider([malformed])
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)
        res, _ = _run(engine)
        assert "circuit breaker" in res
        assert "Task Complete" not in res


class TestProviderErrorTermination:
    """A provider error (e.g. OpenCode Go HTTP 429 usage/rate limit) must
    terminate the current task immediately.

    It is an explicit error result — NOT a tool-less assistant round. It must
    never increment the consecutive-tool-less-round counter, never reach the
    loop detector, and never trigger a re-prompt round.
    """

    def test_provider_429_terminates_immediately(self, engine, tmp_path, monkeypatch):
        # Provider always returns the explicit 429 usage-limit error dict.
        def provider_error(messages):
            return {
                "role": "assistant",
                "content": "[OpenAI Provider Error: GoUsageLimitError: 5-hour usage limit reached]",
                "tool_calls": None,
                "error": "Error code: 429 - GoUsageLimitError: 5-hour usage limit reached",
            }

        provider = StubProvider([provider_error])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)
        res, _ = _run(engine)

        # Terminates after EXACTLY one provider call — no retry loop, no
        # further reasoning rounds.
        assert provider.calls == 1
        # The useful provider message (Go usage/reset limit) is preserved.
        assert "Provider error" in res
        assert "GoUsageLimitError" in res
        assert "5-hour usage limit reached" in res
        # It must NOT be treated as tool-less rounds or a reasoning loop.
        assert "[continue]" not in res
        assert "loop detected" not in res
        # The meaningful tool-less streak and loop detector are untouched.
        assert engine._meaningful_toolless_streak == 0
        assert engine._loop_strike == 0


class TestBridgeChatDoneEmission:
    """core_bridge emits exactly ONE chat_done per turn.

    Drives the real bridge turn path (core_bridge._run_engine_turn) with the
    real engine + stub provider and asserts the protocol contract: a turn that
    ends via the native completion fallback emits exactly one chat_done (not
    zero, not two) followed by an IDLE phase sync, so the TUI returns to idle.
    """

    @staticmethod
    def _bridge():
        import importlib
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        if root not in sys.path:
            sys.path.insert(0, root)
        return importlib.import_module("core_bridge")

    def test_native_fallback_emits_single_chat_done(self, engine, tmp_path, monkeypatch):
        core_bridge = self._bridge()
        provider = StubProvider([
            _text("Here is the complete answer, part one."),
            _text("Here is the complete answer, part two."),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        asyncio.run(core_bridge._run_engine_turn(engine, "do the thing"))

        chat_done = responder.find("chat_done")
        assert len(chat_done) == 1, f"expected exactly one chat_done, got {len(chat_done)}"
        assert provider.calls == 1
        assert "part one" in chat_done[0]["content"]
        assert "part two" not in chat_done[0]["content"]
        idle = [m for m in responder.find("phase") if m.get("value") == "IDLE"]
        assert idle, "bridge must emit an IDLE phase sync after chat_done"

    def test_explicit_task_complete_also_emits_single_chat_done(self, engine, tmp_path, monkeypatch):
        core_bridge = self._bridge()
        provider = StubProvider([_tool_call("task_complete", {"summary": "done"})])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        asyncio.run(core_bridge._run_engine_turn(engine, "finish it"))

        chat_done = responder.find("chat_done")
        assert len(chat_done) == 1, f"expected exactly one chat_done, got {len(chat_done)}"
        assert "[Task Complete: done]" in chat_done[0]["content"]


class TestFalseFinishRegression:
    """Regression for the exact failure: a multi-step coding turn that returned
    to the prompt WITHOUT task_complete and only resumed after the user typed
    "finish".

    Root cause: the native-completion fallback treated the FIRST meaningful
    tool-less round as terminal, so a tool-using turn that narrated ("now let
    me verify…") ended the turn mid-task — and the TUI rendered it as a
    successful completion. The fix: such a stop is an UNVERIFIED stop; the
    engine auto-continues the SAME turn (bounded) and only ends on a real
    completion, and if the budget is exhausted it ends EXPLICITLY incomplete
    (never as success).
    """

    def test_multi_step_turn_does_not_false_finish_on_narration(
        self, engine, tmp_path, monkeypatch
    ):
        # tool → narration (no tool, no task_complete) → narration → complete.
        # The turn must NOT end at the first narration.
        engine._max_auto_continues = 3
        provider = StubProvider([
            _tool_call("search", {"pattern": "s1", "path": "."}),
            _text("Now let me verify the change."),
            _text("Still checking; almost done."),
            _tool_call("task_complete", {"summary": "all verified"}),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        # It auto-continued past BOTH narration rounds to the completion.
        assert provider.calls == 4, "turn returned to the prompt before task_complete"
        assert "[Task Complete: all verified]" in res
        assert engine.last_turn_outcome == "complete"

    def test_unverified_stop_ends_explicitly_incomplete_never_success(
        self, engine, tmp_path, monkeypatch
    ):
        # A tool-using turn that never calls task_complete must end EXPLICITLY
        # incomplete after the bounded auto-continue budget — never as a
        # silent success, and never by handing the prompt back mid-task.
        engine._max_auto_continues = 2
        provider = StubProvider([
            _tool_call("search", {"pattern": "s1", "path": "."}),
            _text("I will keep narrating but never complete."),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        # 1 tool round + 1 initial narration + 2 auto-continued narrations.
        assert provider.calls == 4
        assert engine.last_turn_outcome == "incomplete"
        assert "Task not verified complete" in res
        assert "[Task Complete:" not in res

    def test_pure_qa_answer_is_terminal_without_auto_continue(
        self, engine, tmp_path, monkeypatch
    ):
        # No tool work → a meaningful tool-less round is a genuine answer and
        # stays terminal (native completion), with no extra provider round.
        engine._max_auto_continues = 3
        provider = StubProvider([
            _text("The answer is 42."),
            _text("must never be requested"),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        res, _ = _run(engine)

        assert provider.calls == 1
        assert engine.last_turn_outcome == "answered"
        assert engine.last_turn_had_tools is False
        assert "must never be requested" not in res

    def test_bridge_relays_terminal_outcome_with_single_chat_done(
        self, engine, tmp_path, monkeypatch
    ):
        core_bridge = _bridge()
        engine._max_auto_continues = 3
        provider = StubProvider([
            _tool_call("search", {"pattern": "s1", "path": "."}),
            _text("Now let me verify."),
            _tool_call("task_complete", {"summary": "verified"}),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        asyncio.run(core_bridge._run_engine_turn(engine, "do the multi-step thing"))

        chat_done = responder.find("chat_done")
        assert len(chat_done) == 1, f"expected exactly one chat_done, got {len(chat_done)}"
        assert chat_done[0]["outcome"] == "complete"
        assert chat_done[0]["terminal"] is True
        assert "[Task Complete: verified]" in chat_done[0]["content"]

    def test_bridge_relays_incomplete_outcome_as_non_terminal(
        self, engine, tmp_path, monkeypatch
    ):
        core_bridge = _bridge()
        engine._max_auto_continues = 1
        provider = StubProvider([
            _tool_call("search", {"pattern": "s1", "path": "."}),
            _text("I will never call task_complete."),
        ])
        engine.provider = provider
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        asyncio.run(core_bridge._run_engine_turn(engine, "do the multi-step thing"))

        chat_done = responder.find("chat_done")
        assert len(chat_done) == 1
        assert chat_done[0]["outcome"] == "incomplete"
        assert chat_done[0]["terminal"] is False
        # The TUI must never be told this was a successful completion.
        assert "[Task Complete:" not in chat_done[0]["content"]

    def test_bridge_relays_control_exit_outcome(self, engine, tmp_path, monkeypatch):
        core_bridge = _bridge()

        def always_same(messages):
            return _tool_call("search", {"pattern": "loop_zzz", "path": "."})

        engine.provider = StubProvider([always_same])
        responder = GateResponder()
        monkeypatch.setattr(sys, "stdout", responder)

        asyncio.run(core_bridge._run_engine_turn(engine, "loop forever"))

        chat_done = responder.find("chat_done")
        assert len(chat_done) == 1
        assert chat_done[0]["outcome"] == "loop"
        assert chat_done[0]["terminal"] is False

def test_chat_completion_returns_actual_answer_instead_of_progress_or_receipt(engine, monkeypatch):
    monkeypatch.setenv('KYREX_SURFACE', 'Kyrex Chat')
    monkeypatch.setattr(engine.tools, 'list_local_files', lambda **kwargs: {'files': []})
    answer = 'Friday, October 9, at 7:00 p.m. Source: Kelly Thompson’s “Elementary Announcement: Homecoming 2026.”'
    progress = _tool_call('list_local_files', {'path': '.'})
    progress['content'] = 'I’ll check your email for the WCA homecoming game details.'
    engine.provider = StubProvider([progress, _tool_call('task_complete', {'summary': 'Reported the date and time.', 'answer': answer})])
    result, _ = _run(engine, 'What day and time is the WCA homecoming football game? Check my emails.')
    assert result == answer
    assert engine.session.history[-1]['content'] == answer
    assert engine.provider.calls == 2
    assert engine.last_turn_outcome == 'complete'


def test_chat_completion_schema_requires_user_answer_without_changing_terminal_schema(engine, monkeypatch):
    monkeypatch.setenv('KYREX_SURFACE', 'Kyrex Chat')
    completion = next(s['function'] for s in engine._get_all_tools_schema() if s['function']['name'] == 'task_complete')
    assert completion['parameters']['required'] == ['summary', 'answer']
    monkeypatch.setenv('KYREX_SURFACE', 'terminal')
    completion = next(s['function'] for s in engine._get_all_tools_schema() if s['function']['name'] == 'task_complete')
    assert completion['parameters']['required'] == ['summary']
    assert 'answer' not in completion['parameters']['properties']


def test_chat_legacy_completion_summary_is_not_lost_behind_progress(engine, monkeypatch):
    monkeypatch.setenv('KYREX_SURFACE', 'Kyrex Chat')
    monkeypatch.setattr(engine.tools, 'list_local_files', lambda **kwargs: {})
    progress = _tool_call('list_local_files', {'path': '.'})
    progress['content'] = 'I’ll check.'
    engine.provider = StubProvider([progress, _tool_call('task_complete', {'summary': 'Reported the game time.'}), _text('Friday, October 9, at 7 p.m.')])
    result, _ = _run(engine)
    assert 'Friday, October 9, at 7 p.m.' in result
    assert 'I’ll check' not in result


def test_chat_missing_answer_synthesis_has_no_tools_or_repeat_actions(engine, monkeypatch):
    monkeypatch.setenv('KYREX_SURFACE', 'Kyrex Chat')
    seen = []
    class Provider(StubProvider):
        async def chat(self, *args, **kwargs):
            seen.append(kwargs.get('tools'))
            return await super().chat(*args, **kwargs)
    engine.provider = Provider([_tool_call('task_complete', {'summary': 'Checked email.'}), _text('I could read only a preview, so I could not verify the kickoff time.')])
    result, _ = _run(engine)
    assert seen[-1] == []
    assert engine.provider.calls == 2
    assert 'could not verify' in result
    assert 'Checked email' not in result


def test_chat_missing_answer_repair_failure_is_explicit_and_bounded(engine, monkeypatch):
    monkeypatch.setenv('KYREX_SURFACE', 'Kyrex Chat')
    engine.provider = StubProvider([_tool_call('task_complete', {'summary': 'Reported it.'}), _tool_call('run_command', {'command': 'must not run'})])
    monkeypatch.setattr(engine.tools, 'run_command', lambda **kwargs: pytest.fail('repair must not execute tools'))
    result, _ = _run(engine)
    assert engine.provider.calls == 2
    assert "couldn't produce a final answer" in result
    assert engine.last_turn_outcome == 'incomplete'


def test_chat_bridge_emits_actual_answer_once(engine, monkeypatch):
    monkeypatch.setenv('KYREX_SURFACE', 'Kyrex Chat')
    answer = 'Friday, October 9, at 7:00 p.m. Source: Kelly Thompson’s Homecoming 2026 email.'
    engine.provider = StubProvider([_tool_call('task_complete', {'summary': 'Reported the date and time.', 'answer': answer})])
    responder = GateResponder()
    monkeypatch.setattr(sys, 'stdout', responder)
    asyncio.run(_bridge()._run_engine_turn(engine, 'When is the homecoming game?'))
    done = responder.find('chat_done')
    assert len(done) == 1
    assert done[0]['content'] == answer
    assert done[0]['terminal'] is True



@pytest.mark.parametrize('prompt,question', [
    ('Send it to Alex', 'Which Alex, and should I send an email or a message?'),
    ('Delete the old ones', 'Which items should I delete, and what counts as old?'),
    ('Move it to Friday', 'Which event should I move, and to what time on Friday?'),
    ('Fix the network', 'Which device or connection is affected, and what are you seeing?'),
])
def test_general_clarification_pauses_any_request_without_running_other_calls(engine, monkeypatch, prompt, question):
    monkeypatch.setattr(engine.tools, 'run_command', lambda **kw: pytest.fail('No action may accompany a question'))
    response = _tool_call('request_clarification', {'question': question})
    response['tool_calls'] += _tool_call('run_command', {'command': 'must not run'})['tool_calls']
    response['tool_calls'] += _tool_call('task_complete', {'summary': 'must not complete'})['tool_calls']
    engine.provider = StubProvider([response, _text('must not auto-continue')])
    result, _ = _run(engine, prompt)
    assert result == question
    assert engine.provider.calls == 1
    assert engine.last_turn_outcome == 'answered'
    assert engine.last_clarification['status'] == 'needs_input'
    assert engine.session.history[-1]['content'] == question
    assert 'tool_calls' not in engine.session.history[-1]
    assert '[Task Complete:' not in result


def test_clarification_after_read_keeps_task_and_resumes_from_owner_answer(engine, monkeypatch):
    read = []
    monkeypatch.setattr(engine.tools, 'list_local_files', lambda **kw: read.append(kw) or {'files': ['one', 'two']})
    question = 'Which of these files should I update?'
    seen = []
    def resume(messages):
        seen.extend(messages)
        return _tool_call('task_complete', {'summary': 'Prepared the requested next step'})
    engine.provider = StubProvider([
        _tool_call('list_local_files', {'path': '.'}),
        _tool_call('request_clarification', {'question': question}),
        resume,
    ])
    result, _ = _run(engine, 'Update the configuration for the second device')
    assert result == question and len(read) == 1
    assert engine.provider.calls == 2 and engine._auto_continue_count == 0
    result, _ = _run(engine, 'Use file two, keeping its management address')
    assert engine.provider.calls == 3 and len(read) == 1
    assert any(m['content'] == 'Update the configuration for the second device' for m in seen)
    assert any(m['content'] == question for m in seen)
    assert any(m['content'] == 'Use file two, keeping its management address' for m in seen)
    assert engine.last_clarification is None


def test_clarification_bridge_ends_one_reply_and_marks_waiting_without_completion(engine, monkeypatch):
    engine.provider = StubProvider([_tool_call('request_clarification', {'question': 'Which account should I use?'})])
    responder = GateResponder()
    monkeypatch.setattr(sys, 'stdout', responder)
    asyncio.run(_bridge()._run_engine_turn(engine, 'Use my account'))
    done = responder.find('chat_done')
    assert len(done) == 1 and done[0]['content'] == 'Which account should I use?'
    assert done[0]['awaiting_input'] is True
    assert '[Task Complete:' not in done[0]['content']
    assert any(item.get('value') == 'IDLE' for item in responder.find('phase'))


@pytest.mark.parametrize('arguments', [{'question': ''}, {'question': 42}, {'question': 'Which one?', 'choices': 'bad'}, 'broken JSON'])
def test_invalid_clarification_arguments_still_never_execute_an_effect(engine, monkeypatch, arguments):
    monkeypatch.setattr(engine.tools, 'run_command', lambda **kw: pytest.fail('Malformed questions cannot authorize work'))
    response = _tool_call('request_clarification', arguments)
    response['tool_calls'] += _tool_call('run_command', {'command': 'must not run'})['tool_calls']
    engine.provider = StubProvider([response])
    result, _ = _run(engine, 'Do the thing')
    assert result and engine.last_clarification['status'] == 'needs_input'
    assert engine.provider.calls == 1


def test_shared_clarification_policy_refreshes_older_engine_sessions(engine):
    from kyrex.conversation_policy import CLARIFICATION_POLICY
    engine.session.history = [{'role': 'system', 'content': 'Older Bot personality. Execute first.'},
                              {'role': 'user', 'content': 'Do it'}]
    system = engine._build_api_messages()[0]['content']
    assert 'Older Bot personality' in system
    assert CLARIFICATION_POLICY in system


def test_tui_review_style_applies_to_resumed_sessions_only_on_tui(engine, monkeypatch):
    from kyrex.core import TUI_REVIEW_STYLE

    engine.session.history = [
        {"role": "system", "content": "Existing session rules."},
        {"role": "user", "content": "Show the change for approval."},
    ]
    monkeypatch.setenv("KYREX_TUI", "1")
    for _ in range(2):
        system = engine._build_api_messages()[0]["content"]
        assert system.count(TUI_REVIEW_STYLE) == 1
        assert "Existing session rules." in system

    monkeypatch.delenv("KYREX_TUI")
    assert TUI_REVIEW_STYLE not in engine._build_api_messages()[0]["content"]


def test_tui_round_guidance_is_transient(engine, monkeypatch, tmp_path):
    monkeypatch.setenv("KYREX_TUI", "1")
    engine._max_recursion = 3
    engine._compaction_count = 1
    (tmp_path / "index.html").write_text("function micLoopTranscribe() {}")
    seen = []

    def finish(messages):
        seen.extend(messages)
        return _tool_call("task_complete", {"summary": "Found the function"}, call_id="done")

    engine.provider = StubProvider([_tool_call("read_local_file", {"path": "index.html"}), finish])
    _run(engine, "Locate the transcription function")
    assert "Remaining rounds including this one: 2" in seen[0]["content"]
    assert "recent workspace evidence" in seen[0]["content"]
    assert any(m["role"] == "user" and "Locate the transcription" in m["content"] for m in seen)
    assert any(m["role"] == "tool" and "micLoopTranscribe" in m["content"] for m in seen)
    assert "Remaining rounds" not in str(engine.session.history)
    assert "recent workspace evidence" not in str(engine.session.history)


@pytest.mark.parametrize("tool, prompt, answer", [
    ("web_search", "do you think there’s a wait at the restaurant right now",
     "The restaurant hasn’t posted a live wait time."),
    ("web_search", "Is there any opencode go llm I can use to make a video",
     "The model list I found does not establish video support."),
    ("query_memory", "My hobbies are working out and light reading",
     "You enjoy working out and reading."),
])
def test_chat_read_returns_direct_answer(engine, monkeypatch, tool, prompt, answer):
    monkeypatch.setenv("KYREX_SURFACE", "Kyrex Chat")
    monkeypatch.setenv("KYREX_ALLOWED_TOOLS", tool)
    monkeypatch.setattr(engine.tools, tool, lambda **kw: {"status": "ok", "content": "evidence"})
    lookup = _tool_call(tool, {"query": "topic"})
    lookup["content"] = "Let me check."
    engine.provider = StubProvider([lookup, _text(answer)])
    result, _ = _run(engine, prompt)
    assert result == answer and engine.provider.calls == 2
    assert engine.last_turn_had_tools and engine.last_turn_outcome == "answered"


@pytest.mark.parametrize("case", ["write", "failed", "progress", "denied", "task", "claim", "tui"])
def test_chat_read_never_clears_unverified_work(engine, monkeypatch, case):
    monkeypatch.setenv("KYREX_SURFACE", "TUI" if case == "tui" else "Kyrex Chat")
    monkeypatch.setenv("KYREX_ALLOWED_TOOLS", "query_memory" if case == "denied" else "web_search,run_command")
    monkeypatch.setattr(engine.tools, "web_search", lambda **kw:
                        {"error": "offline"} if case == "failed" else {"results": ["item"]})
    monkeypatch.setattr(engine.tools, "run_command", lambda **kw: {"status": "ok"})
    steps = [_tool_call("web_search", {"query": "topic"})]
    if case == "write":
        steps.insert(0, _tool_call("run_command", {"command": "fake"}, call_id="write"))
    text = {"progress": "Let me check.", "claim": "I sent the message."}.get(case, "Here is the result.")
    engine.provider = StubProvider(steps + [_text(text)])
    engine._max_auto_continues = 1
    _run(engine, "Do you think you can book my class?" if case == "task" else "What did you find?")
    assert engine.last_turn_outcome == "incomplete"


def test_chat_missing_answer_is_not_an_unverified_action(engine, monkeypatch):
    monkeypatch.setenv("KYREX_SURFACE", "Kyrex Chat")
    engine.provider = StubProvider([_tool_call("task_complete", {"summary": "Reported."}), _text("")])
    _run(engine, "Which models support video?")
    assert engine.provider.calls == 2
    assert engine.last_turn_outcome == "answer_missing"
