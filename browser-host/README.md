# Kyrex Browser Host — Phase 1 (local only)

For the optional Railway Sandbox VM deployment of the existing Browser Host,
see [RAILWAY_SANDBOX.md](RAILWAY_SANDBOX.md).

A small, self-hosted browser host for a spare PC. It gives each Bot its own
**persistent Chromium profile** so a login you perform survives across runs,
with CDP bound to **loopback only**.

> **Phase 1 scope.** This directory is the LOCAL HALF of the design. It has no
> Cloud channel, no tunnel, no viewer/takeover route, and no host enrollment.
> Those are Phase 2 and must live in a **separate** file so a Phase-1 machine
> can never reach Cloud by accident.

---

## What is here

| File | Purpose |
|---|---|
| `profiles.py` | per-`(owner, bot_id)` profile directories + opt-in shared profile |
| `Dockerfile` | the host image (system Chromium + Playwright's Python client) |
| `docker-compose.yml` | one persistent Chromium (loopback CDP) + one-shot smoke test |
| `healthcheck.sh` | loopback-only CDP liveness probe (`/json/version`) |
| `smoke_test.py` | harmless static-page + cookie-persistence / isolation check |
| `test_profiles.py` | profile-isolation unit tests |
| `agent.py` | **Phase 2**: outbound authenticated Cloud agent (separate file) |
| `host_allowlist.py` | **Phase 2**: host-side allowlist + CDP/secret redaction |
| `docker-compose.cloud.yml` | **Phase 2**: the agent service (separate stack) |
| `test_agent.py` | **Phase 2**: agent + host-allowlist unit tests |

The operator itself is unchanged in role: `kyrex-cloud/browser_operator.py`
now takes a **managed** mode (below).

---

## The fix that makes persistence real

Previously, a remote session used `connect_over_cdp(...)` then a fresh
`browser.new_context()`. That is a **throwaway incognito profile** — any login
the operator performed vanished on the next run.

`browser_operator.PlaywrightDriver` now honours **managed mode**, selected by
`KYREX_BROWSER_MANAGED=1` (or the mere presence of `KYREX_BROWSER_SESSION_DIR`):

- **managed + local launch** → `launch_persistent_context(user_data_dir=...)`.
  The directory on disk *is* the profile; Chromium reopens it every run.
- **managed + CDP endpoint** → reuse `browser.contexts[0]` (the host's default
  persistent context). No `new_context()`.
- **unmanaged** → unchanged behaviour, so existing callers are unaffected.

A managed CDP guest also **never tears the host's context down** on `close()` —
it detaches, because the persistent profile must outlive the process.

---

## Requirement mapping

1. **Persistent profile per `(owner, bot_id)`** — `profiles.py`; shared-profile
   mode is opt-in (`shared=True`) for your personal account later.
2. **CDP loopback-only** — Chromium is started with
   `--remote-debugging-address=127.0.0.1`; compose publishes **no** port.
3. **Secure connectivity** — **Phase 2, implemented** (see below) as an
   **outbound, authenticated host-agent control channel** (`agent.py` +
   `kyrex-cloud/browser_host_channel.py`). The host dials out, proves
   possession of its enrollment secret with an HMAC, and never opens a
   listener. Raw CDP is never exposed.
4. **Reuse the persistent context** — the managed-mode fix above; covered by
   `kyrex-cloud/test_browser_operator_managed.py`.
5. **No secrets to the model** — cookies/passwords/CDP URLs/session secrets are
   never copied into model text, API responses, logs, or host registration.
6. **Preserve allowlists / isolation / approvals / lifecycle** — the operator's
   allowlist, owner isolation, approval gates and `browser_sessions` records are
   untouched; Phase 1 adds no parallel authority.
7. **Registration / heartbeat / unavailable** — **Phase 2, implemented**:
   enrollment + liveness + `unavailable` state live in
   `kyrex-cloud/browser_hosts.py`; the agent re-registers on every reconnect.
8. **Minimal deployment** — this compose stack; no credentials.

---

## Required safety corrections (revised plan)

These correct the earlier draft and bind Phase 2:

1. **No automatic rerun.** On a host/channel drop, an in-flight browser task is
   marked **interrupted/cancelled** with a clear recovery path. The user must
   **explicitly retry**; nothing is silently re-executed.
2. **Viewer tickets** are short-lived, **single-use**, and bound to
   `owner + bot_id + browser-session`. Raw CDP URLs are **never** exposed.
3. **Cloud is the only policy/approval authority.** Host-side allowlist checks
   are *defense in depth*. The host **rejects any command not received through
   its authenticated Cloud channel**.
4. **Secrets never travel as text.** Provider API keys, passwords, cookies, and
   session secrets are never copied into model text, Chat API responses, logs,
   or host registration.
5. **Phase separation.** The Phase-1 local-only stack is kept separate from
   Phase-2 Cloud connectivity.

---

## Phase 2 — Cloud connectivity (implemented)

The host dials OUT to Cloud over an authenticated websocket and becomes a
worker on that one connection. It is a **separate file** (`agent.py`) launched
by a **separate stack** (`docker-compose.cloud.yml`), so a Phase-1 machine
cannot reach Cloud by accident.

| Piece | Where | Role |
|---|---|---|
| Host agent | `browser-host/agent.py` | outbound WS client; handshake, heartbeat, reconnect, task execution |
| Host allowlist | `browser-host/host_allowlist.py` | independent allowlist + CDP/secret redaction (defense in depth) |
| Cloud registry | `kyrex-cloud/browser_hosts.py` | enrollment, sealed secret, liveness, `unavailable` state, owner/bot binding |
| Cloud channel | `kyrex-cloud/browser_host_channel.py` | frame protocol, policy verdicts, approval pause/resume, task routing |

**Protocol (v1, newline-delimited JSON).** `hello`/`hello_ok` (HMAC-SHA256
proof of the enrollment secret — the secret never travels) → `heartbeat` →
`task` → `operation`/`progress`/`approval`/`result` → Cloud replies `verdict`
(`ALLOW`/`APPROVE`/`DENY`) and `approval_decision`. Cloud is the ONLY
policy/approval authority; the host's allowlist is defense in depth.

**Guarantees.** No public CDP (the agent opens no listener; CDP stays on
loopback). Fail closed when the host is offline/unavailable/stale. Per-`(owner,
bot_id)` profile isolation via `profiles.py`. Enrollment secrets and CDP URLs
are redacted everywhere; the enrollment proof is compared in constant time.

```sh
# Start the Cloud agent (outbound only; no ports published).
KYREX_HOST_ID=box1 KYREX_HOST_OWNER=me \
  KYREX_HOST_CLOUD_URL=wss://cloud.example/browser-host \
  KYREX_HOST_ENROLLMENT_SECRET=... KYREX_HOST_ALLOWLIST=example.com \
  docker compose -f browser-host/docker-compose.cloud.yml --profile cloud up -d agent
```

Enrollment: the Cloud calls `browser_hosts.enroll_host(owner, host_id)`, which
returns the secret **once** (sealed at rest, never returned again); hand that
secret to the host out of band.

### Cloud endpoint (Railway)

The Cloud service is an HTTPS origin on Railway (e.g.
`https://kyrex-production.up.railway.app`). The host dials the **TLS WebSocket
form of the SAME origin**:

```
wss://<railway-host>/api/browser-hosts/ws      # WS_PATH
```

- `POST /api/browser-hosts` (operator-authenticated) enrolls a host and returns
  the secret exactly once; it also returns the exact `wss_url` to configure.
- `GET /api/browser-hosts/endpoint` returns `{"wss_url", "path", "env_var"}` —
  put `wss_url` in the host's `KYREX_HOST_CLOUD_URL`.
- `GET /api/browser-hosts` lists the owner's hosts; `GET
  /api/browser-hosts/{host_id}` shows status; `DELETE` revokes.
- http/ws origins are always coerced **up** to `wss` — a host is never told to
  dial plaintext. There is **no public CDP port** anywhere in this path.

Set `KYREX_PUBLIC_BASE_URL` on Railway to the service's public HTTPS host so the
returned `wss_url` is always correct (falls back to the request origin).

---

## Run it

```sh
# 1. Bring up the persistent browser (loopback CDP, unpublished).
docker compose -f browser-host/docker-compose.yml up -d chromium

# 2. Harmless smoke test: cookie persistence + profile isolation.
docker compose -f browser-host/docker-compose.yml --profile smoke run --rm smoke
```

Profile data lives under `browser-host/profiles/` (git-ignored).

### Scheduled Level 6 group message (existing VPS)

Kyrex can queue the fixed `send-facebook-weekly` operation at **7 PM Sunday in
America/New_York**. The existing Browser Bot opens the pinned Facebook photos
page using the persisted `bot-browser-bot` profile, reads and validates the
printed six-workout week, joins the pinned Glofox trainer schedule, and the
Calendar Bot sends through the paired `bot-google-messages` profile. The
fixed conversation URL remains host-local. A missing post, expired Facebook
login, connection, grant, binding, or paired Messages profile fails closed;
the scheduler never invents the workout.

Test from Kyrex Chat with the Calendar Bot selected. Leave both Railway flags
unset and enter `#L6Workout preview`. Kyrex reads the current Facebook post and
Glofox schedule and displays the exact proposed group message in Chat; **preview
never sends**. Check all six workout lines. To test delivery without posting a
second workout, set `KYREX_LEVEL6_SEND_ENABLED=1` on the **Kyrex Cloud Railway
service** and enter `#L6Workout test` in Calendar Bot. This sends exactly
"Kyrex delivery test — no workout update." to the fixed group once using the
same Messages profile and send control. `#L6Workout` still sends the full
weekly message if explicitly entered. Only after confirming delivery, set
`KYREX_LEVEL6_SCHEDULE_ENABLED=1` to enable the Sunday worker queue. Both flags
must be `1` for an automatic send; keeping either unset prevents it, including
today at 7 PM. If this week's workout was already sent manually, enable the
schedule only after 8 PM Eastern on Sunday to avoid posting it again.

The schedule uses the single
`WEB_ALLOWED_GITHUB_USERNAME` owner, requires exactly one running Calendar Bot
with the **current** Calendar preset, the running `browser-bot` with the current
read-only Browser preset, and both Bots explicitly bound to the
same Browser Host. It queues only once per Sunday (including after a worker
restart). It checks
between 7 and 8 PM Eastern, so a long outage skips that week's send.

On the VPS, recreate the Cloud agent with the updated compose file after
updating from GitHub. `KYREX_MESSAGES_WATCHER_ENABLED` defaults to `0` so the
inbound keyword watcher leaves the paired profile free for scheduled sends;
the Browser Host agent remains online. The owner can also select the Calendar
Bot in Kyrex Chat and send exactly `#L6Workout preview` for a read-only check.
Do not enable the keyword watcher alongside the schedule until the shared-profile
handoff has been repaired and tested.

### Inspect a failed Weekly Six OCR capture

Temporarily set `KYREX_LEVEL6_OCR_DEBUG=1` in `browser-host/enrollment.env`,
then rebuild/recreate the agent with the Cloud compose command above. Run
`#L6Workout preview` once. Every OCR failure, including a missing heading,
saves the actual candidate image and all attempted OCR layouts inside the container;
nothing is uploaded or sent. The bounded six-candidate scan retains
`candidate-01.png`/`.txt` through `candidate-06.png`/`.txt` for failed candidates.
`latest.png` and `latest.txt` also contain the most recent failure.

```bash
docker cp browser-host-agent-1:/tmp/kyrex-level6-debug/latest.png ./level6-ocr-capture.png
docker cp browser-host-agent-1:/tmp/kyrex-level6-debug/latest.txt ./level6-ocr-output.txt
```

Inspect the image before changing date parsing: a cropped or wrong candidate
needs a capture fix. These files reset before each fresh scan and disappear
on container recreation. Set the flag back to `0` and recreate the agent after
collecting them. Default operation still deletes captures, and missing/ambiguous
dates or fewer than six workout rows still fail closed.

**Do not add a `ports:` mapping to the `chromium` service.** That single line
is what would expose CDP beyond this machine.

---

## Phase 3 — manual viewer (Tailscale-only; implemented in repo, NOT yet activated)

Lets the OWNER take eyes-on + keyboard on ONE Bot's persistent profile
(e.g. logging into Instagram, pairing Google Messages Web), with browser
automation **hard-paused** for that window. Reachability is Tailscale Serve +
tailnet ACLs ONLY. **There is deliberately NO Cloud/Railway viewer route:**
owner keystrokes must never transit Railway, and no other transport can
correctly claim they don't.

| File | Purpose |
|---|---|
| `manual_mode.py` | the durable manual-control boundary: exclusive per-profile `flock` + TTL record; crash/reboot-safe (the kernel drops the lock on death; stale records are reaped automatically) |
| `viewer_ctl.py` | `hold` (in-container lifecycle: lock → Xvfb → headed Chromium → x11vnc → websockify, ALL loopback-only, auto-teardown at TTL) and `start`/`end`/`status`/`reap` (VPS-side control). Starts Chromium with `--disable-setuid-sandbox` so it uses the user-namespace sandbox |
| `Dockerfile.viewer` | the separate viewer image (non-root `viewer` uid 1000; pinned `websockify==0.13.0`, `numpy==1.26.4`; X/VNC/noVNC stack; build-validated `chromium-sandbox` retained as a fallback) |
| `docker-compose.viewer.yml` | the **separate** viewer stack: `network_mode: host` (so loopback binds are the host's for `tailscale serve`), NO `ports:` anywhere, non-root, `restart: no`; binds `seccomp=./seccomp/kyrex-viewer-chromium.json` (viewer service ONLY); runs the image ENTRYPOINT (`tini -- viewer_ctl.py hold`) — no empty-command override; declares the shared `KYREX_VIEWER_STATE_DIR` |
| `seccomp/kyrex-viewer-chromium.json` | the ONLY security-profile override: Docker/Moby's default allowlist + four exact amd64 `clone`/`unshare` rules (`seccomp/README.md` records provenance) |
| `test_viewer_seccomp_profile.py` | semantic seccomp-JSON tests: default-deny preserved, the four exact rules, arbitrary clone/unshare denied, dangerous syscalls not newly allowed, `clone3` ENOSYS retained, viewer-only binding, no AppArmor override |
| `test_viewer.py` | locking, expiry, crash recovery, agent refusal, isolation, no-published-ports, loopback-only, no-Cloud-egress, pins, offline compose validation |
| `test_viewer_lock.py` | the shared-lock regressions: full-lifetime automation lock, viewer-during-task and task-during-viewer refusal, cross-container shared paths, symlink/traversal rejection, corrected compose command, SIGTERM/SIGKILL recovery, TTL child termination, secret ignore/mode |

**Security shape (asserted by tests):** no `ports:` in any compose file;
viewer Chromium has **zero CDP**; x11vnc+websockify bind `127.0.0.1` only;
Xvfb runs `-nolisten tcp`; a VNC password is REQUIRED (fail closed) and lives
only in a 0600 bind-mounted file; the viewer runs as uid 1000 and refuses
root; no `KYREX_HOST_CLOUD_URL`/secrets ever enter the viewer env; the Cloud
channel gains no viewer/keystroke frame.

**The Chromium sandbox (verified on the VPS).** The blocker was Docker's
**builtin seccomp**, *not* AppArmor: running with `seccomp` unconfined while
`docker-default` AppArmor stayed enforcing made Chromium succeed (`about:blank`,
rc=0). AppArmor therefore stays `docker-default` enforcing and needs **no**
profile — no AppArmor customisation is required. The fix is a repository-managed
seccomp profile (`seccomp/kyrex-viewer-chromium.json`) bound to the viewer
service ONLY in `docker-compose.viewer.yml`. It is Docker/Moby's default
allowlist (`defaultAction` `SCMP_ACT_ERRNO`) plus exactly four amd64 rules, one
per flag combination in the VPS syscall trace:
`clone(CLONE_NEWUSER|SIGCHLD)`,
`clone(CLONE_NEWUSER|CLONE_NEWPID|CLONE_NEWNET|SIGCHLD)`,
`clone(CLONE_NEWPID|SIGCHLD)`,
`unshare(CLONE_NEWUSER)`.
No mount, `pivot_root` or `setns` call was observed and none is added; `clone3`
keeps Docker's ENOSYS (38) fallback; arbitrary `clone`/`unshare` stay denied;
mount/setns/bpf/perf_event_open/keyctl/ptrace keep Docker's capability gates.
The agent and every other container remain on Docker's builtin defaults. No
capability is added, nothing runs in a privileged mode, no host-wide kernel
setting changes, and there is no `--no-sandbox` anywhere.

**One lock, both sides.** Automation and the manual viewer acquire the SAME
per-`(owner, bot)` kernel `flock` (in `manual_mode.py`) — NOT a check-then-start.
The agent acquires it before it starts the browser operator and **holds it for
the whole task lifetime** (approvals, cancellation, subprocess shutdown,
terminal result); the viewer acquires it before it starts any X/Chromium/VNC
process. If the viewer owns the profile the agent's acquire fails and it returns
`ManualControlActive` before starting anything; if automation owns it the
viewer's acquire fails and it refuses. Both TOCTOU directions are closed, so two
Chromium processes can never share a profile. The lock + records live under the
shared profiles volume at `<profiles_root>/.kyrex-viewer-state` — the SAME path
in the agent and viewer containers (`KYREX_VIEWER_STATE_DIR`), so a `/run` split
cannot hide one side from the other. A live manual session on ANY profile is an
ADDITIONAL best-effort host-wide refusal. Two independent TTL enforcement points
(record expiry + the viewer's own watchdog, which SIGTERM/SIGKILLs the
X/Chromium/VNC process groups) mean a hung websockify can never keep a host
"manual".

### Not yet done — VPS activation (deliberately out of scope here)

1. `docker compose -f browser-host/docker-compose.viewer.yml build viewer`.
   The base image is already DIGEST-PINNED in `Dockerfile.viewer`
   (`python:3.11-slim@sha256:9534e5a8…`) and the pip deps are exact; re-verify
   only when intentionally bumping: `docker buildx imagetools inspect python:3.11-slim`.
2. `chown -R 1000:1000` the target profile subtree under `browser-host/profiles/`
   so uid-1000 Chromium can open it; Tailscale installed + `tailscale up`
   (OWNER's tailnet only); tailnet ACL that scopes the serve target to the
   owner identity; `tailscale serve --https=443 http://127.0.0.1:6080`.
   Never `tailscale funnel` — that would make the viewer public.
3. Create the VNC password file (mode 0600; `browser-host/viewer-vnc-pass` is
   git-ignored, and the viewer REFUSES a file that is not 0600):
   `umask 077; pwgen 16 1 > browser-host/viewer-vnc-pass; chmod 600 browser-host/viewer-vnc-pass`
   then `KYREX_VIEWER_VNC_PASSWORD_FILE=$PWD/browser-host/viewer-vnc-pass`.
   Also pre-create the SHARED state dir writable by uid 1000 so both containers
   agree on it: `install -d -m 700 -o 1000 -g 1000 browser-host/profiles/.kyrex-viewer-state`.
4. Start + verify per session:
   `python3 browser-host/viewer_ctl.py start --owner <owner> --bot <bot> --ttl 2700`
   → owner's phone opens `https:<vps-tailnet-name>/#/` (noVNC in-browser,
   Tailscale client needed on the phone) → automation eligibility returns
   automatically at TTL or `viewer_ctl.py end`.
5. Verify on the VPS BEFORE trusting the session (needs docker there; the
   offline semantic checks in `test_viewer.py` and
   `test_viewer_seccomp_profile.py` cover the same invariants meanwhile):

   ```sh
   # a. compose is valid (no ports; seccomp bound to the viewer service)
   docker compose -f browser-host/docker-compose.viewer.yml config -q

   # b. start the viewer — this takes the per-profile lock
   KYREX_VIEWER_OWNER=<owner> KYREX_VIEWER_BOT=<bot> KYREX_VIEWER_TTL=2700 \
   KYREX_VIEWER_VNC_PASSWORD_FILE=$PWD/browser-host/viewer-vnc-pass \
     python3 browser-host/viewer_ctl.py start --owner <owner> --bot <bot> --ttl 2700

   # c. prove the APPLIED seccomp profile is OUR file (never unconfined)
   cid=$(docker compose -f browser-host/docker-compose.viewer.yml ps -q viewer)
   docker inspect "$cid" --format '{{json .HostConfig.SecurityOpt}}'
   docker exec "$cid" sh -c 'grep -E "^Seccomp|^CapEff|^NoNewPrivs" /proc/self/status'

   # d. prove Chromium starts, with a real sandbox (distinct ns per process)
   docker exec "$cid" pgrep -af chromium
   docker exec "$cid" sh -c 'for p in $(pgrep chromium); do echo "== $p"; \
     readlink /proc/$p/ns/user /proc/$p/ns/pid /proc/$p/ns/net; done'

   # e. open chrome://sandbox in the PRIVATE viewer
   #    from a phone ON the tailnet: https://<vps-tailnet-name>/#/
   #    browse to chrome://sandbox and confirm the sandbox layers are active
   #    (user/PID/net namespace + seccomp-BPF).

   # f. VNC password authentication (a wrong/empty password must be refused)
   tailscale serve status        # loopback-only target; NEVER "funnel"

   # g. lock exclusion + TTL/end recovery
   python3 browser-host/viewer_ctl.py status
   python3 browser-host/viewer_ctl.py end      # releases the lock
   python3 browser-host/viewer_ctl.py reap     # clears dead records
   ```

### Open websites from Kyrex Chat

Update Kyrex Cloud and the Browser Host agent image. Use a running read-only
Browser Bot bound to your Browser Host. For public websites, choose **Use all
public sites** in the Bot’s **Browser sites** and use `KYREX_HOST_ALLOWLIST=*`
on the host. A narrower setting on either side limits the destinations.
If multiple Bots qualify, use the chat for the Bot whose profile you want.

- Say `Open https://example.com in the browser` in Overwatcher or Browser Bot.
  The browser card shows the page title and numbered links when a preview is
  available. If the page loads without saved sign-in cookies, open **Read page
  text**, ask **Summarize this page**, or send **Ask this page:** followed by a
  question. Answers use the selected Chat model and the public excerpt from
  the latest visit in the conversation.
- The host checks DNS and connects directly to the verified public
  address over HTTPS. Chromium renders the result offline with scripts
  disabled. Sites that rely on redirects, scripts, or URL parameters may need
  the private browser.
- Say `Follow browser link 1` to open a link from the latest browser card in
  that conversation.
- Select **Start private browser** on the card to use the same Bot profile on
  your existing Tailscale viewer. You sign in, review the site’s forms, and
  submit any changes in that window. The viewer needs the private reconnect
  service and its existing viewer password. When your browser supports password
  saving, choose **Save viewer password in this browser** from the viewer itself.
  The browser password manager handles sign-in on this private viewer origin.
  Rebuild the viewer/reconnect image to add this control.
- Select **Finish and hand back** to close the private window and save the
  profile. Say `Check this browser page again` to revisit the last page from
  Chat with the saved session.

### Messages profile in manual Chrome

`viewer_ctl.py start --owner <owner> --connector messages` opens regular
Chrome on the dedicated owner-hashed Messages profile. It shares the exact
lock used by the Messages reader, so automation and manual control cannot run
together. Stop the agent first to release its persistent Chrome. The viewer
keeps the same non-root sandbox, private Tailscale transport and expiry.
See [the manual Messages test](../docs/connectors/android-messages.md#manual-chrome-test-on-the-vps)
for profile ownership, stopping/resuming the agent and the required live Google
verification. This path has not yet passed that live test.
