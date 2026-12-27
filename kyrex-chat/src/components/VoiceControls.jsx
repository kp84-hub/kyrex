import React, { useEffect, useId, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { VoiceClient } from '../lib/voiceClient.js';
import Wave from './Wave.jsx';
import VoiceCore from './VoiceCore.jsx';
import VoiceIcon from './VoiceIcon.jsx';
import VoiceModeButton from './VoiceModeButton.jsx';

const labels = { stopped: 'Voice off', starting: 'Starting voice…', loading: 'Loading wake detection…', listening: 'Listening for Kyrex', resuming: 'Resuming wake listening…', recording: 'Speak after the tone', paused: 'Paused', transcribing: 'Recognizing your request…', working: 'Kyrex is working…', synthesizing: 'Preparing the reply…', speaking: 'Speaking the reply', interrupting: 'Interrupting the reply…', followup_wait: 'Preparing to listen again…', followup: 'Listening for your follow-up'  };
// Keep the more detailed status for screen readers and the compact Kbot surface.
const voiceHeadings = {
  recording: 'Listening', followup: 'Listening',
  transcribing: 'Thinking', working: 'Thinking', synthesizing: 'Thinking',
  speaking: 'Speaking',
};

export default function VoiceControls({ voiceRelay, activeId, onConversation, onResult, onPhaseChange, compact = false, disabled = false, triggerContainer }) {
  const [state, setState] = useState({ phase: 'stopped' });
  const [partial, setPartial] = useState('');
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const container = useRef(null), trigger = useRef(null), panel = useRef(null);
  const callbacks = useRef({ onConversation, onResult, onPhaseChange }); callbacks.current = { onConversation, onResult, onPhaseChange };
  const client = useRef(null);
  const keyboard = () => {
    if (!['stopped', 'elsewhere'].includes(state.phase)) client.current?.stop();
    setOpen(false);
    const input = trigger.current?.closest('.composer')?.querySelector('textarea');
    (input || trigger.current)?.focus();
  };
  // Interim captions are display-only. Require an installed local recognizer
  // and reuse the live track. Never use a second cloud transcription service.
  useEffect(() => {
    setPartial('');
    if (!open || compact || state.phase !== 'recording') return;
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    const track = client.current?.mic?.stream?.getAudioTracks()?.[0];
    if (track?.readyState !== 'live' || !Recognition?.available || !('processLocally' in Recognition.prototype)) return;
    let cancelled = false, speech;
    const lang = navigator.language || 'en-US';
    (async () => {
      if (await Recognition.available({ langs: [lang], processLocally: true }) !== 'available'
          || cancelled || track.readyState !== 'live') return;
      speech = new Recognition();
      speech.lang = lang;
      speech.processLocally = true;
      if (!speech.processLocally) return;
      speech.interimResults = true;
      speech.continuous = true;
      speech.onresult = event => {
        if (!cancelled) setPartial(Array.from(event.results, row => row[0].transcript).join(' ').trim());
      };
      speech.start(track);
    })().catch(() => {}); // The normal voice turn supplies the final text.
    return () => { cancelled = true; if (speech) { speech.onresult = null; try { speech.abort(); } catch {} } };
  }, [open, compact, state.phase]);
  const minimize = () => { setOpen(false); trigger.current?.focus(); };
  useEffect(() => {
    const voice = new VoiceClient({ onState: update => { setState(previous => ({ ...previous, ...update,
        ...(['stopped', 'starting', 'recording', 'followup', 'listening'].includes(update.phase) ? { transcript: '' } : {}) })); if (update.phase) callbacks.current.onPhaseChange?.(update.phase); },
      onConversation: cid => callbacks.current.onConversation?.(cid), onResult: cid => callbacks.current.onResult?.(cid) });
    client.current = voice;
    const leave = () => { voice.visibilityChanged(document.hidden); };
    const hide = () => voice.stop();
    document.addEventListener('visibilitychange', leave); window.addEventListener('pagehide', hide);
    return () => { document.removeEventListener('visibilitychange', leave); window.removeEventListener('pagehide', hide); voice.onState = () => {}; voice.stop(); };
  }, []);
  useEffect(() => {
    if (!voiceRelay || disabled) return;
    const voice = client.current;
    voiceRelay.current = (cid, rows, tasks) => {
      if (cid === activeId) voice.queueResults(cid, rows, tasks);
    };
    return () => { voiceRelay.current = null; voice.clearResults(); };
  }, [voiceRelay, activeId, disabled]);
  useEffect(() => { if (disabled) client.current?.stop(); }, [disabled]);
  useEffect(() => {
    // The native companion's explicit Talk shortcut enters this same voice
    // session. It never takes over another device without confirmation.
    const talk = () => {
      const requested = window.__kyrexDesktopTalkPending;
      if (typeof requested !== 'number' || Date.now() - requested > 15000) return;
      if (disabled || document.hidden) return;
      window.__kyrexDesktopTalkPending = false;
      setOpen(true);
      client.current?.talkNow();
    };
    window.addEventListener('kyrex-desktop-talk', talk);
    document.addEventListener('visibilitychange', talk);
    if (window.__kyrexDesktopTalkPending) talk();
    return () => { window.removeEventListener('kyrex-desktop-talk', talk); document.removeEventListener('visibilitychange', talk); };
  }, [disabled]);
  useEffect(() => {
    if (!open) return undefined;
    (panel.current?.querySelector('.voice-primary:not(:disabled)') || panel.current?.querySelector('button:not(:disabled)'))?.focus();
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    const close = event => {
      if (event.type === 'keydown') {
        if (event.key === 'Tab') {
          const buttons = [...(panel.current?.querySelectorAll('button:not(:disabled), [href], select, input') || [])];
          const first = buttons[0], last = buttons.at(-1);
          if (event.shiftKey && (document.activeElement === first || !panel.current?.contains(document.activeElement))) { event.preventDefault(); last?.focus(); }
          else if (!event.shiftKey && (document.activeElement === last || !panel.current?.contains(document.activeElement))) { event.preventDefault(); first?.focus(); }
          return;
        }
        if (event.key !== 'Escape') return;
        event.preventDefault();
      }
      if (event.type === 'pointerdown' && (container.current?.contains(event.target) || panel.current?.contains(event.target))) return;
      minimize();
    };
    document.addEventListener('pointerdown', close);
    document.addEventListener('keydown', close);
    return () => { document.body.style.overflow = previousOverflow; document.removeEventListener('pointerdown', close); document.removeEventListener('keydown', close); };
  }, [open]);
  const active = !['stopped', 'elsewhere'].includes(state.phase);
  const start = (wake, takeover = false) => { setState({ phase: 'starting' }); client.current.start(wake, takeover); };
  const status = state.phase === 'elsewhere'
    ? (state.device ? `Voice is listening on ${state.device}.` : 'Voice is listening on another device.')
    : (state.phase === 'working' && state.progress) || labels[state.phase];
  const level = Math.max(0, Math.min(100, Number(state.level) || 0));
  const heading = state.phase === 'stopped' && !state.error ? 'Ready'
    : compact ? status : (voiceHeadings[state.phase] || status);
  const interruptible = ['transcribing', 'working', 'synthesizing', 'speaking'].includes(state.phase);
  const controls = <div className="voice-controls" ref={container}>
    {!compact && !active && <button type="button" className="voice-talk" aria-label="Start voice conversation"
      disabled={disabled} onClick={() => { setOpen(true); if (state.phase === 'stopped') start(false); }}>
      <VoiceIcon />
    </button>}
    <button ref={trigger} type="button" className={`voice-trigger${active ? ' is-active' : ''}`}
      disabled={disabled && !active} aria-label={compact && !active ? "Talk to Kbot" : "Voice controls"} aria-haspopup="dialog"
      aria-expanded={open} aria-controls={panelId} title={status}
      onClick={() => {
        if (!compact || disabled || state.phase === 'elsewhere') {
          setOpen(value => !value);
          return;
        }
        setOpen(true);
        if (client.current.phase === 'stopped') start(false);
        else client.current.talkNow();
      }}>
      <VoiceIcon name={compact ? 'mic' : 'wave'} width={compact ? 18 : 22} height={compact ? 18 : 22} />
      <span>{active ? 'Voice on' : 'Voice'}</span>
    </button>
    <span role="status" className="sr-only">{status}</span>
  </div>;
  return <>
    {/* The trigger follows the composer while the voice session stays mounted. */}
    {triggerContainer === undefined ? controls : triggerContainer && createPortal(controls, triggerContainer)}
    {open && createPortal(<div className="voice-surface" data-compact={compact || undefined}>
      <div className="voice-scrim" aria-hidden="true" />
      <section ref={panel} id={panelId} className="voice-panel" data-phase={state.phase} role="dialog" aria-modal="true" aria-label="Voice options">
        <header className="voice-panel-heading"><span>{compact ? <span className="voice-brand-dot" /> : <img width="32" height="32" src="/icons/icon-192.png?v=extension-logo" alt="" />}Kyrex <span className="voice-wordmark-detail">Voice</span></span>
          <button type="button" className="voice-minimize" aria-label="Minimize voice" title="Back to Chat. Listening stays on." onClick={minimize}><VoiceIcon name="close" /></button>
        </header>
        <div className="voice-experience">
          {compact ? <div className="voice-orb-space" aria-hidden="true"><VoiceCore phase={state.phase} level={level} /></div>
            : <Wave phase={state.phase} level={level} />}
          <div className="voice-copy">
            <h2 className="voice-status" role="status">{heading}</h2>
            {!compact && (state.phase === 'recording' ? partial : state.transcript) &&
              <p className="voice-caption" dir="auto">{state.phase === 'recording' ? partial : state.transcript}</p>}
            {state.phase === 'elsewhere' && <p className="voice-device-notice">Switching will stop listening on that device.</p>}
          </div>
          {state.error && <p role="alert" className="voice-error">{state.error}</p>}
        </div>
        <div className="voice-actions">
          {!compact && state.phase === 'stopped' && <button type="button" className="voice-wake" aria-label="Start wake listening"
            title="Listen for Kyrex" disabled={disabled} onClick={() => start(true)}><VoiceIcon name="wake" width="24" height="24" /></button>}
          {!compact && <button type="button" className="voice-keyboard" aria-label="Switch to keyboard"
            title="End voice and type" onClick={keyboard}><VoiceIcon name="keyboard" width="24" height="24" /></button>}
          {!compact && ['recording', 'paused'].includes(state.phase) &&
            <button type="button" className="voice-primary voice-pause" aria-label={state.phase === 'paused' ? 'Resume recording' : 'Pause recording'}
              onClick={() => client.current.toggleCapturePause()}><VoiceIcon name={state.phase === 'paused' ? 'play' : 'pause'} width="27" height="27" /></button>}
          {state.phase === 'elsewhere' ? <button type="button" className="voice-primary" disabled={disabled} onClick={() => start(client.current.wake, true)}><VoiceIcon name="mic" />Use this browser</button>
            : !active ? <VoiceModeButton disabled={disabled} onSelect={wake => start(wake)} /> : <>
              {state.phase === 'listening' && <VoiceModeButton disabled={disabled} onSelect={wake => { if (!wake) client.current.capture(); }} />}
              {state.phase === 'recording' && <button type="button" className="voice-primary voice-finish" title="Done speaking" onClick={() => client.current.finishCapture()}><VoiceIcon name="check" />Done speaking</button>}
              {interruptible && <button type="button" className="voice-primary voice-interrupt"
                title="Interrupt reply" aria-label="Interrupt reply" onClick={() => client.current.interrupt()}>
                <VoiceIcon name="pause" width={compact ? 18 : 27} height={compact ? 18 : 27} />
                <span className={compact ? undefined : 'sr-only'}>Interrupt reply</span>
              </button>}
              <button type="button" className="voice-stop" title="Stop voice" onClick={() => client.current.stop()}><VoiceIcon name="stop" />Stop voice</button>
            </>}
        </div>
        {active && <meter className="sr-only" min="0" max="100" value={level} aria-label="Microphone activity" />}
      </section>
    </div>, document.body)}
  </>;
}

