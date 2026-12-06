"""Host-defined expectations for fixed read jobs and workout previews.

These contracts describe data flow, not permission. Existing owner, Bot policy,
connector scope, and approval checks remain authoritative. Unknown executors
keep their existing lifecycle; no model-supplied contract can grant an action.
"""
import hashlib
import json


class JobContractError(ValueError):
    """A request, route, or result disagrees with the host's job definition."""


def _contract(prefix, text, source, operation, kind, actions, mode):
    return {
        "version": 1,
        "executor": prefix,
        "request_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "source": source,
        "operation": operation,
        "result_kind": kind,
        "allowed_actions": list(actions),
        "mode": mode,
    }


def contract_for_task(executor_prefix, task_text):
    """Derive a contract from a validated host command, never from model fields."""
    prefix = str(executor_prefix or "repo")
    text = str(task_text or "").strip()
    if prefix == 'crypto_paper':
        raise JobContractError('Crypto paper trading has been retired.')
    if prefix == 'calendar_briefing':
        from calendar_briefing import revision_from
        try:
            revision_from(text)
        except ValueError:
            raise JobContractError('Calendar briefing requires saved owner settings.') from None
        return _contract(prefix, text, 'google_calendar', 'read', 'calendar_briefing',
                         ('calendar.read',), 'calendar_briefing')
    if prefix == 'calendar_watch':
        try:
            value = json.loads(text)
            import re
            if set(value) != {'revision'} or not re.fullmatch(r'[a-f0-9]{32}', value['revision']):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise JobContractError('Event scanning requires a saved owner configuration.') from None
        return _contract(prefix, text, 'selected_messages', 'read', 'calendar_suggestions',
                         ('mail.read','messages.read','calendar.read'), 'calendar_watch')
    if prefix == 'vision':
        from vision import task_payload
        try:
            task_payload(text)
        except ValueError as exc:
            raise JobContractError(str(exc)) from None
        return _contract(prefix, text, 'chat_images', 'read', 'image_analysis',
                         ('images.read',), 'vision')
    if prefix == 'member_bookings':
        import member_bookings
        payload = member_bookings.validate_task(json.loads(text))
        calendar = payload['operation'] == 'calendar'
        # Fixed read contracts deliberately reject action approvals in the
        # worker. Imports retain the ordinary durable write/approval path,
        # exactly as the existing email -> Calendar flow does.
        if calendar: return None
        return _contract(prefix, text, 'glofox_member', 'read', 'booked_classes',
                         ('member_bookings.read',), 'member_bookings')
    if prefix == "fitness":
        from fitness_delegation import is_read_request
        if not is_read_request(text):
            raise JobContractError("Fitness delegation requires an owner fitness read request.")
        return _contract(prefix, text, "fitness", "read", "fitness_review",
                         ("fitness.read", "fitness_profile.read", "chart.render"), "fitness")
    if prefix not in {"level6", "calendar", "gmail"}:
        return None
    import serve  # lazy: importing the task store stays lightweight

    if prefix == "level6":
        definitions = {
            serve.LEVEL6_MESSAGE_PREVIEW_REQUEST: (
                "facebook+glofox", "preview", "workout_preview",
                ("facebook.read", "glofox.read", "preview.render"), "level6_preview"),
            serve.LEVEL6_WEEKLY_REQUEST: (
                "facebook+glofox", "read", "workout_week",
                ("facebook.read", "glofox.read"), "level6_weekly"),
            serve.LEVEL6_CALENDAR_REQUEST: (
                "calendar+glofox", "read", "workout_week",
                ("calendar.read", "glofox.read"), "level6_calendar"),
        }
        definition = definitions.get(text)
        # Delivery and calendar writes retain their existing confirmation gates.
        return _contract(prefix, text, *definition) if definition else None
    if prefix == "calendar":
        if not serve.calendar_task_supported(text):
            raise JobContractError("Calendar job requires a supported read command.")
        return _contract(prefix, text, "calendar", "read", "calendar_agenda",
                         ("calendar.read",), "calendar")
    if serve.canonical_gmail_task(text) != text:
        raise JobContractError("Email job requires a canonical read command.")
    if text.startswith(serve.GMAIL_TASK_READ + " id "):
        mode = "read"
    elif text.startswith(serve.GMAIL_TASK_READ + " "):
        mode = "read_query"
    elif text.startswith(serve.GMAIL_TASK_MESSAGE + " "):
        mode = "message"
    elif text == serve.GMAIL_TASK_LATEST or text.startswith(serve.GMAIL_TASK_LATEST + " "):
        mode = "latest"
    else:
        mode = "search"  # search and continuation share the same result schema
    return _contract(prefix, text, "gmail", "read", "email_" + mode,
                     ("gmail.read",), mode)


