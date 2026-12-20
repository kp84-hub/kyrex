# Kyrex Chat memory (Firestore)

This is a separate, opt-in store for facts a user explicitly asks Kyrex to
remember across conversations. Existing chat transcripts continue to use the
per-user JSON files; this change does not copy old messages into Firestore.

## Configure the Railway server

Use the **Kyrex-Chat** Firebase project, its default Firestore database in
production mode, and a service account for that project with the Cloud Datastore
User (`roles/datastore.user`) role. Add these Railway **service variables**:

- `KYREX_FIRESTORE_PROJECT_ID=kyrex-chat`: the Kyrex Firebase project ID.
- `KYREX_FIRESTORE_SERVICE_ACCOUNT_JSON`: the complete service-account JSON
  stored as a Railway secret. Never commit it, paste it into a chat, or expose it
  through frontend environment variables.

Both settings are required; the backend refuses credentials whose project ID
does not match. The server client uses IAM and does not rely on Firestore client
Security Rules. No Firebase web app or Hosting setup is needed.

## User behavior

- In any Kyrex Chat conversation: `Remember that I prefer short replies`.
- In any Kyrex Chat conversation: `What do you remember about me?`.
- To remove a fact: `Forget memory <ID>`, using the ID shown in the list.

Only explicit remember commands save facts. At most 24 facts per signed-in user,
500 characters per fact, and 3,500 characters of memory context are fed to an
ordinary or The Overwatcher turn. A Firestore read outage does not stop unrelated
Gmail, Bot, or chat turns. Failed explicit memory operations are surfaced to the
user. Deleting a chat transcript does not delete these user-owned memories;
the explicit forget command deletes individual facts.

## Optional Overwatcher continuity

In Chat privacy, enable sharing saved memories and **Recall earlier Overwatcher chats**.
This independent server-side index does not require Firestore credentials. The
same signed-in owner and coordinator can pick up a discussion across devices.
Use a new thread with that coordinator and ask about a distinctive earlier
topic to test it. Ordinary chats, workspaces and other owners cannot use this
recall path. Normal recent dialogue is independent of this preference.

On each eligible engine request the server derives notes from up to 800 prior
timeline messages, including chats predating opt-in. No close event is required.
Only complete exchanges from the same thread are paired. Recognizable secrets,
memory commands, approval language and certain evidence are skipped on a
best-effort basis. Excerpts can contain personal details. They are untrusted
historical data, never permission to act. A new turn can add at most 3,000
characters to the provider request. There are no separate model or embedding calls.

Under KYREX_DATA_DIR/chat_continuity/<owner hash>/<bot hash>/ the disposable files are

- CONTEXT.md with four recent eligible exchanges
- daily/ and projects/ with dated and thread-grouped excerpts
- TASKS.md with active status snapshots for up to three recent threads, without task text
- MEMORY.md pointing to the existing explicit memory controls
- search.sqlite for keyword ranking with FTS5, falling back to recency if unavailable

The Markdown is generated, so manual edits will be overwritten. Correct durable
facts through the existing forget and remember commands. Delete the source
chat to remove transcript material. Deleting a chat clears the owner's derived
cache and the next eligible request rebuilds it from surviving chats. Turning
either switch off clears the cache and prevents regeneration until opted in
again. Source JSON and Firestore facts have their own deletion controls.
