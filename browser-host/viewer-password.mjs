// The browser password manager is used only on the private viewer origin.
// noVNC still authenticates against the existing VNC server on every connection.
const CREDENTIAL_ID = 'kyrex-private-browser';

export function installViewerPassword(ui, win) {
  const origin = win.location;
  if (win.top !== win || origin.protocol !== 'https:' || !origin.hostname.endsWith('.ts.net')
      || origin.hash || [...new URLSearchParams(origin.search)].some(([name, value]) =>
        name !== 'autoconnect' || !['0', '1', 'false', 'true'].includes(value))) return;

  const manager = win.navigator.credentials;
  const supportsSaving = typeof win.PasswordCredential === 'function' && manager?.get && manager?.store;
  const document = win.document;
  const passwordInput = () => document.getElementById('noVNC_password_input');
  let controls;
  let triedSaved = false;

  function isPrivateViewer(rfb) {
    // noVNC 1.3 and 1.6 keep the resolved WebSocket URL on the RFB instance.
    // Use that endpoint so equivalent settings work and other hosts fail closed.
    if (!rfb || rfb !== ui.rfb || rfb._repeaterID !== '' || !rfb._url) return false;
    const expected = new URL('/websockify', origin.href);
    expected.protocol = 'wss:';
    try {
      return new URL(rfb._url).href === expected.href;
    } catch {
      return false;
    }
  }

  function addControls() {
    const field = passwordInput();
    if (!field?.parentElement) return null;
    const panel = document.createElement('div');
    const status = document.createElement('div');
    status.setAttribute('role', 'status');
    let checkbox;
    if (supportsSaving) {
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
        retrieve(ui.rfb, 'optional');
      });
      panel.append(label, useSaved);
    } else {
      status.textContent = 'Password saving is unavailable in this browser. You can still enter the viewer password to connect.';
    }
    panel.append(status);
    field.parentElement.append(panel);
    return {panel, checkbox, status};
  }

  const credentials = ui.credentials;
  ui.credentials = function (event) {
    credentials.call(this, event);
    const rfb = ui.rfb;
    const eligible = isPrivateViewer(rfb) && event.detail.types.includes('password')
      && !event.detail.types.includes('username');
    if (controls) {
      controls.panel.hidden = !eligible;
      if (controls.checkbox) {
        controls.checkbox.checked = false;
        controls.status.textContent = '';
      }
    }
    if (!eligible) return;
    controls ??= addControls();
    if (!supportsSaving || triedSaved) return;
    triedSaved = true;
    retrieve(rfb, 'silent');
  };

  function retrieve(rfb, mediation) {
    if (!isPrivateViewer(rfb) || controls?.panel.hidden) return;
    Promise.resolve().then(() => manager.get({password: true, mediation})).then(saved => {
      const input = passwordInput();
      const dialog = document.getElementById('noVNC_credentials_dlg');
      if (!isPrivateViewer(rfb) || controls?.panel.hidden || input?.value
          || !dialog?.classList.contains('noVNC_open')) return;
      if (saved?.id !== CREDENTIAL_ID || !saved.password) {
        if (mediation === 'optional') controls.status.textContent = 'No saved viewer password is available.';
        return;
      }
      rfb.sendCredentials({password: saved.password});
      dialog.classList.remove('noVNC_open');
    }).catch(() => {
      if (mediation === 'optional' && isPrivateViewer(rfb)) {
        controls.status.textContent = 'This browser could not open its password manager.';
      }
    });
  }

  const setCredentials = ui.setCredentials;
  ui.setCredentials = function (event) {
    const rfb = ui.rfb;
    const choice = controls?.checkbox;
    let password = isPrivateViewer(rfb) && !controls?.panel.hidden && choice?.checked ? passwordInput()?.value : '';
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