def validate_request_route(request_text, executor_prefix, task_text):
    """Compare recognizable user intent with the route BEFORE queuing work.

    Reuse Kyrex's deterministic parsers. A natural email question may be
    refined from search to a full read; an explicit read may not be downgraded.
    A preview always stays a preview and cannot become delivery or a write.
    """
    if executor_prefix in {'member_bookings', 'vision'}:
        # This typed request is constructed by the native booking-read router,
        # including same-conversation evidence for pronouns. Generic Calendar
        # window detection must not substitute an agenda for member bookings.
        contract_for_task(executor_prefix, task_text)
        return
    import serve
    raw = str(request_text or "").strip()
    import rift_sandbox
    docker_smoke = rift_sandbox.docker_delegation_requested(raw)
    if docker_smoke or executor_prefix == rift_sandbox.EXECUTOR:
        if not docker_smoke or executor_prefix != rift_sandbox.EXECUTOR or task_text != rift_sandbox.DOCKER_TASK_TEXT:
            raise JobContractError('Request the Docker smoke test through its sandbox command.')
        return
    from developer_requests import action as developer_action
    if developer_action(raw) in {'work', 'prepare'}:
        if executor_prefix not in {'developer', 'repo'}:
            raise JobContractError('Repository work needs the Developer Bot workflow.')
        return
    import level6_calendar_batch as workout_batch
    pasted = workout_batch.pasted_task(raw)
    if pasted:
        if executor_prefix != 'level6' or task_text != pasted:
            raise JobContractError('The pasted workout calendar payload must match the owner request.')
        return
    import cal_writer
    if cal_writer.create_shaped(raw):
        try:
            expected_create = cal_writer.parse_create_request(raw)
        except cal_writer.CalendarWriterError:
            pass  # Missing facts still use the existing clarification path.
        else:
            if str(executor_prefix) != 'cal_write':
                raise JobContractError("A calendar creation request must use the Calendar writer, not a read or unrelated job.")
            try:
                actual_create = cal_writer.intent_from_task(task_text)
            except cal_writer.CalendarWriterError:
                raise JobContractError("The selected Calendar create payload is invalid.") from None
            if actual_create != expected_create:
                raise JobContractError("The selected Calendar create payload does not match the owner's request.")
            return
    from fitness_delegation import is_read_request
    if is_read_request(raw):
        if str(executor_prefix) != "fitness":
            raise JobContractError("Wearable analysis cannot run through a repository or unrelated executor.")
        contract_for_task("fitness", task_text)
        return
    preview = serve.natural_level6_preview_command(raw)
    if preview:
        expected = contract_for_task("level6", serve.LEVEL6_MESSAGE_PREVIEW_REQUEST)
    else:
        gmail = serve.canonical_gmail_task(raw)
        natural_gmail = None if gmail else serve.natural_gmail_command(raw)
        if gmail or natural_gmail:
            expected = contract_for_task("gmail", gmail or natural_gmail)
        else:
            weekly = {serve.LEVEL6_TASK_TEXT: serve.LEVEL6_WEEKLY_REQUEST,
                      serve.LEVEL6_CALENDAR_TASK_TEXT: serve.LEVEL6_CALENDAR_REQUEST}
            level6 = weekly.get(raw) or (
                serve.LEVEL6_CALENDAR_REQUEST if serve.natural_level6_calendar_command(raw) else None)
            calendar = (raw if serve.calendar_task_supported(raw) else
                        serve.natural_calendar_command(raw))
            if level6:
                expected = contract_for_task("level6", level6)
            elif calendar:
                expected = contract_for_task("calendar", calendar)
            else:
                return  # ambiguous requests still use the existing router
    actual = contract_for_task(executor_prefix, task_text)
    if actual is None or expected["source"] != actual["source"]:
        raise JobContractError("The selected route does not match the requested source.")
    if expected['source'] == 'calendar':
        window = serve.calendar_window_for_task(calendar)
        if window is not None and window != serve.calendar_window_for_task(task_text):
            raise JobContractError('The selected Calendar window does not match the request.')
    if preview and actual["mode"] != "level6_preview":
        raise JobContractError("A workout preview cannot become a delivery or another job.")
    if not preview and gmail and gmail != str(task_text or "").strip():
        raise JobContractError("The selected email command does not match the explicit request.")
    named_mailbox = serve.natural_mailbox_command(raw)
    if named_mailbox and named_mailbox != str(task_text or '').strip():
        raise JobContractError('The selected email command does not match the requested mailbox.')
    if (not preview and expected["source"] == "gmail"
            and expected["mode"] in {"read", "read_query", "latest"}
            and actual["mode"] not in {"read", "read_query", "latest"}):
        raise JobContractError("A full email read cannot be replaced by a search or preview.")


