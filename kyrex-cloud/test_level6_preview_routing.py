"""Natural workout previews stay on the fixed read-only preview workflow."""
import asyncio
from datetime import date, datetime
from types import SimpleNamespace

import pytest
import serve
import delegation

PROMPT = (
    "Prepare the #L6Workout message for this week and preview it for the "
    "Level 6 group chat. Don’t send yet."
)


@pytest.mark.parametrize("prompt", [
    PROMPT,
    "#L6Workout preview",
    "#L6 Workout preview",
    "##L6Workout preview",
    "#L6Workout preview please",
    "Can you preview this week's Level 6 workout message?",
    "Draft the Level 6 workout message for the group chat",
    "Show me a preview of the #L6Workout message",
    "Prepare the #L6Workout message. Do not send yet.",
])
def test_preview_wording(prompt):
    assert serve.natural_level6_preview_command(prompt) == "#L6Workout preview"


@pytest.mark.parametrize("prompt", [
    "#L6Workout", "#L6Workout test", "#L6Workout calendar",
    "#L6 Workout", "#L6 Workout test", "#L6 Workout calendar",
    "##L6Workout", "##L6Workout test", "##L6Workout calendar",
    "Show my Level 6 workout schedule", "Preview an email from Kelly",
    "Read my email about #L6Workout preview",
    "Why did the #L6Workout preview return an email?",
    "Preview next week’s Level 6 workout message",
    "Preview #L6Workout for 2026-10-19",
    "Delete the Level 6 workout draft",
    "Do not preview #L6Workout", "Send #L6Workout without a preview",
    "Prepare and send the #L6Workout message",
])
def test_other_requests_keep_their_own_routes(prompt):
    assert serve.natural_level6_preview_command(prompt) is None


def bot(bot_id, policy, owner="alice", status="running"):
    return {"id": bot_id, "owner": owner, "status": status, "policy": policy}


def test_delegation_normalizes_preview_and_requires_calendar_grant(monkeypatch):
    monkeypatch.setenv("KYREX_LEVEL6_SEND_ENABLED", "0")
    calendar = bot("calendar", serve.CALENDAR_PRESET)
    assert delegation._delegated_level6_message(calendar, PROMPT) == serve.LEVEL6_MESSAGE_PREVIEW_REQUEST
    with pytest.raises(delegation.DelegationError):
        delegation._delegated_level6_message(bot("email", {}), PROMPT)


def test_email_fallback_cannot_claim_workout_preview():
    import jev_stream_router as router
    chat = SimpleNamespace(serve=serve)
    hint = {"selected_bot_id": "email-bot", "selected_bot_name": "Email Bot"}
    assert router._gmail_command_for_routed_turn(
        chat, 'gmail: search "Level 6 workouts"', PROMPT, hint=hint) is None
    assert router._gmail_command_for_routed_turn(
        chat, PROMPT, "", hint=hint) is None


def test_chat_preview_bypasses_model_and_old_email_context(monkeypatch):
    import chat_service as chat
    chief = bot("overwatcher", serve.COORDINATOR_PRESET)
    calendar = bot("calendar", serve.CALENDAR_PRESET)
    # An email-looking Calendar name must not change capability-based routing.
    calendar["name"] = "Calendar and email helper"
    conv = {"conversation_id": "test", "bot_id": "overwatcher", "messages": [
        {"role": "assistant", "content": "Kelly Thompson's email says October 9."},
    ], "gmail_results": ["old-email-id"]}
    monkeypatch.setattr(chat, "get_conversation", lambda *a: conv)
    monkeypatch.setattr(chat, "_write", lambda *a: None)
    monkeypatch.setattr(chat, "resolve_bot_for_user", lambda *a: chief)
    monkeypatch.setattr(chat.bots, "load_bots", lambda: {"chief": chief, "calendar": calendar})
    monkeypatch.setattr(chat, "_resolve_provider", lambda *a, **k: pytest.fail("Preview reached model"))
    monkeypatch.setattr(chat.bot_provider, "resolve_bot_provider", lambda *a: pytest.fail("Preview reached model"))
    captured = []

    async def stream(user, saved, target, command, cid, cancel, **kwargs):
        captured.append((user, target["id"], command, kwargs["mode"]))
        yield {"type": "status", "status": "complete", "content": "Preview only — nothing sent."}

    monkeypatch.setattr(chat, "_stream_writable_bot_task", stream)

    async def run():
        return [frame async for frame in chat.stream_chat("alice", "test", PROMPT)]

    frames = asyncio.run(run())
    assert captured == [("alice", "calendar", "#L6Workout preview", "level6_message")]
    assert frames[-1]["content"] == "Preview only — nothing sent."
    assert conv["messages"][-1]["content"] == PROMPT


