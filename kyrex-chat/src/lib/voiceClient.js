import { CommandCapture, openMicrophone, wavBlob } from './voiceAudio.js';
import { locationForMessage } from './location.js';
import { progressText } from './progress.js';
import { spokenText, speechChunks } from './voiceText.js';
import { VoiceScreenLock } from './voiceScreenLock.js';
export { spokenText, speechChunks } from './voiceText.js';

class UnconfirmedTurn extends Error {}

export async function voiceReply(response, onApproval = () => {}, onProgress = () => {}, onDelegation = () => {}) {
  const reader = response.body.getReader(), decoder = new TextDecoder();
  let buffer = '', reply = null;
  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
      let end;
      while ((end = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, end).replace(/\r$/, ''); buffer = buffer.slice(end + 1);
        if (!line.startsWith('data: ')) continue;
        const event = JSON.parse(line.slice(6));
        if (event.type === 'delegation' && event.delegation?.delegation_id) {
          onDelegation(event.delegation.delegation_id);
        }
        if (event.type === 'done') {
          if (event.voice_approval === true) onApproval();
          // Begin preparing audio once the server has sent its terminal result.
          void reader.cancel().catch(() => {});
          return spokenText(event.content, event.voice_approval === true);
        }
        if (event.type === 'error') throw new UnconfirmedTurn('No confirmed reply. Check voice chat before repeating the command.');
        if (event.type === 'cancelled') throw new Error('The voice request was interrupted. Check its status in voice chat.');
        if (event.type === 'approval_request') reply = 'This needs your approval. Open your voice chat in Kyrex to review it.';
        if (event.type === 'progress' && typeof event.payload?.stage === 'string' && event.payload.stage.trim()) {
          const speech = event.payload.speech;
          const commentary = typeof speech === 'string' && speech.length <= 160 && !/[<>\[\]]/.test(speech) ? speech.trim() : '';
          onProgress(progressText(event.payload), commentary);
        }
      }
      if (buffer.length > 65536) throw new Error('Voice received an unreadable response. Check Chat.');
      if (done) break;
    }
    if (!reply) throw new UnconfirmedTurn('The connection ended. Check your voice chat before repeating the command.');
    return reply;
  } finally { reader.releaseLock(); }
}