def validate_task_contract(task):
    """Check a persisted contract at execution; derive one for pre-migration rows."""
    expected = contract_for_task(task.get("executor_prefix"), task.get("task_text"))
    saved = task.get("job_contract")
    if saved is not None:
        if isinstance(saved, str):
            try:
                saved = json.loads(saved)
            except (ValueError, TypeError):
                raise JobContractError("The saved job contract is unreadable.") from None
        binding = saved.get('mailbox_binding') if isinstance(saved, dict) else None
        compared = {key:value for key,value in saved.items() if key != 'mailbox_binding'} if binding else saved
        if compared != expected:
            raise JobContractError("The queued job no longer matches its saved contract.")
        if binding:
            import email_accounts
            owner = str(task.get('chat_id') or '')
            if not expected or expected['source'] != 'gmail' or not owner:
                raise JobContractError('The email task has no valid owner/source binding.')
            try:
                if isinstance(binding, dict) and binding.get('scope') == 'legacy':
                    import agent_inbox
                    current = {'scope':'legacy', 'epoch':list(agent_inbox.default_store().epoch(owner))}
                else:
                    current = email_accounts.default_store().binding(owner)
            except Exception:
                raise JobContractError('Email account settings could not be verified; no inbox was substituted.') from None
            if binding != current:
                raise JobContractError('Email account settings changed after this task was queued. Search again.')
    return expected


def can_run_in_parallel_on_takeover(contract):
    """Only independent, fixed connector reads can bypass an occupied Bot."""
    return bool(contract and (
        contract["executor"] in {"calendar", "gmail"}
        or contract["mode"] == "level6_preview"
    ))


def validate_result(contract, result):
    """Validate structured output before it can be stored or relayed to Chat."""
    if contract is None:
        return
    if not isinstance(result, dict) or result.get("mode") != contract["mode"]:
        raise JobContractError("The job returned a result from the wrong source or operation.")
    if result.get("status") not in {"no_changes", "error", "failed"}:
        raise JobContractError("A read or preview job returned an invalid completion status.")
    if not isinstance(result.get("final_response"), str) or not result["final_response"].strip():
        raise JobContractError("The job returned no readable response.")
    count = result.get("count")
    if type(count) is not int or count < 0:
        raise JobContractError("The job returned an invalid item count.")
    if contract['source'] == 'glofox_member':
        if result.get('status') in {'error', 'failed'}:
            if count != 0: raise JobContractError('An unavailable member read cannot contain successful items.')
            return
        import member_bookings_schema
        if result.get('verified_bookings') is not True:
            raise JobContractError('Member booking evidence is missing.')
        try:
            member_bookings_schema.result(result.get('bookings'), result.get('identity'), result.get('window'))
        except (ValueError, KeyError, TypeError):
            raise JobContractError('Member booking evidence was malformed.') from None
        if contract['operation'] == 'read' and count != len(result['bookings']):
            raise JobContractError('The member booking read count does not match its evidence.')
        return
    if result.get("status") in {"error", "failed"} or result.get("outcome") == "unavailable":
        if count != 0:
            raise JobContractError("An unavailable read cannot contain successful items.")
        return
    if contract["result_kind"] in {"workout_preview", "workout_week"}:
        lines = result.get("lines")
        if (not isinstance(lines, list) or len(lines) != 6 or count != 6
                or any(not isinstance(line, str) or not line.strip() for line in lines)):
            raise JobContractError("The workout job did not return six workout entries.")
        if contract["result_kind"] == "workout_preview":
            if "preview_state" not in result:
                # Older executors identified a preview by its heading.
                if not result["final_response"].startswith("Preview only — nothing sent."):
                    raise JobContractError("The workout job did not return a preview response.")
            elif result["preview_state"] == "source_incomplete":
                if result.get("message_text") != "":
                    raise JobContractError("An incomplete workout preview cannot contain a message draft.")
            elif result["preview_state"] in ("ready", "title_conflict"):
                text = result.get("message_text")
                if result["preview_state"] == "title_conflict" and text == "":
                    return  # Older conflict previews did not include a draft.
                prefix = "#L6Workout\n"
                if (not isinstance(text, str) or not text.startswith(prefix)
                        or not text.removeprefix(prefix).strip()):
                    raise JobContractError("The workout preview did not include valid workout draft text.")
            else:
                raise JobContractError("The workout job did not return a preview response.")
    elif contract["source"] == "calendar":
        if not isinstance(result.get("window"), str) or not result["window"]:
            raise JobContractError("The calendar read did not identify its window.")
    elif contract["source"] == "gmail":
        if not isinstance(result.get("message_ids"), list) or not isinstance(result.get("query"), str):
            raise JobContractError("The email read did not return its search or selection metadata.")
