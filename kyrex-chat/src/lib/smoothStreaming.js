// Turn irregular provider chunks into a steady visual text stream.
// The server's final text remains authoritative; this only controls pacing.
export function createTextStreamSmoother(onText, options = {}) {
  const raf = options.raf || requestAnimationFrame;
  const caf = options.caf || cancelAnimationFrame;
  const baseChars = options.baseChars || 3;
  let lastTime = null;
  let credit = 0;
  let started = false;
  let opening = false;
  let finishing = false;
  let shown = '';
  let target = '';
  let frame = null;
  let stopped = false;
  let terminal = null;
  let waiters = [];

  const settle = () => {
    const pending = waiters;
    waiters = [];
    pending.forEach((resolve) => resolve());
  };

  const tick = (time) => {
    frame = null;
    if (stopped) return;
    const remaining = target.length - shown.length;
    if (remaining > 0) {
      // Carry fractional characters across frames so 120 Hz gives smaller
      // increments at the same reading speed. Never bank time while idle.
      const elapsed = lastTime == null || !Number.isFinite(time)
        ? 1000 / 120 : Math.max(0, Math.min(32, time - lastTime));
      lastTime = time;
      const rate = Math.min(1440, (baseChars * 75 + remaining * 2.6) * (finishing ? 1.45 : 1));
      credit += elapsed * rate / 1000;
      let count = Math.min(remaining, 24, Math.floor(credit));
      credit -= Math.floor(credit);
      if (!started) {
        // Show a short opening word, even for a single large provider chunk.
        count = target.match(/^\S{1,12}(?=\s|$)/u)?.[0].length || Math.min(remaining, 3);
        started = true;
      }
      if (!count) {
        frame = raf(tick);
        return;
      }
      if (/[\uD800-\uDBFF]/.test(target[shown.length + count - 1])) {
        if (count < remaining) count += count === 24 ? -1 : 1;
        else if (!finishing) count--;
      }
      if (!count) { lastTime = null; return; }
      shown = target.slice(0, shown.length + count);
      onText(shown);
    }
    if (shown.length < target.length) {
      frame = raf(tick);
      return;
    }
    lastTime = null;
    credit = 0;
    if (terminal) {
      const done = terminal;
      terminal = null;
      done(shown);
    }
    settle();
  };

  const schedule = () => {
    if (!stopped && frame == null) frame = raf(tick);
  };

  return {
    push(chunk) {
      if (stopped || typeof chunk !== 'string' || !chunk) return;
      target += chunk;
      if (!started && !opening && frame == null) {
        // Coalesce synchronous deltas and honor cancellation before first paint.
        opening = true;
        queueMicrotask(() => {
          opening = false;
          if (!stopped && frame == null) tick();
        });
      } else if (!opening) schedule();
    },
    finish(authoritative, onFinished) {
      if (stopped) return;
      const finalText = typeof authoritative === 'string' ? authoritative : target;
      finishing = true;
      target = finalText;
      if (!target.startsWith(shown)) {
        // Retain the matching prefix and animate the corrected suffix.
        let length = 0;
        while (length < shown.length && shown[length] === target[length]) length++;
        if (length && /[\uD800-\uDBFF]/.test(target[length - 1])) length--;
        shown = target.slice(0, length);
        onText(shown);
      }
      terminal = typeof onFinished === 'function' ? onFinished : null;
      opening = false;
      schedule();
    },
    whenIdle() {
      if (stopped || (frame == null && shown.length >= target.length && !terminal)) {
        return Promise.resolve();
      }
      return new Promise((resolve) => waiters.push(resolve));
    },
    cancel() {
      stopped = true;
      if (frame != null) caf(frame);
      frame = null;
      terminal = null;
      settle();
    },
  };
}
