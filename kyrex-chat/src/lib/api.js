// api.js — Kyrex Chat backend client.

const BASE = '/api';

export async function webSearchRequest(method = 'GET', body) {
  return handle(await fetch(`${BASE}/connections/web-search`, {
    method, cache: 'no-store', credentials: 'same-origin', signal: AbortSignal.timeout(15000),
    ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
  }));
}

export async function accountRequest(path, method = 'GET', body) {
  return handle(await fetch(path, { method, cache: 'no-store', credentials: 'same-origin',
    signal: AbortSignal.timeout(35000), ...(body !== undefined ? {
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    } : {}) }));
}

export async function composioRequest(method = 'GET', path = '', body) {
  return handle(await fetch(`${BASE}/connections/composio${path}`, {
    method, cache: 'no-store', signal: AbortSignal.timeout(65000),
    ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
  }));
}

export async function remoteMCPRequest(method = 'GET', path = '', body) {
  return handle(await fetch(`${BASE}/connections/mcp${path}`, {
    method, cache: 'no-store', signal: AbortSignal.timeout(65000),
    ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
  }));
}

export async function onboardingRequest(action = '', body) {
  const post = ['provider', 'test', 'complete'].includes(action);
  if (!['', 'provider', 'models', 'test', 'complete'].includes(action)) throw new Error('Unsupported setup action');
  return handle(await fetch(`${BASE}/chat/onboarding${action ? '/' + action : ''}`, {
    method: post ? 'POST' : 'GET', cache: 'no-store', signal: AbortSignal.timeout(35000),
    ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
  }));
}

export async function checkBotModel(botId, selection) {
  return handle(await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/llm/check`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: AbortSignal.timeout(60000),
    body: JSON.stringify(selection),
  }));
}

async function handle(resp) {
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const body = await resp.json();
      if (body && body.detail) detail = body.detail;
    } catch {
      /* not json */
    }
    const err = new Error(detail || `Request failed (${resp.status})`);
    err.status = resp.status; // 401 → the UI offers the same-origin sign-in link
    throw err;
  }
  return resp.json();
}

export async function listConversations() {
  const resp = await fetch(`${BASE}/conversations`);
  const data = await handle(resp);
  return data.conversations || [];
}

// Creates a conversation. With botId, the server validates the Bot binding
// (exists, visible to the user, resolvable Rift) and persists it; without
// one this is ordinary Kyrex Chat, unchanged.
export async function createConversation(botId) {
  const payload = botId ? { bot_id: botId } : {};
  return handle(
    await fetch(`${BASE}/conversations`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  );
}

// Opening a Bot is navigation. Only an explicit New Chat creates another one.
export function openBotConversation(botId) {
  return accountRequest(`${BASE}/bots/${encodeURIComponent(botId)}/conversation`, 'POST', {});
}

// Bots visible to the authenticated user (id/name/status/model only — the
// backend never exposes rift paths, policies, or credentials).
export async function listBots() {
  const data = await handle(await fetch(`${BASE}/bots`));
  return data.bots || [];
}

export async function listEmailAutomationRules() {
  const data = await handle(await fetch(`${BASE}/automations/email/managed`));
  return data;
}

export async function calendarBriefingRequest(method = 'GET', payload) {
  return handle(await fetch(`${BASE}/automations/calendar-briefing`, {
    method, cache: 'no-store',
    ...(payload === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }),
  }));
}

export async function eventReviewRequest(path = '', method = 'GET', payload) {
  return handle(await fetch(`${BASE}/automations/calendar-events${path}`, {
    method, cache: 'no-store',
    ...(payload === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }),
  }));
}

export async function budgetRequest(path = '', method = 'GET', payload) {
  return handle(await fetch(`${BASE}/automations/budget${path}`, {
    method, cache: 'no-store', signal: AbortSignal.timeout(35000),
    ...(payload === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }),
  }));
}

export async function createEmailAutomationRule(payload) {
  return handle(await fetch(`${BASE}/automations/email/managed`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }));
}

export async function setEmailAutomationRule(ruleId, enabled) {
  return handle(await fetch(`${BASE}/automations/email/managed/${encodeURIComponent(ruleId)}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  }));
}

