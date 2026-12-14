#!/usr/bin/env python3
"""
kyrex-cloud/web/backend/main.py — Kyrex Cloud Web trigger.

FastAPI application providing:
  - "Sign in with GitHub" OAuth (single allowed username via env var)
  - POST /api/task — queue a task in the shared store (worker executes it)
  - GET /api/task/{id}/events — Flux: live task event stream (Server-Sent
    Events over the durable task_events table; cursor-resumable)
  - POST /api/task/{id}/respond — route an approval reply to a pending task
  - POST /api/task/{id}/cancel — request cancellation of a task
  - List of past results via /api/results

This app only *submits* tasks to the shared CloudTaskStore and streams
events from it (flux.py). The worker process is the single execution
path, so every task — Telegram or web — goes through the same
tier/approval/policy/audit gate in serve.py.
"""

import asyncio
import base64
import hashlib
import html
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

# ── paths ──────────────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).resolve().parent          # web/backend/
WEB_DIR = SCRIPT_DIR.parent                            # web/
KYREX_CLOUD_DIR = WEB_DIR.parent                       # kyrex-cloud/
GIT_WORKFLOW = KYREX_CLOUD_DIR / "git_workflow.py"
RESULTS_DIR = KYREX_CLOUD_DIR / "results"

# The web app is a *submitter*: it shares the CloudTaskStore (SQLite
# under DATA_DIR) with the worker process, which is the only thing that
# executes tasks. Import it here, after KYREX_CLOUD_DIR is known.
sys.path.insert(0, str(KYREX_CLOUD_DIR))
from task_store import CloudTaskStore  # noqa: E402
import flux  # noqa: E402  — durable, cursor-based task event streaming
import serve as kyrex_serve  # noqa: E402  — executor prefix routing (single source)
from web_sessions import SessionStore  # noqa: E402
import desktop_handoff  # noqa: E402

# ── env ────────────────────────────────────────────────────────────
GITHUB_CLIENT_ID = os.environ.get("GITHUB_CLIENT_ID", "")
GITHUB_CLIENT_SECRET = os.environ.get("GITHUB_CLIENT_SECRET", "")
ALLOWED_USERNAME = os.environ.get("WEB_ALLOWED_GITHUB_USERNAME", "")
REPO_URL = os.environ.get("KYREX_TARGET_REPO_URL", "https://github.com/kp84-hub/kyrex.git")
BASE_BRANCH = os.environ.get("KYREX_TARGET_BASE", "main")
SESSION_SECRET = (
    os.environ.get("WEB_SESSION_SECRET")
    or os.environ.get("KYREX_PROVIDER_SECRETS_KEY")
    or secrets.token_hex(32)
)
# Public base URL used to build GitHub-facing callback URLs. Deployment
# configuration: set KYREX_PUBLIC_BASE_URL (e.g. https://kyrex-production.up.railway.app)
# to the externally reachable HTTPS origin. When unset, the request base is
# used with the scheme coerced to https so callbacks never receive http://.
PUBLIC_BASE_URL = os.environ.get("KYREX_PUBLIC_BASE_URL", "").rstrip("/")

# ── globals ────────────────────────────────────────────────────────

# Durable across deploys/restarts when KYREX_DATA_DIR is mounted persistently.
# Only an HMAC digest of the browser's bearer cookie is stored on disk.
sessions = SessionStore(secret=SESSION_SECRET)  # token -> github_username

# Desktop OAuth uses a fixed custom-scheme redirect and short-lived, opaque
# handoff codes. Legacy IDE transactions remain process-local. Account-based
# Kbot handoffs use the durable account transaction store at every step.
DESKTOP_REDIRECT_URI = "kyrex://auth/callback"
CHAT_DESKTOP_REDIRECT_URI = "kyrex-chat://auth/callback"
DESKTOP_REDIRECT_ALLOWLIST = frozenset(
    value.strip() for value in os.environ.get(
        "KYREX_DESKTOP_REDIRECT_ALLOWLIST", DESKTOP_REDIRECT_URI + "," + CHAT_DESKTOP_REDIRECT_URI
    ).split(",") if value.strip()
)
DESKTOP_TX_TTL_SECONDS = int(os.environ.get("KYREX_DESKTOP_TX_TTL_SECONDS", "600"))
DESKTOP_CODE_TTL_SECONDS = int(os.environ.get("KYREX_DESKTOP_CODE_TTL_SECONDS", "120"))
desktop_transactions: dict[str, dict] = {}
desktop_handoffs: dict[str, dict] = {}
desktop_access_tokens: dict[str, dict] = {}
desktop_refresh_tokens: dict[str, dict] = {}
desktop_lock = threading.Lock()
DESKTOP_ACCESS_TTL_SECONDS = int(os.environ.get("KYREX_DESKTOP_ACCESS_TTL_SECONDS", "900"))
DESKTOP_REFRESH_TTL_SECONDS = int(os.environ.get("KYREX_DESKTOP_REFRESH_TTL_SECONDS", str(60 * 60 * 24 * 30)))

# Server-side OAuth login transactions.  State is deliberately not placed in
# the browser cookie: it is a one-time transaction credential, not a session.
# The lock makes consume_oauth_state atomic within this process, matching the
# existing process-local session architecture.
OAUTH_STATE_TTL_SECONDS = int(os.environ.get("WEB_OAUTH_STATE_TTL_SECONDS", "600"))
oauth_states: dict[str, dict[str, float | bool]] = {}
oauth_state_lock = threading.Lock()

# Shared task store. This process only submits; the TaskWorker in the
# worker process claims and executes through serve.run_task, which
# applies tier derivation, policy, approvals, and audit.
store = CloudTaskStore()

