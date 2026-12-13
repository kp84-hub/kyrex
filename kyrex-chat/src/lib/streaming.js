// streaming.js — SSE consumption for Kyrex Chat.
//
// Consumes the Phase 2 SSE contract exactly as the backend emits it:
//   * conversation — {type, conversation_id}   (once, first frame)
//   * delta        — {type, content}           (0..N incremental tokens)
//   * done         — {type, content, conversation_id}  (terminal, success)
//   * error        — {type, message}           (terminal, provider/engine failure)
//   * cancelled    — {type, content}           (terminal, user/client cancelled)
//
// Exactly one terminal frame arrives per request. The resolved value carries
// the authoritative terminal outcome so callers never have to guess, and the
// final assistant text is never duplicated: `done.content` is the server's
// authoritative full text and replaces the accumulated deltas.
//
// Terminal content is passed through sanitizeAssistantText so internal engine
// control markers ([Task Complete: …], [continue], loop-detector diagnostics)
// can never reach the rendered bubble. The backend already strips them; this
// is the client half of the presentation boundary. Error text is untouched.

import { sanitizeAssistantText } from './sanitize.js';

function readableError(err) {
  // Human-readable, no stack traces.
  if (err instanceof Error) return err.message || 'Request failed';
  return String(err || 'Request failed');
}

// Consumes an SSE stream (async iterator of parsed events) and drives the
// provided callbacks. Resolves with { full, terminal } where terminal is one
// of: {kind:'done', content, conversationId} | {kind:'cancelled', content} |
// {kind:'error', message} | {kind:'aborted', content} (local transport abort).
export async function consumeStream(stream, handlers = {}) {
  let full = '';
  let terminal = null;
  let hasResultCard = false;

  try {
    for await (const event of stream) {
      const t = event && event.type;
      if (t === 'conversation') {
        handlers.onConversation?.(event.conversation_id);
      } else if (t === 'coordinator_turn') {
        handlers.onCoordinatorTurn?.(event.task_id);
      } else if (t === 'delta' && typeof event.content === 'string') {
        full += event.content;
        handlers.onDelta?.(event.content);
      } else if (t === 'done') {
        terminal = {
          kind: 'done',
          // The server's terminal content is authoritative (it is the exact
          // text that was persisted) and must not be duplicated client-side.
          // Sanitized so no internal marker can render.
          content: sanitizeAssistantText(
            typeof event.content === 'string' ? event.content : full),
          conversationId: event.conversation_id,
          ...(event.message_draft && event.message_id
            ? { message_draft: event.message_draft, persisted_id: event.message_id } : {}),
          ...(event.workout_report ? { workout_report: event.workout_report } : {}),
          ...(event.sleep_report ? { sleep_report: event.sleep_report } : {}),
          ...(event.email_draft ? { email_draft: event.email_draft } : {}),
          ...(event.gmail_cleanup ? { gmail_cleanup: event.gmail_cleanup } : {}),
          ...(event.gmail_forwarding ? { gmail_forwarding: event.gmail_forwarding } : {}),
          ...(event.local_project ? { local_project: event.local_project } : {}),
          ...(event.browser_visit ? { browser_visit: event.browser_visit } : {}),
          ...(event.maps_route ? { maps_route: event.maps_route } : {}),
          ...(event.budget_worksheet ? { budget_worksheet: event.budget_worksheet } : {}),
          ...(event.developer_result ? { developer_result: true, events: event.events || [] } : {}),
          ...(event.developer_has_changes ? { developer_has_changes: true } : {}),
          ...(event.developer_verification ? { developer_verification: event.developer_verification } : {}),
        };
        break;
      } else if (t === 'cancelled') {
        terminal = {
          kind: 'cancelled',
          content: sanitizeAssistantText(
            typeof event.content === 'string' ? event.content : full),
        };
        break;
      } else if (t === 'error') {
        terminal = { kind: 'error', message: event.message || 'Stream error',
          ...(event.developer_result ? { developer_result: true, events: event.events || [] } : {}),
          ...(event.developer_verification ? { developer_verification: event.developer_verification } : {}),
          ...(event.task_id && event.task_status === 'failed'
            ? { task_id: event.task_id, task_status: 'failed' } : {}) };
        break;
      } else if (t === 'email_draft') {
        hasResultCard ||= Boolean(event.draft_id);
        handlers.onEmailDraft?.(event);
      } else if (t === 'message_send') {
        hasResultCard ||= Boolean(event.send_id);
        handlers.onMessageSend?.(event);
      } else if (t === 'task') {
        hasResultCard ||= Boolean(event.task_id);
        handlers.onTask?.(event);
      } else if (t === 'progress') {
        handlers.onProgress?.(event.payload || {});
      } else if (t === 'workout_report') {
        hasResultCard ||= Boolean(event.report?.sessions?.length);
        handlers.onWorkoutReport?.(event.report);
      } else if (t === 'sleep_report') {
        hasResultCard ||= Boolean(event.report?.sources?.length);
        handlers.onSleepReport?.(event.report);
      } else if (t === 'approval_request') {
        hasResultCard = true;
        handlers.onApprovalRequest?.(event);
      } else if (t === 'approval_result') {
        handlers.onApprovalResult?.(event);
      }
      // Unknown event types are ignored (forward compatibility).
    }
  } catch (err) {
    if (err && err.name === 'AbortError') {
      // Local transport abort (browser-side cancel fallback): keep partial.
      terminal = { kind: 'aborted', content: sanitizeAssistantText(full) };
    } else {
      terminal = { kind: 'error', message: readableError(err), transport: true };
    }
  }

  if (!terminal) terminal = {
    kind: 'error',
    transport: true,
    message: 'Chat connection ended before the reply completed. Any partial reply is preserved. Check this conversation before retrying an action.',
  };
  if (terminal.kind === 'done' && !terminal.content.trim() && !hasResultCard && !terminal.email_draft?.id && !terminal.workout_report?.sessions?.length && !terminal.sleep_report?.sources?.length) {
    terminal = { kind: 'error', message: 'Chat finished without a reply. Check this conversation before retrying an action.' };
  }
  return { full, terminal };
}