export class VoiceClient {
  constructor({ onState = () => {}, onConversation = () => {}, onResult = () => {}, fetcher = (...args) => globalThis.fetch(...args),
    microphone = openMicrophone, workerFactory = () => new Worker('/voice-wake-worker.js'), clientId,
    screenLock = new VoiceScreenLock() } = {}) {
    this.onState = onState; this.onConversation = onConversation; this.onResult = onResult;
    this.fetcher = fetcher; this.microphone = microphone; this.workerFactory = workerFactory;
    this.clientId = clientId || crypto.randomUUID().replaceAll('-', '');
    this.generation = 0; this.phase = 'stopped'; this.lease = ''; this.wake = false;
    this.turnGeneration = 0;
    this.results = [];
    this.seenResults = new Set();
    this.voiceTasks = new Set();
    this.reviewAlerts = new Set();
    this.lastLevelAt = -Infinity;
    this.screenLock = screenLock;
  }
  state(phase, extra = {}) {
    this.phase = phase;
    this.scheduleResult();
    this.screenLock.setActive(!['stopped', 'elsewhere'].includes(phase));
    this.onState({ phase, ...extra });
  }
  clearResults() {
    clearTimeout(this.resultTimer);
    this.results = [];
    this.resultController?.abort();
    if (this.resultController) this.stopPlayback();
  }
  queueResults(cid, rows, tasks = []) {
    if (!this.lease || cid !== this.cid || !this.hasVoiceTurn) return;
    // Only notify for a delegation observed on this voice lease. Never
    // synthesize approval tokens or treat a notification as a review.
    const pending = new Set(tasks.filter(task => task.status === 'awaiting_approval'
      && task.approval?.tier === 2 && this.voiceTasks.has(task.delegation_id))
      .map(task => task.delegation_id));
    this.results = this.results.filter(item => !item.review || pending.has(item.review));
    for (const id of this.reviewAlerts) if (!pending.has(id)) this.reviewAlerts.delete(id);
    for (const id of pending) {
      if (this.reviewAlerts.has(id)) continue;
      this.reviewAlerts.add(id);
      if (!this.waitingApproval) this.results.push({ review: id,
        text: 'A background task needs your approval. Say “review approval” or open Chat for details.' });
    }
    for (const row of rows) {
      const id = row.delegation_id;
      if (!id || this.seenResults.has(id) || !row.message?.trim()) continue;
      this.seenResults.add(id);
      // Use the host's user-facing notice, never a raw task summary.
      this.voiceTasks.delete(id);
      this.results.push({ text: spokenText(row.message) });
    }
    this.scheduleResult();
  }
  scheduleResult() {
    clearTimeout(this.resultTimer);
    if (this.waitingApproval || !this.results?.length || !['followup', 'listening'].includes(this.phase)) return;
    this.resultTimer = setTimeout(() => this.readResult(), 1200);
  }
  async readResult() {
    if (!this.lease || !this.results.length || !['followup', 'listening'].includes(this.phase)) return;
    if (globalThis.document?.hidden || (this.recording?.voiced && this.recording.silence < 16000) || this.pendingTurn) {
      this.scheduleResult();
      return;
    }
    clearTimeout(this.followTimer);
    this.recording = null;
    const generation = this.generation, turn = ++this.turnGeneration;
    const current = () => generation === this.generation && turn === this.turnGeneration;
    const controller = new AbortController();
    this.turnAbort = this.resultController = controller;
    const { text } = this.results.shift();
    this.state('synthesizing');
    try {
      await this.playSpeech("I have an update. " + text,
        () => current() && !controller.signal.aborted, controller.signal);
    } catch {
      // The notice is already saved in chat. Never repeat the task.
    } finally {
      if (this.resultController === controller) this.resultController = null;
      if (current()) this.afterReply();
    }
  }
  headers(extra = {}) { return { 'X-Voice-Client': this.clientId, ...(this.lease ? { 'X-Voice-Lease': this.lease } : {}), ...extra }; }
  async request(path, { method = 'POST', body, headers = {}, signal = this.abort?.signal } = {}) {
    const response = await this.fetcher('/api/voice/' + path, { method, body, signal: AbortSignal.any([...(signal ? [signal] : []), AbortSignal.timeout(path === 'chat' ? 330000 : path === 'speech' ? 90000 : path === 'transcribe' ? 60000 : 15000)]), headers: this.headers(headers), cache: 'no-store' });
    if (!response.ok) {
      let message = 'Voice is unavailable. Check your voice chat before repeating a command.';
      try { message = (await response.json()).detail || message; } catch {}
      const error = new Error(message); error.reason = response.headers?.get('X-Voice-Reason');
      throw error;
    }
    return response;
  }
  async start(wake = false, takeover = false) {
    await this.stop();
    const token = ++this.generation; this.abort = new AbortController(); this.wake = wake; this.state('starting', { error: null });
    try {
      const session = await (await this.request('session', { method: 'GET' })).json();
      if (token !== this.generation) return;
      if (!session.settings.configured) throw new Error('Set up Voice in Connections once to use it on your PC and phone.');
      this.settings = session.settings; this.cid = session.conversation_id;
      if (session.active_device && !takeover) {
        this.state('elsewhere', { device: session.active_device.name, error: null }); return;
      }
      // Startup failure must not evict a working companion. Prepare local audio
      // and wake detection before atomically claiming the account's session.
      const mic = await this.microphone(samples => { if (token === this.generation) this.samples(samples); });
      if (token !== this.generation) { mic.stop(); return; }
      this.mic = mic;
      this.mic.stream?.getAudioTracks().forEach(track => track.addEventListener('ended', () => {
        if (token === this.generation) this.fail(new Error('Microphone access ended. Start listening again.'));
      }));
      if (wake) await this.loadWake(token);
      if (token !== this.generation) return;
      this.state('starting');
      const lease = (await (await this.request('listen', { body: JSON.stringify({ name: /Android|iPhone|iPad/.test(navigator.userAgent) ? 'Phone browser' : 'PC browser', takeover }), headers: { 'Content-Type': 'application/json', 'X-Voice-Replace': '1' } })).json()).lease;
      if (token !== this.generation) { try { await this.fetcher('/api/voice/stop', { method: 'POST', headers: { 'X-Voice-Client': this.clientId, 'X-Voice-Lease': lease } }); } catch {} return; }
      this.lease = lease;
      this.heartbeat = setInterval(async () => {
        if (this.heartbeatBusy || this.interruption) return;
        const leaseAtSend = this.lease;
        this.heartbeatBusy = true;
        try { await this.request('heartbeat'); }
        catch (error) { if (token === this.generation && leaseAtSend === this.lease && !this.interruption) await this.fail(error); }
        finally { this.heartbeatBusy = false; }
      }, 15000);
      this.onConversation(this.cid);
      if (wake) this.state('listening'); else this.capture();
    } catch (error) {
      if (token !== this.generation) return;
      if (error.reason === 'active') {
        await this.stop(); this.state('elsewhere', { device: null, error: error.message });
      } else await this.fail(error);
    }
  }
  async visibilityChanged(hidden) {
    this.screenLock.setVisible(!hidden);
    // Wake mode is explicitly enabled by the user. Tab changes must not turn
    // it off; background availability still depends on browser/OS suspension.
    if (hidden) { if (!this.wake) await this.stop(); return; }
    if (!this.wake || !this.lease || !this.mic || this.audioResume) return;
    const token = this.generation, mic = this.mic, idle = this.phase === 'listening';
    const resume = async () => {
      if (idle) { this.state('resuming'); this.worker?.postMessage({ type: 'pause' }); this.pending = new Float32Array(); }
      try {
        // Renew only the existing lease. Never reclaim a session from another
        // device, reopen a microphone, or repeat a submitted command.
        await this.request('heartbeat');
        if (token !== this.generation) return;
        if (mic.context?.state === 'closed') throw new Error('Browser audio closed. Start listening again.');
        if (mic.context && mic.context.state !== 'running') await mic.context.resume();
        if (token !== this.generation) return;
        if (mic.context && mic.context.state !== undefined && mic.context.state !== 'running')
          throw new Error('Browser audio is paused. Start listening again.');
        if (idle && this.phase === 'resuming') { this.armWake(); this.state('listening', { error: null }); }
      } catch (error) { if (token === this.generation) await this.fail(error); }
    };
    const operation = resume(); this.audioResume = operation;
    try { await operation; } finally { if (this.audioResume === operation) this.audioResume = null; }
  }
  async loadWake(token) {
    this.state('loading');
    this.worker = this.workerFactory(); this.pending = new Float32Array(); this.workerBusy = false;
    await new Promise((resolve, reject) => {
      let ready = false;
      const timer = setTimeout(() => reject(new Error('Wake detection took too long to load. Try Talk now.')), 60000);
      this.wakeReject = error => { clearTimeout(timer); reject(error); };
      this.worker.onerror = () => { if (token !== this.generation) return; clearTimeout(timer); const error = new Error('Wake detection stopped. Try Talk now.'); if (!ready) reject(error); else this.fail(error); };
      this.worker.onmessage = event => {
        if (token !== this.generation) return;
        if (event.data.type === 'ready') { clearTimeout(timer); this.wakeReject = null; ready = true; resolve(); }
        else if (event.data.type === 'error') { clearTimeout(timer); if (!ready) reject(new Error(event.data.error)); else this.fail(new Error(event.data.error)); }
        else if (event.data.type === 'wake') {
          if (this.phase === 'listening') this.capture();
          else if (this.canInterrupt()) this.interrupt();
        }
        else if (event.data.type === 'accepted') { this.workerBusy = false; this.flushWake(); }
      };
    });
  }
  samples(samples) {
    if (!samples.length || this.phase === 'paused') return;
    // Render microphone feedback at 10 Hz without dropping any detector or
    // command audio. Per-audio-block React updates compete with wake inference
    // on phones, particularly when the voice panel is open.
    const now = performance.now();
    if (now - this.lastLevelAt >= 100) {
      this.lastLevelAt = now;
      this.onState({ phase: this.phase, level: Math.round(Math.min(1, samples.reduce((peak, sample) => Math.max(peak, Math.abs(sample)), 0)) * 100) });
    }
    if (['recording', 'followup'].includes(this.phase)) {
      const result = this.recording.push(samples);
      if (this.phase === 'followup' && this.recording.voiced >= 2400) { clearTimeout(this.followTimer); this.state('recording'); }
      if (result === 'done') this.finishCapture();
      else if (result === 'empty' && this.phase === 'followup') this.endFollowUp();
      else if (result === 'empty' && this.wake) this.endFollowUp();
      else if (result === 'empty') this.fail(new Error('No speech was heard. Wait for the tone and try again.'));
    } else if (this.wakeListening()) {
      if (this.pending.length + samples.length > 48000) { this.fail(new Error('Wake detection could not keep up. Try Talk now.')); return; }
      const pending = new Float32Array(this.pending.length + samples.length);
      pending.set(this.pending); pending.set(samples, this.pending.length); this.pending = pending; this.flushWake();
    }
  }
  flushWake() {
    if (!this.wakeListening() || this.workerBusy || !this.pending.length) return;
    const samples = this.pending; this.pending = new Float32Array(); this.workerBusy = true;
    this.worker.postMessage({ type: 'samples', samples }, [samples.buffer]);
  }
  canInterrupt() { return ['working', 'synthesizing', 'speaking'].includes(this.phase); }
  wakeListening() { return this.wake && (this.phase === 'listening' || this.canInterrupt()); }
  armWake() {
    if (!this.wake) return;
    this.pending = new Float32Array(); this.workerBusy = false;
    this.worker?.postMessage({ type: 'resume' });
  }
  stopPlayback() {
    const done = this.playbackDone; this.playbackDone = null;
    try { this.player?.stop(); } catch {} this.player = null;
    window.speechSynthesis?.cancel(); done?.();
  }
  talkNow() {
    if (this.phase === 'stopped') return this.start(false);
    if (this.phase === 'listening') return this.capture();
    if (this.phase === 'paused') this.toggleCapturePause();
    if (['recording', 'followup', 'followup_wait'].includes(this.phase)) {
      clearTimeout(this.followTimer);
      this.state('starting'); this.capture();
      return;
    }
    return this.interrupt();
  }
  interrupt() {
    if (this.interruption) return this.interruption;
    if (!this.canInterrupt() && this.phase !== 'transcribing') return Promise.resolve();
    const pending = this.interruptTurn(); this.interruption = pending;
    const clear = () => { if (this.interruption === pending) this.interruption = null; };
    pending.then(clear, clear); return pending;
  }
  async interruptTurn() {
    const token = this.generation, requestId = this.turnRequestId, working = this.chatRunning;
    ++this.turnGeneration;
    this.state('interrupting'); this.worker?.postMessage({ type: 'pause' });
    this.pending = new Float32Array(); this.stopPlayback();
    // Keep the stream registered until the server has signalled cancellation.
    const oldController = this.turnAbort;
    if (!working) oldController?.abort();
    this.turnRequestId = null; this.chatRunning = false; this.chatResponse = null;
    try {
      if (working) {
        // Rotate the lease even before chat headers arrive. A late upload
        // from the old turn can no longer reserve a slot on this microphone.
        const { lease } = await (await this.request('listen', {
          body: JSON.stringify({ name: /Android|iPhone|iPad/.test(navigator.userAgent) ? 'Phone browser' : 'PC browser' }),
          headers: { 'Content-Type': 'application/json', 'X-Voice-Replace': '1' },
        })).json();
        if (token !== this.generation) {
          await this.fetcher('/api/voice/stop', { method: 'POST', headers: { 'X-Voice-Client': this.clientId, 'X-Voice-Lease': lease } });
          return;
        }
        this.lease = lease;
        this.onResult(this.cid);
      } else if (requestId) {
        const result = await (await this.request('interrupt', {
          body: JSON.stringify({ request_id: requestId, replace_turn: true }), headers: { 'Content-Type': 'application/json' },
        })).json();
        if (token !== this.generation) return;
        this.onResult(this.cid);
        if (!result.ready) throw new Error('The previous request is still stopping. Check voice chat before starting another.');
      }
      if (token !== this.generation) return;
      this.state('starting', { error: null }); this.capture();
    } catch (error) { if (token === this.generation) await this.fail(error); }
    finally { oldController?.abort(); }
  }
  capture() {
    if (!['starting', 'listening'].includes(this.phase)) return;
    this.worker?.postMessage({ type: 'pause' }); this.pending = new Float32Array(); this.recording = new CommandCapture();
    this.state('recording', { error: null }); this.mic.tone();
  }
  afterReply(approval = false) {
    this.waitingApproval = approval;
    const seconds = approval ? 15 : (this.settings.follow_up_seconds ?? 8);
    if (![8, 15].includes(seconds)) { this.endFollowUp(); return; }
    const token = this.generation;
    this.state('followup_wait');
    // Let the speaker tail settle before accepting another command.
    this.followTimer = setTimeout(() => {
      if (token !== this.generation) return;
      this.recording = new CommandCapture(seconds);
      this.state('followup'); this.mic.tone();
      this.followTimer = setTimeout(() => {
        if (token === this.generation && this.phase === 'followup') this.endFollowUp();
      }, seconds * 1000);
    }, 250);
  }
  endFollowUp() {
    this.waitingApproval = false;
    clearTimeout(this.followTimer); this.recording = null;
    if (this.wake) { this.pending = new Float32Array(); this.state('listening', { error: null }); this.worker.postMessage({ type: 'resume' }); }
    else return this.stop();
  }
  toggleCapturePause() {
    if (!['recording', 'paused'].includes(this.phase) || !this.recording) return;
    const resume = this.phase === 'paused';
    for (const track of this.mic?.stream?.getAudioTracks() || []) track.enabled = resume;
    this.state(resume ? 'recording' : 'paused', { level: 0 });
  }

