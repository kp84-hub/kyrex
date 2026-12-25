import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useChat } from './hooks/useChat.js';
import { useAppInstall } from './hooks/useAppInstall.js';
import Sidebar from './components/Sidebar.jsx';
import ChatHeader from './components/ChatHeader.jsx';
import BudgetWorksheet from './components/BudgetWorksheet.jsx';
import KbotHeader from './components/KbotHeader.jsx';
import { isKbotSurface, kbotPhase } from './lib/kbotSurface.js';
import './Kbot.css';
import MessageList from './components/MessageList.jsx';
import Composer from './components/Composer.jsx';
import VoiceControls from './components/VoiceControls.jsx';
import NotificationCenter from './components/NotificationCenter.jsx';
import './Voice.css';
import ProviderSettings from './components/ProviderSettings.jsx';
import Onboarding from './components/Onboarding.jsx';
import ConnectionsSettings from './components/ConnectionsSettings.jsx';
import BotSettings from './components/BotSettings.jsx';
import DelegatedWork from './components/DelegatedWork.jsx';
import DeveloperChanges from './components/DeveloperChanges.jsx';
import Level6PreviewActions from './components/Level6PreviewActions.jsx';
import { approveDelegatedTask, cancelTask, developerWorkspace, fetchDelegations, respondTask, onboardingRequest, replyToDelegatedTask } from './lib/api.js';
import { delegationsNeedPolling, hasDeveloperTarget } from './lib/delegations.js';

import {
  activeSubscriptions,
  buildActivityLines,
  isActiveActivity,
  isTerminalActivity,
} from './lib/activeWork.js';
import { useLiveActivity } from './hooks/useLiveActivity.js';
import { latestProgressStage, mergeDeveloperProgress } from './lib/progress.js';

