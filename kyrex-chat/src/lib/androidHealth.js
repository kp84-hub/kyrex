const proof = /^[A-Za-z0-9_-]{43,128}$/;
const appKey = 'kyrex.android.app';
function currentApp() {
  try { return window.sessionStorage.getItem(appKey); } catch { return null; }
}
const pendingKey = 'kyrex.android.health.setup.v1';

export function readAndroidHealthSetup(location, storage) {
  const params = new URLSearchParams(location.search);
  let value = null;
  try {
    if (params.has('android_app') || params.has('android_health') || params.has('android_device')) {
      if (params.get('android_app') === 'next') storage.setItem(appKey, 'next');
      else storage.removeItem(appKey);
    }
    if (params.get('android_health') === '1' || params.has('android_device')) {
      value = { next: params.get('android_app') === 'next', challenge: params.get('challenge'), state: params.get('state'),
        capability: params.get('android_health') === '1' ? 'health' : params.get('android_device') };
      if (typeof value.challenge !== 'string' || value.challenge.length !== 43 ||
          !proof.test(value.challenge) || typeof value.state !== 'string' || !proof.test(value.state) ||
          !['health', 'voice', 'messages'].includes(value.capability)) {
        storage.removeItem(pendingKey);
        return { invalid: true };
      }
      value.expires = Date.now() + 10 * 60 * 1000;
      storage.setItem(pendingKey, JSON.stringify(value));
    } else {
      value = JSON.parse(storage.getItem(pendingKey) || 'null');
      if (!value || !Number.isFinite(value.expires) || value.expires < Date.now() ||
          !proof.test(value.challenge || '') || !proof.test(value.state || '') ||
          !['health', 'voice', 'messages'].includes(value.capability)) {
        storage.removeItem(pendingKey);
        return null;
      }
    }
    return value;
  } catch { return params.get('android_health') === '1' || params.has('android_device') ? { invalid: true } : null; }
}

export function clearAndroidHealthSetup(storage) { storage.removeItem(pendingKey); }

export function androidHealthIntent(result = null) {
  return androidNativeIntent('health', result);
}

export function androidNativeIntent(capability, result = null, next = currentApp() === 'next') {
  if (!['health', 'voice', 'messages', 'licenses'].includes(capability)) throw new Error('Unsupported phone settings.');
  const target = next === true ? 'scheme=kyrex-next;package=com.kyrex.chat.next;end'
    : 'scheme=kyrex-chat;package=com.kyrex.chat;end';
  if (!result) return `intent://${capability}/start#Intent;${target}`;
  if (!proof.test(result.code || '') || !proof.test(result.state || '')) throw new Error('Invalid phone connection.');
  return `intent://${capability}/complete?code=${encodeURIComponent(result.code)}&state=${encodeURIComponent(result.state)}#Intent;${target}`;
}
