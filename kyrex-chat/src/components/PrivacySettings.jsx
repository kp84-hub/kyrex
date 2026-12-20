import React, { useEffect, useState } from 'react';
import { getChatPrivacy, saveChatPrivacy } from '../lib/api.js';

export default function PrivacySettings() {
  const [settings, setSettings] = useState(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    getChatPrivacy().then((value) => { if (active) setSettings(value); })
      .catch((err) => { if (active) setError(err.message); });
    return () => { active = false; };
  }, []);
  const save = async (preferences) => {
    setSaving(true);
    setError('');
    try { setSettings(await saveChatPrivacy(preferences)); }
    catch (err) { setError(err.message); }
    finally { setSaving(false); }
  };
  return (
    <section className="chat-privacy" aria-label="Chat privacy">
      <h3>Privacy</h3>
      <p>Kyrex filters recognizable passwords, API keys, access tokens, Social Security numbers, payment card numbers, labeled bank account numbers, and login codes before model requests. Names, email text, calendar details, and messages needed for your task can still reach your selected provider.</p>
      <p>Email reads use focused excerpts when available, omit recognizable quoted reply history, and limit the text sent to models. Earlier email evidence bodies are withheld on later turns; metadata and event facts can remain. This does not trim the email text displayed in Kyrex.</p>
      <p>Filtering is best effort. Medical, legal, work, and other private details can still be present in an excerpt.</p>
      <label>
        <input type="checkbox" checked={settings?.share_saved_memory ?? false}
          disabled={!settings || saving} onChange={e => save({ share_saved_memory: e.target.checked })} />
        Share saved memories with models
      </label>
      <p>Turning this off stops adding saved memories to future requests. Memories stay saved; details already in this chat remain part of its history.</p>
      <label>
        <input type="checkbox" checked={settings?.chat_continuity ?? false}
          disabled={!settings?.share_saved_memory || saving}
          onChange={e => save({ share_saved_memory: true, chat_continuity: e.target.checked })} />
        Recall earlier Overwatcher chats
      </label>
      <p>Include excerpts from earlier chats with the same coordinator in model requests.
        Turning either switch off deletes the extra notes and search index. Original chats
        and normal recent history remain. Turning recall back on rebuilds from existing chats.</p>
      <p>Chat history is stored on your Kyrex server. Provider retention and training depend on your selected model.</p>
      {saving && <span role="status">Saving…</span>}
      {error && <div className="message-error" role="alert">{error}</div>}
    </section>
  );
}