export async function deleteEmailAutomationRule(ruleId) {
  return handle(await fetch(`${BASE}/automations/email/managed/${encodeURIComponent(ruleId)}`, {
    method: 'DELETE',
  }));
}

// Creates a user-owned Bot. The BASIC flow sends only `name` (+ `role` and a
// `model`); the backend derives the stable id from the name, creates a safe
// Rift server-side, and defaults the provider profile/model from the caller's
// own configured profile. Everything else is advanced and optional: an
// explicit `id`, `providerProfileId` (the backend validates the owner-scoped
// pair and never receives the profile's secret), a `preset` or explicit
// `policy`, a `browserAllowlist` of bare domains, an initial `status`, and a
// `workspaceId` selecting a SERVER-REGISTERED workspace as the Rift. The
// backend never accepts a raw filesystem path, and a Bot created with no
// provider profile stays unconfigured — it fails closed at turn time rather
// than inheriting any global default.
export async function createBot({
  id, name, role, model,
  providerProfileId, systemPrompt, preset, policy,
  browserAllowlist, status, workspaceId,
}) {
  // Omit an absent id/model so the server can generate/default it.
  const payload = { name };
  if (id) payload.id = id;
  if (role) payload.role = role;
  if (model) payload.model = model;
  if (providerProfileId) payload.provider_profile_id = providerProfileId;
  if (systemPrompt) payload.system_prompt = systemPrompt;
  if (preset) payload.preset = preset;
  if (policy) payload.policy = policy;
  if (Array.isArray(browserAllowlist) && browserAllowlist.length) {
    payload.browser_allowlist = browserAllowlist;
  }
  if (status) payload.status = status;
  if (workspaceId) payload.workspace_id = workspaceId;
  return handle(
    await fetch(`${BASE}/bots`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  );
}

// Named Bot configuration presets (id/label/policy + the host-derived
// effective permissions) plus the PRIMARY capability options for the one
// Change capability control (deterministic server-side labels/descriptions).
export async function listBotPresets() {
  return handle(await fetch(`${BASE}/bots/presets`));
}

// Explicitly configure a user-owned Bot. `payload` may carry a named
// `preset` (e.g. "developer"), an explicit `policy`, a `system_prompt`, or a
// `model`. The server is owner-scoped and fails closed when a writable Bot's
// Rift is not a real repository.
export async function configureBot(botId, payload) {
  return handle(
    await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/configure`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })
  );
}

// One-time claim of an OWNERLESS legacy Bot. The server only allows the
// configured Kyrex web operator to claim, and only when the Bot has no owner —
// a Bot owned by anyone else (409) is never overwritten. Claiming records the
// caller as owner and nothing else: it does not start the Bot or change its
// policy. After a successful claim the Bot becomes owner-manageable, so the
// existing Start/Pause/Stop and Configure controls apply.
export async function claimBot(botId) {
  return handle(
    await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/claim`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    })
  );
}

// Owner-scoped Bot lifecycle update. `status` is "running", "paused", or
// "stopped". "running" makes the Bot eligible for NEW Chat conversations and
// task submissions; "paused"/"stopped" reject new work. This toggles a work-
// eligibility LABEL only — Kyrex runs Bots on a shared worker, so no separate
// process is started or stopped. The server is owner-scoped (403 otherwise).
export async function updateBotStatus(botId, status) {
  return handle(
    await fetch(`${BASE}/bots/${encodeURIComponent(botId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status }),
    })
  );
}

// Owner-scoped browser domain allowlist update, via the SAME PATCH route the
// lifecycle update uses. Bare hostnames only; the server re-validates every
// entry and fails closed (an empty list denies every navigation). The
// response is the redacted Bot view, including the new allowlist.
export async function updateBotAllowlist(botId, browserAllowlist) {
  return handle(
    await fetch(`${BASE}/bots/${encodeURIComponent(botId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ browser_allowlist: browserAllowlist || [] }),
    })
  );
}