app = FastAPI(title="Kyrex Cloud Web", version="1.0.0")

# ── CORS ───────────────────────────────────────────────────────────
# The Tauri IDE WebView is a cross-origin client (dev: http://localhost:1420,
# packaged: tauri://localhost). Browser users are same-origin (frontend is
# mounted at "/"), so they are unaffected; this only opens the desktop-flow
# origins used by the IDE. Overridable via KYREX_IDE_ALLOWED_ORIGINS.
KYREX_IDE_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.environ.get(
        "KYREX_IDE_ALLOWED_ORIGINS",
        # Packaged Tauri apps use platform-specific origins (http(s)://tauri.localhost
        # on Windows, tauri://localhost on macOS/Linux, http://localhost:1420 in dev).
        # These endpoints authenticate via bearer tokens (allow_credentials=False),
        # so there is no cookie/credential to leak — allow all origins for the IDE flow.
        "*"
    ).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=KYREX_IDE_ALLOWED_ORIGINS,
    allow_credentials=False,  # desktop flow uses bearer tokens, not cookies
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)

# ── helpers ────────────────────────────────────────────────────────

def github_oauth_base_url(request: Request) -> str:
    """Return the origin used to build GitHub-facing OAuth callback URLs.

    Prefers the deployment-configured KYREX_PUBLIC_BASE_URL. When unset, the
    request base is used with the scheme coerced to https so callbacks are
    never assembled with an http:// origin (which GitHub rejects).
    """
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL
    base = str(request.base_url).rstrip("/")
    return base.replace("http://", "https://", 1)


# Public host that serves the Chat product UI (e.g. "chat.kyrex.dev"). Empty
# by default: no chat host routing is active unless the deployment opts in.
CHAT_PUBLIC_HOST = os.environ.get("KYREX_CHAT_PUBLIC_HOST", "").strip().lower()


def login_base_url(request: Request) -> str:
    """Return the origin used to build *browser login* OAuth callback URLs.

    The Chat product can be served from its own host (KYREX_CHAT_PUBLIC_HOST,
    e.g. chat.kyrex.dev). A login initiated on that host must send the OAuth
    callback back to the same host, otherwise the session cookie would be set
    on the canonical Cloud host and the browser (which is talking to the chat
    host) would stay unauthenticated. Every other host keeps the existing
    KYREX_PUBLIC_BASE_URL behaviour byte-for-byte unchanged.

    Only the cookie login routes (/auth/login, /auth/callback) use this; the
    desktop OAuth routes remain pinned to github_oauth_base_url() because their
    GitHub-registered callback must not move.
    """
    host = ""
    try:
        host = (request.headers.get("host") or "").strip().lower()
    except AttributeError:
        # Test stand-ins may omit headers entirely; treat as canonical host.
        host = ""
    if CHAT_PUBLIC_HOST and host.split(":")[0] == CHAT_PUBLIC_HOST:
        return f"https://{CHAT_PUBLIC_HOST}"
    return github_oauth_base_url(request)


def get_session_user(request: Request) -> Optional[str]:
    """Return the GitHub username for the browser session, if present."""
    token = request.cookies.get("session")
    return _live_account(sessions.get(token)) if token else None


def _live_account(user, epoch=None):
    import account_store
    if account_store.isolated(user):
        account = account_store.get(user)
        if not account_store.enabled() or not account or not account['active']:
            return None
        if account['kind'] == 'managed' and not account_store.managed_enabled():
            return None
        if epoch is not None and epoch != account['profile'].get('session_epoch', 0):
            return None
    return user


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _new_desktop_tokens(user: str, family: Optional[str] = None, epoch=None) -> dict:
    if not _live_account(user, epoch):
        raise HTTPException(403, "This account is paused or unavailable")
    now = time.time()
    family = family or secrets.token_urlsafe(24)
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(48)
    import account_store
    epoch = account_store.session_epoch(user) if epoch is None else epoch
    with desktop_lock:
        desktop_access_tokens[_token_hash(access)] = {"user": user, "epoch": epoch, "expires_at": now + DESKTOP_ACCESS_TTL_SECONDS, "revoked": False, "family": family}
        desktop_refresh_tokens[_token_hash(refresh)] = {"user": user, "epoch": epoch, "expires_at": now + DESKTOP_REFRESH_TTL_SECONDS, "revoked": False, "family": family, "used": False}
    return {"access_token": access, "refresh_token": refresh, "expires_in": DESKTOP_ACCESS_TTL_SECONDS, "username": user}


def _bearer_user(request: Request) -> Optional[str]:
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        return None
    token = header[7:].strip()
    if not token:
        return None
    with desktop_lock:
        entry = desktop_access_tokens.get(_token_hash(token))
        if not entry or entry["revoked"] or entry["expires_at"] <= time.time():
            return None
        return _live_account(entry["user"], entry.get('epoch'))


def require_user(request: Request) -> str:
    user = get_session_user(request) or _bearer_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def format_result_summary(result: dict) -> dict:
    """Build a short summary dict suitable for the past-results list."""
    status = result.get("status", "unknown")
    summary = {
        "task": result.get("task", ""),
        "status": status,
        "branch": result.get("branch", ""),
        "started_at": result.get("started_at", ""),
        "finished_at": result.get("finished_at", ""),
        "pr_url": None,
        "review": None,
        "final_response": (result.get("final_response") or "")[:500],
        "errors": (result.get("errors") or [])[-1:] if result.get("errors") else [],
    }
    pr = result.get("pull_request")
    if pr and pr.get("url"):
        summary["pr_url"] = pr["url"]
    review = result.get("review")
    if review and review.get("available"):
        summary["review"] = {
            "matches_task": review.get("matches_task"),
            "reasoning": review.get("reasoning", ""),
        }
    return summary


