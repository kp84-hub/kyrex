import assert from 'node:assert/strict';
import test from 'node:test';
import { createTextStreamSmoother } from '../src/lib/smoothStreaming.js';

function clock() {
  let next = 1;
  const callbacks = new Map();
  return {
    raf(fn) { const id = next++; callbacks.set(id, fn); return id; },
    caf(id) { callbacks.delete(id); },
    step(time) {
      const current = [...callbacks.values()];
      callbacks.clear();
      current.forEach((fn) => fn(time));
    },
    pending() { return callbacks.size; },
  };
}

test('irregular chunks become progressive frames and finish authoritatively', async () => {
  const c = clock();
  const seen = [];
  let finished = null;
  const smoother = createTextStreamSmoother((text) => seen.push(text), {
    raf: c.raf, caf: c.caf, baseChars: 2,
  });
  smoother.push('Hello');
  smoother.push(' world');
  smoother.finish('Hello world!', (text) => { finished = text; });
  while (c.pending()) c.step();
  await smoother.whenIdle();
  assert.ok(seen.length > 2);
  assert.equal(seen.at(-1), 'Hello world!');
  assert.equal(finished, 'Hello world!');
});

test('authoritative non-prefix replaces streamed text without duplication', () => {
  const c = clock();
  const seen = [];
  const smoother = createTextStreamSmoother((text) => seen.push(text), {
    raf: c.raf, caf: c.caf, baseChars: 20,
  });
  smoother.push('partial');
  c.step();
  smoother.finish('correct final');
  while (c.pending()) c.step();
  assert.equal(seen.at(-1), 'correct final');
  assert.ok(!seen.at(-1).includes('partialcorrect'));
});

test('cancel stops pending animation work', async () => {
  const c = clock();
  const seen = [];
  const smoother = createTextStreamSmoother((text) => seen.push(text), {
    raf: c.raf, caf: c.caf,
  });
  smoother.push('never rendered');
  smoother.cancel();
  c.step();
  await smoother.whenIdle();
  assert.deepEqual(seen, []);
});

test('first word appears before the next paint and cancellation stops the rest', async () => {
  const c = clock();
  const seen = [];
  const s = createTextStreamSmoother(text => seen.push(text), c);
  s.push('Hello there, this arrived together');
  await Promise.resolve();
  assert.deepEqual(seen, ['Hello']);
  s.cancel();
  c.step(100);
  await s.whenIdle();
  assert.equal(seen.length, 1);
});

function playback(hz, size, gap = 0) {
  const c = clock();
  const seen = [];
  const s = createTextStreamSmoother(text => seen.push(text), c);
  const text = 'x'.repeat(size);
  s.finish(text);
  let frames = 0;
  while (c.pending() && frames < 1000) {
    c.step(frames * 1000 / hz + (frames ? gap : 0));
    frames++;
  }
  assert.equal(seen.at(-1), text);
  assert.ok(seen.length > 3);
  seen.forEach((part, i) => assert.ok(part.length - (seen[i-1]?.length || 0) <= 24));
  return (frames - 1) * 1000 / hz;
}

test('smooth catch-up takes similar time at 60 and 120 Hz', () => {
  for (const size of [80, 240, 600, 1000]) {
    assert.ok(Math.abs(playback(60, size) - playback(120, size)) < 40);
  }
  playback(120, 1000, 5000);
});

test('a corrected final paragraph stays progressive', async () => {
  const c = clock();
  const seen = [];
  const s = createTextStreamSmoother(text => seen.push(text), c);
  s.push('Original text');
  await Promise.resolve();
  const final = 'Corrected '.repeat(50);
  s.finish(final);
  c.step(20);
  assert.ok(seen.at(-1).length < final.length);
  while (c.pending()) c.step();
  assert.equal(seen.at(-1), final);
});

test('split emoji stays intact across streamed chunks', async () => {
  const c = clock();
  const seen = [];
  const s = createTextStreamSmoother(text => seen.push(text), c);
  s.push('\ud83d');
  await Promise.resolve();
  s.push('\ude03 hello');
  s.finish('😃 hello');
  while (c.pending()) c.step();
  assert.ok(seen.every(text => !/[\ud800-\udbff]$/.test(text)));
  assert.equal(seen.at(-1), '😃 hello');
});
