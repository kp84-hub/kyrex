import pytest

import chat_continuity as recall
import chat_privacy as privacy


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("KYREX_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(privacy, "data_dir", lambda: tmp_path)


def enable(user="alice"):
    privacy.save_settings(user, {"share_saved_memory": True, "chat_continuity": True})


def pair(question, answer="ok", cid="a", **extra):
    return [dict(role=role, content=text, source_conversation_id=cid,
                 created_at="2026-01-01T12:00:00Z", **extra)
            for role, text in [("user", question), ("assistant", answer)]]


def read(messages, user="alice", bot="coordinator", exists=True):
    return recall.context(user, bot, 'Which telescope? " OR *', messages,
                          lambda *_: {"status": "running", "text": "hidden payload"},
                          lambda *_: exists)


def test_opt_in_and_revocation(tmp_path):
    history = pair("telescope")
    assert not read(history)
    assert not list(tmp_path.rglob("*.sqlite"))
    enable()
    assert "telescope" in read(history)
    assert not read(history, user="bob")
    privacy.save_settings("alice", {"share_saved_memory": False})
    assert not list(tmp_path.rglob("*.md"))
    assert not list(tmp_path.rglob("*.sqlite"))
    privacy.save_settings("alice", {"share_saved_memory": True})
    assert not read(history)
    with pytest.raises(ValueError):
        privacy.save_settings("alice", {"share_saved_memory": True, "chat_continuity": 1})


def test_older_topic_and_fresh_handoff(tmp_path):
    enable()
    history = pair("telescope", "choose the brass one")
    for i in range(24):
        history += pair(f"turn {i}", "other words " * 35, cid="b")
    result = read(history)
    assert "turn 23" in result and "brass" in result
    assert "hidden payload" not in result and "running" in result
    assert len(result) <= recall.BUDGET
    assert read(history) == result
    assert "brass" not in read(history[2:], bot="different")
    assert len(list(tmp_path.rglob("CONTEXT.md"))) == 2
    assert "brass" not in read(history[2:])
    assert not read(history, exists=False)
    assert not any("brass" in p.read_text() for p in tmp_path.rglob("*.md"))


@pytest.mark.parametrize("history", [
    pair("remember that", "private"), pair("approval", "private", approval=True),
    pair("approve", "private"), pair("private", model_content="safe"),
    pair("private", "login code 123456"), pair("private", image_ids=["x"]),
    pair("private")[:1] + pair("other", cid="b")[1:]])
def test_sensitive_or_incomplete(tmp_path, history):
    enable()
    assert "private" not in read(history)
    assert not any("private" in p.read_text() for p in tmp_path.rglob("*.md"))


def test_no_fts(monkeypatch):
    enable()
    def missing(*args, **kwargs):
        raise recall.sqlite3.OperationalError()
    monkeypatch.setattr(recall.sqlite3, "connect", missing)
    assert "recent" in read(pair("recent"))


def test_latest_request_does_not_require_an_answer_or_pair_across_threads(tmp_path):
    enable()
    history = pair("older discussion") + pair("which telescope should I buy?")[:1]

    result = read(history)
    assert 'previous user request' in result and 'which telescope' in result

    assert not any("which telescope" in p.read_text() for p in tmp_path.rglob("*.md"))


def test_handoff_omits_long_reply_and_current_retry():
    enable()
    history = pair("choose a telescope", "excluded detail " * 600)
    history.append({**pair("what did I ask?")[0], "id": "current"})
    result = recall.context("alice", "chief", "what did I ask?", history,
                            lambda *_: None, lambda *_: True, current_id="current")
    assert "choose a telescope" in result
    assert "excluded detail" not in result and "what did I ask" not in result


def test_withheld_latest_does_not_relabel_older_request():
    enable()
    result = read(pair("first") + pair("my password is private"))
    assert "Latest request unavailable" in result
    assert "private" not in result


def test_new_chat_handoff_uses_request_order_after_late_reply():
    enable()
    slow = pair("old task", "late result", cid="slow")
    latest = pair("keep the typewriter effect", "Next is faster retrieval", cid="recent")
    new = dict(pair("Where were we?", cid="new")[0], id="current")
    history = [slow[0], *latest, slow[1], new]
    result = recall.context("alice", "chief", "Where were we?", history,
                            lambda *_: None, lambda *_: True, current_id="current")
    assert "previous user request" in result and "Where were we?" not in result
    assert result.index("Next is faster retrieval") < result.index("late result")
    assert "Latest request thread: " + recall._digest("recent")[:24] in result


def test_archived_topic_in_fresh_chat(tmp_path):
    enable()
    older = pair("Which telescope mount?", "Use the brass tripod", cid="original")
    recent = pair("other topic", "unrelated", cid="recent") * 400
    result = read(older + recent)
    assert "brass tripod" in result and len(result) <= recall.BUDGET
    assert "brass tripod" not in read(older + recent, user="bob")
    assert not any("brass tripod" in p.read_text() for p in tmp_path.rglob("*.md"))
    deleted = recall.context("alice", "chief", "telescope", older + recent,
                             lambda *_: None, lambda _, cid: cid != "original")
    assert "brass tripod" not in deleted
    assert "brass tripod" not in read(recent)


def test_older_topics_reject_sensitive_and_malformed_pairs():
    enable()
    history = (pair("telescope", "private", approval=True)
               + pair("telescope", "private password")
               + [dict(m, created_at="invalid") for m in pair("telescope", "private")]
               + pair("ordinary", cid="other") * 400)
    assert "private" not in read(history)



def handoff(history, query="Let's continue where we left off", exists=lambda *_: True):
    return recall.context("alice", "chief", query, history, lambda *_: None, exists)


def test_long_term_resume_and_revision(tmp_path):
    enable()
    original = pair("We decided on pine for Atlas", "Pine selected")
    revision = pair("Actually use oak instead", "Next step is fitting the hinges")
    history = original + revision + pair("other discussion", cid="b") * 2450
    result = handoff(history)
    assert "oak" in result and "hinges" in result and "pine" not in result
    assert len(result) <= recall.BUDGET
    assert "oak" in handoff(history, "What did we choose for Atlas?")
    assert "oak" not in handoff(history, exists=lambda _, cid: cid != "a")
    assert "oak" not in handoff(history[4:])
    assert not any("oak" in p.read_text() for p in tmp_path.rglob("*.md"))
    privacy.save_settings("alice", {"share_saved_memory": False})
    assert not handoff(history)


def test_completed_work_replaces_stale_next_step():
    enable()
    history = pair("Atlas", "Next step is fitting the hinges")
    history += pair("Atlas hinges finished", "All done")
    history += pair("other discussion", cid="b") * 2450
    result = handoff(history, "Resume Atlas")
    assert "All done" in result and "Next step" not in result


def test_long_term_scope_and_filters():
    enable()
    history = pair("We decided to use Atlas", "Next step is polish")
    history += pair("Actually use private instead", "approval", cid="a")
    history += pair("We decided on cobalt for Orion", "Next step is casting", cid="c")
    history += pair("other discussion", cid="b") * 2450
    result = handoff(history, "Resume Atlas")
    assert "polish" in result
    assert "private" not in result and "cobalt" not in result


def test_unmatched_named_resume_does_not_invent_a_project():
    enable()
    history = pair("We decided on cobalt for Orion", "Next step is casting")
    history += pair("other discussion", cid="b") * 2450
    assert "cobalt" not in handoff(history, "Resume Atlas")