// The Bot's bound Browser Host plus the owner's ELIGIBLE hosts to choose from.
// The backend is owner-scoped and returns only redacted host views (never a
// secret, a sealed blob, or a CDP URL). Availability is same-owner Bots only.
export async function getBotBrowserHost(botId) {
  return handle(
    await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/browser-host`)
  );
}

export async function fetchBrowserDiagnostics() {
  return handle(await fetch(`${BASE}/browser-diagnostics`, { cache: 'no-store' }));
}

export async function startBrowserDiagnostic(botId, url, requestId) {
  return handle(await fetch(`${BASE}/browser-diagnostics`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ bot_id: botId, url, request_id: requestId }),
  }));
}

// Explicitly bind the Bot to ONE of the owner's hosts. The server refuses an
// unknown, revoked, or foreign-owned host (409) and never guesses a host
// implicitly — a bound Bot runs only on the host chosen here.
export async function bindBotBrowserHost(botId, hostId) {
  return handle(
    await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/browser-host`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ host_id: hostId }),
    })
  );
}

// Remove the Bot's host binding (idempotent, owner-scoped).
export async function unbindBotBrowserHost(botId) {
  return handle(
    await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/browser-host`, {
      method: 'DELETE',
    })
  );
}

// Owner-scoped Change capability control — the ONE user-facing control that
// replaces the wall of Configure-as actions. `capability` is one of the
// server's PRIMARY capability ids ('chief-of-staff' | 'calendar' |
// 'developer' | 'browser'). The server derives the policy, the bot name, and
// the description deterministically from its own capability table (truthful
// Overwatcher reporting), and applies the same fail-closed surface gates
// as the configure endpoint.
export async function changeBotCapability(botId, capability) {
  return handle(
    await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/capability`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ capability }),
    })
  );
}

// Owner-scoped delete with EXPLICIT name confirmation. The caller must echo
// the bot's exact current name; the server stops the bot and removes its
// registry/configuration entry while preserving conversations, task history,
// Google authorization, provider profiles, and calendar events.
export async function deleteBot(botId, confirmName) {
  return handle(
    await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/delete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm_name: confirmName }),
    })
  );
}

// Detect the owner's legacy calendar-family Bots (Calendar Reader, Calendar
// Writer, Glofox Reader, Level 6, Level 6 Calendar) so the UI can offer the
// safe consolidation into ONE Calendar Bot. Read-only.
export async function fetchBotMigration() {
  const data = await handle(await fetch(`${BASE}/bots/migrate`));
  return data;
}

// Consolidate the owner's legacy calendar-family Bots into ONE Calendar Bot.
// The server NEVER deletes a legacy bot — it stops each one and records
// `migrated_to` on the record — and reports exactly what stopped/moved.
export async function migrateLegacyCalendarBots() {
  const data = await handle(
    await fetch(`${BASE}/bots/migrate/legacy-calendar`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    })
  );
  return data;
}

// The connected Google account (email) + destination calendar id (non-secret,
// read-only).
export async function fetchGoogleAccount() {
  const data = await handle(await fetch(`${BASE}/connections/google/account`));
  return data;
}

// The owner's destination-calendar choices (calendarList, read-only).
export async function fetchGoogleCalendars() {
  const data = await handle(await fetch(`${BASE}/connections/google/calendars`));
  return data;
}

// Set the owner's destination calendar (Change calendar control).
export async function setGoogleCalendar(calendarId) {
  return handle(
    await fetch(`${BASE}/connections/google/calendar`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ calendar_id: calendarId }),
    })
  );
}

export async function getConversation(conversationId) {
  return handle(await fetch(`${BASE}/conversations/${encodeURIComponent(conversationId)}`, {
    cache: 'no-store', signal: AbortSignal.timeout(15000),
  }));
}

export async function deleteConversation(conversationId) {
  return handle(
    await fetch(`${BASE}/conversations/${conversationId}`, { method: 'DELETE' })
  );
}

export async function listChatProviders() {
  const data = await handle(await fetch(BASE + '/chat/providers'));
  return data.providers || [];
}

export async function getChatPrivacy() {
  return handle(await fetch(BASE + '/chat/privacy'));
}

export async function saveChatPrivacy(settings) {
  return handle(await fetch(BASE + '/chat/privacy', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(settings),
  }));
}

export async function listProviderProfiles() {
  const data = await handle(await fetch(BASE + '/chat/provider-profiles'));
  return data.profiles || [];
}

