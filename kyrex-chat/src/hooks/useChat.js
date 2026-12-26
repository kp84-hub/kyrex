// useChat.js — the chat state machine.
//
// Consumes the real Phase 2 SSE stream via lib/api.js + lib/streaming.js.
// Terminal-frame contract:
//   done      → assistant message shows the authoritative `done.content`
//               (never duplicated from accumulated deltas)
//   cancelled → partial text is preserved with a "stopped" marker
//   error     → clean, human-readable error (no fake content, no stacks)
// The active conversation id is persisted so a browser refresh restores it.

import { useCallback, useEffect, useRef, useState } from 'react';
import {
  listConversations,
  createConversation,
  openBotConversation,
  getConversation,
  deleteConversation,
  streamChat,
  uploadChatImage,
  cancelChat,
  cancelTask,
  listChatProviders,
  updateConversationSettings,
  newRequestId,
  listWorkspaces as listWorkspacesApi,
  attachWorkspace as attachWorkspaceApi,
  listBots as listBotsApi,
  respondTask as respondTaskApi,
  getTask,
} from '../lib/api';
import { consumeStream } from '../lib/streaming';
import { createTextStreamSmoother } from '../lib/smoothStreaming';
import { sanitizeAssistantText, sanitizeConversation } from '../lib/sanitize';
import { hasPendingCoordinator, needsTaskRecovery, reconcileTranscript } from '../lib/transcript';
import { locationForMessage } from '../lib/location';

const ACTIVE_KEY = 'kyrex-chat.activeConversationId';

// Minimum interval between FOCUS-triggered Bot-roster refreshes. Turn
// boundaries and explicit mutations refresh unthrottled; this only stops rapid
// focus/visibility churn (alt-tabbing) from spamming the API — there is no
// idle polling loop.
const BOTS_REFRESH_MIN_MS = 10000;
const CONVERSATION_REFRESH_INTERVAL_MS = 30000;

function persistActive(id) {
  try {
    if (id) localStorage.setItem(ACTIVE_KEY, id);
    else localStorage.removeItem(ACTIVE_KEY);
  } catch {
    /* storage unavailable — non-fatal */
  }
}

function readActive() {
  try {
    return localStorage.getItem(ACTIVE_KEY) || null;
  } catch {
    return null;
  }
}

