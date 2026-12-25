# Kyrex for Android — unified native test build

Version 0.5 bundles the existing Chat UI, Samsung Health, background Voice and
phone-local Google Messages into one Android package (`com.kyrex.chat`) and one
launcher icon. Connections is the common setup/status entry point. Each native
feature has separate consent and can be enabled or disconnected independently.
Ordinary browser Chat remains available on phones and PCs without installation.

This completes the source consolidation, not real-phone acceptance or public
release. The new app replaces the need for three separate feature installs once
its phone acceptance checks pass. It still requires one Android installation
for native device APIs. It does not turn the existing PWA into a Health Connect
or background microphone client.

## Build and deployment

Use JDK 17, SDK 36 extension 19, build tools 35.0.0, NDK 27.2.12479018 and Gradle 8.11.1.
Build the existing Go Messages bridge as documented in
`kyrex-messages-pairing-android/README.md` and run
`python kyrex-voice-android/prepare_assets.py` for checksum-verified wake assets.
The integrated Actions workflow performs these steps and tests both adapters.

```sh
gradle --no-daemon -PkyrexChatOrigin=https://chat.example \
  :app:testDebugUnitTest :app:lintDebug :app:assembleDebug
```

Set Cloud's `KYREX_ANDROID_CHAT_ORIGIN` to that exact trusted HTTPS origin.
Configure `KYREX_ANDROID_CERT_SHA256` with this APK's public signing fingerprint
(colon separated) for verified TWA display. A mismatched/unconfigured certificate
keeps the browser security toolbar. The fingerprint comes from the built APK;
never disable domain verification. A different signed build needs its own
fingerprint. Existing API, device and Windows pairing paths stay compatible.

Use one retained signing keystore outside Git for maintainable updates. Locally
set `KYREX_CHAT_ANDROID_KEYSTORE`; CI accepts a standard Android debug-format
keystore through the `KYREX_CHAT_ANDROID_KEYSTORE_B64` secret. Unconfigured CI
uses temporary debug keys, suitable for initial tests; differently signed builds
require reinstall/reconnect. Do not distribute a signing key in build artifacts.

## Health Connect read compatibility

Version 0.4 fixes automatic-sync settings during permission handoff. The switch
is disabled while another settings operation is running, pending permission
requests survive activity recreation, and enabling rechecks the current pairing
and grants. Missing permissions or unsupported background access leave a saved
reason below the switch, including after leaving and reopening settings. A
successful opt-in retains the existing single hourly WorkManager job. Install
the updated APK with the retained signing key; deploying the website alone does
not update this native screen. Real phone background scheduling still needs
verification; Android can delay work and revoked permissions still pause it.