export async function listOpenCodeGoModels() {
  const data = await handle(await fetch(BASE + '/chat/provider-profiles/opencode-go/models'));
  return data.models || [];
}

export async function saveProviderProfile(profile) {
  return handle(await fetch(BASE + '/chat/provider-profiles', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(profile),
  }));
}

export async function consolidateProviderProfiles(sourceId, targetId) {
  return handle(await fetch(BASE + `/chat/provider-profiles/${encodeURIComponent(sourceId)}/consolidate`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target_id: targetId }),
  }));
}

export async function deleteProviderProfile(profileId) {
  return handle(await fetch(BASE + '/chat/provider-profiles/' + encodeURIComponent(profileId), {
    method: 'DELETE',
  }));
}

export async function updateConversationSettings(conversationId, provider, model) {
  return handle(await fetch(BASE + '/conversations/' + encodeURIComponent(conversationId) + '/settings', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, model }),
  }));
}

// Server-registered workspaces attachable to a conversation. Only ids and
// names are returned by the backend — never filesystem paths — so the client
// can only ever reference a server-controlled registry entry.
export async function listWorkspaces() {
  const data = await handle(await fetch(`${BASE}/chat/workspaces`));
  return data.workspaces || [];
}

// Attach (or, with workspaceId=null, detach) a registered workspace on an
// existing conversation. The server validates the id against its registry.
export async function attachWorkspace(conversationId, workspaceId) {
  return handle(
    await fetch(`${BASE}/chat/workspace`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        conversation_id: conversationId,
        workspace_id: workspaceId || null,
      }),
    })
  );
}

// Generates a client-side request_id so /api/chat/cancel can target the
// exact in-flight generation (the backend keys its cancel registry on it).
export function newRequestId() {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
  return `req-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

// Read the existing owner-scoped task after a Chat stream is interrupted.
export async function getTask(taskId) {
  return handle(await fetch(`${BASE}/task/${encodeURIComponent(taskId)}`, { cache: 'no-store' }));
}

export async function fetchPrivateBrowser(botId) {
  return handle(await fetch(`${BASE}/browser-diagnostics/reconnect/${encodeURIComponent(botId)}`, {cache: 'no-store'}));
}

export async function controlPrivateBrowser(body) {
  return handle(await fetch(`${BASE}/browser-diagnostics/reconnect`, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
  }));
}

// Records an approval reply against a specific Bot task. The backend scopes
// the reply to the task's pending approval (task_id + chat ownership), so a
// reply can never resolve a different Bot's or conversation's approval.
export async function respondTask(taskId, text, approvalId) {
  const review = approvalId ? `?approval_id=${encodeURIComponent(approvalId)}` : '';
  return handle(
    await fetch(`${BASE}/task/${encodeURIComponent(taskId)}/respond${review}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text }),
    })
  );
}

// Owner-scoped, EXACT-task T2 approval for DELEGATED work. The backend resolves
// the named task's STORED approval token host-side (mirroring the Chief
// exact-word "approve" shortcut), so no token is ever sent from — or returned
// to this client. The review ID, when available, binds approval to the
// request shown on the card.
export async function approveDelegatedTask(taskId, approvalId) {
  const review = approvalId ? `?approval_id=${encodeURIComponent(approvalId)}` : '';
  return handle(
    await fetch(`${BASE}/task/${encodeURIComponent(taskId)}/approve${review}`, {
      method: 'POST',
    })
  );
}


// Owner-scoped cancellation for a durable Bot task. Queued tasks cancel
// immediately; running/awaiting-approval tasks record a cancellation request
// that the worker applies at the next safe boundary.
export async function cancelTask(taskId) {
  return handle(
    await fetch(`${BASE}/task/${encodeURIComponent(taskId)}/cancel`, {
      method: 'POST',
    })
  );
}

