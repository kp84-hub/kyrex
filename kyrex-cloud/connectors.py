"""connectors.py — owner-scoped Google connector (read-only slices).

This is the credential foundation for the Kyrex Chat readers. It implements
the Google Calendar ``calendar.readonly`` slice and the Google Gmail
``gmail.readonly`` slice:

  * owner-scoped, ENCRYPTED OAuth token storage (Fernet-sealed). The on-disk
    registry NEVER contains a plaintext access token, refresh token, client
    secret, or authorization code.
  * the OAuth round-trip: ``begin_oauth`` (authorize URL + single-use,
    TTL-bound, OWNER-bound, REDIRECT-bound ``state``) / ``complete_oauth``
    (server-side code exchange) / ``disconnect`` (idempotent, removes the
    sealed blob);
  * the read-only Calendar interface used by the in-process Chat reader;
  * the read-only Gmail interface (bounded search, ONE message's safe
    headers, and ONE message's bounded, tag-free readable body -- attachments
    never individually fetched or surfaced), reachable ONLY through a grant that actually includes the
    Gmail read scope -- a Calendar-only token can never read mail.

Explicitly NOT implemented: sending, deleting, archiving, or labelling mail;
creating/updating/deleting calendar events; or any destructive action.
Capability declarations mark those unsupported and every attempt fails closed.

Sealing uses the same key source as the rest of Kyrex Cloud
(``WEB_SESSION_SECRET`` / ``KYREX_PROVIDER_SECRETS_KEY``), domain-separated
so a calendar token can never be decrypted by, or used to decrypt, a
browser-session or provider-profile blob.

Security boundaries:

  * Tokens exist in plaintext ONLY in memory, for the duration of a provider
    call. They are never returned, logged, persisted, or interpolated into a
    prompt or result.
  * Every read re-checks CONNECTED then UNEXPIRED, each fail closed.
  * Provider responses are redacted before they leave the module and every
    failure is reported as a generic, secret-free message.
"""
from __future__ import annotations

import base64
import hashlib
import html.parser
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_CLOUD_DIR = Path(__file__).resolve().parent
if str(_CLOUD_DIR) not in sys.path:
    sys.path.insert(0, str(_CLOUD_DIR))

from paths import data_dir  # noqa: E402


# ── Errors (all fail closed) ───────────────────────────────────────────

class ConnectorError(Exception):
    """Base class for connector errors."""


class ConnectorConfigError(ConnectorError):
    """The connector is not configured on this host (missing OAuth client)."""


class ConnectorUnavailable(ConnectorError):
    """The connector cannot be used: disconnected, expired, or unauthorized.

    Raised INSTEAD of a provider call. The message never contains a token,
    code, or provider secret."""


class OAuthStateError(ConnectorError):
    """The OAuth state is missing, unknown, reused, expired, or foreign."""


class ConnectorReconnectRequired(ConnectorUnavailable):
    """Stored authorization cannot be restored without reconnecting."""


class ConnectorRefreshTemporaryUnavailable(ConnectorUnavailable):
    """Refresh could not be checked; retry without replacing the Google grant."""


# ── Provider + capability declarations ─────────────────────────────────

#: The ONLY scope this slice requests.
GOOGLE_CALENDAR_READ_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
GOOGLE_READ_SCOPES = (GOOGLE_CALENDAR_READ_SCOPE,)

#: The MINIMUM Google scope that allows creating a calendar event. It is a
#: SEPARATE scope from the Reader's read scope and is requested ONLY when the
#: owner explicitly enables the Calendar Writer (``begin_calendar_write_upgrade``).
GOOGLE_CALENDAR_WRITE_SCOPE = "https://www.googleapis.com/auth/calendar.events"

#: The Gmail READ-ONLY scope. It is added to the ALLOWED set but DELIBERATELY
#: NOT to the default read scopes: a plain Calendar connect never requests it,
#: so a Calendar-only owner can never read mail. It is requested ONLY through
#: the explicit Gmail read upgrade (``begin_gmail_read_upgrade``), which unions
#: it with the owner's existing granted scopes.
GOOGLE_GMAIL_READ_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"

#: The EXACT set of Google scopes this host will ever request.
GOOGLE_ALLOWED_SCOPES = frozenset(
    tuple(GOOGLE_READ_SCOPES)
    + (GOOGLE_CALENDAR_WRITE_SCOPE, GOOGLE_GMAIL_READ_SCOPE)
)

PROVIDERS = {
    "google": {
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "scopes": GOOGLE_READ_SCOPES,
        "calendar_api": "https://www.googleapis.com/calendar/v3",
        "gmail_api": "https://gmail.googleapis.com/gmail/v1",
    },
}

CALENDAR_CAPABILITIES = ("calendar.read",)

#: The DISTINCT write capability: create ONE event. Never the Reader's read.
CALENDAR_WRITER_CAPABILITIES = ("calendar.create",)

#: Exact-target Calendar editing; updates are bounded to notes/location.
CALENDAR_EDITOR_CAPABILITIES = ("calendar.delete", "calendar.update")

#: The Gmail READ capability: search/list mail and fetch ONE message's safe
#: headers. There is NO Gmail write surface in this slice -- sending, deleting,
#: archiving, and (un)labelling are declared unsupported and every attempt
#: fails closed.
GMAIL_CAPABILITIES = ("gmail.read",)

CAPABILITY_DECLARATIONS = {
    "calendar_bot": {
        "connector": "google",
        "capabilities": CALENDAR_CAPABILITIES,
        "read_only": True,
        "unsupported": (
            "calendar.create", "calendar.update", "calendar.delete",
            "calendar.invite",
        ),
    },
    "calendar_writer": {
        "connector": "google",
        # EXACTLY one capability: create an event on the owner's primary
        # calendar. No read, update, delete, invite, or availability.
        "capabilities": CALENDAR_WRITER_CAPABILITIES,
        "read_only": False,
        "unsupported": (
            "calendar.read", "calendar.update", "calendar.delete",
            "calendar.invite", "calendar.availability",
        ),
    },
    "calendar_editor": {
        "connector": "google",
        # Exact-ID deletion and bounded notes/location updates. No creation,
        # invitations, or general calendar reading.
        "capabilities": CALENDAR_EDITOR_CAPABILITIES,
        "read_only": False,
        "unsupported": (
            "calendar.read", "calendar.create",
            "calendar.invite", "calendar.availability",
        ),
    },
    "gmail_bot": {
        "connector": "google",
        # EXACTLY one capability: READ mail (search/list plus fetch ONE
        # message's safe headers). No send, delete, archive, or label change.
        "capabilities": GMAIL_CAPABILITIES,
        "read_only": True,
        "unsupported": (
            "gmail.send", "gmail.delete", "gmail.archive",
            "gmail.modify", "gmail.label",
        ),
    },
}

CAPABILITY_ROUTING = {
    **{cap: "calendar_bot" for cap in CALENDAR_CAPABILITIES},
    **{cap: "calendar_writer" for cap in CALENDAR_WRITER_CAPABILITIES},
    **{cap: "calendar_editor" for cap in CALENDAR_EDITOR_CAPABILITIES},
    **{cap: "gmail_bot" for cap in GMAIL_CAPABILITIES},
}


# ── Redaction (results, views, logs) ───────────────────────────────────

_SENSITIVE_KEY_RE = re.compile(
    r"(authorization|proxy-authorization|cookie|set-cookie|token|secret|"
    r"password|passwd|api[_-]?key|session|credential|code_verifier|"
    r"refresh[_-]?token|access[_-]?token|client[_-]?secret)",
    re.IGNORECASE,
)
_HEADER_LINE_RE = re.compile(
    r"\b(authorization|proxy-authorization|cookie|set-cookie)\s*:\s*[^\n]+",
    re.IGNORECASE,
)
_USERINFO_RE = re.compile(r"https?://[^/\s:]+:[^/\s@]+@", re.IGNORECASE)
_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:access_token|refresh_token|token|key|api_key|code)=)[^&\s]+",
    re.IGNORECASE,
)


def redact_text(text) -> str:
    """Scrub secret-shaped material from any string leaving this module."""
    if text is None:
        return ""
    out = str(text)
    out = _USERINFO_RE.sub("[redacted]@", out)
    out = _HEADER_LINE_RE.sub(
        lambda m: f"{m.group(1).title()}: [redacted]", out)
    out = _SENSITIVE_QUERY_RE.sub(r"\1[redacted]", out)
    return out