export default function App() {
  const kbotMode = isKbotSurface();
  const [voicePhase, setVoicePhase] = useState('stopped');
  const [voiceAnchor, setVoiceAnchor] = useState(null);
  const installState = useAppInstall();
  const [setup, setSetup] = useState(null), [setupError, setSetupError] = useState('');
  const homeId = setup?.bot_id || null;
  const booted = useRef(false);
  const {
    conversations,
    activeId,
    messages,
    isGenerating,
    isConversationReady,
    error,
    needsAuth,
    loadConversation,
    refreshMessages,
    refreshList,
    newChat,
    openBot,
    runOverwatcherShortcut,
    removeConversation,
    send,
    stop,
    pendingCoordinator,
    retry,
    respondApproval,
    bootstrap, reopenHome,
    dismissError,
    workspaces,
    activeWorkspaceId,
    attachWorkspace,
    bots,
    activeBotId,
    refreshBots,
    providers,
    refreshProviders,
    activeProvider,
    activeModel,
    changeProvider,
  } = useChat(homeId);

  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [botsOpen, setBotsOpen] = useState(false);
  const [connectionsOpen, setConnectionsOpen] = useState(false);
  const [workspaceContext, setWorkspaceContext] = useState(null);
  const [workspaceReview, setWorkspaceReview] = useState(null);
  const [worksheetConversation, setWorksheetConversation] = useState(null);
  const [suggestionFocus, setSuggestionFocus] = useState(null);
  const activeConv = conversations.find(c => c.conversation_id === activeId);
  const budgetConversation = activeConv?.automation === 'budget-worksheet';
  const previewConversation = activeConv?.automation === 'level6-weekly-preview';
  const worksheetOpen = budgetConversation && worksheetConversation === activeId;
  const [setupLoading, setSetupLoading] = useState(true);
  const refreshSetup = useCallback(async () => {
    setSetupLoading(true); setSetupError('');
    try {
      const value = await onboardingRequest();
      if (typeof value.required !== 'boolean') throw new Error('Setup status could not be verified. Try again.');
      setSetup(value);
    } catch (e) { setSetupError(e.status === 401 ? 'Sign in to set up Kyrex.' : e.message); }
    finally { setSetupLoading(false); }
  }, []);
  useEffect(() => { refreshSetup(); }, [refreshSetup]);
  const setupRequired = setupLoading || Boolean(setupError) || setup?.required !== false;
  const finishSetup = async next => {
    booted.current = true;
    await Promise.all([refreshProviders(), refreshBots(), refreshList({ silent: true })]);
    if (next.conversation_id) await loadConversation(next.conversation_id);
    else if (next.bot_id) await openBot(next.bot_id);
  };
  // Read-only "Delegated work" rows for the active conversation. Refreshed when
  // the conversation changes, when a turn finishes, and — while any delegation
  // is still NON-TERMINAL — by a bounded poll, so a target that finishes while
  // the conversation sits idle still moves the card to its final result. The
  // poll stops as soon as every delegation is terminal (no idle refresh loop).
  const [delegations, setDelegations] = useState([]);
  const promptRef = useRef(null);
  const voiceRelay = useRef(null);
  const [replyRefresh, setReplyRefresh] = useState(0);
  const deferredDelegationRefresh = useRef(null);
  const knownTargetThreads = useRef(new Set());

  useEffect(() => {
    let cancelled = false;
    let timer = null;
    let retries = 0;

    const load = async () => {
      if (!activeId) {
        setDelegations([]);
        return;
      }
      try {
        const { delegations: rows, relayed } = await fetchDelegations(activeId);
        if (cancelled) return;
        retries = 0;
        setDelegations(rows);
        voiceRelay.current?.(activeId, relayed || [], rows);
        const newThreads = rows.filter(d => d.target_conversation_id
          && !knownTargetThreads.current.has(d.target_conversation_id));
        if (newThreads.length) {
          newThreads.forEach(d => knownTargetThreads.current.add(d.target_conversation_id));
          refreshList({ silent: true });
        }
        if (relayed?.length && isGenerating) deferredDelegationRefresh.current = activeId;
        // A terminal result was just relayed into the stored conversation:
        // reflect it in the open transcript (never while a turn is streaming).
        if (!isGenerating && (relayed?.length || deferredDelegationRefresh.current === activeId)) {
          deferredDelegationRefresh.current = null;
          refreshMessages(activeId);
        }
        // Cards keep following the target even while the coordinator streams.
        // Transcript refresh still waits for that turn to finish.
        if (delegationsNeedPolling(rows) && !cancelled) {
          timer = setTimeout(load, 2500);
        }
      } catch {
        if (!cancelled && retries++ < 2) timer = setTimeout(load, retries * 2500);
        else if (!cancelled) setDelegations([]);
      }
    };

    load();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [activeId, isGenerating, refreshMessages, refreshList, replyRefresh]);

  const replyToResearch = async (delegationId, taskId, requestId, text) => {
    const reply = await replyToDelegatedTask(activeId, delegationId, taskId, requestId, text);
    setDelegations(rows => rows.map(row => row.delegation_id === delegationId
      ? { ...row, task_replies: [...(row.task_replies || []).filter(item => item.id !== reply.id), reply] }
      : row));
    setReplyRefresh(value => value + 1);
  };

  const respondDelegatedApproval = async (taskId, text, approvalId) => {
    await respondTask(taskId, text, approvalId);
    // Remove stale controls immediately; bounded polling supplies the next
    // durable state without fabricating success.
    setDelegations((rows) => rows.map((row) =>
      row && row.task_id === taskId ? { ...row, approval: null } : row
    ));
  };

  // Delegated T2 Approve: the backend resolves THIS task's stored approval
  // token host-side, so no token is ever sent from (or returned to) the client.
  const approveDelegated = async (taskId, approvalId) => {
    await approveDelegatedTask(taskId, approvalId);
    setDelegations((rows) => rows.map((row) =>
      row && row.task_id === taskId ? { ...row, approval: null } : row
    ));
  };


  const cancelDelegatedTask = async (taskId) => {
    const result = await cancelTask(taskId);
    // Reflect the server's authoritative immediate state. A queued task becomes
    // cancelled immediately; running/approval work may remain active briefly
    // while the worker observes the cancellation request.
    setDelegations((rows) => rows.map((row) =>
      row && row.task_id === taskId
        ? { ...row, status: result.status || row.status, approval: null }
        : row
    ));
  };

  useEffect(() => {
    if (new URLSearchParams(window.location.search).get('settings') === 'voice') setConnectionsOpen(true);
    if (new URLSearchParams(window.location.search).get('settings') === 'budget') setSettingsOpen(true);
  }, []);

  // Wait for the account's coordinator ID. A settings refresh must not
  // interrupt a specialist chat or reopen a previously viewed notification.
  useEffect(() => {
    if (setupRequired || booted.current) return;
    booted.current = true;
    bootstrap();
  }, [bootstrap, setupRequired]);

  // Only presentation changes. Tasks, memory, reviews and replies continue
  // to use the original coordinator and its server-side conversation.
  const home = homeId && bots.find(bot => bot.id === homeId);
  const chatBots = homeId ? [
    { ...(home || { id: homeId, available: false }), name: 'Kyrex', isHome: true },
    ...bots.filter(bot => bot.id !== homeId),
  ] : bots;
  const selectedBot = activeBotId || (!activeId ? homeId : null);

  // Selecting a conversation also closes the mobile drawer.
  const selectConversation = (id) => {
    loadConversation(id);
    setSidebarOpen(false);
  };

  const openBudgetWorksheet = async (id) => {
    if (id !== activeId && !(await loadConversation(id))) return;
    await refreshList({ silent: true });
    setWorksheetConversation(id);
    setSidebarOpen(false);
  };

  // A fresh view keeps the coordinator binding, pending work and transcript intact.
  const [hiddenHistory, setHiddenHistory] = useState(null);
  useEffect(() => { setHiddenHistory(null); }, [activeId]);
  const coordinator = chatBots.find(bot => bot.id === activeBotId && bot.coordinator && bot.manageable);
  const freshView = coordinator && hiddenHistory?.id === activeId && hiddenHistory;
  const toggleHistory = () => {
    setHiddenHistory(freshView ? null : {
      id: activeId, ids: new Set(messages.map(m => m.id).filter(Boolean)),
    });
    setSidebarOpen(false);
  };

  const startNewChat = async () => {
    if (setupRequired) return;
    if (homeId) await reopenHome();
    else await newChat();
    setSidebarOpen(false);
  };

  // Bot selection reopens its latest conversation; New Chat stays explicit.
  const openSelectedBot = async (botId) => {
    if (setupRequired) return;
    setSidebarOpen(false);
    await openBot(botId);
  };

  // ── Sidebar active-work line ───────────────────────────────────────────
  // One concise, visually secondary line per open bot chat, derived
  // from durable task/delegation state plus the latest SSE/Flux progress
  // stage. No polling is added: background tasks
  // are followed over the existing Flux event stream, and the active turn
  // reuses chat state already in memory.
  const currentDelegations = delegations.filter(d =>
    d && (!d.parent_conversation_id || d.parent_conversation_id === activeId));
  const pending = currentDelegations.find(d => isActiveActivity(d.status));
  const targetTask = messages.findLast(m => m.developer_result && m.durable_active
    && isActiveActivity(m.task?.status))?.task;
  const activitySubs = activeSubscriptions(conversations);
  const liveTask = pending?.task_id && hasDeveloperTarget(pending) ? { taskId: pending.task_id, status: pending.status }
    : targetTask;
  if (activeId && liveTask?.taskId && !activitySubs.some(s => s.conversationId === activeId && s.taskId === liveTask.taskId)) {
    const index = activitySubs.findIndex(s => s.conversationId === activeId);
    const subscription = { conversationId: activeId, taskId: liveTask.taskId,
      activity: { status: liveTask.status } };
    if (index < 0) activitySubs.push(subscription);
    else activitySubs[index] = subscription;
  }
  const liveFlux = useLiveActivity(activitySubs);
  const targetActivity = liveFlux[activeId];
  useEffect(() => {
    if (targetActivity && (isTerminalActivity(targetActivity.status)
      || targetActivity.status === 'awaiting_approval')) {
      refreshMessages(activeId);
    }
  }, [activeId, targetActivity?.task_id, targetActivity?.status, refreshMessages]);

  const transcript = previewConversation
    ? messages.filter(message => !message.superseded_level6_preview)
    : messages;
  const displayed = freshView ? transcript.filter(m => !freshView.ids.has(m.id)
    || m.durable_active || m.delegated_active || m.streaming || m.approval
    || m.task || m.coordinator_status === 'running') : transcript;
  const visibleMessages = displayed.map(message => {
    if (!(message.durable_active || message.delegated_active)
      || message.task?.taskId !== targetActivity?.task_id) return message;
    let events = message.events || [];
    const stage = targetActivity.progress_update;
    if (message.developer_result && targetActivity.developer_progress?.length) {
      events = mergeDeveloperProgress(events, targetActivity.developer_progress);
    } else if (stage && stage !== latestProgressStage(events)) {
      events = [...events, { kind: 'progress', payload: { stage } }].slice(-100);
    }
    return { ...message, task: { ...message.task, status: targetActivity.status }, events };
  });
  const liveDelegations = currentDelegations.map(d => {
    if (!targetActivity || targetActivity.task_id !== d.task_id || isTerminalActivity(d.status)) return d;
    return { ...d, status: targetActivity.status,
      progress: targetActivity.progress_update
        ? [{ stage: targetActivity.progress_update }] : d.progress };
  });
  const deliveredNotices = new Set(messages.map(m => m.source_message_id || m.id));
  const visibleDelegatedWork = liveDelegations.flatMap(d => {
    if (!hasDeveloperTarget(d)) return [d];
    if (isTerminalActivity(d.status) && deliveredNotices.has(`delegation-${d.delegation_id}-result`)) return [];
    return [d];
  });
  const reviewBot = bots.find(bot => bot.id === activeBotId && (bot.repository_available === true
    || (bot.repository_available === undefined && bot.role?.id === 'developer')));
  const starterAgent = budgetConversation ? 'budget' : reviewBot ? 'developer'
    : activeBotId && !coordinator ? 'custom' : null;
  function handleStarter(prompt) {
    if (starterAgent) return promptRef.current?.fill(prompt);
    return runOverwatcherShortcut(prompt, setup?.bot_id, () => promptRef.current?.isEmpty());
  }
  const lastDeveloperResult = messages.findLast(message => message.developer_result && !message.streaming
    && !isActiveActivity(message.task?.status) && message.content);
  useEffect(() => {
    if (!reviewBot || kbotMode || setupRequired || botsOpen || connectionsOpen || settingsOpen) return;
    const controller = new AbortController();
    developerWorkspace(reviewBot.id, { signal: controller.signal }).then(context => {
      if (!controller.signal.aborted) setWorkspaceContext({ botId: reviewBot.id, context });
    }).catch(() => {
      if (!controller.signal.aborted) setWorkspaceContext(null);
    });
    return () => controller.abort();
  }, [reviewBot, kbotMode, setupRequired, botsOpen, connectionsOpen, settingsOpen,
    isGenerating, lastDeveloperResult?.id]);
  useEffect(() => { setWorkspaceReview(null); }, [activeId, activeBotId]);
  const openWorkspaceReview = report => setWorkspaceReview({ conversationId: activeId, botId: reviewBot.id, report });

  const activeIsBot = Boolean(activeConv && activeConv.bot_id);

  // Immediate, reactive state for the ACTIVE conversation, so the line shows
  // during the turn (before the next list refresh): the delegations already
  // fetched for it, else the in-flight Bot task whose text is the user's own
  // (owner-typed) message. `undefined` defers to the durable descriptor.
  const activeActivity = (() => {
    if (!activeId || !activeIsBot) return undefined;
    if (pending) {
      const live = liveDelegations.find(d => d.delegation_id === pending.delegation_id) || pending;
      return {
        kind: 'delegation',
        status: live.status,
        task_id: pending.task_id,
        delegation_id: pending.delegation_id,
        target_bot_id: pending.target_bot_id,
        text: pending.text,
        progress_update: latestProgressStage((live.progress || []).map(payload => ({ kind: 'progress', payload }))),
      };
    }
    if (isGenerating) {
      const lastUser = [...messages].reverse().find((m) => m.role === 'user');
      const lastAssistant = [...messages].reverse().find((m) => m.role === 'assistant');
      return {
        kind: 'task',
        status: lastAssistant?.approval || lastAssistant?.task?.status === 'awaiting_approval'
          ? 'awaiting_approval' : 'running',
        task_id: lastAssistant?.task?.taskId,
        text: lastUser ? lastUser.content : '',
        progress_update: latestProgressStage(lastAssistant?.events),
      };
    }
    // Delegations for this conversation all settled → clear the line now,
    // without waiting for the next list refresh.
    if (currentDelegations.length > 0) return null;
    return undefined;
  })();

  const live = { ...liveFlux };
  if (activeId && activeActivity !== undefined) live[activeId] = activeActivity;
  const activityLines = buildActivityLines(conversations, { bots, live });

  const phase = setupRequired || needsAuth ? 'idle' : kbotPhase(voicePhase, isGenerating, visibleMessages.at(-1));
  const headerActivity = Object.prototype.hasOwnProperty.call(live, activeId) ? live[activeId] : activeConv?.activity;
  const headerWorking = !setupRequired && !needsAuth && headerActivity?.status !== 'awaiting_approval'
    && (isGenerating || ['queued', 'running'].includes(headerActivity?.status)
      || ['thinking', 'replying', 'speaking'].includes(phase));
  useEffect(() => {
    if (!kbotMode) return undefined;
    const previous = document.title;
    document.documentElement.dataset.kbot = 'true';
    return () => { delete document.documentElement.dataset.kbot; document.title = previous; };
  }, [kbotMode]);
  useEffect(() => { if (kbotMode) document.title = `Kbot|${phase}`; }, [kbotMode, phase]);

  const notificationControls = !setupRequired && !needsAuth && <NotificationCenter compact={kbotMode} onOpenConversation={async (cid, suggestion) => {
    setSettingsOpen(false); setBotsOpen(false); setConnectionsOpen(false); setSidebarOpen(false);
    setHiddenHistory(null);
    await refreshList({ silent: true });
    const conversation = await loadConversation(cid);
    if (suggestion && conversation?.conversation_id === cid) setSuggestionFocus({ cid, id: suggestion });
  }} />;

  return (
    <div className={kbotMode ? 'app kbot-app' : 'app'} data-phase={kbotMode ? phase : undefined}>
      <Sidebar
        conversations={conversations}
        activeId={activeId}
        onSelect={selectConversation}
        onNew={homeId && activeBotId === homeId ? null : startNewChat}
        homeId={homeId}
        coordinatorName={coordinator?.name}
        historyHidden={Boolean(freshView)}
        onToggleHistory={isConversationReady && !isGenerating && !pendingCoordinator
          && !worksheetOpen && !previewConversation ? toggleHistory : null}
        onOpenBot={async botId => { await openBot(botId); setSidebarOpen(false); }}
        onDelete={removeConversation}
        onSettings={() => { setSettingsOpen(true); setBotsOpen(false); setConnectionsOpen(false); setSidebarOpen(false); }}
        onBots={() => { setBotsOpen(true); setSettingsOpen(false); setConnectionsOpen(false); setSidebarOpen(false); }}
        onConnections={() => { setConnectionsOpen(true); setSettingsOpen(false); setBotsOpen(false); setSidebarOpen(false); }}
        bots={chatBots}
        activityLines={activityLines}
        open={sidebarOpen}
      />
      <div
        className={`backdrop ${sidebarOpen ? 'visible' : ''}`}
        onClick={() => setSidebarOpen(false)}
        aria-hidden="true"
      />
      <main className="main">
        {kbotMode ? <KbotHeader phase={phase}
          bots={chatBots}
          activeBotId={selectedBot}
          onSelectBot={openSelectedBot}
          botPickerDisabled={setupRequired || needsAuth}
          botName={chatBots.find(bot => bot.id === activeBotId)?.name || (activeBotId ? activeBotId : 'Kyrex')}
          conversationId={activeId}
          onHistory={() => setSidebarOpen(value => !value)} /> : <ChatHeader
          onToggleSidebar={() => setSidebarOpen((o) => !o)}
          bots={chatBots}
          activeBotId={selectedBot}
          onSelectBot={openSelectedBot}
          notificationControls={notificationControls}
          isWorking={headerWorking}
          developerWorkspace={reviewBot && !setupRequired && !botsOpen && !connectionsOpen && !settingsOpen
            && workspaceContext?.botId === reviewBot.id ? workspaceContext.context : null}
          onReviewDeveloperChanges={() => openWorkspaceReview(lastDeveloperResult?.content)}
        />}
        {!setupRequired && <VoiceControls voiceRelay={voiceRelay} activeId={activeId} disabled={needsAuth} compact={kbotMode} triggerContainer={voiceAnchor}
          onPhaseChange={kbotMode ? setVoicePhase : undefined}
          onConversation={async cid => {
            setHiddenHistory(null);
            refreshList({ silent: true });
            if (cid !== activeId) await loadConversation(cid);
          }}
          onResult={async cid => { setReplyRefresh(value => value + 1); await refreshList({ silent: true }); refreshMessages(cid); }} />}
        {kbotMode && notificationControls}
        {/* Provider configuration errors are surfaced through this banner.
            Provider configuration and workspace attachment are distinct
            states; provider-only must never be labelled “Engine ready”. */}
        {error && (
          <div className="banner" role="alert">
            <span className="banner-text">{error}</span>
            {needsAuth && (
              <a className="banner-link" href="/auth/login">
                Sign in with GitHub
              </a>
            )}
            <button
              type="button"
              className="banner-close"
              aria-label="Dismiss error"
              onClick={dismissError}
            >
              ×
            </button>
          </div>
        )}
        {settingsOpen ? (
          <ProviderSettings installState={installState} onOpenConversation={async cid => { await selectConversation(cid); setSettingsOpen(false); }} onClose={() => { setSettingsOpen(false); refreshSetup(); }} onSaved={() => { refreshProviders(); refreshBots(); refreshSetup(); }} />
        ) : connectionsOpen ? (
          <ConnectionsSettings onClose={() => setConnectionsOpen(false)} />
        ) : botsOpen ? (
          <BotSettings
            bots={bots}
            reviewBotId={typeof botsOpen === 'string' ? botsOpen : null}
            onClose={() => setBotsOpen(false)}
            onChanged={() => { refreshBots(); refreshSetup(); }}
          />
        ) : setupRequired ? (
          setupLoading ? <section className="onboarding" role="status">Checking your account setup…</section>
            : setupError ? <section className="onboarding"><p role="alert">{setupError}</p>
                {needsAuth && <a href="/auth/login">Sign in with GitHub</a>}
                <button className="onboarding-secondary" onClick={refreshSetup}>Retry setup check</button></section>
            : <Onboarding state={setup} onState={setSetup} onComplete={finishSetup}
                onAdvanced={() => setSettingsOpen(true)} />
        ) : (
        <div className="chat-area">
          {budgetConversation && <button type="button" className="connection-btn worksheet-toggle"
            aria-expanded={worksheetOpen} onClick={() => setWorksheetConversation(worksheetOpen ? null : activeId)}>
            {worksheetOpen ? 'Back to Budget Bot chat' : 'Budget worksheet'}
          </button>}
          {previewConversation && (
            <Level6PreviewActions key={activeId} conversationId={activeId} messages={messages}
              onQueued={async id => { await refreshMessages(id); await refreshList({ silent: true }); }} />
          )}
          {worksheetOpen ? <BudgetWorksheet key={activeId} refreshing={isGenerating} /> : <MessageList compact={kbotMode}
            onPrompt={!needsAuth && isConversationReady && !pendingCoordinator && !previewConversation
              ? handleStarter : undefined}
            agent={starterAgent}
            messages={visibleMessages}
            conversationId={activeId}
            suggestionFocus={suggestionFocus?.cid === activeId ? suggestionFocus : null}
            isGenerating={isGenerating}
            onRetry={retry}
            onRouteFromHere={(request, fix, sourceId) => send(request, [], [], fix, sourceId)}
            onRespondApproval={respondApproval}
            onApproveDelegated={async taskId => {
              await approveDelegatedTask(taskId);
              refreshMessages(activeId);
            }}
            delegatedWork={visibleDelegatedWork.length > 0 && <DelegatedWork
              delegations={visibleDelegatedWork}
              conversationId={activeId}
              onRespondApproval={respondDelegatedApproval}
              onApproveDelegated={approveDelegated}
              onCancelTask={cancelDelegatedTask}
              onReply={replyToResearch}
              onTakeOver={!isGenerating && bots.some(bot => bot.id === activeBotId
                && bot.coordinator && bot.manageable)
                ? (taskId) => send(`Take over task ${taskId}`, [], [], null, activeId) : undefined}
              onOpenConversation={selectConversation}
            />}
            onOpenConversation={selectConversation}
            onOpenBudgetWorksheet={openBudgetWorksheet}
            onReviewDeveloperChanges={reviewBot ? openWorkspaceReview : undefined}
          />}
          <Composer promptRef={promptRef} compact={kbotMode} conversationId={activeId} onSend={send} onStop={stop} isGenerating={isGenerating || pendingCoordinator} isConversationReady={isConversationReady} providers={providers} activeProvider={activeProvider} activeModel={activeModel} activeBotId={activeBotId} onChangeProvider={changeProvider} workspaces={workspaces} activeWorkspaceId={activeWorkspaceId} onAttachWorkspace={attachWorkspace} voiceAnchorRef={setVoiceAnchor} />
          {reviewBot && workspaceReview?.botId === reviewBot.id && workspaceReview.conversationId === activeId &&
            <DeveloperChanges botId={reviewBot.id} report={workspaceReview.report}
              onClose={() => setWorkspaceReview(null)} onRepositorySettings={() => {
                setWorkspaceReview(null); setBotsOpen(reviewBot.id);
              }} />}
        </div>
        )}
      </main>
    </div>
  );
}

