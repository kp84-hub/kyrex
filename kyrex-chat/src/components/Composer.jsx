import React, { useEffect, useImperativeHandle, useId, useRef, useState } from 'react';
import { currentLocation, isLocationRequest } from '../lib/location';

export default function Composer({ promptRef, compact = false, conversationId, onSend, onStop, isGenerating, isConversationReady = true, providers = [], activeProvider, activeModel, activeBotId, onChangeProvider, workspaces = [], activeWorkspaceId = null, onAttachWorkspace, voiceAnchorRef }) {
  const [text, setText] = useState('');
  const [images, setImages] = useState([]);
  const [imageError, setImageError] = useState('');
  const fileInputRef = useRef(null);
  const imagesRef = useRef([]);
  const sendingRef = useRef(false);
  const draftBindingRef = useRef(0);
  const [location, setLocation] = useState(null);
  const [locating, setLocating] = useState(false);
  const locationAbortRef = useRef(null);

  const replaceImages = next => {
    imagesRef.current.filter(old => !next.includes(old)).forEach(old => URL.revokeObjectURL(old.url));
    imagesRef.current = next;
    setImages(next);
  };
  useEffect(() => {
    draftBindingRef.current += 1;
    replaceImages([]); setImageError('');
    locationAbortRef.current?.abort(); setLocation(null); setLocating(false);
  }, [conversationId, activeBotId]);
  useEffect(() => () => imagesRef.current.forEach(image => URL.revokeObjectURL(image.url)), []);
  useEffect(() => () => locationAbortRef.current?.abort(), []);

  const shareLocation = async () => {
    if (locating || isGenerating) return;
    const binding = draftBindingRef.current;
    const controller = new AbortController();
    locationAbortRef.current = controller;
    setLocating(true);
    const fix = await currentLocation({ signal: controller.signal });
    if (controller.signal.aborted || binding !== draftBindingRef.current) return;
    setLocation(fix); setLocating(false);
  };

  const attachImages = files => {
    if (isGenerating || !isConversationReady) return;
    const selected = Array.from(files || []);
    if (!selected.length) return;
    if (selected.length + imagesRef.current.length > 3) {
      setImageError('Attach up to three images per message.'); return;
    }
    if (selected.some(file => !['image/png', 'image/jpeg', 'image/webp'].includes(file.type) || file.size > 5 * 1024 * 1024)) {
      setImageError('Choose PNG, JPEG, or WebP images, up to 5 MB each.'); return;
    }
    setImageError('');
    replaceImages([...imagesRef.current, ...selected.map(file => ({ file, url: URL.createObjectURL(file) }))]);
  };
  const [modelDraft, setModelDraft] = useState(activeModel || '');
  const [isApplyingModel, setIsApplyingModel] = useState(false);
  const [workspaceOpen, setWorkspaceOpen] = useState(false);
  const [modelOpen, setModelOpen] = useState(false);
  const [toolsOpen, setToolsOpen] = useState(false);
  const toolsRef = useRef(null);
  const toolsId = useId();
  const toggleTools = value => {
    setToolsOpen(value); setWorkspaceOpen(false); setModelOpen(false);
  };
  useEffect(() => { toggleTools(false); }, [conversationId, activeBotId]);
  useEffect(() => {
    if (!toolsOpen) return;
    const outside = event => {
      if (!toolsRef.current?.contains(event.target)) toggleTools(false);
    };
    const escape = event => {
      if (event.key !== 'Escape' || modelOpen || workspaceOpen) return;
      toggleTools(false);
      toolsRef.current?.querySelector('button')?.focus();
    };
    document.addEventListener('pointerdown', outside);
    document.addEventListener('keydown', escape);
    return () => {
      document.removeEventListener('pointerdown', outside);
      document.removeEventListener('keydown', escape);
    };
  }, [toolsOpen, modelOpen, workspaceOpen]);
  const modelPanelId = useId();
  const modelPickerRef = useRef(null), modelTriggerRef = useRef(null);
  const taRef = useRef(null);
  const workspacePickerRef = useRef(null);
  const workspaceTriggerRef = useRef(null);
  const attachedWorkspace = workspaces.find((workspace) => workspace.id === activeWorkspaceId);

  useEffect(() => {
    setModelDraft(activeModel || '');
  }, [activeModel]);

  const closeWorkspacePicker = (restoreFocus = true) => {
    setWorkspaceOpen(false);
    if (restoreFocus) workspaceTriggerRef.current?.focus();
  };

  useEffect(() => {
    if (!workspaceOpen) return undefined;
    const onPointerDown = (event) => {
      if (workspacePickerRef.current?.contains(event.target)) return;
      const clickedControl = event.target.closest?.('a, button, input, select, textarea, [tabindex]:not([tabindex="-1"])');
      closeWorkspacePicker(!clickedControl);
    };
    const onKeyDown = (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeWorkspacePicker();
      }
    };
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [workspaceOpen]);

  useEffect(() => {
    if (!modelOpen) return undefined;
    modelPickerRef.current?.querySelector('select')?.focus();
    const close = event => {
      if (event.type === 'keydown' && event.key !== 'Escape') return;
      if (event.type === 'pointerdown' && modelPickerRef.current?.contains(event.target)) return;
      setModelOpen(false);
      if (event.type === 'keydown') { event.preventDefault(); modelTriggerRef.current?.focus(); }
    };
    document.addEventListener('pointerdown', close);
    document.addEventListener('keydown', close);
    return () => { document.removeEventListener('pointerdown', close); document.removeEventListener('keydown', close); };
  }, [modelOpen]);
  useEffect(() => { setModelOpen(false); setWorkspaceOpen(false); }, [activeBotId]);
  useEffect(() => {
    if (!isConversationReady) { setModelOpen(false); setWorkspaceOpen(false); }
  }, [isConversationReady]);

  // Keep focus in the composer as soon as the page loads and after each turn.
  useEffect(() => {
    taRef.current?.focus();
  }, [isGenerating]);

  const submit = async () => {
    const value = text.trim();
    if ((!value && !images.length) || sendingRef.current || isGenerating || !isConversationReady || isApplyingModel || locating) return;
    sendingRef.current = true;
    const binding = draftBindingRef.current;
    const sentImages = [...images];
    const sentLocation = location;
    setText(''); replaceImages([]);
    setLocation(null);
    if (taRef.current) taRef.current.style.height = 'auto';
    try {
      const result = await onSend(value, sentImages.map(image => image.file), [], sentLocation);
      if (result === false && binding === draftBindingRef.current) {
        setText(value);
        replaceImages(sentImages.map(image => ({ ...image, url: URL.createObjectURL(image.file) })));
      }
    } finally { sendingRef.current = false; }
  };

  const handleKeyDown = (e) => {
    // Enter sends; Shift+Enter inserts a newline. IME composition (CJK
    // input) must never trigger a send mid-composition.
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      submit();
    }
  };

  const autoResize = () => {
    const el = taRef.current;
    if (!el) return;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, compact ? 90 : 240) + 'px';
  };

  useImperativeHandle(promptRef, () => ({
    // Check again after a Bot opens in case the user started a draft mid-request.
    isEmpty: () => !text && !images.length && !location && !locating && !sendingRef.current,
    fill(prompt) {
      if (isGenerating || !isConversationReady) return;
      if (!text && !images.length) {
        setText(prompt);
        requestAnimationFrame(autoResize);
      }
      taRef.current?.focus();
    },
  }));

  const applyModel = async () => {
    const model = modelDraft.trim();
    if (!model || !activeProvider || isGenerating || !isConversationReady || isApplyingModel || activeBotId || !onChangeProvider) return;
    if (model === activeModel) return;
    setIsApplyingModel(true);
    try {
      await onChangeProvider(activeProvider, model);
    } finally {
      setIsApplyingModel(false);
    }
  };

  return (
    <div className="composer" onDragOver={event => {
      if (event.dataTransfer.types.includes('Files')) event.preventDefault();
    }} onDrop={event => {
      if (event.dataTransfer.files.length) { event.preventDefault(); attachImages(event.dataTransfer.files); }
    }}>
      {images.length > 0 && <div className="composer-images" aria-label="Attached images">
        {images.map((image, index) => <div className="composer-image" key={image.url}>
          <img src={image.url} alt={`Attached image ${index + 1}`} />
          <button type="button" aria-label={`Remove image ${index + 1}`} onClick={() => replaceImages(images.filter(item => item !== image))}>×</button>
        </div>)}
        <small>Images expire after 30 days.</small>
      </div>}
      {imageError && <div className="message-error" role="alert">{imageError}</div>}
      {isLocationRequest(text) && <div className="composer-location" aria-live="polite">
        <button type="button" className="composer-model-trigger" disabled={locating || isGenerating || !isConversationReady}
          title="Use your device location for this message’s Maps route"
          onClick={shareLocation}>{locating ? 'Finding your location…' : location?.status === 'available' ? 'Current location attached' : 'Use current location'}</button>
        {location?.status === 'available'
          ? <button type="button" className="composer-model-trigger" aria-label="Remove current location" onClick={() => setLocation({ status: 'not_shared' })}>×</button>
          : location && <small>{location.status === 'not_shared' ? 'Location omitted for this message.' : location.status === 'denied' ? 'Location is blocked. Allow it in your browser settings or type a starting address.' : 'Location unavailable. Try again or type a starting address.'}</small>}
      </div>}
      <div className="composer-entry-row" data-idle={!compact && voiceAnchorRef && !text.trim() && !images.length && !isGenerating ? true : undefined}>
        <input type="file" hidden multiple accept="image/png,image/jpeg,image/webp" ref={fileInputRef}
          aria-label="Choose images" onChange={event => { attachImages(event.target.files); event.target.value = ''; }} />
        {compact ? (
        <button type="button" className="image-attach-btn" title="Attach images" aria-label="Attach images"
          disabled={isGenerating || !isConversationReady || images.length >= 3} onClick={() => fileInputRef.current?.click()}>
          <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
            <rect x="3" y="3" width="18" height="18" rx="4" /><circle cx="8" cy="8" r="1.5" /><path d="m3 17 5-5 4 4 4-6 5 7" />
          </svg>
        </button>
        ) : <div className="chat-tools" ref={toolsRef}>
          <button type="button" aria-label="Attachments and settings" className="chat-tools-toggle"
            aria-expanded={toolsOpen} aria-controls={toolsId} onClick={() => toggleTools(!toolsOpen)}>
            <svg aria-hidden="true" width="22" height="22" viewBox="0 0 24 24" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round"><path d="M4 12h16M12 4v16" /></svg>
          </button>
          <div className="chat-tools-popover" hidden={!toolsOpen} id={toolsId} role="group" aria-label="Attachments and settings">
        <button type="button" className="image-attach-btn" title="Attach images" aria-label="Attach images"
          disabled={isGenerating || !isConversationReady || images.length >= 3} onClick={() => { setToolsOpen(false); fileInputRef.current?.click(); }}>
          <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
            <rect x="3" y="3" width="18" height="18" rx="4" /><circle cx="8" cy="8" r="1.5" /><path d="m3 17 5-5 4 4 4-6 5 7" />
          </svg>
          Attach images
        </button>
        {!compact && !activeBotId && <div className="workspace-picker" ref={workspacePickerRef}>
          <button
            ref={workspaceTriggerRef}
            type="button"
            className="workspace-attach-btn"
            aria-label="Attach workspace"
            aria-haspopup="menu"
            aria-expanded={workspaceOpen}
            title={activeBotId
              ? 'A Bot-bound conversation uses the Bot’s Rift — workspaces cannot be attached.'
              : attachedWorkspace
                ? 'A repo/workspace is attached — Kyrex can inspect it (read-only). Select “No workspace” to detach.'
                : 'Attach a server-registered workspace (read-only inspection)'}
            disabled={Boolean(activeBotId) || !isConversationReady}
            onClick={() => { setModelOpen(false); setWorkspaceOpen((open) => !open); }}
          >Attach workspace</button>
          {workspaceOpen && !activeBotId && (
            <div className="workspace-menu" role="menu" aria-label="Select workspace">
              <button
                type="button"
                role="menuitemradio"
                aria-checked={!activeWorkspaceId}
                className="workspace-menu-item"
                onClick={() => { onAttachWorkspace?.(null); toggleTools(false); }}
              >No workspace</button>
              {workspaces.map((workspace) => (
                <button
                  key={workspace.id}
                  type="button"
                  role="menuitemradio"
                  aria-checked={workspace.id === activeWorkspaceId}
                  className="workspace-menu-item"
                  disabled={workspace.available === false}
                  title={workspace.available === false ? 'Workspace is unavailable' : 'Attach this workspace (read-only inspection)'}
                  onClick={() => { onAttachWorkspace?.(workspace.id); toggleTools(false); }}
                >
                  {workspace.name}{workspace.available === false ? ' (unavailable)' : ''}
                </button>
              ))}
            </div>
          )}
        </div>}
        {!activeBotId && onChangeProvider && <div className="composer-model-picker" ref={modelPickerRef}>
          <button ref={modelTriggerRef} type="button" className="composer-model-trigger"
            aria-label="Change conversation model" aria-haspopup="dialog" aria-expanded={modelOpen} aria-controls={modelPanelId}
            title={`Conversation model: ${activeModel || 'Choose model'}`} disabled={isGenerating || !isConversationReady || isApplyingModel}
            onClick={() => { setWorkspaceOpen(false); setModelOpen(value => !value); }}>
            <span>Model settings</span><small>{activeModel || 'Choose model'}</small>
          </button>
          {modelOpen && <div id={modelPanelId} className="composer-model-panel" role="dialog" aria-label="Conversation model">
          <p className="composer-model-heading">Conversation model</p>
          <div className="composer-model-controls">
          <label>Provider
          <select
            className="composer-model-select"
            value={activeProvider || ''}
            disabled={Boolean(activeBotId) || isGenerating || !isConversationReady || isApplyingModel || !onChangeProvider}
            onChange={(e) => {
              const profile = providers.find((p) => p.id === e.target.value);
              if (profile?.models?.length) onChangeProvider(profile.id, profile.models.includes(activeModel) ? activeModel : profile.models[0]);
            }}
            aria-label="Provider"
          >
            {providers.map((p) => <option key={p.id} value={p.id}>{p.label || p.id}</option>)}
          </select>
          </label>
          <label>Model ID
          <input
            className="composer-model-input"
            type="text"
            value={modelDraft}
            maxLength={256}
            disabled={Boolean(activeBotId) || isGenerating || !isConversationReady || isApplyingModel || !onChangeProvider}
            onChange={(e) => setModelDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                applyModel();
              }
            }}
            placeholder="Paste model ID"
            aria-label="Model ID"
            title="Paste the model ID exactly as your provider lists it, then select Apply model."
          />
          </label>
          <button
            type="button"
            className="composer-model-apply"
            onClick={applyModel}
            disabled={Boolean(activeBotId) || isGenerating || !isConversationReady || isApplyingModel || !onChangeProvider || !modelDraft.trim() || modelDraft.trim() === activeModel}
            aria-label="Use model ID"
          >{isApplyingModel ? 'Saving…' : 'Apply model'}</button>
          </div>
          </div>}
        </div>}
          </div>
        </div>}
        <textarea
          ref={taRef}
          className="composer-input"
          placeholder={compact ? "Message Kbot…" : "Message Kyrex…"}
          aria-label={compact ? "Message Kbot" : "Message Kyrex"}
          value={text}
          rows={1}
          onChange={(e) => {
            setText(e.target.value);
            autoResize();
          }}
          onKeyDown={handleKeyDown}
          onPaste={event => {
            const files = Array.from(event.clipboardData.items).filter(item => item.kind === 'file' && item.type.startsWith('image/'))
              .map(item => item.getAsFile()).filter(Boolean);
            if (files.length) { event.preventDefault(); attachImages(files); }
          }}
          aria-busy={isGenerating}
        />
        {voiceAnchorRef && <div ref={voiceAnchorRef} />}
        {isGenerating ? (
          <button type="button" className="send-btn stop" onClick={onStop} aria-label="Stop generating" title="Stop generating">
            <svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
              <rect x="4" y="4" width="8" height="8" />
            </svg>
          </button>
        ) : (
          <button type="button" className="send-btn" onClick={submit} disabled={(!text.trim() && !images.length) || !isConversationReady || isApplyingModel || locating}
            aria-label="Send message" title="Send message">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M12 19V5m-6 6 6-6 6 6" />
            </svg>
          </button>
        )}
      </div>
      {!compact && !activeBotId && (attachedWorkspace || activeWorkspaceId) && <div className="composer-meta">
        {!activeBotId && (attachedWorkspace || activeWorkspaceId) && <span className="workspace-active-chip" title="Attached workspace · read-only inspection">
          {attachedWorkspace?.name || activeWorkspaceId}
        </span>}

      </div>}
    </div>
  );
}