Both Android hosts pin Health Connect 1.2.0-alpha03. The former stable 1.1.0
rejects equal start/end timestamps before decoding a page on Android 14+, even
though the platform accepts those step intervals. The 1.2 line [defers interval
validation to the platform](https://developer.android.com/jetpack/androidx/releases/health-connect#1.2.0-alpha03).
This is a deliberate alpha dependency for that compatibility fix; native tests
exercise a platform-accepted point interval and rejection of reversed intervals.
The screenshot's exception does not establish which record caused the failure;
actual seven-day sync still needs verification on the affected phone.

Raw reads also request Samsung origin filtering from Health Connect, including
on subsequent pages, rather than decoding every source before filtering locally.
Existing timestamp bounds, Samsung-only upload checks, consent and completion
semantics remain in place. There is no timestamp rewriting, skipped-type success
fallback or broadened health access.

## Setup in the unified app

Open Kyrex and sign in using the normal browser account. Go to Connections:

- Samsung Health → Health settings on this phone. Connect your Kyrex account,
  grant selected Health Connect reads, then sync the last seven days. Optional
  automatic sync needs its separate background grant. Samsung-only filtering,
  bounded uploads, owner isolation and normal retention remain unchanged.
- Voice → Voice settings on this phone. Connect the account, then explicitly
  choose Start listening or Talk now and grant microphone access. The existing
  listening lease prevents two devices from submitting the same wake. Stop is
  available in the persistent notification. Merely signing in never starts it.
- Messages → Start phone setup (or Manage Messages on this phone for saved
  texts). The native screen presents four steps: pair Google Messages with
  emoji confirmation, link the displayed Kyrex account through browser consent,
  choose independent background/sending options, then verify sync. No server
  address or pairing code is copied in this path. Google keys stay on the phone.
  A successful snapshot upload (including an empty inbox) and fresh cloud
  check-in are both required before showing Messages connected. Failed or
  revoked links cannot use an earlier sync as proof of readiness. Existing
  connections skip completed setup and expose connection options and saved-pair
  reconnect; connection recovery never replays a send. The separate old
  companion/code path remains under compatibility settings for rollback.
  Sending still uses the exact recipient/message preview, explicit confirmation,
  single claimed attempt, receipt and no automatic send retry.

On desktop, Connect expands phone instructions instead of issuing an unrelated
compatibility code. Returning to visible Chat refreshes saved connection status;
the open Messages panel separately shows live phone presence. Saved texts can
remain readable while a phone is offline. Android may limit background activity,
and Google sign-in can still reject the existing embedded pairing flow; the guide
does not bypass either constraint or promise unattended uptime.

The guided UI has DOM coverage for desktop/phone entry, return refresh, saved
texts with an offline phone, and read/send separation. Native Robolectric checks
exercise step transitions, cancel/explicit send opt-in, empty-inbox sync and live
check-in gating, and reconnect without sending. Real-device acceptance still
requires pairing, screen lock, network recovery and revoke checks below.

These are native settings within the same package, not separate feature apps.
The native shell opens existing browser Chat and does not create another AI
engine, task queue, approval system or general JavaScript-to-Android bridge.
Notification taps return to the relevant unified settings screen.

## Migration and phone acceptance

1. Finish/check any confirmed send in progress. Stop listening and background
   Messages connection in the old companions. Keep them installed for rollback
   until the new flows pass; do not run two phone protocol sessions together.
2. Install the unified app and connect only the features you want. Android
   package sandboxes and Keystore keys cannot be transferred silently; Health
   needs new OS grants and Messages needs a deliberate Google re-pair. The
   same Kyrex sign-in is reused; no server-address or pairing-code copy is needed.
3. Sync Health and verify the readings/timestamps in Chat. Test permission
   denial and turning automatic sync off without affecting other modules.
4. Start native Voice, test a read request, lock/unlock the phone, and verify
   Stop, listening takeover and reply voice settings. Native requests use the
   same Chat conversation and execution/approval path as before.
5. Verify saved Messages, new-message sync and live status after closing setup.
   Prepare a draft, check every recipient and text, then cancel. Only conduct a
   real send when the owner explicitly confirms it in Chat. Confirm no replay
   after reconnect, screen changes or a process restart.
6. Sign out/change account. Subsequent native Health uploads, Voice operations
   and Messages upload/poll/ack/heartbeat must be rejected. Voice heartbeats stop
   listening; revoked Messages links stop background activity. An accepted
   external task keeps its existing reconciliation semantics.
7. Retire the old feature apps only after these checks pass. The PWA shortcut
   can also be removed if the user chooses the native launcher as their entry.

Messages migration preserves saved cloud texts and terminal/unknown receipts,
rotates the old phone credential and disables sending by default. A queued or
claimed confirmed send blocks migration until its outcome is checked; pending
unconfirmed drafts are cancelled, never moved/replayed. Existing generic legacy
pairing retains its previous replacement behavior. Health readings and the
shared voice conversation/speech settings remain in the original owner stores.

## Authentication, isolation and licenses

Native setup uses per-feature private, encrypted pending verifiers and state.
Browser consent binds the displayed owner, feature, deployment and live session
into a one-use, two-minute S256 handoff. Only narrow existing device credentials
are redeemed; browser cookies and provider credentials never enter callbacks or
native setup pages. Logout/expiry/account replacement blocks further native
requests. Existing connector revocation and per-operation policies still apply.

Health, Messages Google sessions, Messages cloud link and Voice use separate
credential preferences and Keystore aliases. Forgetting Health must not erase a
Messages pairing. Services are independently permissioned and not exported.
Microphone/background operation requires explicit native user action.

The Messages module and bridge carry AGPL-3.0-or-later notices; the APK includes
its license, the original MIT license, third-party notices and an accessible
corresponding-source link in Connections → Android app licenses and source.
Original module license notices are retained. Generated model/JNI files are
prepared during the build and are not checked into the repository.

Controlled HTTP/SQLite/Robolectric/Go tests establish code behavior and build
compatibility. They do not establish real Google pairing, microphone/wake
accuracy, Health Connect availability or successful phone migration; complete
the acceptance checks on the actual phone before retiring working companions.

## In-app updates (0.6 and newer)

From a trusted Bash workstation with JDK 17, GitHub CLI authenticated as a
repository administrator and the merged main branch checked out, run
`bash kyrex-chat-android/setup-updates.sh`. Pass the path to the original
Android debug-format keystore as the first argument if available. Without
one, the helper generates a new identity in ~/.kyrex/android. This cannot
replace an existing installation signed by a different key. Never uninstall
to resolve a mismatch without planning for loss of local data and pairing.
The helper leaves an existing repository secret untouched. For an existing
secret, run Check integrated Android Chat on main manually if needed.

Enabling the retained key publishes passing main builds as public test APKs
on the [Android prerelease](https://github.com/kp84-hub/kyrex/releases/tag/android-chat).
Keep the signing file private and backed up. Install the highest numbered APK
once. Android will require matching signatures for updates. The app checks
GitHub on launcher opens at most every six hours after a successful check,
offers cached updates on the next launch and defers declined offers for a day.
For an immediate check open Messages → Check for updates. Confirm Download,
allow installs from Kyrex if prompted, then return to Check for updates and
confirm Install. The system installer makes the final decision. No Messages
data or Kyrex credentials are sent to GitHub.

## Parallel installation for old test builds

If Android cannot update a legacy test APK, leave it installed. After the signed
main workflow publishes, use the highest numbered APK in the
[Kyrex Next channel](https://github.com/kp84-hub/kyrex/releases/tag/android-next).
Do not install a pull request artifact on the phone. CI test keys may differ
from the retained main signing key. The Next variant is non-debuggable and has
a separate package (com.kyrex.chat.next), provider, callback scheme and feed.
Keep using this channel for subsequent in-place updates. Original Kyrex updates
continue independently. Neither app can silently copy the other's pairing.

Deploy the matching Chat web client before connecting. Open Next and tap Set up
Messages, or use Connections → Messages. Pair Google Messages, then tap Link
Kyrex account. The first link checks counts locally. If nothing is readable,
leave the old app linked and use the counts to diagnose the issue. If successful,
continue only when ready to switch. Approving the account link and completing
the handoff revokes the old Messages upload token. Verify Sync now and Show my
texts before retiring the old app. To move back, link Messages again in the old
app. Background sync and sending require separate opt-in. Health and Voice
can stay on the old app until explicitly connected in Next.