export function useChat(homeId = null) {
  const [conversations, setConversations] = useState([]);
  const [activeId, setActiveId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [isGenerating, setIsGenerating] = useState(false);
  const [isConversationReady, setIsConversationReady] = useState(true);
  const [error, setError] = useState(null);
  // True when the backend rejected a call with 401 (no session cookie on this
  // origin). The banner then offers the same-origin GitHub sign-in link — the
  // identical auth entry point the existing Cloud web frontend uses.
  const [needsAuth, setNeedsAuth] = useState(false);
  // Server-registered workspaces (ids/names only — never filesystem paths)
  // and the workspace attached to the ACTIVE conversation. pendingWorkspaceId
  // holds a selection made before any conversation exists; it is sent with
  // the first message, after which the server persists the binding.
  const [workspaces, setWorkspaces] = useState([]);
  const [activeWorkspaceId, setActiveWorkspaceId] = useState(null);
  const pendingWorkspaceRef = useRef(null);
  // Server-loaded conversation binding, separate from the roster's display
  // selection (which can clear when a Bot disappears). A Bot's own Rift must
  // never become an explicit Chat workspace override.
  const conversationBindingRef = useRef({ id: null, botId: null, workspaceId: null });
  // Bots visible to the authenticated user (discovery endpoint) and the Bot
  // bound to the ACTIVE conversation. The binding lives on the stored
  // conversation (server-authoritative) and is read back on every load, so
  // a refresh restores the same Bot. It is never inferred from the client.
  const [bots, setBots] = useState([]);
  const [activeBotId, setActiveBotId] = useState(null);
  // Latest active Bot binding without making refreshBots depend on it (so the
  // focus/turn callers keep a STABLE callback identity and the effect that
  // binds the focus listener never re-subscribes). Also the throttle clock.
  const activeBotIdRef = useRef(activeBotId);
  activeBotIdRef.current = activeBotId;
  const lastBotsRefreshRef = useRef(0);
  // Monotonic request-sequence for /api/bots. Only the NEWEST in-flight roster
  // request may update state; an earlier request that resolves after a newer
  // one is discarded, so a stale list can never restore a Bot a newer refresh
  // already observed as deleted.
  const botsRequestSeqRef = useRef(0);
  const [providers, setProviders] = useState([]);
  const [activeProvider, setActiveProvider] = useState(null);
  const [activeModel, setActiveModel] = useState(null);
  const streamRef = useRef(null); // { cancel, requestId, assistantId }
  const activeIdRef = useRef(activeId);
  activeIdRef.current = activeId;
  const transcriptRevisionRef = useRef(0);
  const transcriptRequestRef = useRef(0);
  const listRequestRef = useRef(0);
  const deletingConversations = useRef(new Set());
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  // Latest provider list without making loadConversation's identity depend on
  // the `providers` state. A `providers` dependency made loadConversation's
  // identity churn on every refreshProviders() call (fresh array each cycle),
  // which churned bootstrap's identity and re-fired App's `useEffect
  // (…, [bootstrap])` — an infinite refetch loop that re-loaded the stored
  // conversation every iteration, replacing (and visually flashing) the
  // message bubbles. The ref keeps the same fallback behavior with a stable
  // callback identity.
  const providersRef = useRef(providers);
  providersRef.current = providers;

  const refreshList = useCallback(async ({ silent = false } = {}) => {
    const request = ++listRequestRef.current;
    try {
      const list = await listConversations();
      if (request === listRequestRef.current) {
        setConversations(list);
        setNeedsAuth(false);
      }
      return list;
    } catch (e) {
      if (request === listRequestRef.current) {
        if (!silent) setError(e.message);
        if (e.status === 401) setNeedsAuth(true);
      }
      return [];
    }
  }, []);

  // Background Bot work can update a conversation while this page is open.
  // Refresh the sidebar periodically while visible, and immediately when the
  // user returns, so its latest-update preview replaces a stale "Ready" label.
  // Keep background failures quiet so they do not interrupt an active chat.
  useEffect(() => {
    let lastRefresh = 0;
    const refreshVisible = () => {
      if (document.visibilityState !== 'visible') return;
      const now = Date.now();
      if (now - lastRefresh < 2000) return;
      lastRefresh = now;
      refreshList({ silent: true });
    };
    const timer = window.setInterval(
      refreshVisible, CONVERSATION_REFRESH_INTERVAL_MS);
    window.addEventListener('focus', refreshVisible);
    document.addEventListener('visibilitychange', refreshVisible);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('focus', refreshVisible);
      document.removeEventListener('visibilitychange', refreshVisible);
    };
  }, [refreshList]);

  const refreshWorkspaces = useCallback(async () => {
    try {
      setWorkspaces(await listWorkspacesApi());
    } catch {
      setWorkspaces([]); // registry listing is best-effort; pure chat still works
    }
  }, []);

  const refreshProviders = useCallback(async () => {
    try { setProviders(await listChatProviders()); } catch { setProviders([]); }
  }, []);

  // Refresh the Bot roster from the authoritative `/api/bots` endpoint and
  // reconcile the ACTIVE selection against it. The backend is the sole
  // authority (it reloads the registry on every call), so a Bot deleted
  // elsewhere disappears here WITHOUT a full page reload.
  //
  // Reconcile rule: a selection whose Bot STILL EXISTS is preserved exactly; a
  // selection whose Bot was DELETED is cleared so the UI falls back cleanly
  // (the deleted id is no longer a valid option and the backend would reject a
  // turn for it anyway). The binding on the stored conversation is untouched —
  // this only drops a phantom client-side selection.
  //
  // `throttle` is used by the focus/visibility boundary so rapid focus changes
  // never spam the API; bootstrap, mutations, and turn boundaries pass no
  // throttle and always refetch.
  const refreshBots = useCallback(async ({ throttle = false } = {}) => {
    const now = Date.now();
    if (throttle && now - lastBotsRefreshRef.current < BOTS_REFRESH_MIN_MS) {
      return null;
    }
    lastBotsRefreshRef.current = now;
    // Request-sequence guard. Capture this request's slot; a later call
    // advances the counter, so ONLY the newest response is allowed to touch
    // bots/activeBotId. This makes a slower, older response a no-op — it can
    // never resurrect a deleted Bot or re-select a cleared one.
    const seq = ++botsRequestSeqRef.current;
    let list;
    try {
      list = await listBotsApi();
    } catch {
      if (seq !== botsRequestSeqRef.current) return null; // superseded — drop
      setBots([]); // discovery is best-effort; ordinary chat still works
      return [];
    }
    if (seq !== botsRequestSeqRef.current) return null; // superseded — drop
    setBots(list);
    const current = activeBotIdRef.current;
    if (current && !list.some((b) => b && String(b.id) === String(current))) {
      setActiveBotId(null);
    }
    return list;
  }, []);

  // Sensible turn/focus boundaries for the roster refresh (never a poll):
  //   * returning to the tab (window focus / visibilitychange) — throttled;
  //   * the end of every chat turn (see `send`'s finally) — unthrottled, one
  //     call per turn.
  // This is what makes a Bot deleted in another tab/session vanish from the
  // picker, Bot settings, and sidebar attribution without a page reload.
  useEffect(() => {
    const onBoundary = () => { refreshBots({ throttle: true }); };
    const onVisibility = () => {
      if (document.visibilityState === 'visible') onBoundary();
    };
    window.addEventListener('focus', onBoundary);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.removeEventListener('focus', onBoundary);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [refreshBots]);

  // Attach (or detach with null) a registered workspace. With an active
  // conversation the binding is persisted server-side immediately; otherwise
  // the selection is held and sent with the first message of the next chat.
  const attachWorkspace = useCallback(
    async (id) => {
      const targetId = activeIdRef.current;
      const binding = conversationBindingRef.current;
      if (binding.botId || binding.botId === undefined || binding.id !== targetId) return;
      if (targetId) {
        try {
          const r = await attachWorkspaceApi(targetId, id);
          if (activeIdRef.current !== targetId || conversationBindingRef.current !== binding) return;
          conversationBindingRef.current = { ...binding, workspaceId: r.workspace_id || null };
          setActiveWorkspaceId(r.workspace_id || null);
        } catch (e) {
          if (activeIdRef.current === targetId && conversationBindingRef.current === binding) setError(e.message);
        }
      } else {
        pendingWorkspaceRef.current = id || null;
        setActiveWorkspaceId(id || null);
      }
    },
    []
  );

  const clearActiveConversation = useCallback(() => {
    ++transcriptRevisionRef.current;
    activeIdRef.current = null;
    conversationBindingRef.current = { id: null, botId: null, workspaceId: null };
    pendingWorkspaceRef.current = null;
    setIsConversationReady(true);
    setActiveWorkspaceId(null);
    setActiveId(null);
    persistActive(null);
    setMessages([]);
    setActiveBotId(null);
  }, []);

  const loadConversation = useCallback(async (id, openedConversation) => {
    const sameConversation = activeIdRef.current === id;
    if (sameConversation && streamRef.current) return;
    const revision = ++transcriptRevisionRef.current;
    const request = ++transcriptRequestRef.current;
    // Switching conversations during generation cancels the in-flight turn
    // so the stream can never append into the wrong conversation view.
    if (streamRef.current) {
      streamRef.current.cancel();
      streamRef.current.cancelSmoother?.();
      streamRef.current = null;
      setIsGenerating(false);
    }
    activeIdRef.current = id;
    conversationBindingRef.current = { id, botId: undefined, workspaceId: null };
    setIsConversationReady(false);
    pendingWorkspaceRef.current = null;
    if (!sameConversation) setActiveWorkspaceId(null);
    setActiveId(id);
    persistActive(id);
    if (!sameConversation) setMessages([]);
    setError(null);
    try {
      const conv = openedConversation?.conversation_id === id ? openedConversation : await getConversation(id);
      if (activeIdRef.current !== id || revision !== transcriptRevisionRef.current) return;
      // Presentation boundary: stored assistant text is sanitized on load so a
      // conversation persisted before/outside the sanitizer still renders
      // without internal control markers.
      const incoming = sanitizeConversation(conv).messages || [];
      if (request === transcriptRequestRef.current) {
        setMessages(current => sameConversation ? reconcileTranscript(current, incoming) : incoming);
      }
      const workspaceId = conv.bot_id ? null : conv.workspace_id || null;
      conversationBindingRef.current = { id, botId: conv.bot_id || null, workspaceId };
      setIsConversationReady(true);
      setActiveWorkspaceId(workspaceId);
      // The stored binding is authoritative — never inferred client-side.
      setActiveBotId(conv.bot_id || null);
      const fallback = providersRef.current[0];
      setActiveProvider(conv.provider || (!conv.bot_id ? fallback?.id : null));
      setActiveModel(conv.model || (!conv.bot_id ? fallback?.models?.[0] : null));
      pendingWorkspaceRef.current = null;
      return conv;
    } catch (e) {
      if (activeIdRef.current === id && revision === transcriptRevisionRef.current
          && request === transcriptRequestRef.current) {
        setError(e.message);
        if (e.status === 401) setNeedsAuth(true);
        if (e.status === 404) clearActiveConversation();
      }
    }
  }, [clearActiveConversation]);

  // Re-fetch the conversation's messages from the server WITHOUT touching any
  // other state. Used by the Delegated Work poller to reflect a just-relayed
  // terminal result in the open transcript. Never runs while a generation
  // stream is live (that would clobber the streaming bubble) — the caller
  // polls only when idle, and this guards defensively via streamRef.
  const refreshMessages = useCallback(async (id) => {
    const target = id || activeId;
    if (!target || streamRef.current) return;
    const revision = transcriptRevisionRef.current;
    const request = ++transcriptRequestRef.current;
    try {
      // An SSE failure closes only the viewer, not the durable task. Read its
      // status before the transcript so a terminal task can publish its saved
      // reply through the existing conversation recovery path.
      const statuses = new Map();
      await Promise.all(messagesRef.current.filter(m => needsTaskRecovery(m) && m.task?.taskId)
        .map(async m => {
          try {
            const task = await getTask(m.task.taskId);
            statuses.set(m.task.taskId, task.status || 'unknown');
          } catch {
            statuses.set(m.task.taskId, m.task.status === 'failed' ? 'failed' : 'unknown');
          }
        }));
      let incoming = null;
      try {
        const conv = await getConversation(target);
        incoming = sanitizeConversation(conv).messages || [];
      } catch {
        // A transcript read can fail after a successful task-status read.
        // Keep the last visible text and still apply the verified status.
      }
      if (streamRef.current || activeIdRef.current !== target
          || revision !== transcriptRevisionRef.current
          || request !== transcriptRequestRef.current) return;
      setMessages(current => {
        const updated = current.map(m =>
          needsTaskRecovery(m) && statuses.has(m.task?.taskId)
            ? { ...m, task: { ...m.task, status: statuses.get(m.task.taskId) },
                ...(statuses.get(m.task.taskId) === 'failed'
                  ? { connection_interrupted: false, task_recovery: true } : {}) }
            : m);
        return incoming ? reconcileTranscript(updated, incoming) : updated;
      });
      if (incoming?.some(m => messagesRef.current.some(old =>
        ((m.workout_booking || m.workout_pending) && old.id === m.id
          && (old.connection_interrupted || old.workout_pending))
        || (m.coordinator_turn && m.turn_user_id === old.turn_user_id && old.error)))) {
        setError(null);
      }
    } catch {
      /* best-effort: the Delegated Work card still shows the status */
    }
  }, [activeId]);

  // Check immediately after a lost stream; the existing visible-page poll
  // and focus/online boundaries then follow the SAME task without resending.
  const interruptedTasksKey = messages.filter(needsTaskRecovery)
    .map(m => m.task?.taskId).join(',');
  const pendingCoordinator = messages.find(hasPendingCoordinator);
  const pendingCoordinatorId = pendingCoordinator?.coordinator_turn;
  useEffect(() => {
    if (!isGenerating && messagesRef.current.some(needsTaskRecovery)) {
      refreshMessages(activeId);
    }
  }, [activeId, isGenerating, refreshMessages, interruptedTasksKey]);
  useEffect(() => {
    if (!activeId || !pendingCoordinatorId || isGenerating) return;
    refreshMessages(activeId);
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') refreshMessages(activeId);
    }, 2000);
    return () => window.clearInterval(timer);
  }, [activeId, pendingCoordinatorId, isGenerating, refreshMessages]);

  // Completed research can publish a final answer while this page is idle.
  // Re-fetch the active transcript without replacing an in-flight stream.
  useEffect(() => {
    if (!activeId) return;
    let hidden = document.visibilityState !== 'visible';
    const detach = (viewer, recover) => {
      if (streamRef.current !== viewer || activeIdRef.current !== activeId) return;
      recover();
      viewer.cancelSmoother?.();
      viewer.cancel();
      streamRef.current = null;
      setIsGenerating(false);
      refreshMessages(activeId);
    };
    const refresh = (event) => {
      if (document.visibilityState !== 'visible') { hidden = true; return; }
      const viewer = streamRef.current;
      if (viewer && (hidden || event?.type === 'online')) {
        // Release a frozen mobile fetch once its server producer is known.
        if (viewer.coordinatorTurn) detach(viewer, () => viewer.recoverCoordinator(viewer.coordinatorTurn));
        else if (viewer.booking) detach(viewer, viewer.recoverBooking);
        else {
          // Sleep can happen before even the first progress frame arrives.
          // Verify the saved turn identity before detaching that viewer.
          getConversation(activeId).then(conv => {
            const reply = conv.messages?.find(m => m.coordinator_turn && m.turn_user_id === viewer.userId);
            if (reply) detach(viewer, () => viewer.recoverCoordinator(reply.coordinator_turn));
            if (conv.messages?.some(m => m.id === viewer.assistantId
                && (m.workout_pending || m.workout_booking))) detach(viewer, viewer.recoverBooking);
          }).catch(() => {});
        }
      }
      hidden = false;
      refreshMessages(activeId);
    };
    const timer = window.setInterval(refresh, 10000);
    window.addEventListener('focus', refresh);
    window.addEventListener('online', refresh);
    document.addEventListener('visibilitychange', refresh);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('focus', refresh);
      window.removeEventListener('online', refresh);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [activeId, refreshMessages]);

  // Start a conversation, optionally bound to a Bot. botId=null/undefined
  // creates ordinary Kyrex Chat. The server validates and persists the
  // binding. Explicit New Chat creates a new thread; picker navigation uses
  // openBot below and never changes an existing thread's Bot binding.
  const newChat = useCallback(
    async (botId) => {
      const revision = ++transcriptRevisionRef.current;
      const previousReady = conversationBindingRef.current.botId !== undefined;
      setIsConversationReady(false);
      if (streamRef.current) {
        streamRef.current.cancel();
        streamRef.current.cancelSmoother?.();
        streamRef.current = null;
        setIsGenerating(false);
      }
      try {
        const conv = await createConversation(botId || undefined);
        if (revision !== transcriptRevisionRef.current) return null;
        activeIdRef.current = conv.conversation_id;
        conversationBindingRef.current = { id: conv.conversation_id, botId: conv.bot_id || null, workspaceId: null };
        setIsConversationReady(true);
        if (conv.bot_id) pendingWorkspaceRef.current = null;
        setActiveId(conv.conversation_id);
        persistActive(conv.conversation_id);
        setMessages([]);
        setActiveWorkspaceId(conv.bot_id ? null : pendingWorkspaceRef.current);
        setActiveBotId(conv.bot_id || null);
        setActiveProvider(!conv.bot_id ? (providersRef.current[0]?.id || null) : null);
        setActiveModel(!conv.bot_id ? (providersRef.current[0]?.models?.[0] || null) : null);
        setError(null);
        await refreshList();
        return conv;
      } catch (e) {
        if (revision === transcriptRevisionRef.current) {
          setError(e.message); setIsConversationReady(previousReady);
        }
        return null;
      }
    },
    [refreshList]
  );

  const openBot = useCallback(async (botId, beforeSwitch) => {
    if (!botId) return newChat();
    if (conversationBindingRef.current.botId === botId && activeIdRef.current) return;
    const revision = ++transcriptRevisionRef.current;
    const sourceId = activeIdRef.current;
    if (streamRef.current) {
      streamRef.current.cancel(); streamRef.current.cancelSmoother?.();
      streamRef.current = null; setIsGenerating(false);
    }
    setIsConversationReady(false); setError(null);
    try {
      const conv = await openBotConversation(botId);
      if (revision !== transcriptRevisionRef.current || activeIdRef.current !== sourceId) return;
      if (!conv.conversation_id || conv.bot_id !== botId) throw new Error('The Bot conversation could not be verified.');
      if (beforeSwitch) beforeSwitch(conv);
      const loaded = await loadConversation(conv.conversation_id, Array.isArray(conv.messages) ? conv : undefined);
      refreshList({ silent: true });
      return loaded;
    } catch (e) {
      if (revision === transcriptRevisionRef.current && activeIdRef.current === sourceId) {
        setError(e.message);
        setIsConversationReady(conversationBindingRef.current.botId !== undefined);
      }
      return null;
    }
  }, [newChat, loadConversation, refreshList]);

  const removeConversation = useCallback(
    async (id) => {
      if (deletingConversations.current.has(id)) return;
      deletingConversations.current.add(id);
      if (id === activeIdRef.current && streamRef.current) {
        streamRef.current.cancel();
        streamRef.current.cancelSmoother?.();
        streamRef.current = null;
        setIsGenerating(false);
      }
      try {
        await deleteConversation(id);
      } catch (e) {
        if (e.status !== 404) {
          setError(e.message);
          return;
        }
      } finally {
        deletingConversations.current.delete(id);
      }
      setConversations(rows => rows.filter(row => row.conversation_id !== id));
      if (id === activeIdRef.current) clearActiveConversation();
      refreshList({ silent: true });
    },
    [clearActiveConversation, refreshList]
  );

  // Clear the active conversation on refresh if it no longer exists.
  const openHome = useCallback(async (roster, revision) => {
    if (revision !== transcriptRevisionRef.current) return;
    const home = roster?.find(bot => bot.id === homeId && bot.manageable && bot.coordinator);
    if (home?.status !== 'running' || home.available === false) {
      setError('Kyrex is unavailable. Check its status in Bots and try again.');
      return;
    }
    return openBot(homeId);
  }, [homeId, openBot]);

  const bootstrap = useCallback(async () => {
    const linked = new URLSearchParams(window.location.search).get('conversation');
    const stored = readActive();
    const revision = transcriptRevisionRef.current;
    // An explicit link (for example, a review notification) takes priority.
    // Older ordinary chats keep their original bindings in history.
    const restored = stored && !homeId && !linked && !activeIdRef.current ? loadConversation(stored) : null;
    const listRequest = refreshList();
    refreshWorkspaces();
    refreshProviders();
    const rosterRequest = refreshBots();
    const list = await listRequest;
    if (restored) return restored;
    if (activeIdRef.current || revision !== transcriptRevisionRef.current) return;
    if (linked) {
      const target = [linked, !homeId && stored].find(id => id && list.some(c => c.conversation_id === id));
      if (target) return loadConversation(target);
    }
    if (homeId) return openHome(await rosterRequest, revision);
  }, [homeId, refreshList, refreshWorkspaces, refreshProviders, loadConversation, refreshBots, openHome]);

  const changeProvider = useCallback(async (provider, model) => {
    if (!activeId || activeBotId) return;
    try {
      const conv = await updateConversationSettings(activeId, provider, model);
      setActiveProvider(conv.provider || provider);
      setActiveModel(conv.model || model);
    } catch (e) { setError(e.message); }
  }, [activeId, activeBotId]);

  const send = useCallback(
    async (text, files = [], imageRefs = [], explicitLocation = null, expectedConversationId = null) => {
      if (homeId && !activeIdRef.current) return false;
      if (expectedConversationId && expectedConversationId !== activeIdRef.current) return false;
      const trimmed = (text || '').trim() || (files.length ? 'Describe this image and read any relevant visible text.' : '');
      if (!trimmed || isGenerating || messagesRef.current.some(hasPendingCoordinator)) return;
      const binding = conversationBindingRef.current;
      if (activeIdRef.current && (binding.id !== activeIdRef.current || binding.botId === undefined)) {
        setError('Wait for this conversation to load, or reopen it before sending.');
        return;
      }
      if (messagesRef.current.some(m => m.workout_pending)) {
        setError('Your existing workout booking check is still running. Wait for its saved result before sending another request or approval.');
        refreshMessages(activeId);
        return;
      }
      transcriptRevisionRef.current += 1;
      const turnRequestId = newRequestId();

      // Optimistically append the user message.
      const userMsg = {
        id: `turn-${turnRequestId}-user`,
        role: 'user',
        content: trimmed,
        created_at: new Date().toISOString(),
        ...(imageRefs.length ? { images: imageRefs } : {}),
      };

      let targetId = activeIdRef.current;
      if (!targetId) {
        // No active conversation: create one first (existing API contract).
        try {
          const conv = await createConversation();
          targetId = conv.conversation_id;
          activeIdRef.current = targetId;
          conversationBindingRef.current = { id: targetId, botId: conv.bot_id || null, workspaceId: null };
          if (conv.bot_id) pendingWorkspaceRef.current = null;
          setActiveId(targetId);
          persistActive(targetId);
          // The sidebar has its own stale-response guard. Send immediately.
          void refreshList({ silent: true });
        } catch (e) {
          setError(e.message);
          return;
        }
      }

      if (files.length) {
        // Upload against the conversation selected at send, even if the owner
        // switches chats while the upload is in progress.
        setIsGenerating(true);
        try {
          const images = [];
          for (const file of files) images.push(await uploadChatImage(targetId, file));
          userMsg.images = images;
        } catch (e) {
          if (activeIdRef.current === targetId) {
            setError(e.message); setIsGenerating(false);
          }
          return false;
        }
        if (activeIdRef.current !== targetId) {
          return false;
        }
      }
      setMessages((prev) => [...prev, userMsg]);
      setError(null);
      setIsGenerating(true);

      // Assistant placeholder that accumulates streamed text.
      const assistantMsg = {
        id: `turn-${turnRequestId}-assistant`,
        turn_user_id: userMsg.id,
        role: 'assistant',
        content: '',
        created_at: new Date().toISOString(),
        streaming: true,
        task: null,
        events: [],
        approval: null,
      };
      setMessages((prev) => [...prev, assistantMsg]);

      const updateAssistant = (patch) =>
        setMessages((prev) =>
          prev.map((m) => (m.id === assistantMsg.id ? { ...m, ...patch } : m))
        );
      let durableTaskId = null;
      let coordinatorId = null;
      let bookingTurn = false;
      let bookingDetached = false;
      const isSavedBooking = async () => {
        if (bookingTurn) return true;
        try {
          const conv = await getConversation(targetId);
          bookingTurn = Boolean(conv.messages?.some(m => m.id === assistantMsg.id
            && (m.workout_pending || m.workout_booking)));
        } catch { /* Preserve the transport error until a later read succeeds. */ }
        return bookingTurn;
      };
      const recoverBooking = () => {
        bookingDetached = true;
        updateAssistant({ streaming: false, error: null, cancelled: false,
          connection_interrupted: true, task: null, approval: null,
          workout_pending: {},
          content: 'Checking the existing workout booking. Reopen this conversation for its saved result; do not resend the request or approval.' });
        setError(null);
      };
      const recoverTask = (content) => updateAssistant({
        ...(typeof content === 'string' ? { content } : {}),
        streaming: false,
        error: null,
        connection_interrupted: true,
        task: { taskId: durableTaskId, status: 'unknown' },
      });
      const recoverCoordinator = (id) => {
        coordinatorId = id;
        updateAssistant({ streaming: false, cancelled: false, error: null, approval: null,
          coordinator_turn: id, coordinator_status: 'running', task: { taskId: id, status: 'running' } });
        if (activeIdRef.current === targetId) setError(null);
      };
      const findCoordinator = async () => {
        if (coordinatorId) return coordinatorId;
        try {
          const conv = await getConversation(targetId);
          return conv.messages?.find(m => m.coordinator_turn && m.turn_user_id === userMsg.id)?.coordinator_turn;
        } catch { return null; }
      };

      const smoother = createTextStreamSmoother((content) => {
        updateAssistant({ content });
      });

      // Bot authority comes from the stored conversation, never the visible
      // picker or a workspace selected for another conversation.
      let bindingForTurn = conversationBindingRef.current;
      const wsForTurn = bindingForTurn.botId ? null
        : bindingForTurn.workspaceId || pendingWorkspaceRef.current || null;
      let workspaceConfirmed = false;
      const locationAbort = new AbortController();
      streamRef.current = { cancel: () => locationAbort.abort(), requestId: turnRequestId,
        assistantId: assistantMsg.id, cancelSmoother: () => smoother.cancel() };
      const deviceLocation = await locationForMessage(trimmed, explicitLocation, { signal: locationAbort.signal });
      if (locationAbort.signal.aborted || activeIdRef.current !== targetId) {
        updateAssistant({ streaming: false, cancelled: true });
        if (activeIdRef.current === targetId) { streamRef.current = null; setIsGenerating(false); }
        return false;
      }
      const { stream, cancel, requestId } = streamChat(
        targetId, trimmed, turnRequestId, wsForTurn || undefined, userMsg.images?.map(image => image.id), deviceLocation);
      streamRef.current = {
        cancel, requestId, assistantId: assistantMsg.id, userId: userMsg.id,
        cancelSmoother: () => smoother.cancel(),
        recoverBooking, recoverCoordinator,
      };

      try {
        const { full, terminal } = await consumeStream(stream, {
          onConversation: (cid) => {
            // Server-created conversation (first message, no id sent):
            // adopt the id so sidebar/refresh stay consistent.
            if (cid && cid !== targetId && conversationBindingRef.current === bindingForTurn) {
              targetId = cid;
              activeIdRef.current = cid;
              bindingForTurn = { ...bindingForTurn, id: cid };
              conversationBindingRef.current = bindingForTurn;
              setActiveId(cid);
              persistActive(cid);
              refreshList();
            }
          },
          onDelta: (delta) => {
            smoother.push(delta);
          },
          onDone: (t) => {
            // If an intermediate stream frame set the page-level error but
            // the authoritative terminal frame is successful, clear the
            // stale banner along with the message-level error.
            setError(null);
            // Authoritative final text — replaces accumulated deltas so the
            // response is never duplicated or truncated.
            smoother.finish(t.content, (content) => {
              updateAssistant({
                content,
                streaming: false,
                error: null,
                cancelled: false,
                approval: null,
              });
            });
          },
          onCancelled: (t) => {
            smoother.finish(t.content, (content) => {
              updateAssistant({
                content,
                streaming: false,
                cancelled: true,
                approval: null,
              });
            });
          },
          onError: (t) => {
            smoother.cancel();
            updateAssistant({ error: t.message, streaming: false, approval: null });
            setError(t.message);
          },
          onMessageSend: (event) => { updateAssistant({ message_send: { id: event.send_id } }); },
          onEmailDraft: (event) => { updateAssistant({ email_draft: { id: event.draft_id } }); },
          onCoordinatorTurn: (id) => {
            coordinatorId = id;
            if (streamRef.current?.requestId === requestId) streamRef.current.coordinatorTurn = id;
          },
          onTask: (t) => {
            durableTaskId = t.task_id || durableTaskId;
            updateAssistant({
              task: { taskId: t.task_id, status: t.status },
              persisted_id: `task-${t.task_id}-result`,
              ...(t.developer_result ? { developer_result: true } : {}),
            });
          },
          onProgress: (p) => {
            if (p.workout_booking) {
              bookingTurn = true;
              if (streamRef.current?.requestId === requestId) streamRef.current.booking = true;
            }
            setMessages((prev) =>
              prev.map((m) =>
                m.id === assistantMsg.id
                  ? { ...m, events: [...(m.events || []), { kind: 'progress', payload: p }].slice(-100) }
                  : m
              )
            );
          },
          onWorkoutReport: (report) => { updateAssistant({ workout_report: report }); },
          onSleepReport: (report) => { updateAssistant({ sleep_report: report }); },
          onApprovalRequest: (req) => {
            setMessages((prev) =>
              prev.map((m) =>
                m.id === assistantMsg.id
                  ? {
                      ...m,
                      approval: req,
                      events: [...(m.events || []), { kind: 'approval_request', ...req }],
                    }
                  : m
              )
            );
          },
          onApprovalResult: (res) => {
            setMessages((prev) =>
              prev.map((m) =>
                m.id === assistantMsg.id
                  ? {
                      ...m,
                      approval: null,
                      events: [...(m.events || []), { kind: 'approval_result', ...res }],
                    }
                  : m
              )
            );
          },
        });
        await smoother.whenIdle();

        // Writable Bot tasks complete through the durable-task stream, which
        // emits a terminal done frame rather than incremental text. Apply it
        // here so the placeholder never remains in the typing state.
        if (terminal.kind === 'done') {
          workspaceConfirmed = true;
          setError(null);
          updateAssistant({
            content: terminal.content || sanitizeAssistantText(full),
            ...(terminal.developer_result ? { developer_result: true, events: terminal.events } : {}),
            ...(terminal.developer_has_changes ? { developer_has_changes: true } : {}),
            ...(terminal.developer_verification ? { developer_verification: terminal.developer_verification } : {}),
            ...(terminal.workout_report ? { workout_report: terminal.workout_report } : {}),
            ...(terminal.sleep_report ? { sleep_report: terminal.sleep_report } : {}),
            ...(terminal.email_draft ? { email_draft: terminal.email_draft } : {}),
            ...(terminal.gmail_cleanup ? { gmail_cleanup: terminal.gmail_cleanup } : {}),
            ...(terminal.gmail_forwarding ? { gmail_forwarding: terminal.gmail_forwarding } : {}),
            ...(terminal.local_project ? { local_project: terminal.local_project } : {}),
            ...(terminal.browser_visit ? { browser_visit: terminal.browser_visit } : {}),
            ...(terminal.maps_route ? { maps_route: terminal.maps_route } : {}),
            ...(terminal.budget_worksheet ? { budget_worksheet: terminal.budget_worksheet } : {}),
            ...(terminal.message_draft ? { message_draft: terminal.message_draft, persisted_id: terminal.persisted_id } : {}),
            streaming: false,
            error: null,
            cancelled: false,
            approval: null,
            task: null,
          });
        } else
        // Local transport abort fallback (e.g. cancel POST raced the stream):
        // preserve the partial text exactly like a server-side cancellation.
        if (terminal.kind === 'aborted' || terminal.kind === 'cancelled') {
          if (terminal.kind === 'aborted' && coordinatorId) recoverCoordinator(coordinatorId);
          else if (bookingDetached) recoverBooking();
          else updateAssistant({
            content: terminal.content || sanitizeAssistantText(full),
            streaming: false,
            cancelled: true,
            task: null,
            approval: null,
          });
        } else if (terminal.kind === 'error') {
          smoother.cancel();
          const accepted = terminal.transport && await findCoordinator();
          if (accepted) recoverCoordinator(accepted);
          else if (durableTaskId && terminal.task_id === durableTaskId && terminal.task_status === 'failed') {
            // An executor failure is authoritative, unlike a broken viewer.
            // Fetch the saved result without submitting another repository task.
            updateAssistant({ content: full, streaming: false, approval: null,
              ...(terminal.developer_result ? { developer_result: true, events: terminal.events } : {}),
              ...(terminal.developer_verification ? { developer_verification: terminal.developer_verification } : {}),
              error: terminal.message || 'Task failed', connection_interrupted: false,
              task_recovery: true, task: { taskId: durableTaskId, status: 'failed' } });
          } else if (durableTaskId) recoverTask(full);
          else if (await isSavedBooking()) recoverBooking();
          else {
            updateAssistant({
              content: full,
              streaming: false,
              ...(coordinatorId ? { coordinator_turn: coordinatorId, coordinator_status: 'failed' } : {}),
              error: terminal.message || 'Stream error',
            });
            setError(terminal.message || 'Stream error');
          }
        }
      } catch (err) {
        smoother.cancel();
        const accepted = await findCoordinator();
        if (accepted) recoverCoordinator(accepted);
        else if (await isSavedBooking()) recoverBooking();
        else if (durableTaskId) recoverTask();
        else {
          updateAssistant({
            error: err?.message || 'Generation failed',
            streaming: false,
          });
          setError(err?.message || 'Generation failed');
          if (err?.status === 401) setNeedsAuth(true);
        }
      } finally {
        if (!streamRef.current || streamRef.current.requestId === requestId) {
          streamRef.current = null;
          setIsGenerating(false);
        }
        // Adopt a successful ordinary-chat binding only in its original
        // conversation. Failed or superseded turns cannot restore a stale
        // workspace over a newly selected Bot or a newer attachment.
        if (wsForTurn && workspaceConfirmed && activeIdRef.current === targetId
            && conversationBindingRef.current === bindingForTurn) {
          conversationBindingRef.current = { ...bindingForTurn, workspaceId: wsForTurn };
          setActiveWorkspaceId(wsForTurn);
          pendingWorkspaceRef.current = null;
        }
        // Refresh list metadata only (title/order). Messages are NOT refetched
        // wholesale — that would replace streamed content and can duplicate
        // the final assistant response.
        refreshList({ silent: true });
        // Turn boundary: refresh the Bot roster too, so a Bot created/deleted
        // while this turn ran is reflected in the picker and sidebar at once.
        refreshBots();
      }
    },
    [homeId, activeId, isGenerating, refreshList, refreshBots, refreshMessages]
  );

  const shortcutRunning = useRef(false);
  async function runOverwatcherShortcut(prompt, configuredId, composerEmpty) {
    if (shortcutRunning.current || !isConversationReady || isGenerating || streamRef.current) return;
    // The account's setup points at its Overwatcher. A display name alone
    // never makes a shared, paused or unrelated Bot a valid destination.
    const owned = bots.filter(bot => bot.coordinator && bot.manageable);
    const target = configuredId ? owned.find(bot => bot.id === configuredId)
      : owned.length === 1 ? owned[0] : null;
    if (!target?.id || target.status !== 'running' || target.available === false) {
      setError('Kyrex is unavailable. Check its status in Bots and try again.');
      return;
    }
    const draftWarning = 'Finish or clear your draft before using this shortcut.';
    if (!composerEmpty()) { setError(draftWarning); return; }

    shortcutRunning.current = true;
    try {
      let id = activeIdRef.current;
      if (!id || conversationBindingRef.current.botId !== target.id) {
        const opened = await openBot(target.id, conv => {
          if (!composerEmpty()) throw new Error(draftWarning);
          if (!Array.isArray(conv.messages) || conv.conversation_id === id) {
            throw new Error('Could not verify the Kyrex conversation. Try again.');
          }
        });
        if (!opened) return; // Opening failed, or navigation superseded the tap.
        id = opened.conversation_id;
        // React may not have committed the new transcript when openBot resolves.
        if (opened.messages.some(m => hasPendingCoordinator(m) || m.workout_pending)) {
          setError('Kyrex is still working. Try this shortcut when it finishes.');
          return;
        }
      }
      const binding = conversationBindingRef.current;
      if (!id || binding.id !== id || binding.botId !== target.id || streamRef.current) return;
      await send(prompt, [], [], null, id);
    } finally {
      shortcutRunning.current = false;
    }
  }

  const stop = useCallback(async () => {
    const s = streamRef.current;
    if (!s) {
      const pending = messagesRef.current.find(hasPendingCoordinator);
      if (pending) await cancelTask(pending.coordinator_turn).catch(err => setError(err.message));
      return;
    }
    streamRef.current = null;
    // Ask the server to cancel the in-flight generation by request_id.
    // The stream then emits its `cancelled` terminal frame carrying the
    // partial text; the UI preserves it and re-enables the composer.
    // Safety net: if the terminal frame is somehow not delivered, abort the
    // transport locally even while the cancellation POST is stalled.
    setTimeout(() => {
      try {
        s.cancel();
      } catch {
        /* noop */
      }
    }, 1500);
    await cancelChat(s.requestId).catch(() => {});
  }, []);

  // Retry: re-send the last user message (its failed assistant bubble is
  // replaced). Only offered when the trailing assistant message errored.
  // Approve/deny a pending Bot-task approval. The reply is recorded against
  // the exact task (server-scoped by task_id + chat ownership) so it can
  // never resolve a different Bot's or conversation's approval.
  const respondApproval = useCallback(async (taskId, text, assistantId) => {
    if (!taskId || !text) return;
    try {
      await respondTaskApi(taskId, text);
      setMessages((prev) =>
        prev.map((m) =>
          m.id === assistantId ? { ...m, approval: null } : m
        )
      );
    } catch (e) {
      setError(e.message);
    }
  }, []);

  const retry = useCallback(() => {
    if (isGenerating) return;
    const lastUser = [...messages].reverse().find((m) => m.role === 'user');
    const lastAssistant = [...messages].reverse().find(
      (m) => m.role === 'assistant'
    );
    if (lastAssistant?.coordinator_turn || needsTaskRecovery(lastAssistant)) {
      return refreshMessages(activeId);
    }
    if (!lastUser || !lastAssistant || !lastAssistant.error) return;
    setMessages((prev) => prev.filter((m) => m.id !== lastAssistant.id));
    send(lastUser.content, [], lastUser.images || []).catch(() => {});
  }, [messages, isGenerating, send, refreshMessages, activeId]);

  const dismissError = useCallback(() => setError(null), []);

  return {
    conversations,
    activeId,
    messages,
    isGenerating,
    isConversationReady: isConversationReady && (!homeId || Boolean(activeId)),
    error,
    needsAuth,
    workspaces,
    activeWorkspaceId,
    attachWorkspace,
    refreshWorkspaces,
    bots,
    activeBotId,
    providers,
    refreshProviders,
    activeProvider,
    activeModel,
    changeProvider,
    refreshBots,
    setActiveId,
    loadConversation,
    refreshMessages,
    newChat,
    openBot,
    runOverwatcherShortcut,
    removeConversation,
    send,
    stop,
    pendingCoordinator: Boolean(pendingCoordinator),
    retry,
    respondApproval,
    refreshList,
    bootstrap,
    reopenHome: async () => {
      const revision = transcriptRevisionRef.current;
      return openHome(await refreshBots(), revision);
    },
    dismissError,
  };
}