// Owner-scoped view of delegated (Bot-to-Bot) work. Returns safe public views
// only: coordinator/target ids, status, timestamps, the task text, and a
// sanitized final summary. Never provider keys, Rift paths, prompts, approval
// secrets, or browser-session metadata. This is status-only — there are
// deliberately no approve/cancel controls here; a delegated approval is
// answered only by the owner through the target task's existing flow.
//
// With a conversationId this is the Delegated Work card's refresh path: the
// backend reconciles each delegation against its target task and, when work
// just finished, relays the result into the conversation exactly once. The
// response is `{ delegations, relayed }` — `relayed` carries any terminal
// notices produced by THIS call so the open transcript can append them live.
export async function fetchDelegations(conversationId) {
  const q = conversationId
    ? `?conversation_id=${encodeURIComponent(conversationId)}`
    : '';
  const data = await handle(await fetch(`${BASE}/delegations${q}`));
  return {
    delegations: data.delegations || [],
    relayed: data.relayed || [],
  };
}

// Cancels an in-flight generation server-side (idempotent when unknown).
export async function cancelChat(requestId) {
  return handle(
    await fetch(`${BASE}/chat/cancel`, {
      method: 'POST',
      signal: AbortSignal.timeout(10000),
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ request_id: requestId }),
    })
  );
}

// Opens an SSE stream for a chat turn. Returns an object with `cancel()`,
// an async iterator-compatible `stream` of parsed events, and the
// `requestId` that was sent so Stop can cancel this exact stream.
//
// `workspaceId` (optional): a server-registered workspace id to use for this
// turn. Omitted → the conversation keeps its stored binding (pure chat when
// none). The value is only ever a registry id — never a filesystem path.
export async function uploadChatImage(conversationId, file) {
  const resp = await fetch(`${BASE}/conversations/${encodeURIComponent(conversationId)}/images`, {
    method: 'POST', headers: { 'Content-Type': file.type || 'application/octet-stream' }, body: file,
  });
  const data = await resp.json();
  if (!resp.ok) throw new Error(data.detail || 'Image upload failed.');
  return data;
}

export function streamChat(conversationId, message, requestId, workspaceId, imageIds, deviceLocation, resume = false) {
  const reqId = requestId || newRequestId();
  const payload = { conversation_id: conversationId || '', message, request_id: reqId, resumable: true };
  if (imageIds?.length) payload.image_ids = imageIds;
  if (deviceLocation) payload.device_location = deviceLocation;
  if (workspaceId) payload.workspace_id = workspaceId;

  let viewer, cancelled = false, reconnect = false, supported = resume ? true : null, cursor = 0;
  async function* read(resuming) {
    const resp = await fetch(resuming
      ? BASE + '/chat/resume/' + encodeURIComponent(conversationId) + '/' + encodeURIComponent(reqId) + '?after=' + cursor
      : BASE + '/chat', {
      ...(resuming ? { cache: 'no-store' } : {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
      }),
      signal: viewer.signal,
    });
    if (!resp.ok) {
      let detail = resp.statusText;
      try { detail = (await resp.json()).detail || detail; } catch {}
      const error = new Error(detail || 'Chat request failed.');
      error.status = resp.status;
      throw error;
    }
    supported = resp.headers?.get('X-Kyrex-Resumable') === '1';
    const reader = resp.body.getReader(), decoder = new TextDecoder();
    let buffer = '';
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) return;
        buffer += decoder.decode(value, { stream: true });
        let end;
        while ((end = buffer.indexOf('\n\n')) !== -1) {
          const frame = buffer.slice(0, end);
          buffer = buffer.slice(end + 2);
          const data = frame.split('\n').find(line => line.startsWith('data:'));
          if (!data) continue;
          const number = /^id: (\d+)$/m.exec(frame);
          if (number) {
            const position = Number(number[1]);
            if (position <= cursor) continue;
            cursor = position;
          }
          const event = JSON.parse(data.slice(5));
          // An accepted turn may already have delegated work before it
          // reports an error. Inspect that work before starting a new turn.
          if (supported && event.type === 'error') event.check_status = true;
          yield event;
        }
      }
    } finally {
      void reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }

  async function* stream() {
    let hidden = document.visibilityState === 'hidden';
    const foreground = event => {
      if (document.visibilityState === 'hidden') { hidden = true; return; }
      if (conversationId && supported !== false && (hidden || event.type === 'online' || event.persisted)) {
        reconnect = true;
        viewer?.abort();
      }
      hidden = false;
    };
    document.addEventListener('visibilitychange', foreground);
    window.addEventListener('online', foreground);
    window.addEventListener('pageshow', foreground);
    let resuming = resume;
    try {
      while (!cancelled) {
        viewer = new AbortController();
        try {
          for await (const event of read(resuming)) {
            yield event;
            if (['done', 'error', 'cancelled'].includes(event.type)) return;
          }
          if (!supported) return;
          throw new Error('The live reply disconnected.');
        } catch (error) {
          if (cancelled) throw error;
          if (reconnect || (!resuming && !error.status && conversationId && (supported || error instanceof TypeError))) {
            reconnect = false;
            resuming = true;
            continue;
          }
          if (resuming && error.status === 404) error.checkStatus = true;
          else if (resuming) error.resumeTurn = true;
          throw error;
        }
      }
    } finally {
      document.removeEventListener('visibilitychange', foreground);
      window.removeEventListener('online', foreground);
      window.removeEventListener('pageshow', foreground);
    }
  }

  return {
    stream: stream(), requestId: reqId,
    cancel: () => { cancelled = true; viewer?.abort(); },
  };
}


