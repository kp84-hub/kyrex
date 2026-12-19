# Kyrex Chat desktop companion

A Windows 10/11 companion that keeps a small, draggable Kbot mascot above the
desktop. Click him to open or hide a speech bubble beside him. Compact starts at
320 × 300; the window-size picker also offers Medium (640 × 620) and Full screen
(the display's usable work area, keeping the taskbar accessible). Sizes scale
with display DPI and shrink to fit smaller screens. It loads the existing
hosted Kyrex Chat UI and uses the same account, chats, bots, connectors, reviews
and task execution as the website. This is separate from the Kyrex IDE and does
not bundle a local agent engine.

## Install and use

1. Deploy this change to the existing Cloud/Chat service first. It adds the
   desktop session handoff, Talk shortcut listener and compact Kbot Chat surface.
2. In GitHub Actions, open **Build Kyrex Chat companion**, choose a successful
   Windows run and download **Kyrex-Chat-Windows** from its artifacts. Unzip it
   and run the per-user setup `.exe`. The initial build is unsigned.
3. Choose **Sign in** in Companion settings or **Sign in in browser** in the
   signed-out bubble. Finish account sign-in in your normal browser and allow
   the `kyrex-chat` link to return to the companion.
   Use the same account as the website; no provider API key goes into the shell.
4. Click Kbot to chat; drag him to move him and his bubble. Right-click the floating icon
   for settings. The tray menu can open Chat, start Talk, hide/show the floating
   icon, reset its position, or quit.

| Control | Behavior |
| --- | --- |
| Hold Kbot for 0.6 seconds | Open the notification inbox in his bubble |
| N while Kbot is focused | Open notifications using the keyboard |
| Ctrl + Alt + Space | Open/hide the existing Chat panel |
| Ctrl + Alt + K | Open Chat and start **Talk now**, if voice is configured and idle |
| Fly around | On by default; switch off in Companion settings to park Kbot |
| Hover or keyboard focus | Stop flying; hover wakes him from a nap |
| Drag Kbot | Move him and pause flights for 30 seconds after the last move |
| Keep Chat on top | Optional pinning for the Chat panel; the floating icon is always on top |
| Window size (window icon) | Choose Compact, Medium, or Full screen; remembers the choice after hiding or restarting |
| Start with Windows | Explicit opt-in; starts the icon in the background |
| Desktop alerts | Explicit opt-in; generic alerts for an increased unread count, without message content |
| Close Chat | Hide its existing window; accepted server tasks keep running |
| Quit Kyrex | Exit the companion; server tasks keep running |

With **Fly around** enabled, Kbot gently explores his current display's work
area. About 24 seconds into a flight he gets carried away with his rockets,
bumps the top edge and shakes off a few stars. After roughly a minute of active
flying he rests with closed eyes and quiet jets for 25 seconds. Hover wakes him;
clicking still opens Chat and holding still opens notifications. He stays put
while hovered, keyboard-focused, hidden, or while Chat/Companion settings is
open. Windows **Show animations** / reduced motion stops autonomous motion and
pose animation. Movement uses display bounds, not screen content or global
mouse tracking. Drag him to another display to explore there; positions use
physical pixels and that display's DPI and work area, excluding the taskbar.

Notifications update while the companion is running, about every 20 seconds.
Hold Kbot briefly to read the same notification inbox as browser Chat, then
select an alert to open its conversation. The tray and Companion settings also
have a Notifications action. A normal click still opens Chat and dragging never
opens notifications. No bell is added to the bubble header.
The icon shows an unread badge and the tray tooltip shows its count. Windows
notification settings can suppress alerts. After a session expires, sign in
again from the tray's **Companion settings / Sign in** action.

### Background voice on Windows

Click the floating Kbot for normal Kyrex Chat. Select **Kbot Control** in
the tray menu to focus the local session controls. Opening this panel never
starts the microphone or gives Chat permission to act on the PC.

Right-click Kbot and choose **Chat only** for voice without screen or control, or **Kbot Control** for reviewed snapshots after signing in. This moves
the active voice session to this PC. No separate pairing code or tray app is
needed. The bundled worker uses the desktop session in memory. Wake detection
runs locally. Commands go to the configured speech provider. Save credentials
in Chat's Voice settings first. Closing the bubble keeps background voice
running while Windows is awake. Stop from settings or the tray. Signing out
or quitting ends listening. Start with Windows does not activate the mic.

In Review only, say “Kyrex”, wait for the tone and ask “What am I looking at?” with a harmless
Notepad window in front. Review the preview and cancel once, then repeat and
choose Share once. A shared capture is saved in Chat and analyzed by the
configured Vision Bot. Verify the spoken description, then stop and verify
the listening indicator clears. Chat's existing Talk shortcut remains available.

Connections open consent pages in the normal browser. If a reserved blank
popup cannot open, Chat shows **Continue connecting**; click that link and
return after consent. A connection's owner binding and callback validation stay
on the server. Desktop sign-in also signs that normal browser into the same
Kyrex account for authenticated connection setup/callback pages; the companion
receives a separate session through its PKCE handoff. The remote Chat page cannot start the native listener or request a screenshot.

The bubble has no title bar or taskbar entry. Its tail points toward Kbot and
stays within the display work area, including on mixed-DPI monitors. Kbot glows
while listening and moves his mouth while replying or speaking. The small
microphone starts the existing Talk mode only when clicked. The robot-face picker
starts a chat with a running Bot; its name stays visible beneath Kbot. The menu keeps chat
history, Bot selection and settings available; the expand arrow opens the same
conversation in full browser Chat, keeping the bubble and its unsent draft. The
separate window-size picker resizes the same bubble without reloading it,
switching conversations or interrupting work. It appears with companion 0.1.4
or newer; deploy the Chat UI and install the updated companion to use it.
Escape or × hides the bubble. Messages and
existing approval/review controls remain scrollable in the small surface.

## Development

On Windows install Node 24, Rust stable, the Visual Studio C++ build tools and
WebView2 ([Tauri prerequisites](https://v2.tauri.app/start/prerequisites/)). Then:

```powershell
cd kyrex-desktop
npm ci
npm test
npm run tauri dev
```

For an installer, run `npm run tauri -- build --bundles nsis -- --locked`. No
Python sidecar is needed. The Windows workflow runs native policy tests,
Clippy, frontend tests, builds the installer, and starts the real WebView2
windows/tray with `--smoke-test` without signing in, loading the remote app or
opening a microphone. The browser-voice test remains a controlled UI test;
test microphone permissions, browser consent and sign-in on a real PC before
calling those live-verified.

The default Chat origin is `https://chat.kyrex.dev`. For a separate deployment,
set `KYREX_DESKTOP_CHAT_URL` to its HTTPS origin **when building**. Paths,
embedded credentials, queries and non-HTTPS addresses are rejected. The origin
cannot be changed by a chat message or remote page. An explicit server
`KYREX_DESKTOP_REDIRECT_ALLOWLIST` must include `kyrex-chat://auth/callback` (keep
`kyrex://auth/callback` for the IDE). Without that override, both are enabled.
Chat's desktop login reuses the website's configured `/auth/callback`; it
doesn't require changing the GitHub OAuth App or the IDE's callback URL.

With account onboarding enabled, the signed-out bubble is an opaque, compact
sign-in panel with a hide control. Provider login and account setup stay in the
normal browser. The account-based Kbot flow stores short-lived transactions,
PKCE-bound handoffs and one-time cookie-conversion credentials in the existing
account database, with encrypted payloads and keyed bearer digests. Each step
can run in a fresh web process without losing the pending request. Expiry,
redirect checks, origin checks, device revocation and single-use consumption
remain enforced. The cookie-conversion credential cannot access ordinary APIs
or refresh itself. The IDE and legacy account-disabled login keep their existing
token behavior. A lost response after consuming a credential requires a fresh
sign-in; it is never blindly replayed.

Deploy the Cloud/Chat changes together with the same persistent data directory
and stable session/encryption secret. No companion installer change is needed.
Old process-local requests may still expire during deployment; start a fresh
sign-in from Kbot afterward. Browser account UI tests and fresh-process HTTP
tests are controlled checks, not verification of an installed Windows login.

## Replace the icon

The floating launcher and settings use the transparent Kyrex rocket mascot in
`public/companion.png`. Its hand and foot thrusters are part of the artwork.
The launcher has no background disc. Its four exhaust plumes pulse independently
while the mascot gently hovers. Windows' reduced-motion preference keeps the
artwork still. The plume clips and mouth overlay in `src/style.css` match this
pose; update their coordinates if the replacement artwork moves its nozzles or
face. To change it, replace that PNG with square
artwork that retains transparency and padding. For the tray, taskbar and
installer, export a square PNG and run:

```powershell
npm run tauri icon path/to/your-icon.png
```

Rebuild the app. `src-tauri/icons/icon.png` and `icon.ico` are the desktop
assets and use the same Kbot artwork.

## Security and lifecycle

- Only the bundled `launcher` and `settings` documents can invoke the narrow
  companion controls. The remote `chat` WebView has **no native capabilities**.
  No filesystem, shell, screen-capture, clipboard, general URL opener or device
  commands are exposed to it.
- External links use the native HTTPS handler. The opener plugin's automatic
  JavaScript link interception is disabled because remote Chat has no plugin
  IPC authority; it must not consume a click before native link handling.
- The remote UI can request hide or one of three fixed sizes through exact
  same-origin navigations, and publish five fixed visual phases through its
  title. Resize navigations are intercepted without replacing the document.
  These presentation signals carry no tool commands or message content.
- Sign-in uses the existing desktop OAuth flow, fresh state, S256 PKCE, a
  fixed distinct `kyrex-chat` callback, and one-use short-lived handoff codes.
  Native code converts the bearer token family into one existing durable
  browser session, revoking that family. No refresh token is saved by this app.
- The session is an HttpOnly, Secure, SameSite=Lax cookie in WebView2's app
  profile. Preferences contain only non-secret UI choices and position. The
  server stores the existing session HMAC, not its bearer cookie. Treat the
  Windows profile as private, as with a browser profile.
- The native HTTP client is HTTPS-only, timeout-bounded and refuses redirects.
  It sends the session only to the compiled Chat origin. External links allow
  HTTPS only and open in the user's browser, without a native bridge.
- Closing/hiding Chat doesn't submit, approve, cancel, or replay a task. Task
  policy and ownership remain on the existing server. Restart recovery has the
  same limits as the web client; the companion does not introduce another queue.

### Voice control preview for Windows

Right-click Kbot, check **Allow PC actions for this session**, then
select **Kbot Control**. If the mic is already active, stop first. Anyone
within earshot can speak these commands during the session. Use **Stop** in
settings or **Stop background listening** in the tray to turn it off.

In PC Control, wait for **Mic on** and speak normally. No wake word or
follow-up timer is required, even after long pauses. Nearby voices may issue
commands. The worker keeps a short rolling audio buffer on this PC, sends
detected speech to the configured transcription service and closes the mic
while acting or speaking. Say “Stop listening” while the mic is on to end the
session. In a voice review you can also say “Stop listening”. Use the tray Stop control at any time. Chat only and
Review only retain their local wake word and normal follow-up timer.

With PC control active, Kbot handles execution and follow-ups locally. Unknown commands stay out of regular Chat. Switch to Chat only for
conversation or Review only for a reviewed screenshot. Transcription and
speech playback still use configured voice services.

- “Open Chrome and go to Facebook” uses Chrome registered for the system.
  “Make it bigger” refers to the verified window for up to 90 seconds.
- “Open Facebook” opens the fixed HTTPS homepage in the default browser.
  Other supported destinations include ChatGPT, Gmail, Google, Google Maps,
  YouTube, GitHub, LinkedIn, Instagram, Reddit, Outlook and Amazon.
- “Move the mouse over to the Dot icon on the ChatGPT page” looks for a
  visible named control on the front browser page. “Hover over Search”
  searches the active window. Kbot uses local Windows accessibility labels
  and tooltips. Move your mouse to interrupt. Moving the pointer does not click.
- “Now click that” uses the last control found by pointing or scrolling for up to 45 seconds.
  Outside Smart vision, review the exact target before choosing **Click once**. Kbot checks the
  foreground window, control identity and nearby pixels again. When Windows Invoke is unavailable Kbot can review a physical click instead. A click may submit a form or
  start another action. Cancel if the target or consequence is unclear.
- “Scroll down”, “again”, “scroll to the top” and “scroll down until Settings”
  work in a single identifiable accessible scroll area. Search stops after six pages.
- “Open Notepad and maximize it” and “Open Notepad and type: Call Sam”
  run in order. Dictation still requires local review. Kbot stops a sequence
  when an intermediate result is uncertain. It never retries a click.
- “Open Calculator” or “Open Notepad” launches the Windows app.
- “Close Notepad” requests a normal close of the foreground Notepad window. Handle any save prompt yourself.
- “Maximize this window”, “restore this window” and “minimize this window”
  change the foreground window. Restore requires a visible target.
- With standard Calculator in front, “press five in Calculator” invokes the
  named button. Try digits, plus, minus, times, divide, equals and clear.
- With the cursor in Notepad, “type in Notepad: Hello from Kbot” opens a
  30-second review. Choose **Insert once** or cancel. Existing selections
  are refused. The check verifies the change in document length.

The usual speech provider transcribes voice. Only the Windows worker performs
these commands. Some apps and protected windows can block automation.

### Finding controls and navigating

- “Click on Dot” checks visible controls, accessibility labels, help text,
  automation IDs and ARIA labels first. A nested icon can use its parent button.
- When a control is unclear, Kbot can send a window view with control
  markers to a cloud model. Outside Smart vision, approve one view first.
  If unsure Kbot asks for clarification. “Show numbered controls for Dot”
  explicitly opens the local picker. “Show mouse grid” works without AI.
- Kbot can remember up to 12 manual picks in memory. Reuse requires the same
  window, title, control identity, position and pixels. Outside Smart vision, clicks
  still require review. For unmarked artwork try “Visually point to Dot”.

### Smart vision for a low-power Windows PC

In **Kbot Control** with PC actions enabled, bring a window forward and say
**“Start smart vision”**. Review the window and named providers, then say
**“Yes, approve”**. A purple **Cloud** label shows the active permission.
It covers that foreground window including later tabs, pages and private
details. Say **“Stop vision”**, switch windows or end PC Control to clear it.
Kbot’s confirmation dialogs pause capture without changing the target.

The worker uses Windows Graphics Capture for a reduced view about once per
second. It keeps two distinct views in memory. A blank ordinary capture gets
a second attempt on the same window using Graphics Capture. If both fail,
Kbot stops. No entire-monitor fallback or local vision, OCR or language model
runs in PC Control. The capture dependency includes OpenCV for its image API.
Idle watching makes no model calls. Ask a question or start a task to share
the relevant view. A task can share additional views as it progresses.
Session approval covers spoken navigation requests in that window, including
links, common navigation buttons, visible feed reading, and typing or pressing
Enter in a verified search field. Audio from nearby people or playback can
trigger actions. Stop vision before leaving the PC unattended. Unrecognized
controls, sensitive actions, general dictation and unverified pixel clicks
can still require a review. Window changes end approval.

Try “Move it to the search bar”, then “Now click it”. Kbot aims inside the
editable field, follows the same control through small layout shifts and
verifies keyboard focus. Move the mouse yourself to interrupt. On YouTube,
say “Click the video called Cats and Dogs” or “Play Cats and Dogs on YouTube”.
Kbot matches visible link titles, asks for more detail on ties, and can ask
the approved vision provider to read titles when labels are missing.

| Command | Behavior |
| --- | --- |
| “Start smart vision” | Use OpenCode for target identification and routine navigation, Groq for window questions and detailed analysis. If Console is unavailable, the prompt offers Groq alone. |
| “Start smart vision with OpenCode” | Use only OpenCode for shared images. If unavailable, stop without sending them elsewhere. |
| “Start smart vision with Groq” | Use the existing Groq Vision Bot for shared images. |
| “Vision budget” or “How much did that cost?” | Read the month’s estimated Kbot advice charges and the last billed command. |
| “Set vision budget to two dollars” | Confirm a new account limit. Choose whole dollars from 0 to 50. Zero blocks Kbot advice calls. |

**Server setup.** Keep one running, read-only Groq Vision Bot and the
existing coordinator grant. For the cheaper route, save exactly one paid
OpenCode Console connection under your Kyrex provider profiles using the
OpenAI-compatible endpoint `https://opencode.ai/inference/openai/v1`, the
model `qwen3.8-omni-flash` and your Console key. Go subscriptions and free
chat models do not supply this connection. Deploy the matching backend and
install the rebuilt companion. No provider keys are sent to the desktop.

**Cost estimates.** The server defaults to $5 per owner per UTC month for
Kbot advice including optional text planning. It reserves estimated input
and maximum output cost before each call, then applies reported usage at
published list prices. It retains the reservation if usage is missing.
The ledger stores identifiers, provider, time, task type and estimated cost.
Voice, taxes, payment fees and other Kyrex services are separate. Set limits
with the provider for a hard billing ceiling. Price changes, tokenization
and provider reporting can affect actual charges.

### Talking over browser playback

With PC actions enabled, say “Turn on video mode” before playing a video.
Kbot checks active browser audio sessions on the default Windows output
every three seconds and reduces their volume to 18% of the previous level.
This affects other tabs and browser calls too. Say “Turn off video mode”
or stop PC Control to restore unchanged levels. Manual mixer changes take
priority. If the process is force-killed, check the Windows volume mixer.

This uses Windows volume controls and a microphone level threshold. It
does not record system audio or isolate speakers. Loud playback can still
trigger transcription or actions. Use headphones if needed.

### Everyday actions in Kbot Control

Enable PC actions. These requests work directly from speech without a Smart Vision screenshot or a planning call.

- “Go to example dot org slash Help” opens a reviewed HTTPS address and checks the browser location. Redirects or inaccessible address bars can prevent verification.
- “Make a folder called Project Files in Documents” creates one folder without replacing anything. Desktop is the default. Downloads is also supported. Say “Now open it” on the next turn within a minute to open the new folder in Explorer.
- “Send an email” prompts for one full address, subject and message. Say “cancel” to discard the request. You can also say “Send an email to Alex at example dot org subject Update saying I’m on my way.” Check every field in the review before approving. Dictation still uses the configured speech service.
- Direct submission requires one verifiable classic Outlook account and an exact SMTP recipient. Submission does not confirm delivery. Check Outbox and Sent before repeating an uncertain request. If verification fails, Kbot offers an unsent draft through the default mail app. “Draft an email” always uses that route.

Answer each prompt within a minute. Use plain text up to 100 characters for the subject and 500 for the body.

### Multi-step Smart vision tasks

Smart vision can send unfamiliar utterances with the approved window to
the configured guide, consuming vision budget. For example, say “I am
trying to get to the warranty details”, then “How about the other one?”
Inferred requests require review for clicks and search entry. Only
spoken goals carry forward. Stop vision before private conversations.

With the intended window in front, start Smart vision with Groq and approve
that window. Try “Find a video about AI agents, play it and put it in full
screen” or “Filter the list by newest”. Follow up with “Play it” or “Show
me the second one”. A related request can refer to the previous spoken goal
for two minutes in the same watch. Screen text and model replies never
become stored instructions. Exact local commands still take priority.

Each task allows up to 12 observations over three minutes, subject to the
vision budget. A changing target can trigger two extra observations within
that limit before input. Kbot checks the foreground, pointer and accessible
control when available. Unrecognized clicks require a review and end the
action sequence after one final observation. Unverified input is never
retried. A visual report can be wrong, particularly on animated pages.
If fullscreen hides the address bar only a final observation is permitted.
No paid analysis runs between requests.

### Other navigation commands

- “Navigate to NC Triangle” tries a visible link or button first. Otherwise
  Kbot offers a Google search with the exact recognized words for review.
  “Navigate to NC Triangle on Facebook” offers a Facebook search instead.
  YouTube search is also supported. Kbot verifies the results address and
  does not choose a search result for you.

### Voice approvals and looking at a window

PC Control reads the review prompt with the selected voice and opens the mic for one
response. Wait for the amber “Approve?” indicator. Say “Yes, approve” or
“Cancel”. A timeout, lost lease or unclear reply cancels the review.
Anyone within earshot could approve. Use this mode in a trusted setting.
Nearby voices and audio playback can be transcribed. A voice answer is
only valid for that pending review. It never becomes the next command.

For an explicitly requested numbered preview, say “number three” to select
locally. Confirm the final click separately. Cloud speech uses generic cues
in place of private titles, labels and drafts. Smart vision allows the
configured speech service to read visual answers aloud. Outside Smart vision,
screen and feed answers use device speech.
Ask “What am I looking at?”, “Read this page” or “Where is Settings?” in
PC Control. Kbot can send one approved active-window preview with the
question to Groq, then read the answer using the Windows voice. This one-time question does not start a watch or send Chat history. The answer cannot run actions.
Protected or minimized windows may not support capture.

For Chat only and Review only, the Windows wake model now includes alternate
pronunciations such as “Kai Rex”, “Key Rex”, “Kay Rex”, “Ky Ricks” and
“Hey Kyrex”. Wait for the tone. Similar-sounding phrases can still trigger it.
PC Control skips this wake detector entirely.

### Hands-free desktop navigation

| Say | What Kbot does |
| --- | --- |
| “Open Paint” or “Switch to Paint” | Reviews one installed Start menu app or one matching window. Checks the foreground after the request. |
| “Show mouse grid” | Shows 48 numbered squares locally. Say a number to point, then “Click that”. |
| “Move the mouse right 25 pixels” or “Click at 400, 200” | Nudges the pointer or targets pixels measured from the top left of the active window. |
| “Right click here”, “Double click Downloads”, “Drag grid 9 to grid 21” | Shows the proposed gesture. Moving the pointer can interrupt it. A partially completed drag may still drop. |
| “Wheel down”, “Press Shift Tab”, “New tab”, “Go back”, “Press Control F” | Scrolls under the pointer or reviews a supported shortcut. Browser shortcuts require a browser. |
| “Type here: red bicycle” | Appends reviewed text to a focused, writable Windows value field. Password and address fields are excluded. Enter is separate. |

“Open example.org and find the shipping policy” opens the site, verifies its
address and requests a visual task. “Find the return policy on this page”
starts in place. “Visually point to the Dot icon” can use pixels when Windows
has no label. Review the highlighted location carefully. The model can be wrong.
Say “Yes, approve” or “Cancel” when prompted. See **Voice approvals** above.

Outside Smart vision, a task review lets Kbot send the goal, recent moves and up to 12 successive
window views to the configured Groq Vision Bot over at most three minutes.
Later views include any newly visible private details, including browser chrome.
Outside Smart vision a new host needs new approval. Kbot can point and scroll, then inspect the
next view. Outside Smart vision, each click and each insertion of a search term from the request
gets its own review. A visible change indicates progress, not proof that an
external operation succeeded. Kbot stops on uncertainty or repeated proposals.
Use the tray Stop control while the mic is busy.

“Watch this window” enables a separate local change detector. Kbot keeps
two recent distinct views in RAM and samples about once per second while
that window stays in front. Tabs in the same window are included. The green
Watching label turns gold on a change. “What changed?” offers to send just
the displayed pair to Groq once. No timer uploads images. “Stop watching”,
switching away, losing the voice connection or ending PC Control clears the watch.

### Checking visible Facebook group posts

Try “Find my cycling group on Facebook and see if anyone is selling helmets.”
Kbot opens the group search after review, checks for one matching link, and
verifies the group title and browser address after the reviewed click. If
necessary open the group yourself and ask “Is anyone selling helmets?”

After review Kbot checks accessible text in up to three visible feed views.
It uses local keyword and price signals and counts distinct excerpts, without
sending post text to a model. Only the summary goes to speech playback.
These are possible offers in the current feed order. Kbot cannot guarantee
recency, availability or complete coverage of collapsed or image-only posts.
“Keep looking” and “What about bikes?” refer to that group for two minutes
and require the same window and group. The worker never messages a seller.

For a deeper pass say “Research bikes on Facebook”, “Research bikes in this
group” or “Research bikes in my NC Triangle Facebook group”. The first uses
Facebook post search. Each pass checks up to 15 views or 55 seconds, skipping
repeated text. Kbot reads excerpts and price clues via Windows speech.
“Read more matches” reads another three. “Keep looking” continues the search.
Outside Smart vision, if Windows exposes no posts, a separate approval allows up to six window
views to Groq for visual estimates. This can expose private group content.
Cancel to keep those views local. No seller contact or purchase is performed.

### Optional Groq planning

Enable text planning in the floating chooser or settings before starting PC
actions. It sends unfamiliar PC instructions to the configured Groq Vision
Bot for this session without a per-command sharing prompt. Leave it unchecked
to keep planning local. This option never authorizes sharing a window.
The separate advice endpoint has no tools or Chat history. It requires one
eligible, running Groq Vision Bot on the account. Provider processing applies.

Kbot checks each suggested step against the local vocabulary and rejects
plans longer than five steps. Model-proposed launches and window operations
require plan review. Unverified clicks still require separate approval.