# ── OAuth routes ───────────────────────────────────────────────────


def create_oauth_state() -> str:
    """Create a short-lived, single-use server-side OAuth transaction."""
    state = secrets.token_urlsafe(32)
    with oauth_state_lock:
        now = time.time()
        # Opportunistically discard expired transactions while holding the
        # same lock used by callback consumption.
        for key, transaction in list(oauth_states.items()):
            if transaction["expires_at"] <= now:
                del oauth_states[key]
        oauth_states[state] = {
            "created_at": now,
            "expires_at": now + OAUTH_STATE_TTL_SECONDS,
            "consumed": False,
        }
    return state


def consume_oauth_state(state: str) -> None:
    """Atomically validate and consume an OAuth state value."""
    with oauth_state_lock:
        transaction = oauth_states.get(state)
        if transaction is None:
            raise HTTPException(status_code=400, detail="Invalid OAuth state")
        if transaction["consumed"]:
            raise HTTPException(status_code=400, detail="OAuth state already consumed")
        if transaction["expires_at"] <= time.time():
            del oauth_states[state]
            raise HTTPException(status_code=400, detail="OAuth state expired")
        transaction["consumed"] = True


def _validate_desktop_redirect(redirect_uri: str) -> None:
    if not redirect_uri or redirect_uri not in DESKTOP_REDIRECT_ALLOWLIST:
        raise HTTPException(status_code=400, detail="Invalid desktop redirect URI")


def _consume_desktop_transaction(cloud_state: str) -> dict:
    if desktop_handoff.matches(cloud_state, 'tx'):
        import account_store
        try:
            return desktop_handoff.consume(cloud_state, 'tx', 'native')
        except account_store.AccountError:
            raise HTTPException(400, 'Desktop sign-in expired. Start sign-in again from Kbot.') from None
    with desktop_lock:
        tx = desktop_transactions.get(cloud_state)
        if tx is None:
            raise HTTPException(status_code=400, detail="Invalid desktop OAuth state")
        if tx["consumed"]:
            raise HTTPException(status_code=400, detail="Desktop OAuth state already consumed")
        if tx["expires_at"] <= time.time():
            del desktop_transactions[cloud_state]
            raise HTTPException(status_code=400, detail="Desktop OAuth state expired")
        tx["consumed"] = True
        return dict(tx)


def _github_user(code: str, redirect_uri: str, verifier: Optional[str] = None) -> str:
    values = {"client_id": GITHUB_CLIENT_ID, "client_secret": GITHUB_CLIENT_SECRET,
              "code": code, "redirect_uri": redirect_uri}
    if verifier:
        values["code_verifier"] = verifier
    token_req = urllib.request.Request(
        "https://github.com/login/oauth/access_token", data=urlencode(values).encode(),
        headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(token_req, timeout=15) as resp:
            token_resp = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise HTTPException(status_code=502, detail=f"GitHub token exchange failed: {e} — {body}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"GitHub token exchange failed: {e}")
    access_token = token_resp.get("access_token")
    if not access_token:
        raise HTTPException(status_code=400, detail="GitHub did not return an access token")
    user_req = urllib.request.Request("https://api.github.com/user",
                                      headers={"Authorization": f"Bearer {access_token}"})
    try:
        with urllib.request.urlopen(user_req, timeout=15) as resp:
            user_data = json.loads(resp.read())
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"GitHub user fetch failed: {e}")
    import account_api
    return account_api.github_owner(user_data)


@app.get("/auth/desktop/start")
def desktop_start(state: str, redirect_uri: str, code_challenge: str, code_challenge_method: str = "S256", request: Request = None):
    _validate_desktop_redirect(redirect_uri)
    if not state or not code_challenge or code_challenge_method != "S256":
        raise HTTPException(status_code=400, detail="PKCE state and S256 challenge are required")
    import account_store
    if account_store.enabled() and redirect_uri == CHAT_DESKTOP_REDIRECT_URI:
        cloud_state = desktop_handoff.issue('tx', 'native', {
            'ide_state': state, 'redirect_uri': redirect_uri,
            'code_challenge': code_challenge,
        }, DESKTOP_TX_TTL_SECONDS)
        return RedirectResponse(login_base_url(request) + '/?desktop=' + cloud_state,
                                headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})
    cloud_state = create_oauth_state()
    now = time.time()
    # Chat reuses its working browser OAuth callback. GitHub OAuth Apps can
    # have a single callback URL; installing this companion must not require
    # changing it and breaking the website. Preserve the IDE's existing flow.
    github_redirect = (
        login_base_url(request) + "/auth/callback"
        if redirect_uri == CHAT_DESKTOP_REDIRECT_URI
        else github_oauth_base_url(request) + "/auth/desktop/callback"
    )
    with desktop_lock:
        desktop_transactions[cloud_state] = {"ide_state": state, "redirect_uri": redirect_uri,
            "code_challenge": code_challenge, "github_redirect_uri": github_redirect, "created_at": now,
            "expires_at": now + DESKTOP_TX_TTL_SECONDS, "consumed": False}
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        raise HTTPException(503, 'GitHub sign-in is not configured')
    # NOTE: We deliberately do NOT send code_challenge/code_challenge_method to
    # GitHub. This is a confidential client (client_secret authenticates the
    # token exchange in _github_user), so PKCE-with-GitHub is redundant and, if
    # sent, GitHub would require a code_verifier at exchange that the server-side
    # callback does not hold. PKCE still protects the IDE<->Cloud handoff: the
    # stored code_challenge is verified against the IDE's verifier in
    # /auth/desktop/exchange.
    params = {"client_id": GITHUB_CLIENT_ID, "redirect_uri": github_redirect,
              "scope": "read:user", "state": cloud_state}
    github_url = f"https://github.com/login/oauth/authorize?{urlencode(params)}"
    # Return an HTML redirect rather than a 307 so that embedded/webview windows
    # that do not auto-follow a cross-origin 307 still proceed. A real browser
    # runs the JS redirect immediately; the visible link is a manual fallback.
    esc = html.escape(github_url, quote=True)
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<meta http-equiv=\"refresh\" content=\"0;url={esc}\">"
        f"<script>window.location.replace({json.dumps(github_url)});</script>"
        f"</head><body>Redirecting to GitHub&hellip; "
        f"<a href=\"{esc}\">Continue</a></body></html>"
    )


