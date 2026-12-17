// A bundled local window. Never render speech as HTML or save it to disk.
export function speech(root, { invoke, subscribe, states, modes, ended, voiceStatus }) {
  root.innerHTML = `<section>
    <strong>Kbot Control</strong>
    <div role="status"></div>
    <label id="plan-label" hidden style="font-size:12px"><input style="vertical-align:middle" type="checkbox" id="plan-text"> Send unfamiliar PC commands to Groq</label>
    <div class="choices actions">
      <button id="grant">Allow PC actions</button><button id="review">Review only</button>
      <button id="mute">Mute</button><button id="return">Chat</button><button id="stop">Stop</button>
    </div>
  </section>`;
  const el = id => root.querySelector('#' + id);
  const status = root.querySelector('[role=status]');
  const controls = root.querySelector('.choices');
  let mode = '', phase = 'off', choosing = false, muted = false, hover = false;
  let notice = '', words = [], index = 0, typing, hiding, fading, disposed = false;
  const show = visible => {
    if (!disposed) invoke('speech_visible', { visible }).catch(() => {});
  };
  const clear = () => {
    clearInterval(typing);
    clearTimeout(fading);
    words = [];
    index = 0;
    status.textContent = '';
    root.classList.remove('caption', 'fade');
  };
  function draw() {
    clearTimeout(hiding);
    const active = mode === 'review' || mode === 'control';
    const menu = choosing || hover || muted || !!notice;
    if (!menu && !words.length) {
      hiding = setTimeout(() => show(false), 450);
      return;
    }
    if (!active && !choosing && !muted && !notice) return show(false);
    controls.hidden = !menu;
    el('plan-label').hidden = !!mode || !menu;
    el('grant').hidden = el('review').hidden = !!mode;
    el('mute').hidden = !active;
    el('stop').textContent = mode ? 'Stop' : 'Close';
    el('return').hidden = !mode;
    root.querySelector('strong').textContent = modes[mode] || 'Kbot Control';
    if (!words.length) status.textContent = notice || (muted ? 'Mic off. Choose a mode to resume.' :
      mode === 'chat' ? 'Stop Chat only before switching modes.' :
      active ? voiceStatus(mode, phase) : 'PC actions send nearby speech for transcription. No wake word.');
    show(true);
  }
  const on = (event, fn) => subscribe(event, fn).catch(() => {});
  on('speech-anchor', ([flip, y]) => {
    root.classList.toggle('flip', flip);
    root.style.setProperty('--mouth', Math.min(116, Math.max(16, y)) + 'px');
  });
  on('choose-control', () => { choosing = true; notice = ''; draw(); });
  on('launcher-hover', value => {
    if (mode === 'control' || mode === 'review') { hover = value; draw(); }
  });
  root.onmouseenter = () => { hover = true; draw(); };
  root.onmouseleave = () => { hover = false; draw(); };
  on('native-mode', value => {
    if (!Object.hasOwn(modes, value)) return;
    clear();
    mode = value;
    el('plan-text').checked = false;
    muted = choosing = hover = false;
    notice = '';
    phase = 'connecting';
    draw();
  });
  on('native-voice', value => {
    if (!Object.hasOwn(states, value)) return;
    phase = value;
    if (ended(value)) {
      clear();
      if (mode && mode !== 'chat' && value !== 'off') notice = states[value];
      mode = '';
      hover = false;
    } else if (words.length && value !== 'speaking') {
      clearInterval(typing);
      clearTimeout(fading);
      if (value === 'listening') {
        status.textContent = words.slice(-14).join(' ');
        status.scrollTop = status.scrollHeight;
        root.classList.add('fade');
        fading = setTimeout(() => { clear(); draw(); }, 1450);
      } else clear();
    }
    draw();
  });
  on('spoken-reply', text => {
    if (!['control', 'review'].includes(mode) || typeof text !== 'string' || !text.trim()) return;
    clear();
    words = text.trim().split(/\s+/);
    root.classList.add('caption');
    const step = () => {
      status.textContent = words.slice(Math.max(0, ++index - 14), index).join(' ');
      status.scrollTop = status.scrollHeight;
      if (index >= words.length) clearInterval(typing);
    };
    draw();
    typing = setInterval(step, 265);
    step();
  });
  async function action(id) {
    const enabled = id === 'grant' || id === 'review';
    const planning = id === 'grant' && el('plan-text').checked;
    el('plan-text').checked = false;
    notice = '';
    try {
      if (enabled || mode) {
        muted = id === 'mute';
        choosing = mode === 'chat' && id === 'stop';
        await invoke('background_voice', { enabled, desktop: enabled, control: id === 'grant',
          ...(planning ? { planning: true } : {}) });
      } else muted = choosing = false;
      if (!enabled) {
        mode = '';
        clear();
        hover = false;
        if (id === 'return') await invoke('open_chat');
        if (!muted && !choosing) show(false);
      }
    } catch (error) {
      notice = String(error);
      draw();
    }
  }
  for (const button of controls.children) button.onclick = () => action(button.id);
  return () => { disposed = true; clear(); clearTimeout(hiding); root.onmouseenter = root.onmouseleave = null; };
}