def test_target_selection_rejects_foreign_stopped_missing_and_ambiguous(monkeypatch):
    import chat_service as chat
    chief = bot("chief", serve.COORDINATOR_PRESET)
    calendar = bot("calendar", serve.CALENDAR_PRESET)
    for registry in (
        {},
        {"foreign": bot("foreign", serve.CALENDAR_PRESET, owner="bob")},
        {"stopped": bot("stopped", serve.CALENDAR_PRESET, status="stopped")},
        {"one": calendar, "two": bot("two", serve.CALENDAR_PRESET)},
    ):
        monkeypatch.setattr(chat.bots, "load_bots", lambda: registry)
        with pytest.raises(chat.ChatUnavailable):
            chat._level6_preview_target("alice", chief)
    assert chat._level6_preview_target("alice", calendar) is calendar
    with pytest.raises(chat.ChatUnavailable):
        chat._level6_preview_target("bob", calendar)
    with pytest.raises(chat.ChatUnavailable):
        chat._level6_preview_target("alice", bot("ordinary", {}))


@pytest.mark.parametrize("scenario", [
    "visual_match", "matched", "title_conflict", "duplicate", "strict_send", "holiday", "holiday_conflict",
    "incomplete_ocr_two", "incomplete_ocr", "incomplete_ocr_strict_send", "other_ocr_error",
    "incomplete_ocr_with_duplicate", "incomplete_ocr_with_titles",
    "incomplete_ocr_wrong_week", "incomplete_ocr_bad_date", "incomplete_ocr_one_title",
    "incomplete_ocr_all_titles", "bad_week", "bad_week_strict_send", "bad_week_foreign",
])
def test_workout_preview_from_queue_to_chat(monkeypatch, tmp_path, scenario):
    import bots
    import browser_hosts
    import chat_service as chat
    import level6_weekly as weekly
    import glofox_api
    from task_store import CloudTaskStore, TaskWorker
    calendar = bot("calendar", serve.CALENDAR_PRESET)
    browser = bot(weekly.BROWSER_BOT_ID, serve.BROWSER_PRESET)
    registry = {calendar["id"]: calendar, browser["id"]: browser}
    monkeypatch.setattr(bots, "get_bot", registry.get)
    monkeypatch.setattr(browser_hosts, "binding_for", lambda *a: "same-host")
    monkeypatch.setattr(serve, "build_context", lambda bot_id, *a, **k: serve.ExecutionContext(
        session_id=bot_id, bot_id=bot_id, bot_owner="alice", policy=registry[bot_id]["policy"]))
    holiday = scenario in ("holiday", "holiday_conflict")
    saturday = ("LUNG CANCER WHITE OUT WORKOUT" if holiday or scenario == "matched"
                else "WHITE OUT FOR LUNG CANCER")
    thursday = "NO CLASSES - STUDIO CLOSED" if holiday else "Bench Press"
    ocr = "\n".join([
        "Level 6 Training",
        "THE WEEKLY SIX",
        "WEEK OF 11.16.26",
        "MONDAY 11.16 Back Squat",
        "TUESDAY 11.17 Front Squat",
        "WEDNESDAY 11.18 Deadlift",
        f"THURSDAY 11.19 {thursday}",
        "FRIDAY 11.20 Clean & Jerk",
        f"SATURDAY 11.21 {saturday}",
    ])
    host_result = {
        "status": "no_changes",
        "level6_weekly": {"ocr_text": ocr},
    }
    if scenario.startswith("incomplete_ocr") or scenario == "other_ocr_error":
        host_result = {"status": "error", "level6_weekly": {
            "error_code": "ocr_timeout" if scenario == "other_ocr_error" else "workout_rows_5",
            "marker": weekly.POST_MARKER,
            "page_url": weekly.FACEBOOK_PAGE_URL,
        }}
    if scenario == "incomplete_ocr_two":
        host_result["level6_weekly"].update(
            error_code="workout_rows_2", partial_week="2026-11-16",
            partial_workouts={"2026-11-16": "Back Squat", "2026-11-20": "Clean & Jerk"})
    if scenario in ("incomplete_ocr_with_titles", "incomplete_ocr_wrong_week",
                    "incomplete_ocr_bad_date", "incomplete_ocr_strict_send",
                    "incomplete_ocr_one_title", "incomplete_ocr_all_titles"):
        host_result["level6_weekly"].update(
            partial_week="2026-11-23" if scenario == "incomplete_ocr_wrong_week" else "2026-11-16",
            partial_workouts={
                "2026-11-16": "Back Squat",
                "2026-11-17": "Front Squat",
                "2026-11-19": "Studio closed",
                "2026-11-20": "Clean & Jerk",
                "2026-11-22" if scenario == "incomplete_ocr_bad_date" else "2026-11-21": "Metcon",
            },
        )
        if scenario == "incomplete_ocr_one_title":
            host_result["level6_weekly"]["partial_workouts"] = {
                "2026-11-19": "Upper Body Dropsets",
            }
        elif scenario == "incomplete_ocr_all_titles":
            host_result["level6_weekly"]["partial_workouts"]["2026-11-18"] = "Deadlift"
    if scenario == "visual_match":
        host_result = {"status": "error", "level6_weekly": {
            "error_code": "visual_preview", "marker": weekly.POST_MARKER,
            "page_url": weekly.FACEBOOK_PAGE_URL, "partial_week": "2026-11-16",
            "partial_workouts": {f"2026-11-{i}": name for i, name in enumerate([
                "Back Squat", "Front Squat", "Deadlift · 8:30 AM - class only", "Studio closed",
                "Clean & Jerk", "Lung Cancer White Out Workout · 5 PM - meal packing event"], 16)}}}
    if scenario.startswith("bad_week"):
        host_result = {"status": "error", "level6_weekly": {
            "error_code": "week_label_not_monday", "marker": weekly.POST_MARKER,
            "page_url": "https://example.org" if scenario == "bad_week_foreign" else weekly.FACEBOOK_PAGE_URL,
            "partial_week": "2026-11-16", "partial_workouts": {"2026-11-16": "Wrong workout"},
        }}
    monkeypatch.setattr(serve, "_level6_browser_dispatch", lambda *a, **k: (host_result, None))
    monkeypatch.setattr(weekly, "_reference_day", lambda now=None: date(2026, 11, 15))
    assert_week = weekly.assert_plausible_week
    monkeypatch.setattr(weekly, "assert_plausible_week",
                        lambda plan, today: assert_week(plan, today=date(2026, 11, 15)))
    events = [{
        "_id": f"event-{day}",
        "name": (glofox_api.SCHEDULED_CLASS_NAME if day < 21
                 else "Lung Cancer White Out Workout!"),
        "time_start": int(datetime(2026, 11, day, 8, 30, tzinfo=glofox_api.BRANCH_TZ).timestamp()),
        "trainers": ["coach"],
        "trainers_obj": [{"_id": "coach", "name": "Coach One"}],
    } for day in range(16, 22)]
    if scenario in ("holiday", "incomplete_ocr", "visual_match"):
        events = [event for event in events if event["_id"] != "event-19"]
    if scenario == "title_conflict":
        events[-1]["trainers"] = []
        events[-1]["trainers_obj"] = []
    elif scenario in ("duplicate", "incomplete_ocr_with_duplicate"):
        events.append(dict(events[-1], _id="duplicate", name=glofox_api.SCHEDULED_CLASS_NAME))
    reads = []
    def read_login():
        reads.append("login")
        return "test"
    monkeypatch.setattr(glofox_api, "_post_guest_login", read_login)
    monkeypatch.setattr(glofox_api, "get_branch", lambda token: None)
    monkeypatch.setattr(glofox_api, "_query_week_events", lambda *a: events)
    monkeypatch.setattr(glofox_api, "get_trainers", lambda token: {"coach": "Coach One"})
    monkeypatch.setattr(serve, "browser_host_dispatch", lambda *a, **k: pytest.fail("Preview dispatched a send"))
    monkeypatch.setenv("KYREX_LEVEL6_SEND_ENABLED", "1")
    store = CloudTaskStore(tmp_path / "tasks.db")
    monkeypatch.setattr(chat, "_task_store", lambda: store)
    monkeypatch.setattr(chat, "_chat_root", lambda: tmp_path)
    monkeypatch.setattr(chat, "resolve_bot_for_user", lambda owner, bot_id: registry[bot_id])
    cid = chat.create_conversation("alice", bot_id="calendar")["conversation_id"]
    command = (serve.LEVEL6_MESSAGE_TASK_TEXT if scenario in ("strict_send", "incomplete_ocr_strict_send", "bad_week_strict_send")
               else serve.LEVEL6_MESSAGE_PREVIEW_TASK_TEXT)
    task_id = chat.dev_bot.submit_level6_message_task("alice", calendar, command, store, cid)
    worker = TaskWorker(store, executor=serve.run_task)
    worker.execute_task(store.claim_next("level6-test"))
    task = store.get(task_id)
    result = task["result"]
    message = chat.get_conversation("alice", cid)["messages"][-1]
    reply = message["content"]
    assert store.pending_approvals_for_task(task_id) == []
    if (result or {}).get("preview_state") == "source_incomplete":
        copyable_preview = "\n".join(result["lines"])
        label = "Visual" if scenario == "holiday_conflict" else "Incomplete"
        assert reply.endswith(f"```text\nLevel 6 — {label} workout preview\n\n{copyable_preview}\n```")
    if scenario.startswith("bad_week"):
        assert "message_draft" not in message and "Wrong workout" not in reply
        if scenario != "bad_week":
            assert task["status"] == "failed" and not reads
            return
        assert task["status"] == "done" and reads == ["login"]
        assert result["preview_state"] == "source_incomplete" and result["message_text"] == ""
        assert "no Facebook workouts are shown" in reply
        assert "Monday 2026-11-16 — 8:30 AM · Workout name unavailable · Trainer Coach One" in reply
        return
    if scenario in ("incomplete_ocr_one_title", "incomplete_ocr_all_titles"):
        count = 1 if scenario == "incomplete_ocr_one_title" else 6
        assert task["status"] == "done"
        assert result["preview_state"] == "source_incomplete"
        assert result["message_text"] == ""
        assert "message_draft" not in message
        assert f"matched {count} of 6 workout titles" in reply
        if count == 1:
            assert "Upper Body Dropsets (Weekly Six)" in reply
        return
    if scenario in ("incomplete_ocr_with_titles", "incomplete_ocr_wrong_week", "incomplete_ocr_bad_date"):
        assert reads == ["login"]
        assert task["status"] == "done"
        assert result["preview_state"] == "source_incomplete"
        assert result["message_text"] == ""
        assert "message_draft" not in message
        assert "Wednesday 2026-11-18 — 8:30 AM · Workout name unavailable" in reply
        if scenario == "incomplete_ocr_with_titles":
            assert "matched 5 of 6 workout titles" in reply
            assert "Monday 2026-11-16 — 8:30 AM · Back Squat (Weekly Six) · Trainer Coach One" in reply
            assert "Thursday 2026-11-19 — Studio closed · Conflict: Glofox lists an 8:30 AM class" in reply
            assert "Metcon (Weekly Six) · Lung Cancer White Out Workout! (Glofox)" in reply
        else:
            if scenario == "incomplete_ocr_wrong_week":
                assert "poster is for the week of 2026-11-23" in reply
            assert "(Weekly Six)" not in reply
            assert "Monday 2026-11-16 — 8:30 AM · Workout name unavailable" in reply
        return
    if scenario == "incomplete_ocr_two":
        assert task["status"] == "done" and reads == ["login"]
        assert result["preview_state"] == "source_incomplete"
        assert result["message_text"] == "" and "message_draft" not in message
        assert "matched 2 of 6 workout titles" in reply
        assert "Back Squat (Weekly Six)" in reply and "Clean & Jerk (Weekly Six)" in reply
        assert "Wednesday 2026-11-18 — 8:30 AM · Workout name unavailable" in reply
        return
    if scenario == "incomplete_ocr":
        import workout_message_followup
        assert reads == ["login"]
        assert task["status"] == "done"
        assert result["preview_state"] == "source_incomplete"
        assert result["message_text"] == ""
        assert "matched 0 of 6 workout titles" in reply
        assert "Browser Host returned no dated rows" in reply
        assert "Monday 2026-11-16 — 8:30 AM · Workout name unavailable · Trainer Coach One" in reply
        assert "Thursday 2026-11-19 — No 8:30 AM class listed in Glofox" in reply
        assert "Saturday 2026-11-21 — 8:30 AM · Lung Cancer White Out Workout!" in reply
        assert "message_draft" not in message
        assert workout_message_followup.has_workout_context("Send it", [message])
        assert workout_message_followup.latest_draft([message]) is None
        return
    if scenario in ("incomplete_ocr_strict_send", "other_ocr_error", "incomplete_ocr_with_duplicate"):
        assert task["status"] == "failed"
        assert reads == (["login"] if scenario == "incomplete_ocr_with_duplicate" else [])
        assert "message_draft" not in message
        if scenario == "incomplete_ocr_with_duplicate":
            assert "Glofox schedule could not be verified" in reply
        return
    if scenario == "strict_send":
        assert task["status"] == "failed"
        assert "unexpected 8:30 class name" in reply
        return
    if scenario == "duplicate":
        assert task["status"] == "failed"
        assert "duplicate 8:30" in reply
        assert "message_draft" not in message
        return
    if scenario == "holiday_conflict":
        import workout_message_followup
        assert task["status"] == "done"
        assert result["preview_state"] == "source_incomplete" and not result["message_text"]
        assert "Thursday 2026-11-19 — NO CLASSES - STUDIO CLOSED · Conflict: Glofox lists an 8:30 AM class" in reply
        assert workout_message_followup.has_workout_context("Send it", [message])
        assert workout_message_followup.latest_draft([message]) is None
        assert "message_draft" not in message
        return
    assert task["status"] == "done", task["error"]
    assert result["mode"] == "level6_preview"
    assert result["count"] == 6
    if scenario == "visual_match":
        draft = message["message_draft"]["text"]
        assert draft == result["message_text"] and draft in reply
        assert draft.count("8:30 AM") == 5 and draft.count("Trainer: Coach One") == 5
        assert "8:30 AM only" in draft and "5 PM - meal packing event" in draft
        assert "(Weekly Six)" not in draft and "Nothing sent" in reply
        return
    assert "Monday 2026-11-16 — Back Squat" in reply
    if scenario == "holiday":
        draft = message["message_draft"]["text"]
        assert draft == result["message_text"]
        assert "Thursday 2026-11-19 — No classes - studio closed\nFriday" in draft
        assert draft.count("Trainer: Coach One") == 5
    elif scenario == "matched":
        assert "Saturday 2026-11-21 — LUNG CANCER WHITE OUT WORKOUT\nTrainer: Coach One" in reply
        assert "Preview only — nothing sent." in reply
        assert message["message_draft"]["text"] == result["message_text"]
    else:
        saturday_line = "Saturday 2026-11-21 — Lung Cancer White Out Workout!\nTrainer: Could not verify in Glofox"
        assert saturday_line in reply
        assert "Weekly Six: WHITE OUT FOR LUNG CANCER · Glofox: Lung Cancer White Out Workout!" in reply
        draft = message["message_draft"]["text"]
        assert draft == result["message_text"]
        assert saturday_line in draft
        assert "WHITE OUT FOR LUNG CANCER" not in draft