@app.get("/auth/desktop/callback")
def desktop_callback(code: str, state: str, request: Request):
    # Validate the independent Cloud/GitHub state before any token exchange.
    consume_oauth_state(state)
    tx = _consume_desktop_transaction(state)
    github_redirect_uri = tx["github_redirect_uri"]
    username = _github_user(code, github_redirect_uri)
    handoff = secrets.token_urlsafe(32)
    now = time.time()
    with desktop_lock:
        desktop_handoffs[hashlib.sha256(handoff.encode()).hexdigest()] = {
            "user": username, "transaction": state, "redirect_uri": tx["redirect_uri"],
            "code_challenge": tx["code_challenge"], "created_at": now,
            "expires_at": now + DESKTOP_CODE_TTL_SECONDS, "consumed": False}
    target = tx["redirect_uri"] + "?" + urlencode({"code": handoff, "state": tx["ide_state"]})
    response = RedirectResponse(target, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    if tx["redirect_uri"] == CHAT_DESKTOP_REDIRECT_URI:
        # Consent pages open in this normal browser too. Keep its existing
        # matching session, or sign it in after the same explicit GitHub login,
        # so owner-authenticated GitHub setup/callback pages can finish there.
        # The native app still needs its independent S256 handoff; no browser
        # cookie is copied to it or placed in the custom-scheme URL.
        previous = request.cookies.get("session")
        if not previous or sessions.get(previous) != username:
            browser_token = secrets.token_hex(32)
            sessions[browser_token] = username
            notification_api.rebind_browser(previous, browser_token, username,
                                            request.cookies.get(notification_api.DEVICE_COOKIE))
            response.set_cookie("session", browser_token, max_age=sessions.ttl_seconds,
                                secure=True, httponly=True, samesite="lax", path="/")
    return response


@app.post("/auth/desktop/exchange")
async def desktop_exchange(request: Request):
    body = await request.json()
    code, redirect_uri, verifier = body.get("code"), body.get("redirect_uri"), body.get("code_verifier")
    _validate_desktop_redirect(redirect_uri)
    if not code or not verifier:
        raise HTTPException(status_code=400, detail="code, redirect_uri, and code_verifier are required")
    if desktop_handoff.matches(code, 'code'):
        import account_store
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        try:
            handoff = desktop_handoff.consume(code, 'code', redirect_uri + ':' + expected)
        except account_store.AccountError:
            raise HTTPException(400, 'Invalid, expired or mismatched desktop handoff. Start sign-in again from Kbot.') from None
        if not _live_account(handoff['user'], handoff.get('epoch')):
            raise HTTPException(403, 'This desktop handoff was revoked.')
        # Scoped only to cookie conversion, never a general API bearer or a
        # refresh credential. The installed companion only reads access_token.
        access = desktop_handoff.issue('session', 'cookie', handoff, DESKTOP_CODE_TTL_SECONDS)
        return {'access_token': access, 'expires_in': DESKTOP_CODE_TTL_SECONDS,
                'username': handoff['user']}
    digest = hashlib.sha256(code.encode()).hexdigest()
    with desktop_lock:
        handoff = desktop_handoffs.get(digest)
        if handoff is None or handoff["consumed"]:
            raise HTTPException(status_code=400, detail="Invalid or consumed handoff code")
        if handoff["expires_at"] <= time.time():
            del desktop_handoffs[digest]
            raise HTTPException(status_code=400, detail="Handoff code expired")
        if handoff["redirect_uri"] != redirect_uri:
            raise HTTPException(status_code=400, detail="Redirect URI mismatch")
        if not _live_account(handoff['user'], handoff.get('epoch')):
            raise HTTPException(403, 'This desktop handoff was revoked.')
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if not secrets.compare_digest(expected, handoff["code_challenge"]):
            raise HTTPException(status_code=400, detail="PKCE verifier mismatch")
        handoff["consumed"] = True
        user = handoff["user"]
    return _new_desktop_tokens(user, epoch=handoff.get('epoch'))


@app.post("/auth/desktop/refresh")
async def desktop_refresh(request: Request):
    body = await request.json()
    refresh = body.get("refresh_token")
    if not refresh:
        raise HTTPException(status_code=400, detail="refresh_token is required")
    with desktop_lock:
        entry = desktop_refresh_tokens.get(_token_hash(refresh))
        if not entry or entry["revoked"] or entry["used"] or entry["expires_at"] <= time.time():
            if entry:
                entry["revoked"] = True
            raise HTTPException(status_code=401, detail="Invalid refresh credential")
        entry["used"] = True
        family = entry["family"]
        user = entry["user"]
        if not _live_account(user, entry.get('epoch')):
            raise HTTPException(403, 'This desktop session was revoked.')
    return _new_desktop_tokens(user, family, entry.get('epoch'))


@app.post("/auth/desktop/session")
def desktop_session(request: Request):
    """Consume a desktop token family into one ordinary Chat browser session.

    Called by the native companion after PKCE exchange. No cookie login,
    caller-supplied owner, redirect or JSON credential is accepted. The cookie
    is installed into its dedicated WebView profile by native code, never JS.
    """
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.startswith('Bearer ') else ''
    if desktop_handoff.matches(token, 'session'):
        import account_store
        try:
            entry = desktop_handoff.consume(token, 'session', 'cookie')
        except account_store.AccountError:
            raise HTTPException(401, 'Invalid or expired desktop credential') from None
        if not _live_account(entry['user'], entry.get('epoch')):
            raise HTTPException(403, 'This desktop session was revoked.')
        session_token = secrets.token_hex(32)
        sessions.create(session_token, entry['user'], entry.get('epoch'))
        response = Response(status_code=204, headers={'Cache-Control': 'no-store'})
        response.set_cookie('session', session_token, max_age=sessions.ttl_seconds,
                            secure=True, httponly=True, samesite='lax', path='/')
        return response
    digest = _token_hash(header[7:].strip()) if header.startswith("Bearer ") else ""
    with desktop_lock:
        entry = desktop_access_tokens.get(digest)
        if not entry or entry["revoked"] or entry["expires_at"] <= time.time():
            raise HTTPException(401, "Invalid or expired desktop credential")
        if not _live_account(entry['user'], entry.get('epoch')):
            raise HTTPException(403, 'This desktop session was revoked.')
        # Allocate while the lock is held: concurrent conversions cannot mint
        # two sessions. A failed durable write leaves the family usable.
        session_token = secrets.token_hex(32)
        sessions.create(session_token, entry['user'], entry.get('epoch'))
        for value in list(desktop_access_tokens.values()) + list(desktop_refresh_tokens.values()):
            if value["family"] == entry["family"]:
                value["revoked"] = True
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.set_cookie("session", session_token, max_age=sessions.ttl_seconds,
                        secure=True, httponly=True, samesite="lax", path="/")
    return response


@app.post("/auth/desktop/logout")
def desktop_logout(request: Request):
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated")
    token = header[7:].strip()
    with desktop_lock:
        access = desktop_access_tokens.get(_token_hash(token))
        if not access or access["revoked"]:
            raise HTTPException(status_code=401, detail="Not authenticated")
        family = access["family"]
        for entry in list(desktop_access_tokens.values()) + list(desktop_refresh_tokens.values()):
            if entry["family"] == family:
                entry["revoked"] = True
    return {"revoked": True}


@app.get("/auth/login")
def login(request: Request, link: bool = False):
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        raise HTTPException(503, "GitHub sign-in is not configured")
    redirect_uri = login_base_url(request) + "/auth/callback"
    state = create_oauth_state()
    params = {
        "client_id": GITHUB_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "scope": "read:user",
        "state": state,
    }
    response = RedirectResponse(f"https://github.com/login/oauth/authorize?{urlencode(params)}")
    import account_store, account_api
    if account_store.enabled():
        binding = secrets.token_urlsafe(32)
        context = account_api._link_context(request, link)
        with oauth_state_lock:
            oauth_states[state].update(browser_binding=account_store.digest(binding), **context)
        account_api._login_binding(response, binding)
    return response


@app.get("/auth/callback")
def callback(code: str, state: str, request: Request):
    with desktop_lock:
        is_desktop = state in desktop_transactions
    if is_desktop:
        return desktop_callback(code, state, request)
    import account_store, account_api
    context = {}
    if account_store.enabled():
        with oauth_state_lock:
            context = dict(oauth_states.get(state) or {})
        binding = context.get('browser_binding')
        if not binding or not secrets.compare_digest(binding, account_store.digest(request.cookies.get(account_api.BINDING_COOKIE, ''))):
            raise HTTPException(400, 'GitHub sign-in did not match this browser. Start again.')
    consume_oauth_state(state)
    redirect_uri = login_base_url(request) + "/auth/callback"
    # Exchange code for access token
    token_data = urlencode({
        "client_id": GITHUB_CLIENT_ID,
        "client_secret": GITHUB_CLIENT_SECRET,
        "code": code,
        "redirect_uri": redirect_uri,
    }).encode()
    token_req = urllib.request.Request(
        "https://github.com/login/oauth/access_token",
        data=token_data,
        headers={"Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(token_req, timeout=15) as resp:
            token_resp = json.loads(resp.read())
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"GitHub token exchange failed: {e}")

    access_token = token_resp.get("access_token")
    if not access_token:
        raise HTTPException(status_code=400, detail="GitHub did not return an access token")

    # Fetch the user's profile
    user_req = urllib.request.Request(
        "https://api.github.com/user",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    try:
        with urllib.request.urlopen(user_req, timeout=15) as resp:
            user_data = json.loads(resp.read())
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"GitHub user fetch failed: {e}")

    if context.get('link_owner'):
        if not isinstance(user_data.get('id'), int): raise HTTPException(502, 'GitHub identity could not be verified.')
        try: username = account_api.finish_identity(request, context, 'github', str(user_data['id']))['owner']
        except account_store.AccountError as exc: raise HTTPException(400, str(exc)) from None
    else:
        username = account_api.github_owner(user_data)

    # Create session
    previous_session = request.cookies.get('session')
    if previous_session:
        sessions.pop(previous_session, None)
    session_token = secrets.token_hex(32)
    sessions[session_token] = username

    notification_api.rebind_browser(previous_session, session_token, username,
                                    request.cookies.get(notification_api.DEVICE_COOKIE))

    response = RedirectResponse(url="/")
    response.set_cookie(key="session", value=session_token, secure=True, httponly=True,
                        samesite="lax", max_age=86400 * 7)
    if account_store.enabled(): response.delete_cookie(account_api.BINDING_COOKIE, secure=True, httponly=True, samesite='lax')
    return response


@app.get("/api/me")
def me(request: Request):
    user = get_session_user(request) or _bearer_user(request)
    if not user:
        if request.headers.get("authorization"):
            raise HTTPException(status_code=401, detail="Invalid or expired bearer credential")
        return {"authenticated": False}
    return {"authenticated": True, "username": user}


@app.get("/auth/logout")
def logout(request: Request):
    token = request.cookies.get("session")
    notification_api.logout_browser(token, request.cookies.get(notification_api.DEVICE_COOKIE))
    if token and token in sessions:
        del sessions[token]
    response = RedirectResponse(url="/")
    response.set_cookie(key="session", value="", httponly=True, max_age=0)
    response.delete_cookie(notification_api.DEVICE_COOKIE, secure=True, httponly=True, samesite='lax')
    return response


# ── task routes ────────────────────────────────────────────────────

@app.post("/api/task")
async def accept_task(request: Request):
    """Queue a task in the shared store. The worker executes it, gated.

    This endpoint never runs the agent itself — doing so would bypass the
    tier/approval/policy/audit gate in serve.py. It only enqueues; the
    TaskWorker (separate process) is the single execution path.
    """
    user = require_user(request)
    body = await request.json()
    task_text = (body.get("task") or "").strip()
    if not task_text:
        raise HTTPException(status_code=400, detail="Task text is required")
    if len(task_text) > 2000:
        raise HTTPException(status_code=400, detail="Task text too long (max 2000 chars)")

    # session_key and chat_id are the operator username; the worker's
    # notifier treats a non-numeric chat_id as a web session (not
    # Telegram). Web approval replies are durably handed to the worker.
    # resolve_bot=False: the session_key is a GitHub username, not a Bot
    # binding.  A registered Bot whose id happens to equal this username
    # must never be resolved for a web task (no Rift/policy/identity
    # inheritance) — Telegram bot tasks are submitted through the bot
    # path with an explicit Bot session and keep the default behaviour.
    # Executor routing uses the SAME resolver the Telegram/bot path uses, so a
    # task may carry a leading "browser: {…}" (or any known executor) prefix.
    # A task with no prefix is unchanged (defaults to the repo executor); an
    # unknown prefix is rejected rather than silently run as a repo task.
    executor_prefix, routed_text, unknown = kyrex_serve.resolve_executor(task_text)
    if unknown is not None:
        raise HTTPException(
            status_code=400, detail=f"unknown executor prefix: {unknown!r}"
        )
    task_id = store.submit(
        session_key=user,
        task_text=routed_text if routed_text is not None else task_text,
        repo_url=REPO_URL,
        executor_prefix=executor_prefix or "repo",
        chat_id=user,
        resolve_bot=False,
    )
    return {"status": "queued", "task_id": task_id, "task": task_text}


@app.get("/api/task/{task_id}")
def get_task(task_id: str, request: Request):
    """Return one task's state from the shared store."""
    user = require_user(request)
    task = store.get(task_id)
    if task is None or user not in (
            str(task.get("session_key") or ""),
            str(task.get("chat_id") or "")):
        raise HTTPException(status_code=404, detail="Task not found")
    return {
        "task_id": task["task_id"],
        "status": task["status"],
        "task": task.get("task_text", ""),
        "created_at": task.get("created_at"),
        "started_at": task.get("started_at"),
        "finished_at": task.get("finished_at"),
        "result": task.get("result"),
        "error": task.get("error"),
    }


@app.get("/api/results")
def list_results(request: Request):
    """Return recent task state from the shared store, scoped to the
    authenticated user only — a task (including its task text and final
    response) must never be visible to another user."""
    user = require_user(request)
    results_raw = []
    for task in store.list_tasks(session_key=user, limit=50):
        result = task.get("result") or {}
        if not isinstance(result, dict):
            result = {}
        # Prefer the executor's own status when the run finished;
        # otherwise surface the lifecycle status (queued/running/...).
        merged = {
            "task_id": task.get("task_id", ""),
            "task": task.get("task_text", ""),
            "status": result.get("status") or task.get("status", "unknown"),
            "branch": result.get("branch", ""),
            "started_at": task.get("started_at", ""),
            "finished_at": task.get("finished_at", ""),
            "final_response": result.get("final_response", ""),
            "errors": result.get("errors", []),
            "pull_request": result.get("pull_request"),
            "review": result.get("review"),
        }
        results_raw.append(format_result_summary(merged))
    return {"results": results_raw}


# ── Flux: task event stream (SSE) ──────────────────────────────────

# Hard lifetime for one event stream, so a walked-away-from browser tab
# cannot pin a polling thread forever. Tasks themselves have watchdogs and
# the store recovers orphans; this is only the consumer-side bound.
FLUX_STREAM_MAX_SECONDS = float(os.environ.get("KYREX_FLUX_STREAM_MAX_SECONDS", "3600"))
# SSE comment ping cadence — keeps proxies/CDNs from closing an idle
# connection while a long task is quiet.
FLUX_PING_SECONDS = 15.0


def _stream_user(request: Request, session_param: Optional[str]) -> Optional[str]:
    """Auth for the event stream: session cookie OR ?session= token.

    A same-origin EventSource sends cookies, so the cookie is the primary
    path; the query param exists for parity with the old WebSocket and for
    non-browser clients.
    """
    token = session_param or request.cookies.get("session")
    if token and token in sessions:
        return _live_account(sessions[token])
    return _bearer_user(request)


@app.get("/api/task/{task_id}/events")
async def task_events(
    task_id: str,
    request: Request,
    after: Optional[int] = None,
    session: Optional[str] = None,
):
    """Stream one task's events as Server-Sent Events (flux.py).

    Replays history from the cursor, then tails live until the task is
    terminal. Cursor resolution order: ?after= query param, else the
    Last-Event-ID header (EventSource auto-reconnect), else 0 (full
    replay). The final SSE frame is an ``end`` event carrying the task's
    final status.
    """
    user = _stream_user(request, session)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    task = store.get(task_id)
    # Owner-scoped read. A task submitted through /api/task carries the caller
    # in ``session_key``; a Chat Bot task (and the delegated target task it
    # creates) carries a Bot id there and the OWNER in ``chat_id`` — so the
    # owner could otherwise never follow their own Bot task's stream. Both
    # fields are set by the submitting path, so this grants no access beyond
    # the caller's own tasks.
    if task is None or user not in (
            str(task.get("session_key") or ""),
            str(task.get("chat_id") or "")):
        raise HTTPException(status_code=404, detail="Task not found")

    if after is not None:
        cursor = int(after)
    else:
        last_id = request.headers.get("last-event-id")
        try:
            cursor = int(last_id) if last_id else 0
        except ValueError:
            cursor = 0

    return StreamingResponse(
        _sse_response(task_id, cursor),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _sse_response(task_id: str, cursor: int):
    """Bridge the blocking flux generator into an async SSE body.

    The pump thread walks flux.stream_events — store polling must never
    run on the event loop — and hands events to the loop via a
    call_soon_threadsafe hop. Idle periods emit SSE comment pings.
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    sentinel = object()

    def put(item) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, item)

    def pump() -> None:
        try:
            for event in flux.stream_events(
                store, task_id,
                after_event_id=cursor,
                max_seconds=FLUX_STREAM_MAX_SECONDS,
            ):
                put(event)
        except Exception as exc:  # never leave the stream silently dead
            put({"event_id": None, "type": "error",
                 "payload": {"error": f"stream failure: {exc}"},
                 "created_at": None})
        finally:
            put(sentinel)

    threading.Thread(target=pump, daemon=True,
                     name=f"flux-{task_id[:16]}").start()
    while True:
        try:
            item = await asyncio.wait_for(queue.get(), timeout=FLUX_PING_SECONDS)
        except asyncio.TimeoutError:
            yield ": ping\n\n"
            continue
        if item is sentinel:
            break
        yield flux.format_sse(item)


@app.post("/api/task/{task_id}/respond")
async def respond_task(task_id: str, request: Request, approval_id: str | None = None):
    """Durably record an operator reply for the worker-side bridge."""
    user = require_user(request)
    task = store.get(task_id)
    if task is None or (
        task.get("session_key") != user and task.get("chat_id") != user
    ):
        raise HTTPException(status_code=404, detail="Task not found")
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    recorded = (store.record_operator_reply(task_id, text, approval_id=approval_id)
                if approval_id else store.record_operator_reply(task_id, text))
    if approval_id and not recorded:
        raise HTTPException(status_code=409, detail="The approval changed or was already answered.")
    return {"recorded": bool(recorded)}


@app.post("/api/task/{task_id}/cancel")
async def cancel_task(task_id: str, request: Request):
    """Request cancellation: immediate for queued tasks, flagged for a
    running task (applied by the worker at the next approval gate or
    finalisation)."""
    user = require_user(request)
    task = store.get(task_id)
    if task is None or user not in (
            str(task.get("session_key") or ""),
            str(task.get("chat_id") or "")):
        raise HTTPException(status_code=404, detail="Task not found")
    requested = store.request_cancel(task_id)
    return {"requested": bool(requested), "status": store.status(task_id)}


# ── Kyrex Chat (standalone chat product) ──────────────────────────
# Mounts the chat API into the existing Cloud app. Chat is a separate
# product from Flux/the IDE; it has its own router but reuses this app's
# server, CORS, and auth boundary.
import chat_api  # noqa: E402

app.include_router(chat_api.router)
import onboarding_api  # noqa: E402
app.include_router(onboarding_api.router)

# Outbound VPS automation gateway. Every request is disabled unless explicitly
# configured with an owner, a dedicated credential, and exact destination rules.
import automation_api  # noqa: E402

app.include_router(automation_api.router)
import level6_trainer_api  # noqa: E402
app.include_router(level6_trainer_api.router)
import calendar_briefing_api
app.include_router(calendar_briefing_api.router)
import calendar_watch_api
app.include_router(calendar_watch_api.router)
import budget_api
app.include_router(budget_api.router)
import budget_bank_api
app.include_router(budget_bank_api.router)
import budget_worksheet_api
app.include_router(budget_worksheet_api.router)
import gmail_cleanup_api
app.include_router(gmail_cleanup_api.router)
import gmail_forwarding_api
app.include_router(gmail_forwarding_api.router)
import voice_api
app.include_router(voice_api.router)
import local_projects_api
app.include_router(local_projects_api.router)
import android_chat_api
app.include_router(android_chat_api.router)


# ── Connections (owner-scoped Google Calendar OAuth) ───────────
# Mounts the owner-authenticated connection routes (status / connect /
# callback / disconnect). The durable encrypted store and the OAuth state
# live in connectors.py; this module adds only the HTTP surface. Guarded so
# the app never hard-fails when the connector dependency is absent.
try:  # pragma: no cover — import guard
    import connections_api  # noqa: E402

    app.include_router(connections_api.router)
    import remote_mcp_api
    app.include_router(remote_mcp_api.router)
    import web_search_api
    app.include_router(web_search_api.router)
    import composio_api
    app.include_router(composio_api.router)
    import email_inbox_api
    app.include_router(email_inbox_api.router)
    import email_send_api
    app.include_router(email_send_api.router)
    import zoho_send_api
    app.include_router(zoho_send_api.router)
    import messages_api
    app.include_router(messages_api.router)
except Exception as _connections_exc:  # pragma: no cover
    import sys as _csys
    print(f"[main] connections_api unavailable: {_connections_exc}",
          file=_csys.stderr)


# ── Browser Host channel (Cloud <-> self-hosted Browser Host) ──────
# Mounts the enrollment/status/revoke HTTP routes AND the outbound host
# WebSocket (/api/browser-hosts/ws) into this production app. The host dials
# OUT to this endpoint and authenticates with an HMAC proof; the Cloud never
# dials the host, and no CDP port is ever published. The channel manager's
# heartbeat sweeper is started on startup and stopped on shutdown so a
# silently-dead host becomes ``unavailable`` (fail closed) rather than hanging.
try:  # pragma: no cover — import guard so the app never hard-fails here
    from contextlib import asynccontextmanager  # noqa: E402

    import browser_host_api  # noqa: E402
    import browser_host_channel as _browser_host_channel  # noqa: E402

    app.include_router(browser_host_api.router)
    import browser_diagnostics_api
    app.include_router(browser_diagnostics_api.router)
    import browser_visits_api
    app.include_router(browser_visits_api.router)

    @asynccontextmanager
    async def _browser_host_lifespan(_app: "FastAPI"):
        # Start the channel-manager heartbeat sweeper on startup and stop it on
        # shutdown, so a silently-dead host is swept to ``unavailable`` for the
        # whole life of the process (and no sweeper thread is left at exit).
        _browser_host_channel.default_manager().start()
        import research_completion
        import chat_service
        import workout_booking_chat
        research_completion.start(chat_service)
        auto_reviews = asyncio.create_task(workout_booking_chat.run_auto_reviews())
        # Cross-process Browser Host dispatch bridge: THIS process owns the
        # live host channels, while serve.run_task executes in the worker.
        # The poller here claims durable dispatch requests this process can
        # serve (host ids it currently owns a channel for) and fails closed —
        # with an explicit topology error — the requests it cannot.
        try:
            import browser_host_bridge as _dispatch_bridge
            _dispatch_bridge.start_dispatch_poller(
                store, _browser_host_channel.default_manager())
        except Exception as _poller_exc:
            print(f"[main] browser dispatch poller unavailable: {_poller_exc}",
                  file=sys.stderr)
        try:
            yield
        finally:
            auto_reviews.cancel()
            await asyncio.gather(auto_reviews, return_exceptions=True)
            try:
                import browser_host_bridge as _dispatch_bridge
                _dispatch_bridge.stop_dispatch_poller()
            except Exception:
                pass
            research_completion.stop()
            _browser_host_channel.default_manager().stop()

    app.router.lifespan_context = _browser_host_lifespan
except Exception as _browser_host_exc:  # pragma: no cover
    print(f"[main] browser host api unavailable: {_browser_host_exc}",
          file=sys.stderr)


import notification_api
notification_api.install(app, store)

import account_api
import account_boundary
app.include_router(account_api.router)
app.middleware('http')(account_boundary.boundary)
app.add_middleware(account_boundary.AccountSocketBoundary)

# Must remain outside Jev, mail and other routing shims: those paths may use
# models of their own and must never receive private Budget Bot history.
import budget_bank_chat
import chat_service
budget_bank_chat.install(chat_service)

# ── static frontend ────────────────────────────────────────────────

FRONTEND_DIR = WEB_DIR / "frontend"
# Built Chat SPA (kyrex-chat npm build output). Served when a request's Host
# matches KYREX_CHAT_PUBLIC_HOST so the Chat product can live on its own
# hostname (e.g. chat.kyrex.dev) inside the SAME service — no duplicate
# backend, no new auth system: /api/* routes are registered before this mount
# and therefore always take precedence on every host.
CHAT_UI_DIR = KYREX_CLOUD_DIR.parent / "kyrex-chat" / "dist"


class HostRoutedStaticFiles:
    """Dispatch static-file serving by request Host header.

    The canonical Cloud host serves the existing task frontend; the Chat
    product host (KYREX_CHAT_PUBLIC_HOST) serves the built Chat SPA. Purely an
    ASGI dispatch wrapper: API routes, CORS and auth are unaffected, and with
    no chat UI or no configured chat host it behaves exactly like the previous
    single StaticFiles mount.
    """

    def __init__(self, default_asgi, chat_asgi, chat_host: str):
        self._default = default_asgi
        self._chat = chat_asgi
        self._chat_host = (chat_host or "").strip().lower()

    async def __call__(self, scope, receive, send):
        target = self._default
        # Read the configured chat host live (module global) so the routing
        # follows the current configuration value.
        chat_host = (CHAT_PUBLIC_HOST or self._chat_host or "").strip().lower()
        if self._chat is not None and scope.get("type") == "http" and chat_host:
            host = ""
            for key, value in scope.get("headers", []):
                if key == b"host":
                    host = value.decode("latin-1").strip().lower()
                    break
            if host.split(":")[0] == chat_host:
                target = self._chat
        await target(scope, receive, send)


_static_default = (
    StaticFiles(directory=str(FRONTEND_DIR), html=True) if FRONTEND_DIR.exists() else None
)
_static_chat = (
    StaticFiles(directory=str(CHAT_UI_DIR), html=True) if CHAT_UI_DIR.exists() else None
)
if _static_default is not None and _static_chat is not None:
    app.mount("/", HostRoutedStaticFiles(_static_default, _static_chat, CHAT_PUBLIC_HOST),
              name="frontend")
elif _static_default is not None:
    app.mount("/", _static_default, name="frontend")
elif _static_chat is not None:
    app.mount("/", _static_chat, name="frontend")


# ── entrypoint ─────────────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
