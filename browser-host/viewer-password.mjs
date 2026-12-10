// The browser password manager is used only on the private viewer origin.
// noVNC still authenticates against the existing VNC server on every connection.
const CREDENTIAL_ID = 'kyrex-private-browser';

export function installViewerPassword(ui, win) {
  const manager = win.navigator.credentials;
  const origin = win.location;
  if (win.top !== win || origin.protocol !== 'https:' || !origin.hostname.endsWith('.ts.net')
      || origin.search || origin.hash || typeof win.PasswordCredential !== 'function'
      || !manager?.get || !manager?.store) return;

  const document = win.document;
  const passwordInput = () => document.getElementById('noVNC_password_input');
  let localConnection;
  let triedSaved = false;

  const connect = ui.connect;
  ui.connect = function (...args) {
    if (ui.rfb) return connect.apply(this, args);
    const host = ui.getSetting('host');
    // Newer noVNC uses the page origin directly when the host field is blank.
    const currentHost = !host || (ui.getSetting('encrypt') && host === origin.hostname
      && String(ui.getSetting('port') || '443') === String(origin.port || '443'));
    const sameViewer = currentHost && ui.getSetting('path') === 'websockify'
      && !ui.getSetting('repeaterID');
    const result = connect.apply(this, args);
    localConnection = sameViewer ? ui.rfb : undefined;
    return result;
  };

  function saveChoice() {
    const field = passwordInput();
    if (!field?.parentElement) return null;
    let checkbox = document.getElementById('kyrex_save_viewer_password');
    if (!checkbox) {
      checkbox = document.createElement('input');
      checkbox.id = 'kyrex_save_viewer_password';
      checkbox.type = 'checkbox';
      const label = document.createElement('label');
      label.style.display = 'block';
      label.append(checkbox, ' Save viewer password in this browser');
      const useSaved = document.createElement('button');
      useSaved.type = 'button';
      useSaved.textContent = 'Use saved viewer password';
      useSaved.addEventListener('click', () => {
        if (localConnection && ui.rfb === localConnection) retrieve(localConnection, 'optional');
      });
      field.parentElement.append(label, useSaved);
    }
    return checkbox;
  }

  const credentials = ui.credentials;
  ui.credentials = function (event) {
    credentials.call(this, event);
    const rfb = localConnection;
    if (!rfb || rfb !== ui.rfb || !event.detail.types.includes('password')
        || event.detail.types.includes('username')) return;
    saveChoice();
    if (triedSaved) return;
    triedSaved = true;
    retrieve(rfb, 'silent');
  };

  function retrieve(rfb, mediation) {
    Promise.resolve().then(() => manager.get({password: true, mediation})).then(saved => {
      const input = passwordInput();
      const dialog = document.getElementById('noVNC_credentials_dlg');
      if (saved?.id !== CREDENTIAL_ID || !saved.password || rfb !== ui.rfb || input?.value
          || !dialog?.classList.contains('noVNC_open')) return;
      rfb.sendCredentials({password: saved.password});
      dialog.classList.remove('noVNC_open');
    }).catch(() => {}); // Original noVNC password entry remains available.
  }

  const setCredentials = ui.setCredentials;
  ui.setCredentials = function (event) {
    const rfb = localConnection;
    const choice = document.getElementById('kyrex_save_viewer_password');
    let password = rfb && rfb === ui.rfb && choice?.checked ? passwordInput()?.value : '';
    if (choice) choice.checked = false;
    if (password) {
      const clear = () => {
        password = '';
        rfb.removeEventListener('connect', save);
        rfb.removeEventListener('disconnect', clear);
        rfb.removeEventListener('securityfailure', clear);
      };
      const save = () => {
        const value = password;
        clear();
        Promise.resolve().then(() => manager.store(new win.PasswordCredential({
          id: CREDENTIAL_ID, name: 'Kyrex private browser', password: value,
        }))).catch(() => {});
      };
      rfb.addEventListener('connect', save);
      rfb.addEventListener('disconnect', clear);
      rfb.addEventListener('securityfailure', clear);
    }
    return setCredentials.call(this, event);
  };
}
