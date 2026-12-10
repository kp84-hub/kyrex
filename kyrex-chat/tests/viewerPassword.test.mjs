import assert from 'node:assert/strict';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import {installViewerPassword} from '../../browser-host/viewer-password.mjs';

const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture({endpoint = 'wss://kyrex.tail.ts.net/websockify',
  url = 'https://kyrex.tail.ts.net/vnc.html', repeaterID = '', supported = true, saved} = {}) {
  const {window} = new JSDOM('<div id="noVNC_credentials_dlg"><label>Password<input id="noVNC_password_input" type="password"></label></div>', {url});
  const credentials = [];
  const reads = [];
  const sends = [];
  Object.defineProperty(window.navigator, 'credentials', {value: {
    async get(options) { reads.push(options); return saved; },
    async store(value) { credentials.push(value); },
  }});
  if (supported) {
    window.PasswordCredential = class {
      constructor(value) { Object.assign(this, value); }
    };
  }
  const {document} = window;
  const input = document.getElementById('noVNC_password_input');
  const dialog = document.getElementById('noVNC_credentials_dlg');
  const ui = {
    connect() {
      this.rfb = new window.EventTarget();
      this.rfb._url = endpoint;
      this.rfb._repeaterID = repeaterID;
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
  const explicitPort = fixture({endpoint: 'wss://kyrex.tail.ts.net:443/websockify', saved});
  const unsafe = [
    fixture({endpoint: 'wss://other.tail.ts.net/websockify', saved}),
    fixture({endpoint: 'ws://kyrex.tail.ts.net/websockify', saved}),
    fixture({endpoint: 'wss://kyrex.tail.ts.net:8443/websockify', saved}),
    fixture({endpoint: 'wss://kyrex.tail.ts.net/websockify?token=fixture', saved}),
    fixture({repeaterID: 'another-viewer', saved}),
    fixture({url: 'https://kyrex.tail.ts.net/vnc.html?host=other.tail.ts.net', saved}),
  ];
  await flush();
  for (const f of [local, explicitPort]) {
    assert.deepEqual(f.sends, [{password: 'test-saved'}]);
    assert.deepEqual(f.reads, [{password: true, mediation: 'silent'}]);
  }
  for (const f of unsafe) {
    assert.deepEqual(f.sends, []);
    assert.deepEqual(f.reads, []);
    assert.equal(f.document.getElementById('kyrex_save_viewer_password'), null);
  }
  for (const f of [local, explicitPort, ...unsafe]) f.window.close();
});

test('private viewer offers password saving with autoconnect enabled', () => {
  const f = fixture({url: 'https://kyrex.tail.ts.net/vnc.html?autoconnect=1'});
  assert.ok(f.document.getElementById('kyrex_save_viewer_password'));
  f.window.close();
});

test('private viewer explains when browser password saving is unavailable', async () => {
  const f = fixture({supported: false});
  assert.match(f.document.querySelector('[role="status"]').textContent, /Password saving is unavailable/);
  assert.equal(f.document.getElementById('kyrex_save_viewer_password'), null);
  f.input.value = 'test-entry';
  f.ui.setCredentials({});
  await flush();
  assert.deepEqual(f.sends, [{password: 'test-entry'}]);
  assert.deepEqual(f.reads, []);
  assert.deepEqual(f.credentials, []);
  f.window.close();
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
