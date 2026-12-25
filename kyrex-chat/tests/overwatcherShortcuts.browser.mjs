// Run the production app against an intercepted account. No live calendar or SMS access.
import assert from 'node:assert/strict';
import { resolve } from 'node:path';
const { chromium } = await import(process.env.KYREX_TEST_PLAYWRIGHT_MODULE || 'playwright');
const browser = await chromium.launch({headless: true, executablePath: process.env.KYREX_TEST_CHROMIUM || undefined,
  args: ['--no-sandbox', '--disable-dev-shm-usage']});
const ordinary = 'a'.repeat(32), target = 'b'.repeat(32);
const chief = {id: 'owner-assistant', name: 'My assistant', manageable: true, coordinator: true,
  available: true, status: 'running'};
const day = 'Plan my day', texts = 'Check messages';
try {
  for (const scenario of ['default', 'day', 'texts', 'already open', 'paused', 'mismatch', 'draft', 'late draft', 'superseded']) {
    const page = await browser.newPage({viewport: {width: 390, height: 844}, serviceWorkers: 'block'});
    const errors = [], opens = [], posts = [];
    const current = scenario === 'already open' ? target : ordinary;
    const initial = {conversation_id: ordinary, bot_id: null, messages: [], workspace_id: 'private'};
    const bound = {conversation_id: target, bot_id: chief.id, messages: []};
    let release;
    const delay = new Promise(resolve => { release = resolve; });
    page.on('pageerror', error => errors.push(error.message));
    page.setDefaultTimeout(7000);
    await page.addInitScript(id => localStorage.setItem('kyrex-chat.activeConversationId', id), current);
    await page.route('**/*', async route => {
      const req = route.request(), path = new URL(req.url()).pathname;
      if (path === '/auth/options') return route.fulfill({json: {enabled: false}});
      if (!path.startsWith('/api/')) {
        const file = path === '/' ? 'index.html' : path.slice(1);
        return route.fulfill({path: resolve('dist', file)}).catch(() => route.abort());
      }
      let json = {delegations: [], relayed: [], providers: [], workspaces: []};
      if (path === '/api/chat/onboarding') json = {required: false, bot_id: chief.id};
      if (path === '/api/bots') json = {bots: [
        {...chief, id: 'decoy', name: 'The Overwatcher'},
        {...chief, status: scenario === 'paused' ? 'paused' : 'running'},
      ]};
      if (path === '/api/conversations') json = {conversations: [initial, bound]};
      if (path === '/api/conversations/' + ordinary) json = initial;
      if (path === '/api/conversations/' + target) json = bound;
      if (path.endsWith('/conversation')) {
        opens.push(path);
        if (path === '/api/bots/decoy/conversation') {
          json = {conversation_id: 'c'.repeat(32), bot_id: 'decoy', messages: []};
        } else {
          if (scenario === 'superseded' || scenario === 'late draft') await delay;
          json = scenario === 'mismatch' ? initial : bound;
        }
      }
      if (path === '/api/chat') {
        posts.push(req.postDataJSON());
        return route.fulfill({contentType: 'text/event-stream', body: 'data: ' +
          JSON.stringify({type: 'done', conversation_id: target, content: 'Shortcut completed.'}) + '\n\n'});
      }
      return route.fulfill({json});
    });
    await page.goto('http://localhost/' + (scenario === 'default' ? '' : '?conversation=' + current));
    const picker = page.getByLabel('Select Bot', {exact: true});
    await picker.locator('option[value="owner-assistant"]').waitFor({state: 'attached'});
    const label = scenario === 'day' ? day : texts;
    const shortcut = page.getByRole('button', {name: label, exact: true});
    await shortcut.waitFor();
    if (scenario === 'draft') await page.locator('.composer-input').fill('Keep my draft');
    if (scenario === 'default') {
      assert.equal(await picker.inputValue(), chief.id);
      assert.equal(await picker.locator('option:checked').textContent(), 'Kyrex');
      assert.equal(await picker.locator('option[value=""]').count(), 0);
      assert.equal(posts.length, 0);
      await page.locator('.composer-input').fill('Check my calendar for tomorrow');
      await page.locator('.composer-input').press('Enter');
      await page.getByText('Shortcut completed.', {exact: true}).waitFor();
      assert.deepEqual(opens, ['/api/bots/owner-assistant/conversation']);
      assert.equal(posts.length, 1);
      assert.equal(posts[0].conversation_id, target);
      assert.equal(posts[0].message, 'Check my calendar for tomorrow');
      assert.ok(!posts[0].workspace_id);
    } else if (scenario === 'superseded' || scenario === 'late draft') {
      const opening = page.waitForRequest('**/bots/owner-assistant/conversation');
      await shortcut.click();
      await opening;
      if (scenario === 'superseded') {
        await picker.selectOption('decoy');
        await page.waitForFunction(() => document.querySelector('.bot-picker').value === 'decoy'
          && localStorage.getItem('kyrex-chat.activeConversationId') === 'c'.repeat(32));
      } else {
        await page.locator('.composer-input').fill('Still typing');
      }
      const response = page.waitForResponse('**/bots/owner-assistant/conversation');
      release();
      await (await response).finished();
      if (scenario === 'late draft') {
        await page.getByText(/Finish or clear your draft/).waitFor();
        assert.equal(await page.locator('.composer-input').inputValue(), 'Still typing');
      }
      await page.waitForLoadState('networkidle');
      assert.equal(await picker.inputValue(), scenario === 'superseded' ? 'decoy' : '');
      assert.equal(posts.length, 0);
    } else if (['mismatch', 'paused', 'draft'].includes(scenario)) {
      await shortcut.click();
      await page.locator('.banner-text').waitFor();
      assert.equal(await picker.inputValue(), '');
      if (scenario === 'draft') assert.equal(await page.locator('.composer-input').inputValue(), 'Keep my draft');
    } else {
      await shortcut.evaluate(el => { el.click(); el.click(); });
      await page.getByText('Shortcut completed.', {exact: true}).waitFor();
      assert.equal(await picker.inputValue(), chief.id);
      assert.equal(await page.locator('.composer-input').inputValue(), '');
      assert.deepEqual(opens, current === target ? [] : ['/api/bots/owner-assistant/conversation']);
      assert.equal(posts.length, 1);
      assert.equal(posts[0].conversation_id, target);
      assert.equal(posts[0].message, label === day ? 'What’s on my calendar today? Help me plan my day.' : 'Show my latest 5 text conversations.');
      assert.ok(!posts[0].workspace_id && !posts[0].image_ids && !posts[0].device_location);
    }
    if (['paused', 'draft'].includes(scenario)) assert.equal(opens.length, 0);
    if (['paused', 'draft', 'mismatch', 'superseded'].includes(scenario)) assert.equal(posts.length, 0);
    assert.deepEqual(errors, []);
    await page.close();
    console.log('Overwatcher shortcut passed:', scenario);
  }
} finally { await browser.close(); }