// ── Connections (Google Calendar, read-only) ────────────────────────────
//
// Every call hits the owner-authenticated backend routes (connections_api.py).
// The backend re-validates EVERYTHING fail closed — owner auth on every method,
// the single-use owner-bound redirect-bound OAuth state, and the idempotent
// disconnect. NO method here receives, returns, or renders a token, client
// secret, or authorization code: connect returns an authorization URL only.
export async function fetchConnections() {
  return handle(await fetch(`${BASE}/connections`));
}

export async function fetchMessagesStatus(signal) {
  return handle(await fetch(`${BASE}/connections/messages/status`, { signal, cache: 'no-store' }));
}

export async function connectGoogle() {
  return handle(
    await fetch(`${BASE}/connections/google/connect`, { method: "POST" })
  );
}

export async function upgradeGoogleCalendarWrite() {
  return handle(
    await fetch(`${BASE}/connections/google/upgrade-write`, { method: "POST" })
  );
}

// Enable Gmail READ: starts the OAuth round-trip that ADDS the gmail.readonly
// scope (unioned with the owner's existing scopes, so Calendar is preserved).
// There is NO Gmail write/upgrade variant — the slice is strictly read-only.
export async function upgradeGoogleGmailRead() {
  return handle(
    await fetch(`${BASE}/connections/google/upgrade-gmail`, { method: "POST" })
  );
}

export async function connectEmailGmail() {
  return handle(await fetch(`${BASE}/connections/email-inbox/accounts/gmail`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
  }));
}

// The smallest Gmail reader surface: bounded search (safe stubs) and ONE
// message's safe projection. Read-only; no token is ever returned.
export async function searchGmail(query = "", maxResults = 10) {
  const params = new URLSearchParams();
  if (query) params.set("q", query);
  params.set("max_results", String(maxResults));
  return handle(
    await fetch(`${BASE}/connections/google/gmail/search?${params}`)
  );
}

export async function fetchGmailMessage(messageId) {
  return handle(
    await fetch(
      `${BASE}/connections/google/gmail/message/${encodeURIComponent(messageId)}`
    )
  );
}

export async function disconnectGoogle() {
  return handle(
    await fetch(`${BASE}/connections/google/disconnect`, { method: "POST" })
  );
}

// A one-time, 15-minute phone pairing code; permanent credentials stay on phone.
export async function pairMessages() {
  return handle(await fetch(`${BASE}/connections/messages/connect`, { method: 'POST' }));
}
export async function disconnectMessages() {
  return handle(await fetch(`${BASE}/connections/messages/disconnect`, { method: 'POST' }));
}

