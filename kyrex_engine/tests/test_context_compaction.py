import json
from types import SimpleNamespace
from kyrex.core import PlaneExecute


def test_compaction_applies_when_message_count_stays_the_same():
    engine = object.__new__(PlaneExecute)
    call = {"id": "call-1", "type": "function", "function": {"name": "delegate_task", "arguments": "{}"}}
    older = [{"role": "system", "content": "Policy"},
             {"role": "user", "content": "Find game time"},
             {"role": "assistant", "content": "x" * 12000, "tool_calls": [call], "reasoning_content": "Required reasoning"},
             {"role": "tool", "tool_call_id": "call-1", "content": "y" * 20000}]
    tail = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"Recent {i}"} for i in range(15)]
    original = older + tail
    engine.session = SimpleNamespace(history=original)
    engine.context_limit = 1000
    engine._compaction_count = 0
    engine._check_context_compaction()
    assert len(engine.session.history) == len(original)
    assert len(json.dumps(engine.session.history)) < len(json.dumps(original))
    assert engine.session.history[-15:] == tail
    assert engine.session.history[0:2] == older[0:2]
    assert engine.session.history[2]["tool_calls"] == [call]
    assert engine.session.history[2]["reasoning_content"] == "Required reasoning"
    assert engine.session.history[3]["tool_call_id"] == "call-1"
    assert engine._compaction_count == 1
    engine._check_context_compaction()
    assert engine._compaction_count == 1, "unchanged compaction should not be counted repeatedly"


def test_compaction_keeps_empty_tool_rounds_in_structured_history_without_markers():
    engine = object.__new__(PlaneExecute)
    call = {"id": "call-1", "type": "function", "function": {"name": "delegation_status", "arguments": "{}"}}
    result = {"role": "tool", "tool_call_id": "call-1", "content": "pending"}
    legacy = {"role": "assistant", "content": "[called tools: delegation_status]",
              "tool_calls": [call], "reasoning_content": "Required reasoning"}
    engine.session = SimpleNamespace(history=[
        legacy, result, *[{"role": "user", "content": "More context " * 20} for _ in range(15)],
    ])
    engine._deduplicate_file_trees = lambda: None
    engine.context_limit = 100
    engine._compaction_count = 0

    messages = engine._build_api_messages()
    assert messages[0] == {**legacy, "content": ""}
    assert messages[1] == result

    engine._check_context_compaction()
    assert engine.session.history[0] == {**legacy, "content": ""}
    assert engine.session.history[1] == result


def test_still_over_budget_does_not_recompact_unchanged_evidence():
    engine = object.__new__(PlaneExecute)
    engine.context_limit = 100
    engine._compaction_count = 0
    engine.session = SimpleNamespace(history=[
        {"role": "tool", "content": "index.html " + "x" * 5000 + " next_offset=5000"},
        *[{"role": "user", "content": "Recent " * 100} for _ in range(15)],
    ])
    engine._check_context_compaction()
    result = engine.session.history[0]["content"]
    assert len(result) <= 2000 and "middle omitted" in result
    assert result.startswith("index.html") and result.endswith("next_offset=5000")
    engine._check_context_compaction()
    assert engine._compaction_count == 1
    assert engine.session.history[0]["content"] == result