  finishCapture() {
    if (this.phase !== 'recording') return Promise.resolve();
    const pending = this.runCapturedTurn(); this.pendingTurn = pending;
    const clear = () => { if (this.pendingTurn === pending) this.pendingTurn = null; };
    pending.then(clear, clear); return pending;
  }
  async runCapturedTurn() {
    const token = this.generation, turn = ++this.turnGeneration;
    const active = () => token === this.generation && turn === this.turnGeneration;
    const controller = new AbortController(); this.turnAbort = controller;
    const audio = wavBlob(this.recording.chunks); this.recording = null; this.state('transcribing');
    let requestId;
    try {
      const { text } = await (await this.request('transcribe', { body: audio, signal: controller.signal, headers: { 'Content-Type': 'audio/wav' } })).json();
      if (!active()) return;
      const deviceLocation = await locationForMessage(text, null, { signal: controller.signal });
      if (!active() || controller.signal.aborted) return;
      requestId = crypto.randomUUID().replaceAll('-', ''); this.turnRequestId = requestId; this.chatRunning = true;
      this.chatResponse = this.request('chat', { signal: controller.signal,
        body: JSON.stringify({ message: text, request_id: requestId, background_reviews: true,
          ...(deviceLocation ? { device_location: deviceLocation } : {}) }), headers: { 'Content-Type': 'application/json' } });
      this.state('working', { transcript: text, progress: '' });
      this.armWake();
      let reply, approval = false, commentary = null;
      try {
        reply = await voiceReply(await this.chatResponse, () => { approval = true; }, (progress, speech) => {
          if (!active() || this.phase !== 'working') return;
          this.state('working', { progress });
          if (!speech || commentary) return;
          const update = { controller: new AbortController(), playing: false };
          commentary = update;
          const signal = AbortSignal.any([controller.signal, update.controller.signal]);
          update.done = this.playSpeech(speech, () => active() && !signal.aborted, signal, {
            commentary: true, onStart: () => { update.playing = true; },
          }).catch(() => {}).finally(() => { if (commentary === update) commentary = null; });
        }, id => { if (active()) this.voiceTasks.add(id); });
      } catch (error) {
        if (!active()) return;
        if (!(error instanceof UnconfirmedTurn || error instanceof TypeError || error.name === 'TimeoutError')) throw error;
        commentary?.controller.abort();
        commentary = null;
        this.state('working', { progress: 'Checking saved reply…' });
        // Only reconcile the original turn. Never re-submit an uncertain write.
        try {
          const response = await this.fetcher('/api/conversations/' + encodeURIComponent(this.cid), {
            method: 'GET', cache: 'no-store', signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]),
          });
          const saved = response.ok && await response.json();
          const row = saved.conversation_id === this.cid && saved.messages?.find(m =>
            m.id === 'turn-' + requestId + '-assistant' && m.role === 'assistant');
          if (row && !row.error && !row.cancelled && !row.streaming && !row.connection_interrupted &&
              !row.approval && !row.workout_pending && (!row.status || ['complete', 'done'].includes(row.status)) &&
              typeof row.content === 'string' && row.content.trim()) reply = spokenText(row.content);
        } catch { /* Keep the outcome unknown if the read also failed. */ }
        if (!active()) return;
        if (!reply) {
          this.onResult(this.cid);
          const message = 'No confirmed reply. Check voice chat before repeating the command.';
          if (!this.wake || !this.lease) throw new Error(message);
          this.waitingApproval = false;
          this.armWake();
          this.state('listening', { progress: '', error: message });
          return;
        }
      } finally {
        // Speech for a stale update cannot delay a ready answer. If it is
        // already playing, finish that sentence while preparing final audio.
        if (commentary && !commentary.playing) commentary.controller.abort();
        if (this.turnRequestId === requestId) this.chatRunning = false;
      }
      if (!active()) return;
      this.hasVoiceTurn = true;
      this.onResult(this.cid);
      await this.playSpeech(reply, active, controller.signal, {
        waitFor: commentary?.playing ? commentary.done : undefined,
      });
      if (!active()) return;
      this.afterReply(approval);
    } catch (error) { if (active()) await this.fail(error); }
    finally {
      if (requestId && this.turnRequestId === requestId) {
        this.turnRequestId = null; this.chatResponse = null; this.chatRunning = false;
      }
    }
  }
  async playSpeech(reply, active, signal, { commentary = false, onStart = () => {}, waitFor } = {}) {
    if (this.settings.engine === 'openai') {
      const parts = speechChunks(reply);
      const prepare = async part => {
        if (!active()) return null;
        const speech = await this.request('speech', { signal, body: JSON.stringify({ text: part }), headers: { 'Content-Type': 'application/json' } });
        const data = await speech.arrayBuffer();
        if (data.byteLength > 4 * 1024 * 1024) throw new Error('Reply audio was too large. Read it in voice chat.');
        if (!active()) return null;
        return this.mic.context.decodeAudioData(data);
      };
      // Keep only the current piece and ONE lookahead. Capture a prefetch
      // failure immediately so interruption cannot leave an unhandled reject.
      const prepareNext = part => prepare(part).then(audio => ({ audio }), error => ({ error }));
      let prepared = prepareNext(parts[0]);
      for (let index = 0; index < parts.length; index++) {
        if (!active()) return;
        if (!commentary) this.state('synthesizing');
        const ready = await prepared;
        if (!active()) return;
        if (ready.error) throw ready.error;
        if (index === 0 && waitFor) await waitFor;
        if (!active()) return;
        await new Promise(resolve => {
          this.playbackDone = resolve;
          this.player = this.mic.context.createBufferSource(); this.player.buffer = ready.audio;
          this.player.connect(this.mic.context.destination); this.player.onended = resolve;
          if (commentary) onStart();
          else this.state('speaking');
          this.player.start();
          // Generate the next piece while this one plays, never before the
          // current piece starts. Stop/interrupt fences both with this turn.
          if (active() && index + 1 < parts.length) prepared = prepareNext(parts[index + 1]);
        });
        if (!active()) return;
        this.player = null; this.playbackDone = null;
      }
    } else {
      if (waitFor) await waitFor;
      if (!active()) return;
      if (!window.speechSynthesis) throw new Error('Device speech is unavailable. Choose an AI voice in Connections.');
      await new Promise((resolve, reject) => {
        this.playbackDone = resolve;
        const utterance = new SpeechSynthesisUtterance(reply); utterance.lang = 'en-US';
        utterance.onend = resolve; utterance.onerror = () => reject(new Error('Reply playback failed. Read it in voice chat.'));
        if (commentary) onStart();
        else this.state('speaking');
        window.speechSynthesis.speak(utterance);
      });
    }
    if (!active()) return;
    this.player = null; this.playbackDone = null;
  }
  async fail(error) {
    const message = error?.name === 'NotAllowedError' ? 'Allow microphone access in your browser, then try again.' : error.message;
    const stopped = this.stop();
    const token = this.generation;
    await stopped;
    if (this.generation === token) this.state('stopped', { error: message });
  }
  async stop() {
    this.clearResults();
    this.seenResults.clear();
    this.voiceTasks.clear();
    this.reviewAlerts.clear();
    this.hasVoiceTurn = false;
    this.waitingApproval = false;
    this.screenLock.setActive(false);
    ++this.generation; ++this.turnGeneration; clearTimeout(this.followTimer); this.recording = null;
    this.interruption = null; this.turnRequestId = null; this.chatRunning = false; this.chatResponse = null;
    this.audioResume = null;
    this.turnAbort?.abort(); this.abort?.abort(); clearInterval(this.heartbeat); this.heartbeat = null;
    this.wakeReject?.(new Error('Listening stopped.')); this.wakeReject = null;
    this.worker?.terminate(); this.worker = null; this.pending = new Float32Array();
    this.stopPlayback();
    this.mic?.stop(); this.mic = null;
    const lease = this.lease; this.lease = ''; this.state('stopped', { level: 0 });
    if (lease) {
      try { await this.fetcher('/api/voice/stop', { method: 'POST', headers: { 'X-Voice-Client': this.clientId, 'X-Voice-Lease': lease }, keepalive: true, signal: AbortSignal.timeout(5000) }); } catch {}
    }
  }
}