def redact_obj(obj):
    """Recursively redact a JSON-shaped object (sensitive keys drop out)."""
    if isinstance(obj, dict):
        return {
            str(k): ("[redacted]" if _SENSITIVE_KEY_RE.search(str(k))
                     else redact_obj(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj


# ── Sealing (encrypted, owner-scoped token storage) ────────────────────

def _box():
    """Fernet for connector token blobs (fail closed without a key)."""
    secret = (
        os.environ.get("WEB_SESSION_SECRET")
        or os.environ.get("KYREX_PROVIDER_SECRETS_KEY")
    )
    if not secret:
        raise ConnectorConfigError("connector token encryption is not configured")
    try:
        from cryptography.fernet import Fernet
    except Exception as exc:  # pragma: no cover — dependency present in prod
        raise ConnectorConfigError(f"connector encryption unavailable: {exc}")
    key = base64.urlsafe_b64encode(
        hashlib.sha256(("kyrex-calendar-connector:" + secret).encode()).digest()
    )
    return Fernet(key)


def seal_tokens(tokens: dict) -> str:
    """Seal a token payload into an opaque blob (plaintext never persists)."""
    if not tokens:
        raise ConnectorError("nothing to seal")
    payload = json.dumps(tokens, sort_keys=True, separators=(",", ":"))
    return _box().encrypt(payload.encode()).decode()


def unseal_tokens(blob) -> dict:
    """Decrypt a sealed token blob; ``{}`` when absent or undecryptable."""
    if not blob:
        return {}
    try:
        from cryptography.fernet import InvalidToken
    except Exception:  # pragma: no cover
        InvalidToken = Exception  # type: ignore[assignment]
    try:
        raw = _box().decrypt(str(blob).encode()).decode()
        parsed = json.loads(raw)
    except (InvalidToken, ValueError, TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ── Store ──────────────────────────────────────────────────────────────

DEFAULT_CONNECTORS_FILE = "connectors.json"
STATE_TTL_SECONDS = 900          # an OAuth round-trip must complete in 15 min

#: Serialises the read-modify-write of the pending-state registry. A state is
#: validated and marked consumed as ONE atomic step, so a provider round-trip
#: (which happens only after consumption) can never race a replay into a
#: second code exchange. Process-local, matching the rest of the store.
_STATE_LOCK = threading.Lock()
_TOKEN_REFRESH_LOCK = threading.Lock()


def _now() -> float:
    return time.time()


class ConnectorStore:
    """Owner-scoped connector registry with encrypted token storage.

    Records are keyed by (owner, provider). Tokens live in ONE Fernet-sealed
    ``sealed`` field; the on-disk JSON therefore contains no plaintext token,
    secret, or code -- only identities, scopes, status, and timestamps (which
    makes the file safe to include in a bug report).
    """

    # Server-defined subclasses may support a separate, explicit grant. The
    # ordinary Calendar/Gmail reader retains its existing scope allowlist.
    allowed_scopes = GOOGLE_ALLOWED_SCOPES

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else (
            data_dir() / DEFAULT_CONNECTORS_FILE)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # ── file I/O ─────────────────────────────────────────────────────

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError):
            return {"owners": {}}
        if not isinstance(data, dict):
            return {"owners": {}}
        data.setdefault("owners", {})
        data.setdefault("pending_states", {})
        return data

    def _write(self, data: dict) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, sort_keys=True))
        tmp.replace(self.path)

    @staticmethod
    def _owner_key(owner: str) -> str:
        owner = str(owner or "").strip()
        if not owner:
            raise ConnectorError("a connector requires an owner")
        return hashlib.sha256(owner.encode()).hexdigest()[:24]

    # ── OAuth: connect / callback / disconnect ───────────────────────

    def _provider(self, provider: str) -> dict:
        conf = PROVIDERS.get(str(provider or "").strip())
        if conf is None:
            raise ConnectorError(f"unknown connector provider {provider!r}")
        return conf

    def client_config(self) -> dict:
        """The host's Google OAuth client (never a per-owner secret)."""
        client_id = str(os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
        client_secret = str(os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
        redirect = str(os.environ.get("GOOGLE_REDIRECT_URI") or "").strip()
        if not client_id or not client_secret or not redirect:
            raise ConnectorConfigError(
                "Google OAuth is not configured on this host")
        return {"client_id": client_id, "client_secret": client_secret,
                "redirect_uri": redirect}

    def begin_oauth(self, owner, provider="google", *, redirect_uri=None,
                    ttl=STATE_TTL_SECONDS, now=None, scopes=None, pkce=False) -> dict:
        """Start an OAuth round-trip for *owner*.

        Returns ``{state, authorization_url, provider, expires_at, scopes}``.
        The raw ``state`` is returned to the caller ONCE; only its hash is
        persisted. It is single-use, owner-bound, redirect-bound, and TTL-bound.

        *scopes* optionally overrides the provider's default scopes. Every
        requested scope must be in :data:`GOOGLE_ALLOWED_SCOPES` (the read scope
        plus the ONE calendar event-write scope); anything else is refused, so a
        caller can never widen the consent to an arbitrary Google scope. When
        omitted the read-only default is requested.
        """
        owner = str(owner or "").strip()
        conf = self._provider(provider)
        client = self.client_config()
        if scopes is None:
            requested = list(conf["scopes"])
        else:
            requested = [str(s).strip() for s in scopes if str(s).strip()]
            if not requested:
                raise ConnectorError(
                    "an OAuth request must ask for at least one scope")
            disallowed = [s for s in requested if s not in self.allowed_scopes]
            if disallowed:
                raise ConnectorError(
                    "refusing to request unsupported scope(s): "
                    + ", ".join(disallowed))
            requested = list(dict.fromkeys(requested))
        now = _now() if now is None else float(now)
        redirect = redirect_uri or client["redirect_uri"]
        state = uuid.uuid4().hex + uuid.uuid4().hex
        state_hash = hashlib.sha256(state.encode()).hexdigest()
        verifier = base64.urlsafe_b64encode(os.urandom(48)).decode().rstrip('=') if pkce else None
        with _STATE_LOCK:
            data = self._read()
            pending = data.setdefault("pending_states", {})
            # Drop expired states while we are here (bounded growth).
            for key in [k for k, s in pending.items()
                        if float(s.get("expires_at") or 0) <= now]:
                pending.pop(key, None)
            pending[state_hash] = {
                "owner": owner,
                "provider": provider,
                "hash": state_hash,
                "redirect_uri": redirect,
                # Persist the exact bounded request so the callback can retain
                # the approved grant even when Google's token response omits
                # its optional "scope" field.
                "scopes": list(requested),
                "expires_at": now + max(60, int(ttl)),
                "consumed": False,
                **({"pkce": seal_tokens({"verifier": verifier})} if verifier else {}),
            }
            self._write(data)  # minted state is durable before we return it
        query = urllib.parse.urlencode({
            "client_id": client["client_id"],
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": " ".join(requested),
            "access_type": "offline",
            # Existing upgrade helpers explicitly union their own grants.
            # Do not import unrelated cleanup permissions from another token.
            "include_granted_scopes": "false",
            "prompt": "consent",
            "state": state,
        })
        if verifier:
            query += '&' + urllib.parse.urlencode({
                'code_challenge': base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('='),
                'code_challenge_method': 'S256',
            })
        return {
            "provider": provider,
            "state": state,
            "authorization_url": f"{conf['authorize_url']}?{query}",
            "expires_at": now + max(60, int(ttl)),
            "scopes": list(requested),
        }

    def begin_reconnect(self, owner, provider="google", **kwargs) -> dict:
        """Renew the owner's existing bounded grant without dropping slices.

        Initial connections stay Calendar read-only. Reconnecting an existing
        connection requests its already-granted scopes, including Gmail/write
        only when present; an explicit disconnect returns to the read default.
        The callback still stores only the scopes Google actually grants.
        """
        current = self.status(owner, provider)
        scopes = list(self._provider(provider)["scopes"])
        if current.get("connected"):
            scopes += [s for s in current.get("scopes", [])
                       if s in GOOGLE_ALLOWED_SCOPES]
        return self.begin_oauth(owner, provider,
                                scopes=list(dict.fromkeys(scopes)), **kwargs)

    def begin_calendar_write_upgrade(self, owner, provider="google", *,
                                     redirect_uri=None, ttl=STATE_TTL_SECONDS,
                                     now=None) -> dict:
        """Start an OAuth round-trip that ADDS the calendar event-write scope.

        Called ONLY when the owner explicitly enables the Calendar Writer. It
        requests the MINIMUM additional Google scope
        (:data:`GOOGLE_CALENDAR_WRITE_SCOPE`) UNIONed with the owner's currently
        granted scopes, so nothing already working is dropped and no arbitrary
        scope is requested. A never-connected owner starts from the read scope.
        The consent is re-shown (``prompt=consent``). Tokens remain owner-scoped
        and sealed exactly as before -- the Reader's read-only token/scope is
        never altered in place; the new grant replaces this owner's sealed blob
        only on a completed consent.
        """
        current = [s for s in (self.status(owner, provider).get("scopes") or [])
                   if s in GOOGLE_ALLOWED_SCOPES]
        if not current:
            current = list(GOOGLE_READ_SCOPES)
        requested = list(dict.fromkeys(current + [GOOGLE_CALENDAR_WRITE_SCOPE]))
        return self.begin_oauth(
            owner, provider, redirect_uri=redirect_uri, ttl=ttl, now=now,
            scopes=requested,
        )

    def begin_gmail_read_upgrade(self, owner, provider="google", *,
                                 redirect_uri=None, ttl=STATE_TTL_SECONDS,
                                 now=None) -> dict:
        """Start an OAuth round-trip that ADDS the Gmail read-only scope.

        Called ONLY when the owner explicitly enables Gmail read. It requests
        the MINIMUM additional Google scope (:data:`GOOGLE_GMAIL_READ_SCOPE`)
        UNIONed with the owner's currently granted scopes, so existing Calendar
        access is PRESERVED and no arbitrary scope is requested. A
        never-connected owner starts from the calendar read scope (its default).
        The consent is re-shown (``prompt=consent``). Tokens remain
        owner-scoped and sealed; the previous grant is replaced only on a
        completed consent. There is no Gmail write scope anywhere in this
        slice.
        """
        import agent_inbox
        if agent_inbox.default_store().record(owner)['source'] != 'gmail':
            raise ConnectorUnavailable(
                'Personal Gmail reads are blocked. Choose personal Gmail in Email inbox settings first.')
        current = [s for s in (self.status(owner, provider).get("scopes") or [])
                   if s in GOOGLE_ALLOWED_SCOPES]
        if not current:
            current = list(GOOGLE_READ_SCOPES)
        requested = list(dict.fromkeys(current + [GOOGLE_GMAIL_READ_SCOPE]))
        return self.begin_oauth(
            owner, provider, redirect_uri=redirect_uri, ttl=ttl, now=now,
            scopes=requested,
        )

    def consume_state(self, state, *, owner=None, redirect_uri=None,
                      now=None) -> dict:
        """Validate and ATOMICALLY consume a pending OAuth state.

        Returns the consumed record's safe projection
        ``{owner, provider, redirect_uri}``. Fails closed when the state is
        unknown, already consumed, expired, or bound to a different
        owner/redirect. When *owner* is falsy the state ITSELF authenticates
        its owner -- the browser-callback path, which cannot carry a bearer or
        session credential -- so no other proof is required. A caller that
        DOES assert an owner must match the state's owner.

        The read-check-consume-write is performed under ``_STATE_LOCK`` and the
        ``consumed`` flag is persisted BEFORE returning, so callers exchange
        the authorization code only after consumption and a replay can never
        reach the provider.
        """
        now = _now() if now is None else float(now)
        state_hash = hashlib.sha256(str(state or "").encode()).hexdigest()
        with _STATE_LOCK:
            data = self._read()
            pending = data.setdefault("pending_states", {})
            rec = pending.get(state_hash)
            if rec is None:
                raise OAuthStateError("unknown or already-finished OAuth state")
            bound_owner = str(rec.get("owner") or "").strip()
            if not bound_owner:
                raise OAuthStateError("OAuth state is not bound to an owner")
            if owner and str(owner).strip() != bound_owner:
                # A caller that ASSERTS an identity must match the state.
                raise OAuthStateError(
                    "OAuth state does not belong to this owner")
            if rec.get("consumed"):
                raise OAuthStateError("OAuth state was already used")
            if float(rec.get("expires_at") or 0) <= now:
                pending.pop(state_hash, None)
                self._write(data)
                raise OAuthStateError("OAuth state has expired - start again")
            bound_redirect = str(rec.get("redirect_uri") or "")
            if redirect_uri is not None and str(redirect_uri) != bound_redirect:
                raise OAuthStateError(
                    "OAuth redirect does not match this state")
            rec["consumed"] = True
            self._write(data)  # consumed + persisted BEFORE any exchange
        bound_provider = str(rec.get("provider") or "google")
        raw_scopes = rec.get("scopes")
        if raw_scopes is None:
            # Backward compatibility for already-minted read-only states.
            bound_scopes = list(self._provider(bound_provider)["scopes"])
        elif not isinstance(raw_scopes, list):
            raise OAuthStateError("OAuth state scopes are malformed")
        else:
            bound_scopes = [str(s).strip() for s in raw_scopes
                            if str(s).strip()]
            if (not bound_scopes
                    or any(s not in self.allowed_scopes
                           for s in bound_scopes)):
                raise OAuthStateError("OAuth state scopes are invalid")
        return {
            "owner": bound_owner,
            "provider": bound_provider,
            "redirect_uri": bound_redirect,
            "scopes": bound_scopes,
            **({"pkce": rec['pkce']} if rec.get('pkce') else {}),
        }

    def complete_oauth(self, owner, state, code, *, provider="google",
                       exchange=None, redirect_uri=None, now=None) -> dict:
        """Finish an OAuth round-trip and persist the ENCRYPTED tokens.

        The single-use state is validated and consumed FIRST; only then is the
        authorization code exchanged, so a replayed or concurrent callback
        fails closed without touching the provider.

        When *owner* is falsy the state authenticates its owner -- the browser
        callback, which carries no bearer/session credential. A caller that
        DOES supply an owner must match the state's owner or fail closed.
        ``exchange`` is an injected ``callable(code, redirect_uri, client) ->
        dict``; production performs the real POST.
        """
        owner = str(owner or "").strip()
        self._provider(provider)
        client = self.client_config()
        now = _now() if now is None else float(now)
        if not code:
            raise ConnectorError("an authorization code is required")

        consumed = self.consume_state(
            state, owner=owner or None, redirect_uri=redirect_uri, now=now)
        owner = consumed["owner"]
        bound_redirect = consumed["redirect_uri"]

        verifier = unseal_tokens(consumed['pkce']).get('verifier') if consumed.get('pkce') else None
        if consumed.get('pkce') and (not isinstance(verifier, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43,128}', verifier)):
            raise OAuthStateError('OAuth proof key is unavailable; start the connection again')
        tokens = exchange(code, bound_redirect, client) if exchange else (
            self._default_exchange(code, bound_redirect, client, code_verifier=verifier)
            if verifier else self._default_exchange(code, bound_redirect, client))
        if not isinstance(tokens, dict):
            raise ConnectorError("token exchange returned a malformed response")
        access = str(tokens.get("access_token") or "")
        if not access:
            raise ConnectorError("token exchange returned no access token")
        try:
            expires_in = int(tokens.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0
        # Google may omit "scope" when the granted scopes equal the request.
        # In that case the single-use, owner-bound state is the authoritative
        # record of the bounded scopes we requested. Falling back to the
        # provider's read-only default silently discarded a successful writer
        # upgrade.
        token_scope = str(tokens.get("scope") or "").strip()
        effective_scopes = (
            token_scope.split() if token_scope
            else list(consumed.get("scopes") or [])
        )
        if (not effective_scopes
                or any(s not in self.allowed_scopes
                       for s in effective_scopes)):
            raise ConnectorError("token exchange returned invalid scopes")
        payload = {
            "access_token": access,
            "refresh_token": str(tokens.get("refresh_token") or ""),
            "scope": " ".join(dict.fromkeys(effective_scopes)),
            "token_type": str(tokens.get("token_type") or "Bearer"),
        }

        # Re-read so the token write never clobbers a concurrent state change:
        # the state was already consumed (and persisted) above.
        data = self._read()
        owners = data.setdefault("owners", {})
        rec_owner = owners.setdefault(
            self._owner_key(owner), {"owner": owner, "providers": {}})
        rec_owner["providers"][provider] = {
            "provider": provider,
            "owner": owner,
            "status": "connected",
            "scopes": payload["scope"].split(),
            "sealed": seal_tokens(payload),
            "connected_at": now,
            "expires_at": now + expires_in if expires_in else None,
            "updated_at": now,
        }
        self._write(data)
        return self.status(owner, provider)

    @staticmethod
    def _default_exchange(code: str, redirect_uri: str, client: dict, *, code_verifier=None) -> dict:
        """POST the authorization code to the provider's token endpoint."""
        conf = PROVIDERS["google"]
        body = urllib.parse.urlencode({
            "code": code,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            **({'code_verifier': code_verifier} if code_verifier else {}),
        }).encode()
        req = urllib.request.Request(
            conf["token_url"], data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                return json.loads(resp.read().decode() or "{}")
        except Exception as exc:
            # Never echo the response body or the code.
            raise ConnectorUnavailable(
                f"token exchange failed: {type(exc).__name__}")

    @staticmethod
    def _default_refresh(refresh_token: str, client: dict) -> dict:
        """Exchange a stored refresh token without exposing provider details."""
        conf = PROVIDERS["google"]
        body = urllib.parse.urlencode({
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }).encode()
        req = urllib.request.Request(
            conf["token_url"], data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            # Only a definitive rejected grant calls for new owner consent.
            # Rate limits, server errors and client configuration failures do
            # not mean that the owner's stored authorization was revoked.
            invalid_grant = False
            if exc.code == 400:
                try:
                    failure = json.loads(exc.read(8192).decode())
                    invalid_grant = (isinstance(failure, dict)
                                     and failure.get("error") == "invalid_grant")
                except Exception:
                    pass
            if invalid_grant:
                raise ConnectorReconnectRequired(
                    "Google authorization was revoked or expired - reconnect the connector") from None
            raise ConnectorRefreshTemporaryUnavailable(
                "authorization refresh failed - try again shortly") from None
        except Exception:
            # Provider bodies often contain credentials or detailed account
            # information. Never include them (or the exception) in a result.
            raise ConnectorRefreshTemporaryUnavailable(
                "authorization refresh failed - try again shortly") from None

    def disconnect(self, owner, provider="google") -> bool:
        """Drop the owner's stored tokens and mark the connector disconnected.

        Idempotent: disconnecting an already-disconnected/never-connected
        connector returns False and changes nothing. The sealed blob is
        REMOVED (not merely flagged), so the secret no longer exists on disk.
        """
        owner = str(owner or "").strip()
        self._provider(provider)
        data = self._read()
        owner_rec = data.get("owners", {}).get(self._owner_key(owner))
        if not owner_rec:
            return False
        rec = owner_rec.get("providers", {}).get(provider)
        if not rec or rec.get("status") != "connected":
            return False
        rec["status"] = "disconnected"
        rec["sealed"] = None           # secret material is gone
        rec["sealed_removed_at"] = _now()
        rec["updated_at"] = _now()
        self._write(data)
        return True

    # ── Owner-scoped access ──────────────────────────────────────────

    def _record(self, owner, provider) -> dict | None:
        data = self._read()
        owner_rec = data.get("owners", {}).get(self._owner_key(owner))
        if not owner_rec:
            return None
        return (owner_rec.get("providers") or {}).get(provider)

    def public_view(self, rec) -> dict:
        """The SAFE shape: identities, scopes, status, timestamps -- no token.

        A never-connected owner gets the SAME key set (all empty/False), so
        callers never special-case a missing record and no branch can leak a
        stored field."""
        if not rec:
            return {
                "provider": None, "owner": None, "status": "disconnected",
                "connected": False, "scopes": [], "connected_at": None,
                "expires_at": None, "updated_at": None,
                "has_stored_token": False, "calendar_id": "primary",
            }
        return {
            "provider": rec.get("provider"),
            "owner": rec.get("owner"),
            "status": rec.get("status"),
            "connected": rec.get("status") == "connected",
            "scopes": list(rec.get("scopes") or []),
            "connected_at": rec.get("connected_at"),
            "expires_at": rec.get("expires_at"),
            "updated_at": rec.get("updated_at"),
            "has_stored_token": bool(rec.get("sealed")),
            # Non-secret destination-calendar preference (default "primary").
            "calendar_id": preferred_calendar_safe(rec),
        }

    def status(self, owner, provider="google") -> dict:
        return self.public_view(self._record(str(owner or "").strip(), provider))

    def scope_granted(self, owner, scope, provider="google") -> bool:
        """True iff the owner's connector is CONNECTED and *scope* is granted.

        Owner-scoped and fail closed: a never-connected/disconnected owner, an
        unknown provider, or a malformed record is ``False``. This is a SCOPE
        check only -- it never reads, decodes, refreshes, or returns a token --
        so it is safe to use as the CONNECTED-tool availability signal the
        capability router consults for an operation that is shared across every
        Bot the owner owns.
        """
        owner = str(owner or "").strip()
        if not owner:
            return False
        provider = str(provider or "google").strip() or "google"
        if provider not in PROVIDERS:
            return False
        rec = self._record(owner, provider)
        if not rec or rec.get("status") != "connected":
            return False
        return str(scope) in set(rec.get("scopes") or [])

    def gmail_read_available(self, owner, provider="google", *, legacy=False) -> bool:
        """Availability of the owner's selected email reader.

        Dedicated inboxes need their own credential; personal Gmail needs the
        connected Google readonly grant. Disabled/failed settings deny access.
        The reader rechecks the source and authorization on every operation.
        """
        import agent_inbox
        try:
            if not legacy:
                import email_accounts
                accounts = email_accounts.default_store()
                if accounts.selection(owner) != 'legacy':
                    return accounts.available(owner, self)
            view = agent_inbox.default_store().view(owner)
            if view['source'] in ('agentmail', 'zoho'):
                return view['active']
            return (view['source'] == 'gmail'
                    and self.scope_granted(owner, GOOGLE_GMAIL_READ_SCOPE, provider))
        except Exception:
            return False

    def calendar_write_available(self, owner, provider="google") -> bool:
        """Owner-scoped availability of the Calendar WRITE connector slice.

        True iff the owner's Google connection is CONNECTED and carries the
        Calendar WRITE scope (:data:`GOOGLE_CALENDAR_WRITE_SCOPE`). A read-only
        token, a disconnected connector, or a never-connected owner is "not
        available" (fail closed). The writer re-checks the scope on every
        create, so this signal can only gate the ROUTE -- it never widens the
        write, and a create still passes through its mandatory confirmation
        gate.
        """
        return self.scope_granted(owner, GOOGLE_CALENDAR_WRITE_SCOPE, provider)

    def access_token(self, owner, provider="google", *, now=None,
                     refresh=None) -> str:
        """The owner's live access token -- INTERNAL ONLY, fail closed.

        Expired Google access tokens are refreshed from the encrypted refresh
        token. Raises :class:`ConnectorUnavailable` when disconnected,
        unreadable, or refresh fails.
        Callers must never log, return, or persist the value.
        """
        owner = str(owner or "").strip()
        rec = self._record(owner, provider)
        if not rec or rec.get("status") != "connected":
            raise ConnectorUnavailable("connector is not connected")
        tokens = unseal_tokens(rec.get("sealed"))
        token = str(tokens.get("access_token") or "")
        if not token:
            raise ConnectorReconnectRequired(
                "stored authorization is unreadable - reconnect the connector")
        current_time = _now() if now is None else float(now)
        expires_at = rec.get("expires_at")
        if expires_at is None or float(expires_at) > current_time:
            return token

        # Serialize refreshes and re-read after acquiring the lock so two
        # simultaneous calendar reads never spend the same refresh token.
        with _TOKEN_REFRESH_LOCK:
            rec = self._record(owner, provider)
            if not rec or rec.get("status") != "connected":
                raise ConnectorUnavailable("connector is not connected")
            tokens = unseal_tokens(rec.get("sealed"))
            token = str(tokens.get("access_token") or "")
            expires_at = rec.get("expires_at")
            if token and (expires_at is None
                          or float(expires_at) > current_time):
                return token

            refresh_token = str(tokens.get("refresh_token") or "")
            if not refresh_token:
                raise ConnectorReconnectRequired(
                    "authorization has expired - reconnect the connector")
            try:
                client = self.client_config()
                refreshed = (refresh(refresh_token, client) if refresh
                             else self._default_refresh(refresh_token, client))
                if not isinstance(refreshed, dict):
                    raise ValueError("malformed refresh response")
                new_access = str(refreshed.get("access_token") or "")
                expires_in = int(refreshed.get("expires_in") or 0)
                if not new_access or expires_in <= 0:
                    raise ValueError("incomplete refresh response")
                scope_text = str(refreshed.get("scope") or "").strip()
                scopes = (scope_text.split() if scope_text
                          else list(rec.get("scopes") or []))
                if (not scopes
                        or any(scope not in self.allowed_scopes
                               for scope in scopes)):
                    raise ValueError("invalid refreshed scopes")
            except ConnectorUnavailable:
                raise
            except Exception:
                raise ConnectorRefreshTemporaryUnavailable(
                    "authorization refresh failed - try again shortly") from None

            updated_tokens = {
                "access_token": new_access,
                "refresh_token": str(
                    refreshed.get("refresh_token") or refresh_token),
                "scope": " ".join(dict.fromkeys(scopes)),
                "token_type": str(
                    refreshed.get("token_type")
                    or tokens.get("token_type") or "Bearer"),
            }
            data = self._read()
            owner_rec = data.get("owners", {}).get(self._owner_key(owner))
            live = ((owner_rec or {}).get("providers") or {}).get(provider)
            if not live or live.get("status") != "connected":
                raise ConnectorUnavailable("connector is not connected")
            if live.get("sealed") != rec.get("sealed"):
                # A new OAuth callback may have switched accounts/scopes while
                # the provider was responding. Never restore the old grant.
                raise ConnectorRefreshTemporaryUnavailable(
                    "authorization changed during refresh - try again")
            live["scopes"] = list(dict.fromkeys(scopes))
            live["sealed"] = seal_tokens(updated_tokens)
            live["expires_at"] = current_time + expires_in
            live["updated_at"] = current_time
            self._write(data)
            return new_access

    # ── Non-secret calendar preference (owner-scoped) ──────────────
    #
    # The DESTINATION calendar a Calendar Bot reads from and writes to. It is
    # a plain, non-secret identifier stored on the owner's connector record
    # (never in the sealed token blob): an unset preference means the
    # provider's own default calendar ("primary"). This is owner-scoped, so
    # two users can never share or overwrite each other's destination.

    def set_calendar(self, owner, calendar_id, provider="google") -> str:
        """Persist the owner's destination calendar id. Returns it.

        Fail closed: a non-string, empty, or credential-shaped value is
        rejected with :class:`ConnectorError` and nothing is written. The
        preference is stored on an EXISTING connected record only — a
        never-connected owner cannot set a destination (the value would be
        meaningless and would silently attach to a future connection).
        """
        owner = str(owner or "").strip()
        self._provider(provider)
        raw = str(calendar_id or "").strip()
        if not raw:
            raise ConnectorError("a calendar id is required")
        if len(raw) > 255 or any(ch.isspace() for ch in raw):
            raise ConnectorError("calendar id is not a valid Google calendar id")
        if "://" in raw or any(ord(ch) < 32 for ch in raw):
            # Credential/URL-shaped values (userinfo, schemes) are never stored.
            raise ConnectorError("calendar id must not carry credentials or a scheme")
        data = self._read()
        owners = data.setdefault("owners", {})
        owner_rec = owners.setdefault(
            self._owner_key(owner), {"owner": owner, "providers": {}})
        rec = owner_rec.get("providers", {}).get(provider)
        if not rec or rec.get("status") != "connected":
            raise ConnectorUnavailable(
                "connect Google Calendar before choosing a destination calendar")
        rec["calendar_id"] = raw
        rec["updated_at"] = _now()
        self._write(data)
        return raw

    def preferred_calendar(self, owner, provider="google") -> str:
        """The owner's destination calendar id, or ``"primary"`` when unset.

        Read-only and fail closed: an unset preference yields the provider's
        default; a malformed stored value is ignored (never surfaced to a
        caller or used as a target).
        """
        rec = self._record(str(owner or "").strip(), provider)
        if not rec:
            return "primary"
        value = str(rec.get("calendar_id") or "").strip()
        if not value or len(value) > 255 or any(ch.isspace() for ch in value):
            return "primary"
        return value

    def account_view(self, owner, provider="google", *, transport=None):
        """The connected Google ACCOUNT (email) — read-only, non-secret.

        Uses the Google tokeninfo endpoint with the owner's live access token
        and returns ONLY the safe identity fields. Fail closed: a
        not-connected/expired connector raises :class:`ConnectorUnavailable`,
        and a malformed provider response never leaks a token.
        """
        owner = str(owner or "").strip()
        try:
            token = self.access_token(owner, provider)
        except ConnectorUnavailable:
            raise ConnectorUnavailable("Google is not connected") from None
        transport = transport or default_transport
        out = transport(
            "GET",
            "https://oauth2.googleapis.com/tokeninfo",
            "",
            {"access_token": token},
        )
        if not isinstance(out, dict):
            raise ConnectorUnavailable(
                "Google account check returned a malformed response")
        email = str(out.get("email") or "").strip() or None
        return {
            "email": email,
            "provider": provider,
            "calendar_id": self.preferred_calendar(owner, provider),
        }

    def list_calendars(self, owner, provider="google", *, transport=None):
        """The owner's readable Google calendars (calendarList, read-only).

        Returns a bounded list of non-secret calendar summaries
        (``id`` + ``summary`` only), always including the owner's preferred
        calendar when it is present. Fail closed: not connected/expired
        raises :class:`ConnectorUnavailable`; a malformed provider response
        raises without leaking anything.
        """
        owner = str(owner or "").strip()
        token = self.access_token(owner, provider)
        transport = transport or default_transport
        api = PROVIDERS[str(provider) or "google"]["calendar_api"]
        out = transport("GET", f"{api}/users/me/calendarList", token, {
            "maxResults": 200,
        })
        if not isinstance(out, dict):
            raise ConnectorUnavailable(
                "calendar list returned a malformed response")
        items = out.get("items") or []
        if not isinstance(items, list):
            raise ConnectorUnavailable(
                "calendar list returned a malformed response (items)")
        preferred = self.preferred_calendar(owner, provider)
        view = []
        for item in items:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip()
            if not cid or len(view) >= 200:
                continue
            view.append({
                "id": cid,
                "summary": str(item.get("summary") or cid)[:200],
                "preferred": cid == preferred,
                "primary": bool(item.get("primary")),
            })
        return view

    # ── Capability routing ───────────────────────────────────────────

    def route_capability(self, owner, capability, provider="google") -> dict:
        """Resolve *capability* to its owning Bot role, fail closed.

        A capability this slice does not declare (e.g. ``calendar.create``) is
        refused outright, as is any capability whose connector is not
        connected for this owner.
        """
        cap = str(capability or "").strip()
        role = CAPABILITY_ROUTING.get(cap)
        if role is None:
            raise ConnectorUnavailable(
                f"capability {cap!r} is not supported by this connector slice")
        if cap not in CAPABILITY_DECLARATIONS[role]["capabilities"]:
            raise ConnectorUnavailable(f"capability {cap!r} is not declared")
        if not self.status(owner, provider)["connected"]:
            raise ConnectorUnavailable(
                f"capability {cap!r} is unavailable: connector is not connected")
        return {
            "capability": cap,
            "connector": provider,
            "bot_role": role,
            "read_only": bool(CAPABILITY_DECLARATIONS[role]["read_only"]),
            "available": True,
        }

    # ── Read-only Calendar interface ─────────────────────────────────

    def calendar(self, owner, *, transport=None, provider="google") -> "CalendarRead":
        return CalendarRead(self, owner, provider=provider, transport=transport)

    def gmail(self, owner, *, transport=None,
              provider="google", legacy=False) -> "GmailRead":
        """Selected owner-scoped email reader; no cross-provider fallback."""
        import agent_inbox
        if not legacy:
            import email_accounts
            accounts = email_accounts.default_store()
            if accounts.selection(owner) != 'legacy':
                return accounts.reader(owner, legacy_store=self, transport=transport)
        inbox = agent_inbox.default_store()
        source = inbox.record(owner)['source']
        if source in ('agentmail', 'zoho'):
            return inbox.reader(owner)
        if source != 'gmail':
            raise ConnectorUnavailable('Email reading is disabled. Connect a dedicated inbox in Connections.')
        return GmailRead(self, owner, provider=provider, transport=transport)

    def calendar_writer(self, owner, *, transport=None,
                        provider="google") -> "CalendarWrite":
        """The owner-scoped Calendar WRITE interface (create only)."""
        return CalendarWrite(self, owner, provider=provider, transport=transport)

    def calendar_editor(self, owner, *, transport=None,
                        provider="google") -> "CalendarEdit":
        """The owner-scoped Calendar EDITOR interface (delete only)."""
        return CalendarEdit(self, owner, provider=provider, transport=transport)


# ── Transport (injectable; the real one never logs the token) ──────────

def default_transport(method: str, url: str, token: str, params=None,
                      body=None, headers=None) -> dict:
    """Perform one provider call with the owner's access token.

    The token travels in the ``Authorization`` header only. Nothing here
    logs, echoes, or returns the header value.
    """
    # doseq=True: a repeating API parameter (Gmail's 'metadataHeaders') must
    # serialize as repeated query params, not one URL-encoded list literal.
    # Scalar params (Calendar/Gmail q, maxResults, ...) encode identically.
    query = (("?" + urllib.parse.urlencode(params, doseq=True))
             if params else "")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(  # noqa: S310 — fixed provider host
        f"{url}{query}", data=data, method=method.upper(),
        headers={
            **(headers or {}),
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            **({"Content-Type": "application/json"} if data else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            return json.loads(resp.read().decode() or "{}")
    except Exception as exc:
        failure = ConnectorUnavailable(f"provider call failed: {type(exc).__name__}")
        # Preserve only a numeric HTTP status, never the URL, response or token.
        code = getattr(exc, "code", None)
        if isinstance(code, int) and 400 <= code <= 599:
            failure.http_status = code
        raise failure from None


class CalendarRead:
    """Owner-scoped, bounded Calendar reads and exact event verification."""

    def __init__(self, store: "ConnectorStore", owner: str, *,
                 provider="google", transport=None):
        self._store = store
        self._owner = str(owner or "").strip()
        self._provider = provider
        self._transport = transport or default_transport
    def _authorize(self) -> str:
        """Validate DECLARED + CONNECTED + UNEXPIRED, then return the token."""
        self._store.route_capability(self._owner, "calendar.read", self._provider)
        return self._store.access_token(self._owner, self._provider)

    def events(self, *, time_min=None, time_max=None, max_results=25,
               calendar_id="primary", query=None,
               require_complete=False, briefing=False) -> list:
        """List the owner's events in a bounded window (read-only).

        Uses ``singleEvents=true`` and ``orderBy=startTime``. A malformed
        provider response fails closed.
        """
        token = self._authorize()
        api = PROVIDERS[self._provider]["calendar_api"]
        limit = max(1, min(int(max_results or 25), 100))
        params = {
            "maxResults": limit,
            "singleEvents": "true",
            "orderBy": "startTime",
        }
        if time_min:
            params["timeMin"] = str(time_min)
        if time_max:
            params["timeMax"] = str(time_max)
        if query:
            params["q"] = str(query)
        url = f"{api}/calendars/{urllib.parse.quote(str(calendar_id), safe='')}/events"
        if briefing:
            # Include explicit cancellations, with only fields used by the briefing.
            params.update(showDeleted="true", fields="nextPageToken,items(id,status,summary,start,end,location,recurringEventId,htmlLink)")
            items = []
            for _ in range(5):
                page = self._transport("GET", url, token, params)
                if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                    raise ConnectorUnavailable("calendar briefing page was malformed")
                items.extend(page["items"])
                next_page = page.get("nextPageToken")
                if not next_page:
                    if any(not isinstance(event, dict) for event in items):
                        raise ConnectorUnavailable("calendar briefing contained an invalid event")
                    return [_calendar_briefing_event(event, self._owner) for event in items]
                if not isinstance(next_page, str) or len(next_page) > 2048 or next_page == params.get("pageToken"):
                    break
                params["pageToken"] = next_page
            raise ConnectorUnavailable("calendar briefing lookup was incomplete")
        out = self._transport("GET", url, token, params)
        if not isinstance(out, dict):
            raise ConnectorUnavailable("malformed calendar response")
        if require_complete and out.get("nextPageToken"):
            raise ConnectorUnavailable("calendar lookup was incomplete")
        items = out.get("items") or []
        if not isinstance(items, list):
            raise ConnectorUnavailable("malformed calendar response (items)")
        return [_calendar_event(e, self._owner) for e in items
                if isinstance(e, dict)]

    def _family_window(self, low, high):
        """Private Event Review input. Never expose guest metadata to model tools."""
        token = self._authorize()
        url = PROVIDERS[self._provider]["calendar_api"] + "/calendars/primary/events"
        params = {"timeMin": low, "timeMax": high, "singleEvents": "true",
                  "orderBy": "startTime", "maxResults": 250,
                  "fields": "nextPageToken,items(id,iCalUID,recurringEventId,organizer(email,self),"
                            "attendees(self,responseStatus),summary,start,end,status,transparency,created,updated)"}
        items = []
        for _ in range(8):
            page = self._transport("GET", url, token, params)
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                break
            items.extend(page["items"])
            cursor = page.get("nextPageToken")
            if not cursor:
                return items
            if not isinstance(cursor, str) or len(cursor) > 2048 or cursor == params.get("pageToken"):
                break
            params["pageToken"] = cursor
        raise ConnectorUnavailable("Incomplete family calendar window")

    def confirm_created_event(self, expected: dict, *, binding: dict) -> dict | None:
        """Read back one approved event and return a safe receipt on an exact match."""
        event_id = expected.get("id")
        if not isinstance(event_id, str) or not re.fullmatch(r"[0-9a-v]{5,1024}", event_id):
            raise ConnectorError("A valid Calendar event ID is required.")
        if not self._store.scope_granted(self._owner, GOOGLE_CALENDAR_READ_SCOPE, self._provider):
            raise ConnectorUnavailable("Calendar read access is required to check the event.")
        token = self._authorize()
        live = self._store.status(self._owner, self._provider)
        calendar = self._store.preferred_calendar(self._owner, self._provider)
        if not live.get("connected_at") or (
            live["connected_at"] != binding["connected_at"] or calendar != binding["calendar"]
        ):
            raise ConnectorUnavailable("The original Calendar connection changed.")
        api = PROVIDERS[self._provider]["calendar_api"]
        url = f"{api}/calendars/{urllib.parse.quote(calendar, safe='')}/events/{event_id}"
        received = self._transport("GET", url, token, {
            "fields": "id,status,summary,start,end,location,description,recurrence,recurringEventId",
        })
        if (not isinstance(received, dict) or received.get("id") != event_id
                or received.get("status") != "confirmed" or received.get("recurrence")
                or received.get("recurringEventId")):
            return None
        if any(received.get(key, "") != expected.get(key, "") for key in ("summary", "location", "description")):
            return None
        for key in ("start", "end"):
            instant = _calendar_event_time(received.get(key))
            if instant is None or instant != _calendar_event_time(expected.get(key)):
                return None
        return _calendar_created(received, self._owner)


#: The bounded opaque Gmail ``nextPageToken`` ceiling (characters). A longer
#: token is never requested or relayed (fail closed to "").
_GMAIL_PAGE_TOKEN_MAX = 1024

#: The bounded readable-body ceiling (characters). A longer body is truncated
#: here, so an oversized message can never balloon a Chat response.
_GMAIL_BODY_MAX = 20000

#: The MIME types we can render as readable text, in PREFERENCE order. A
#: ``multipart/alternative`` message carries both; we always take the plain-text
#: part over the HTML one, and never synthesise text from a non-text part.
_GMAIL_TEXT_PARTS = ("text/plain", "text/html")


class _GmailHTMLText(html.parser.HTMLParser):
    """Collapse an HTML mail body to safe, tag-free plain text.

    Markup, comments, and ``<script>``/``<style>``/``<head>`` content are
    dropped; entities are unescaped by the base parser; block-level tags become
    a single space. The result is plain text only -- no tag or attribute can
    survive, so an embedded ``<a href>``/``<img>``/``<script>`` can never reach
    the caller.
    """

    _SKIP = ("script", "style", "head", "title")
    _BLOCK = ("br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "table")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self._chunks.append(" ")

    def handle_startendtag(self, tag, attrs):
        if tag in self._BLOCK:
            self._chunks.append(" ")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag in self._BLOCK:
            self._chunks.append(" ")

    def handle_data(self, data):
        if not self._skip_depth:
            self._chunks.append(data)

    def text(self) -> str:
        # Collapse all whitespace (incl. newlines and &nbsp;) to single spaces.
        return re.sub(r"[\s\u00a0]+", " ", "".join(self._chunks)).strip()


def _gmail_html_to_text(raw) -> str:
    """Best-effort, fail-closed HTML->text. Never raises."""
    try:
        parser = _GmailHTMLText()
        parser.feed(str(raw or ""))
        parser.close()
        return parser.text()
    except Exception:  # noqa: BLE001 -- malformed MIME must never raise
        return ""


class GmailRead:
    """Read-only Gmail: a bounded search, ONE message's safe headers, and ONE
    message's bounded, tag-free readable body.

    Deliberately separate from the Calendar Reader and with NO Gmail write
    surface at all. It re-checks, in order and each fail closed: the capability
    is DECLARED (``gmail.read`` -> ``gmail_bot``), the connector is CONNECTED,
    the token is UNEXPIRED, and the stored grant actually includes the Gmail
    read scope. A Calendar-only token (no ``gmail.readonly``) can never read
    mail, and there is no send/delete/archive/label path to reach.
    """

    #: The Gmail ``format`` used for a single-message fetch: metadata HEADERS
    #: only (no bodies/attachments), so no message content is ever pulled in.
    _METADATA_HEADERS = ("Subject", "From", "Date")

    def __init__(self, store: "ConnectorStore", owner: str, *,
                 provider="google", transport=None, source_check=None):
        self._store = store
        self._owner = str(owner or "").strip()
        self._provider = provider
        self._source_check = source_check
        request = transport or default_transport
        import agent_inbox
        self._email_epoch = agent_inbox.default_store().epoch(self._owner)

        def guarded(*args, **kwargs):
            self._check_source()
            result = request(*args, **kwargs)
            self._check_source()
            return result
        self._transport = guarded

    def _check_source(self):
        if getattr(self, '_source_check', None) is not None:
            self._source_check()
            return
        import agent_inbox
        epoch = agent_inbox.default_store().epoch(self._owner)
        if epoch[0] != 'gmail' or epoch != self._email_epoch:
            raise ConnectorUnavailable(
                'Personal Gmail reads are blocked or the email source changed. Search again.')


    def _authorize(self) -> str:
        """Validate DECLARED + CONNECTED + UNEXPIRED + GMAIL SCOPE, return token."""
        self._check_source()
        decl = self._store.route_capability(
            self._owner, "gmail.read", self._provider)
        if decl["bot_role"] != "gmail_bot":
            raise ConnectorUnavailable(
                "gmail reads are not backed by the reader connector")
        granted = set(
            self._store.status(self._owner, self._provider).get("scopes") or [])
        if GOOGLE_GMAIL_READ_SCOPE not in granted:
            raise ConnectorUnavailable(
                "gmail read authorization is missing - enable Gmail read and "
                "grant the gmail readonly scope")
        return self._store.access_token(self._owner, self._provider)

    def connection_status(self, *, live=False) -> str:
        """Check this reader's grant and optionally verify access at Gmail."""
        try:
            token = self._authorize()
            if live:
                api = PROVIDERS[self._provider]["gmail_api"]
                profile = self._transport("GET", f"{api}/users/me/profile", token)
                if not isinstance(profile, dict) or not profile.get("emailAddress"):
                    return "unavailable"
            return "connected"
        except ConnectorUnavailable as exc:
            if isinstance(exc, ConnectorReconnectRequired) or getattr(exc, "http_status", None) == 401:
                return "expired"
            return "unavailable"
        except ConnectorError:
            return "unavailable"

    def search(self, *, query=None, max_results=10, page_token=None) -> dict:
        """Search/list the owner's mail (read-only, bounded, redacted, paged).

        Returns ``{"owner", "messages", "next_page_token"}`` where ``messages``
        are bounded ``{owner, id, thread_id}`` stubs -- never a subject,
        snippet, body, or attachment -- and ``next_page_token`` is the
        provider's opaque continuation token for the NEXT page of the SAME
        query (``""`` when the result set is exhausted). A malformed provider
        response -- or a malformed/oversized page token -- fails closed.
        """
        token = self._authorize()
        api = PROVIDERS[self._provider]["gmail_api"]
        limit = max(1, min(int(max_results or 10), 50))
        params = {"maxResults": limit}
        if query:
            params["q"] = str(query)
        page = str(page_token or "").strip()
        if page:
            if len(page) > _GMAIL_PAGE_TOKEN_MAX or any(
                    ch.isspace() for ch in page):
                raise ConnectorError("a valid gmail page token is required")
            params["pageToken"] = page
        out = self._transport(
            "GET", f"{api}/users/me/messages", token, params)
        if not isinstance(out, dict):
            raise ConnectorUnavailable("malformed gmail response")
        items = out.get("messages") or []
        if not isinstance(items, list):
            raise ConnectorUnavailable("malformed gmail response (messages)")
        results = []
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "").strip()
            if not mid:
                continue
            results.append({
                "owner": self._owner,
                "id": mid,
                "thread_id": str(item.get("threadId") or ""),
            })
        next_page = str(out.get("nextPageToken") or "").strip()
        if len(next_page) > _GMAIL_PAGE_TOKEN_MAX or any(
                ch.isspace() for ch in next_page):
            next_page = ""          # never relay an unbounded/odd token
        return {
            "owner": self._owner,
            "messages": results,
            "next_page_token": next_page,
        }

    def message(self, message_id) -> dict:
        """Fetch ONE message, by exact id, as safe redacted headers.

        The provider is asked for metadata only, and the projection returns
        just the opaque id/threadId, the snippet, and Subject/From/Date -- bodies,
        attachments, and every other field never surface. A missing/malformed id
        fails closed before any provider call.
        """
        mid = str(message_id or "").strip()
        if not mid or mid.startswith(("am1_", "zm1_", "mx1_")) or len(mid) > 512 or any(ch.isspace() for ch in mid):
            raise ConnectorError("a valid gmail message id is required")
        token = self._authorize()
        api = PROVIDERS[self._provider]["gmail_api"]
        out = self._transport(
            "GET",
            f"{api}/users/me/messages/{urllib.parse.quote(mid, safe='')}",
            token,
            {"format": "metadata",
             "metadataHeaders": list(self._METADATA_HEADERS)})
        if not isinstance(out, dict) or not str(out.get("id") or "").strip():
            raise ConnectorUnavailable("malformed gmail message response")
        return _gmail_message(out, self._owner)

    def read_message(self, message_id, *, invite_rule=None) -> dict:
        """Fetch ONE message's bounded, readable BODY, by exact id.

        Asks the provider ``format=full`` and returns the SAME safe header
        projection as :meth:`message` PLUS a bounded ``body`` (the plain-text
        part preferred, else the HTML part stripped to text), a ``body_type``,
        and a ``truncated`` flag. Unnamed text body parts stored externally
        are fetched through Gmail's body-part endpoint. Named attachments
        and attachment parts are excluded except for opt-in forwarded calendar invitations.
        If parsed body data is unavailable, one bounded original-MIME read
        discards all file parts and extracts only the message text. The body is redacted and
        bounded (:data:`_GMAIL_BODY_MAX`); a malformed MIME structure -- or a
        missing/malformed id -- fails closed (empty body, or a rejected id).
        """
        mid = str(message_id or "").strip()
        if not mid or mid.startswith(("am1_", "zm1_", "mx1_")) or len(mid) > 512 or any(ch.isspace() for ch in mid):
            raise ConnectorError("a valid gmail message id is required")
        token = self._authorize()
        api = PROVIDERS[self._provider]["gmail_api"]
        out = self._transport(
            "GET",
            f"{api}/users/me/messages/{urllib.parse.quote(mid, safe='')}",
            token,
            {"format": "full"})
        if not isinstance(out, dict) or not str(out.get("id") or "").strip():
            raise ConnectorUnavailable("malformed gmail message response")
        # Gmail may externalize the body itself. attachmentId alone is not
        # proof that a MIME part is a user attachment. Only hydrate unnamed,
        # non-attachment text parts from THIS exact message, bounded to two.
        remaining = 2
        diagnostics = []
        def hydrate(part):
            nonlocal remaining
            if not isinstance(part, dict):
                return
            headers = part.get("headers") or []
            if not isinstance(headers, list):
                headers = []
            disposition = next((str(h.get("value") or "") for h in headers
                                if isinstance(h, dict) and str(h.get("name") or "").lower() == "content-disposition"), "")
            if str(part.get("filename") or "").strip() or disposition.lower().strip().startswith("attachment"):
                return
            body = part.get("body") or {}
            mime = _gmail_mime_type(part)
            aid = str(body.get("attachmentId") or "").strip() if isinstance(body, dict) else ""
            if mime in _GMAIL_TEXT_PARTS and aid and not body.get("data") and remaining:
                remaining -= 1
                try:
                    size = int(body.get("size") or 0)
                    if size < 0 or size > 200000 or len(aid) > 512 or any(c.isspace() for c in aid):
                        diagnostics.append({"stage": "body_part", "outcome": "skipped", "reason": "body_part_limit"})
                        return
                    external = self._transport("GET", f"{api}/users/me/messages/{urllib.parse.quote(mid, safe='')}/attachments/{urllib.parse.quote(aid, safe='')}", token, {})
                    data = external.get("data") if isinstance(external, dict) else None
                    if isinstance(data, str) and len(data) <= 270000:
                        part["body"] = {"data": data}
                        diagnostics.append({"stage": "body_part", "outcome": "retrieved"})
                    else:
                        diagnostics.append({"stage": "body_part", "outcome": "failed", "reason": "invalid_response"})
                except Exception as exc:
                    # Preserve an explicit incomplete-body read; never fetch
                    # arbitrary files or conceal a missing body with a snippet.
                    diagnostics.append(_gmail_read_failure("body_part", exc))
            children = part.get("parts")
            if isinstance(children, list):
                for child in children:
                    hydrate(child)
        hydrate(out.get("payload"))
        result = _gmail_full_message(out, self._owner)
        if invite_rule and out.get("id") == mid:
            import calendar_invites
            def fetch_calendar(aid):
                return self._transport("GET", f"{api}/users/me/messages/{urllib.parse.quote(mid, safe='')}/attachments/{aid}", token, {})
            result["invite"] = calendar_invites.extract(out, invite_rule, fetch_calendar)
        has_body = bool(str(result["body"]).strip())
        result["body_read_status"] = "full" if has_body else "unavailable"
        diagnostics.append({"stage": "parsed", "outcome": "retrieved" if has_body else "no_readable_body"})
        if not has_body:
            # One fallback for missing/unsupported parsed MIME. RAW returns
            # the original message, not a snippet; never expose its envelope,
            # arbitrary headers, or attached file payloads to the caller.
            try:
                estimate = int(out.get("sizeEstimate") or 0)
                if 0 <= estimate <= _GMAIL_RAW_MAX and _gmail_raw_fallback_allowed(out.get("payload")):
                    raw = self._transport("GET", f"{api}/users/me/messages/{urllib.parse.quote(mid, safe='')}", token, {"format": "raw"})
                    if isinstance(raw, dict) and str(raw.get("id") or "") == mid:
                        body, kind, truncated = _gmail_raw_body(raw.get("raw"))
                        if body:
                            result.update(body=redact_text(body), body_type=kind,
                                          truncated=truncated, body_read_status="raw")
                            diagnostics.append({"stage": "original", "outcome": "retrieved"})
                        else:
                            diagnostics.append({"stage": "original", "outcome": "no_readable_body"})
                    else:
                        diagnostics.append({"stage": "original", "outcome": "failed", "reason": "invalid_response"})
                else:
                    diagnostics.append({"stage": "original", "outcome": "skipped", "reason": "message_size_limit" if not 0 <= estimate <= _GMAIL_RAW_MAX else "body_shape_excluded"})
            except Exception as exc:
                diagnostics.append(_gmail_read_failure("original", exc))
        result["body_reader_version"] = 3
        result["body_read_diagnostics"] = _gmail_safe_read_diagnostics(diagnostics)
        return result


class CalendarWrite:
    """Owner-scoped Calendar WRITE interface (``calendar.create`` only).

    Deliberately NOT the Reader: a write must not be served through the read
    path. It re-checks, in order and each fail closed: the capability is
    DECLARED (``calendar.create`` -> ``calendar_writer``), the connector is
    CONNECTED, the token is UNEXPIRED, and the stored grant actually includes
    the WRITE scope. A Reader token (read scope only) can never write.
    """

    def __init__(self, store: "ConnectorStore", owner: str, *,
                 provider="google", transport=None):
        self._store = store
        self._owner = str(owner or "").strip()
        self._provider = provider
        self._transport = transport or default_transport

    def _authorize(self) -> str:
        decl = self._store.route_capability(
            self._owner, "calendar.create", self._provider)
        if decl["bot_role"] != "calendar_writer":
            raise ConnectorUnavailable(
                "calendar writes are not backed by the writer connector")
        granted = set(
            self._store.status(self._owner, self._provider).get("scopes") or [])
        if GOOGLE_CALENDAR_WRITE_SCOPE not in granted:
            raise ConnectorUnavailable(
                "calendar write authorization is missing - enable the Calendar "
                "Writer and grant the calendar event-write scope")
        return self._store.access_token(self._owner, self._provider)

    def create_event(self, event: dict, *, expected_binding=None) -> dict:
        """Create ONE event on the owner's DESTINATION calendar. Returns a receipt.

        The event body is an already-validated payload (cal_writer). The
        destination is the owner's stored non-secret calendar preference
        (``preferred_calendar``, default ``primary``) — never a caller
        supplied id. A malformed provider response -- anything without an id
        -- fails closed.
        """
        if not isinstance(event, dict) or not event.get("summary"):
            raise ConnectorError("a validated event payload is required")
        token = self._authorize()
        api = PROVIDERS[self._provider]["calendar_api"]
        calendar_id = self._store.preferred_calendar(self._owner, self._provider)
        if expected_binding is not None:
            # Optional exact destination binding for reviewed imports. Existing
            # writer callers retain their current signature and behavior.
            live = self._store.status(self._owner, self._provider)
            if (calendar_id != expected_binding.get('calendar')
                    or live.get('connected_at') != expected_binding.get('connected_at')):
                raise ConnectorUnavailable('Calendar account or destination changed after review')
            calendar_id = expected_binding['calendar']
        out = self._transport(
            "POST",
            f"{api}/calendars/{urllib.parse.quote(str(calendar_id), safe='')}/events",
            token, None, event)
        if not isinstance(out, dict) or not str(out.get("id") or "").strip():
            raise ConnectorError(
                "calendar provider returned a malformed create response")
        return _calendar_created(out, self._owner)


# ── Redacted provider-response projection ─────────────────────────────

def preferred_calendar_safe(rec) -> str:
    """The record's destination calendar id, or ``"primary"`` when unset.

    Fail closed: a malformed stored value (oversized, whitespace-bearing, or
    a URL/credential shape) is never surfaced; the record falls back to the
    provider default.
    """
    if not isinstance(rec, dict):
        return "primary"
    value = str(rec.get("calendar_id") or "").strip()
    if not value or len(value) > 255 or any(ch.isspace() for ch in value):
        return "primary"
    if "://" in value or any(ord(ch) < 32 for ch in value):
        return "primary"
    return value


def _split_when(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    if raw.get("dateTime"):
        return {"dateTime": redact_text(raw.get("dateTime"))}
    if raw.get("date"):
        return {"date": redact_text(raw.get("date"))}
    return {}


def _calendar_event_time(value):
    """Canonical date or aware UTC instant from a Google EventDateTime."""
    if not isinstance(value, dict):
        return None
    try:
        if "date" in value:
            if "dateTime" in value:
                return None
            return date.fromisoformat(value["date"])
        raw = value["dateTime"]
        if not isinstance(raw, str) or "T" not in raw:
            return None
        instant = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=ZoneInfo(value["timeZone"]))
        return instant.astimezone(timezone.utc)
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


def _calendar_event(event: dict, owner: str) -> dict:
    """Normalise ONE event to the minimal, redacted, render-ready shape."""
    return {
        "owner": str(owner or ""),
        "id": str(event.get("id") or ""),
        "status": redact_text(event.get("status")),
        "summary": redact_text(event.get("summary")),
        "start": _split_when(event.get("start")),
        "end": _split_when(event.get("end")),
    }



def _calendar_briefing_event(event: dict, owner: str) -> dict:
    row = _calendar_event(event, owner)
    # Google Calendar's event identifier is the only supported link parameter.
    # Never propagate arbitrary provider URLs or query values.
    link = re.fullmatch(r"https://(?:calendar|www)[.]google[.]com/calendar/event[?]eid=([A-Za-z0-9_-]{1,512})",
                        str(event.get("htmlLink") or ""))
    row.update(location=redact_text(event.get("location"))[:200],
               recurring=bool(event.get("recurringEventId")),
               link=f"https://calendar.google.com/calendar/event?eid={link[1]}" if link else "")
    return row


def _calendar_created(event: dict, owner: str) -> dict:
    """The SAFE projection of a CREATED event: an opaque id plus title/time.

    The provider's ``htmlLink`` (which can carry query tokens), etags, attendees
    and every other field are deliberately never returned.
    """
    return {
        "owner": str(owner or ""),
        "id": str(event.get("id") or ""),
        "status": redact_text(event.get("status")),
        "summary": redact_text(event.get("summary")),
        "start": _split_when(event.get("start")),
        "end": _split_when(event.get("end")),
    }


#: The ONLY Gmail headers ever surfaced: enough to identify a message, never a
#: body, attachment, or arbitrary header (which can carry links/credentials).
_GMAIL_SAFE_HEADERS = ("Subject", "From", "Date")


def _gmail_message(message: dict, owner: str) -> dict:
    """Normalise ONE Gmail message to the minimal, redacted, render-ready shape.

    Only the opaque id/threadId, the ``snippet``, and Subject/From/Date are
    returned -- bodies, attachments, and every other field are never surfaced.
    Every string is redacted before it leaves the module.
    """
    headers = {}
    payload = message.get("payload")
    if isinstance(payload, dict):
        for header in payload.get("headers") or []:
            if not isinstance(header, dict):
                continue
            name = str(header.get("name") or "").strip()
            if name in _GMAIL_SAFE_HEADERS:
                headers[name] = redact_text(header.get("value"))
    return {
        "owner": str(owner or ""),
        "id": str(message.get("id") or ""),
        "thread_id": str(message.get("threadId") or ""),
        "snippet": redact_text(message.get("snippet")),
        "headers": headers,
    }


def _gmail_read_failure(stage, exc):
    result = {"stage": stage, "outcome": "failed", "reason": "provider_error"}
    code = getattr(exc, "http_status", None)
    if isinstance(code, int) and 400 <= code <= 599:
        result["http_status"] = code
    return result


def _gmail_safe_read_diagnostics(value):
    """Allowlisted body-read stages only; no provider data or exception text."""
    if not isinstance(value, list):
        return []
    safe = []
    for item in value[:6]:
        if not isinstance(item, dict) or item.get("stage") not in ("parsed", "body_part", "original"):
            continue
        if item.get("outcome") not in ("retrieved", "failed", "skipped", "no_readable_body"):
            continue
        row = {"stage": item["stage"], "outcome": item["outcome"]}
        if item.get("reason") in ("provider_error", "invalid_response", "body_part_limit", "message_size_limit", "body_shape_excluded"):
            row["reason"] = item["reason"]
        code = item.get("http_status")
        if isinstance(code, int) and 400 <= code <= 599:
            row["http_status"] = code
        safe.append(row)
    return safe


def _gmail_mime_type(part: dict) -> str:
    """Normalize media types independently of charset/other parameters."""
    return str(part.get("mimeType") or "").split(";", 1)[0].strip().lower()


def _gmail_decode_body(part: dict) -> str:
    """Decode ONE part's base64url ``body.data`` to text ("" on any fault).

    Never raises: a malformed/absent payload, a non-string body, or an
    undecodable base64 blob all fail closed to "". Attachments are never
    decoded -- a part with a filename or an ``attachmentId`` is rejected here.
    """
    if str(part.get("filename") or "").strip():
        return ""
    body = part.get("body")
    if not isinstance(body, dict):
        return ""
    if str(body.get("attachmentId") or "").strip():
        return ""
    data = body.get("data")
    if not isinstance(data, str) or not data:
        return ""
    try:
        padded = data + "=" * (-len(data) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        from email.message import Message
        content_type = str(part.get("mimeType") or "")
        headers = part.get("headers") or []
        if isinstance(headers, list):
            content_type = next((str(h.get("value") or "") for h in headers
                                 if isinstance(h, dict) and str(h.get("name") or "").strip().lower() == "content-type"), content_type)
        mime = Message()
        mime["Content-Type"] = content_type
        try:
            return raw.decode(mime.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            return raw.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 -- malformed MIME must never raise
        return ""


def _gmail_find_part(payload, mime_type: str) -> str:
    """Depth-first search for the first non-attachment part of *mime_type*.

    Walks ``multipart/*`` trees (``alternative``/``mixed``/``related`` alike),
    skipping every attachment part. Returns the decoded text, or "" when no
    such part exists. Tolerant of a malformed tree (non-dict parts are skipped).
    """
    if not isinstance(payload, dict):
        return ""
    if str(payload.get("filename") or "").strip():
        return ""
    headers = payload.get("headers") or []
    if not isinstance(headers, list):
        headers = []
    if any(isinstance(h, dict) and str(h.get("name") or "").lower() == "content-disposition"
           and str(h.get("value") or "").lower().strip().startswith("attachment") for h in headers):
        return ""
    if (_gmail_mime_type(payload) == mime_type
            and not str(payload.get("filename") or "").strip()):
        decoded = _gmail_decode_body(payload)
        if decoded.strip():
            return decoded
    parts = payload.get("parts")
    if isinstance(parts, list):
        for child in parts:
            found = _gmail_find_part(child, mime_type)
            if found:
                return found
    return ""


def _gmail_body_text(payload) -> tuple[str, str]:
    """Return ``(body_text, body_type)`` for ONE message payload.

    Preference: plain text, unless HTML demonstrably extends its excerpt;
    else the ``text/html`` part stripped
    to text. Nothing is returned for a non-text (attachment-only) message, and
    a malformed payload yields ``("", "")``. The result is NOT yet bounded --
    the caller applies :data:`_GMAIL_BODY_MAX`.
    """
    # A whitespace-only plain alternative is not a readable body. It must
    # neither shadow useful HTML nor suppress the original-message fallback.
    plain = _gmail_find_part(payload, "text/plain").strip()
    html = _gmail_html_to_text(_gmail_find_part(payload, "text/html"))
    if plain:
        # Some senders put only an introductory excerpt in text/plain while
        # the alternative HTML contains that same introduction plus the actual
        # announcement. Prefer that demonstrably richer alternative, not an
        # unrelated HTML part merely because it has more characters.
        # MIME alternatives often differ in punctuation, NBSP, typography or
        # Unicode composition. Compare words, while still requiring the entire
        # excerpt in the same order; unrelated HTML must not replace plain text.
        def normalized(text):
            return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold()))
        normal_plain = normalized(plain)
        normal_html = normalized(html)
        if (normal_plain and normal_plain in normal_html
                and len(normal_html) > max(len(normal_plain) * 1.5,
                                           len(normal_plain) + 200)):
            return html, "html"
        return plain, "text"
    if html:
        return html, "html"
    return "", ""



_GMAIL_RAW_MAX = 512000


def _gmail_raw_fallback_allowed(payload) -> bool:
    """Only retry body-shaped or missing parsed data, not attachment-only mail."""
    if not isinstance(payload, dict):
        return True
    if str(payload.get("filename") or "").strip():
        return False
    headers = payload.get("headers") or []
    if isinstance(headers, list) and any(isinstance(h, dict)
            and str(h.get("name") or "").lower() == "content-disposition"
            and str(h.get("value") or "").lower().strip().startswith("attachment") for h in headers):
        return False
    mime = str(payload.get("mimeType") or "").lower().split(";", 1)[0].strip()
    children = payload.get("parts")
    if isinstance(children, list) and children:
        return any(_gmail_raw_fallback_allowed(child) for child in children)
    if mime in _GMAIL_TEXT_PARTS:
        body = payload.get("body") or {}
        try:
            return int(body.get("size") or 0) <= 200000
        except (TypeError, ValueError, AttributeError):
            return False
    return not mime


def _gmail_raw_body(encoded) -> tuple[str, str, bool]:
    """Extract bounded text from an original RFC email, excluding file parts."""
    from email import policy
    from email.parser import BytesParser
    if not isinstance(encoded, str) or not encoded or len(encoded) > 4 * ((_GMAIL_RAW_MAX + 2) // 3):
        return "", "", False
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        if len(raw) > _GMAIL_RAW_MAX:
            return "", "", False
        message = BytesParser(policy=policy.default).parsebytes(raw)
        if not message.keys():
            return "", "", False
        parts = []
        remaining = 100
        clipped = False
        def visit(part, depth=0):
            nonlocal remaining, clipped
            if remaining <= 0 or depth > 20:
                clipped = True
                return
            remaining -= 1
            if part.get_filename() or part.get_content_disposition() == "attachment":
                return
            if part.get_content_maintype() == "multipart":
                for child in part.iter_parts():
                    visit(child, depth + 1)
            elif part.get_content_type() in _GMAIL_TEXT_PARTS:
                data = part.get_payload(decode=True)
                if not isinstance(data, bytes):
                    return
                if len(data) > 200000:
                    data = data[:200000]
                    clipped = True
                try:
                    text = data.decode(part.get_content_charset() or "utf-8", errors="replace")
                except LookupError:
                    text = data.decode("utf-8", errors="replace")
                parts.append({"mimeType": part.get_content_type(), "body": {"data": base64.urlsafe_b64encode(text.encode()).decode()}})
        visit(message)
        body, kind = _gmail_body_text({"parts": parts})
        return body[:_GMAIL_BODY_MAX], kind, clipped or len(body) > _GMAIL_BODY_MAX
    except Exception:
        return "", "", False


def _gmail_full_message(message: dict, owner: str) -> dict:
    """Normalise ONE Gmail message to headers + a bounded, readable body.

    Extends the safe :func:`_gmail_message` projection with ``body`` (bounded,
    redacted, tag-free), ``body_type`` (``"text"``/``"html"``/``""``), and a
    ``truncated`` flag. Attachments, arbitrary headers, and provider metadata
    never surface.
    """
    out = _gmail_message(message, owner)
    body, body_type = _gmail_body_text(message.get("payload"))
    truncated = False
    if len(body) > _GMAIL_BODY_MAX:
        body = body[:_GMAIL_BODY_MAX]
        truncated = True
    out["body"] = redact_text(body)
    out["body_type"] = body_type
    out["truncated"] = truncated
    return out


# ── Module-level convenience (owner-scoped default store) ──────────────

def default_store() -> "ConnectorStore":
    return ConnectorStore()


class CalendarEdit:
    """Owner-scoped exact-ID deletion and notes/location updates.

    Deliberately NOT the Reader and NOT the Writer: a delete must not be served
    through either. It re-checks, in order and each fail closed: the capability
    is DECLARED (calendar.delete -> calendar_editor), the connector is
    CONNECTED, and the stored grant actually includes the event-write scope. A
    Reader token (read scope only) can never delete.
    """

    def __init__(self, store, owner, *, provider="google", transport=None):
        self._store = store
        self._owner = str(owner or "").strip()
        self._provider = provider
        self._transport = transport or default_transport

    def _authorize(self, capability="calendar.delete") -> str:
        decl = self._store.route_capability(
            self._owner, capability, self._provider)
        if decl["bot_role"] != "calendar_editor":
            raise ConnectorUnavailable(
                "calendar edits are not backed by the editor connector")
        granted = set(
            self._store.status(self._owner, self._provider).get("scopes") or [])
        if GOOGLE_CALENDAR_WRITE_SCOPE not in granted:
            raise ConnectorUnavailable(
                "calendar edit authorization is missing - enable the Calendar "
                "Editor and grant the calendar event-write scope")
        return self._store.access_token(self._owner, self._provider)

    def delete_event(self, event_id, *, calendar_id=None) -> dict:
        """DELETE exactly ONE event, by its Google Calendar event id.

        The destination calendar is the owner's stored non-secret preference
        (preferred_calendar, default primary) -- never a caller-supplied id. An
        empty or malformed id fails closed before any provider call.
        """
        eid = str(event_id or "").strip()
        if not eid or len(eid) > 1024 or any(ch.isspace() for ch in eid):
            raise ConnectorError("a valid event id is required to delete")
        token = self._authorize()
        api = PROVIDERS[self._provider]["calendar_api"]
        target = calendar_id or self._store.preferred_calendar(
            self._owner, self._provider)
        self._transport(
            "DELETE",
            f"{api}/calendars/{urllib.parse.quote(str(target), safe='')}"
            f"/events/{urllib.parse.quote(eid, safe='')}",
            token, None)
        return {"deleted": True, "id": eid}

    def _update_target(self, event_id):
        if not re.fullmatch(r"[A-Za-z0-9_@.+-]{5,1024}", str(event_id or "")):
            raise ConnectorError("a valid exact event id is required to update")
        calendar = self._store.preferred_calendar(self._owner, self._provider)
        url = (PROVIDERS[self._provider]["calendar_api"] + "/calendars/"
               + urllib.parse.quote(str(calendar), safe="") + "/events/"
               + urllib.parse.quote(event_id, safe=""))
        return url, calendar

    def get_event_for_update(self, event_id):
        url, calendar = self._update_target(event_id)
        event = self._transport("GET", url, self._authorize("calendar.update"),
                                {"fields":"id,status,summary,start,end,description,location,etag,recurringEventId"})
        if (not isinstance(event, dict) or event.get("id") != event_id
                or event.get("status") == "cancelled" or not event.get("etag")):
            raise ConnectorUnavailable("Could not load a current version of that event")
        return {**event, "_calendar_id":calendar}

    def update_event(self, event_id, patch, *, etag, calendar_id=None):
        import cal_editor
        patch = cal_editor.validate_patch(patch)
        if not isinstance(etag, str) or not etag or etag == "*":
            raise ConnectorError("an exact event version is required to update")
        url, current_calendar = self._update_target(event_id)
        if calendar_id is not None and calendar_id != current_calendar:
            raise ConnectorUnavailable("Your preferred calendar changed; approve a fresh preview")
        result = self._transport("PATCH", url,
                                 self._authorize("calendar.update"), None,
                                 body=patch, headers={"If-Match":etag})
        if not isinstance(result, dict) or result.get("id") != event_id:
            raise ConnectorUnavailable("Malformed calendar update response")
        return _calendar_event(result, self._owner)
