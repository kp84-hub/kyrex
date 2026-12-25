// Browser fixture: real attachment/composer rendering, no account or Groq call.
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { resolve, extname } from 'node:path';
const { chromium } = await import(process.env.KYREX_TEST_PLAYWRIGHT_MODULE || 'playwright');
const cid = 'a'.repeat(32), iid = 'b'.repeat(32), root = resolve('dist');
const pixels = await readFile(resolve('../kyrex-desktop/public/companion.png'));
const posts = [], errors = [];
let messages = [];
let profile = { owner: 'example-handle', name: 'example-handle', kind: 'independent', complete: true };
const server = createServer(async (req, res) => {
  const url = new URL(req.url, 'http://localhost');
  if (url.pathname === '/auth/options') {
    res.writeHead(200, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ enabled: true })); return;
  }
  if (url.pathname.startsWith('/api/')) {
    let data = { bots: [], providers: [], workspaces: [], delegations: [], relayed: [] };
    if (url.pathname === '/api/me') data = { authenticated: true };
    if (url.pathname === '/api/account') data = { account: profile };
    if (url.pathname === '/api/account/profile') {
      assert.equal(req.method, 'PUT');
      let body = ''; for await (const chunk of req) body += chunk;
      assert.deepEqual(JSON.parse(body), { name: 'Alex Example' });
      profile = { ...profile, name: JSON.parse(body).name };
      data = { account: profile };
    }
    if (url.pathname === '/api/chat/onboarding') data = { required: false };
    if (url.pathname === '/api/bots') data = { bots: [{ id: 'chief', name: 'The Overwatcher', status: 'running', available: true, coordinator: true, manageable: true }] };
    if (url.pathname === '/api/conversations') data = { conversations: [{ conversation_id: cid, title: 'Kbot image', bot_id: 'chief' }] };
    if (url.pathname === `/api/conversations/${cid}`) data = { conversation_id: cid, bot_id: 'chief', messages };
    if (url.pathname === `/api/conversations/${cid}/images`) {
      let size = 0; for await (const chunk of req) size += chunk.length;
      assert.ok(size > 1000);
      data = { id: iid, url: `/api/conversations/${cid}/images/${iid}` };
    }
    if (url.pathname === `/api/conversations/${cid}/images/${iid}`) {
      res.writeHead(200, { 'Content-Type': 'image/png' }); res.end(pixels); return;
    }
    if (url.pathname === '/api/chat') {
      let body = ''; for await (const chunk of req) body += chunk;
      const post = JSON.parse(body); posts.push(post);
      assert.deepEqual(post.image_ids, [iid]);
      messages = [{ id: 'u', role: 'user', content: post.message, images: [{ id: iid, url: `/api/conversations/${cid}/images/${iid}` }] },
        { id: 'r', role: 'assistant', content: 'Kbot has blue eyes and rocket boots.' }];
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      res.end('data: ' + JSON.stringify({ type: 'done', conversation_id: cid, content: messages[1].content }) + '\n\n'); return;
    }
    res.writeHead(200, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(data)); return;
  }
  try {
    const file = resolve(root, '.' + (url.pathname === '/' ? '/index.html' : url.pathname));
    if (!file.startsWith(root + '/')) { res.writeHead(404); res.end(); return; }
    res.writeHead(200, { 'Content-Type': ({ '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css' })[extname(file)] || 'application/octet-stream' });
    res.end(await readFile(file));
  } catch { res.writeHead(404); res.end(); }
});
await new Promise(done => server.listen(0, '127.0.0.1', done));
const base = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch({ headless: true, executablePath: process.env.KYREX_TEST_CHROMIUM || undefined,
  args: ['--no-sandbox', '--disable-dev-shm-usage'] });
try {
  for (const [width, height, compact] of [[320, 300, true], [390, 844, false], [1280, 800, false]]) {
    messages = [];
    const page = await browser.newPage({ viewport: { width, height } });
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(id => localStorage.setItem('kyrex-chat.activeConversationId', id), cid);
    await page.goto(base + (compact ? '/?surface=kbot' : '/'));
    if (!compact) {
      await page.locator('.chat-welcome .kyrex-wave').waitFor();
      const shot = async view => {
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
        if (process.env.KYREX_WAVE_SCREENSHOTS)
          await page.screenshot({animations: 'disabled', path: 'wave-' + view + '-' + width + '.png'});
      };
      if (width === 390) {
        assert.equal(await page.locator('.chat-welcome h1').innerText(), 'How can I help?');
        await page.getByRole('button', {name: 'Toggle conversation list'}).click();
        await page.getByRole('button', { name: 'Settings', exact: true }).click();
        await page.getByLabel('Preferred name', {exact: true}).fill('Alex Example');
        await page.getByRole('button', {name: 'Save name', exact: true}).click();
        await page.getByText('Preferred name saved.', {exact: true}).waitFor();
        await page.locator('.provider-settings .settings-close').first().click();
        await page.locator('.chat-welcome').waitFor();
      }
      assert.match(await page.locator('.chat-welcome h1').innerText(), /^Good (morning|afternoon|evening), Alex$/);
      await page.getByRole('button', {name: 'Check messages', exact: true}).waitFor();
      await shot('chat');
      await page.getByRole('button', {name: 'Voice controls'}).click();
      await page.locator('.voice-panel .kyrex-wave').waitFor();
      const size = await page.locator('.voice-panel').boundingBox();
      assert.equal(size.width, width);
      assert.equal(size.height, height);
      await shot('voice');
      await page.getByRole('button', {name: 'Switch to keyboard'}).click();
      assert.ok(await page.locator('.composer-input').evaluate(el => el === document.activeElement));
      await page.getByRole('button', {name: 'Attachments and settings'}).click();
    }
    await page.getByRole('button', { name: 'Attach images', exact: true }).waitFor();
    await page.locator('input[type=file]').setInputFiles({ name: 'Kbot.png', mimeType: 'image/png', buffer: pixels });
    await page.getByAltText('Attached image 1', { exact: true }).waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    if (process.env.KYREX_VISION_SCREENSHOT && compact) await page.screenshot({ path: process.env.KYREX_VISION_SCREENSHOT });
    await page.getByRole('button', { name: 'Send message', exact: true }).click();
    await page.getByText('Kbot has blue eyes and rocket boots.', { exact: true }).waitFor();
    await page.getByAltText('Uploaded image 1', { exact: true }).waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await page.close();
  }
  assert.equal(posts.length, 3); assert.deepEqual(errors, []);
  console.log('Kbot, mobile and desktop image previews/upload/answer rendering passed');
} finally { await browser.close(); await new Promise(done => server.close(done)); }