// Display name only; owner and policy remain server-controlled.
export async function renameBot(botId, name) {
  return handle(await fetch(`${BASE}/bots/${encodeURIComponent(botId)}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  }));
}

export async function connectGitHub() {
  return handle(await fetch(`${BASE}/connections/github/connect`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
  }));
}
export async function disconnectGitHub() {
  return handle(await fetch(`${BASE}/connections/github/disconnect`, { method: 'POST' }));
}

export async function manageGitHub() {
  return handle(await fetch(`${BASE}/connections/github/manage`, { method: 'POST' }));
}

export async function connectOura() {
  return handle(await fetch(`${BASE}/connections/oura/connect`, { method: 'POST' }));
}
export async function pairSamsungHealth() {
  return handle(await fetch(`${BASE}/connections/samsung_health/pair`, { method: 'POST' }));
}
export async function disconnectFitness(provider) {
  return handle(await fetch(`${BASE}/connections/fitness/${encodeURIComponent(provider)}/disconnect`, { method: 'POST' }));
}

export async function fetchMessageSend(id) {
  return handle(await fetch(`${BASE}/connections/messages/sends/${encodeURIComponent(id)}`));
}

export async function preparePreviewMessage(conversationId, messageId) {
  return handle(await fetch(`${BASE}/conversations/${encodeURIComponent(conversationId)}/messages/${encodeURIComponent(messageId)}/prepare-send`, {
    method: 'POST',
  }));
}
export async function runLevel6Preview(conversationId) {
  return handle(await fetch(`${BASE}/conversations/${encodeURIComponent(conversationId)}/level6-preview`, {
    method: 'POST',
  }));
}
export async function decideMessageSend(id, decision) {
  return handle(await fetch(`${BASE}/connections/messages/sends/${encodeURIComponent(id)}/decision`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ decision }),
  }));
}
export async function fetchMessageReply(id) {
  return handle(await fetch(`${BASE}/connections/messages/sends/${encodeURIComponent(id)}/reply`));
}

export async function getTrainerMonitor() {
  return handle(await fetch(`${BASE}/automations/level6-trainers`, { cache: 'no-store' }));
}
export async function saveTrainerMonitor(settings) {
  return handle(await fetch(`${BASE}/automations/level6-trainers`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(settings),
  }));
}
export async function getTrainerAlerts() {
  return handle(await fetch(`${BASE}/automations/level6-trainers/history`, { cache: 'no-store' }));
}
export async function resetTrainerBaseline() {
  return handle(await fetch(`${BASE}/automations/level6-trainers/reset`, { method: 'POST' }));
}
export async function resendTrainerAlert(id, requestId) {
  return handle(await fetch(`${BASE}/automations/level6-trainers/history/${encodeURIComponent(id)}/resend`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ confirm: true, request_id: requestId }),
  }));
}


export async function developerRepository(botId) {
  return handle(await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/repository`));
}
export async function developerWorkspace(botId, { review = false, file, revision, signal } = {}) {
  const query = new URLSearchParams();
  if (review) query.set('files_only', 'true');
  if (file !== undefined) {
    query.set('file', file);
    query.set('revision', revision);
  }
  return handle(await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/repository/workspace${query.size ? '?' + query : ''}`,
    { cache: 'no-store', signal }));
}
export async function selectDeveloperRepository(botId, repository) {
  return handle(await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/repository`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ repository }),
  }));
}
export async function reviewDeveloperRepository(botId) {
  return handle(await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/repository/review`, { method: 'POST' }));
}
export async function refreshDeveloperRepository(botId) {
  return handle(await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/repository/refresh`, { method: 'POST' }));
}
export async function publishDeveloperRepository(botId, payload) {
  return handle(await fetch(`${BASE}/bots/${encodeURIComponent(botId)}/repository/publish`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }));
}
export async function githubPublisher(action) {
  if (!['connect', 'manage', 'disconnect'].includes(action)) throw new Error('Unsupported publisher action');
  return handle(await fetch(`${BASE}/connections/github-write/${action}`, { method: 'POST' }));
}

export async function fetchEmailDraft(id) {
  return handle(await fetch(`${BASE}/email-drafts/${encodeURIComponent(id)}`, { cache: 'no-store' }));
}
export async function editEmailDraft(id, revision, fields) {
  return handle(await fetch(`${BASE}/email-drafts/${encodeURIComponent(id)}/edit`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ revision, ...fields }),
  }));
}
export async function decideEmailDraft(id, revision, decision) {
  return handle(await fetch(`${BASE}/email-drafts/${encodeURIComponent(id)}/decision`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ revision, decision }),
  }));
}
export async function fetchEmailReplies(id) {
  return handle(await fetch(`${BASE}/email-drafts/${encodeURIComponent(id)}/replies`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}),
  }));
}
