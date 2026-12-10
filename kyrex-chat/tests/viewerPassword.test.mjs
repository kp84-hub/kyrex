import assert from 'node:assert/strict';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import {installViewerPassword} from '../../browser-host/viewer-password.mjs';

const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture({host = 'kyrex.tail.ts.net', url = 'https://kyrex.tail.ts.net/vnc.html', saved} = {}) {
  const {window} = new JSDOM('<div id="noVNC_credentials_dlg"><label>Password<input id="noVNC_password_input" type="password"></label></div>', {url});
  const credentials = [];
  const reads = [];
  const sends = [];
  Object.defineProperty(window.navigator, 'credentials', {value: {
    async get(options) { reads.push(options); return saved; },
    async store(value) { credentials.push(value); },
  }});
  window.PasswordCredential = class {
    constructor(value) { Object.assign(this, value); }
  };
  const {document} = window;
  const input = document.getElementById('noVNC_password_input');
  const dialog = document.getElementById('noVNC_credentials_dlg');
  const ui = {
    getSetting(key) { return {host, port: 443, encrypt: true, path: 'websockify'}[key]; },
    connect() {
      this.rfb = new window.EventTarget();
      this.rfb.sendCredentials = value => sends.push(value);
    },
    credentials() { dialog.classList.add('noVNC_open'); },
    setCredentials() {
      this.rfb.sendCredentials({password: input.value});
      input.value = '';
      dialog.classList.remove('noVNC_open');
    },
  };
  installViewerPassword(ui, window);
  ui.connect();
  ui.credentials({detail: {types: ['password']}});
  return {ui, window, input, document, credentials, reads, sends};
}

test('viewer saves only after an opt-in password authenticates', async () => {
  const f = fixture();
  const choice = f.document.getElementById('kyrex_save_viewer_password');
  assert.equal(choice.checked, false);
  f.input.value = 'test-entry';
  choice.checked = true;
  f.ui.setCredentials({});
  await flush();
  assert.deepEqual(f.credentials, []);
  f.ui.rfb.dispatchEvent(new f.window.Event('connect'));
  await flush();
  assert.equal(f.credentials[0].id, 'kyrex-private-browser');
  assert.equal(f.credentials[0].password, 'test-entry');
  assert.equal(f.input.value, '');
  f.window.close();
});

test('viewer reuses the stored credential on its own WebSocket only', async () => {
  const saved = {id: 'kyrex-private-browser', password: 'test-saved'};
  const local = fixture({saved});
  const other = fixture({host: 'other.tail.ts.net', saved});
  const override = fixture({url: 'https://kyrex.tail.ts.net/vnc.html?host=other.tail.ts.net', saved});
  await flush();
  assert.deepEqual(local.sends, [{password: 'test-saved'}]);
  assert.deepEqual(local.reads, [{password: true, mediation: 'silent'}]);
  for (const f of [other, override]) {
    assert.deepEqual(f.sends, []);
    assert.deepEqual(f.reads, []);
    assert.equal(f.document.getElementById('kyrex_save_viewer_password'), null);
  }
  for (const f of [local, other, override]) f.window.close();
});

test('failed passwords are never saved', async () => {
  const f = fixture();
  f.input.value = 'bad-entry';
  f.document.getElementById('kyrex_save_viewer_password').checked = true;
  f.ui.setCredentials({});
  f.ui.rfb.dispatchEvent(new f.window.Event('securityfailure'));
  f.ui.rfb.dispatchEvent(new f.window.Event('connect'));
  await flush();
  assert.deepEqual(f.credentials, []);
  f.window.close();
});
