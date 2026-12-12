"""Owner-reviewed Gmail filters for forwarding future messages from one sender."""

from contextlib import contextmanager
import hashlib
import json
import re
import sqlite3
import urllib.error
import urllib.request

import connectors
from paths import data_dir
from task_store import CloudTaskStore, DuplicateTaskId

SETTINGS = "https://www.googleapis.com/auth/gmail.settings.basic"
METADATA = "https://www.googleapis.com/auth/gmail.metadata"
SCOPES = (SETTINGS, METADATA)
PREFIX = "gmail_forwarding"
TASK_ID = re.compile(r"gmail-forwarding-[a-f0-9]{32}")
# Accept one conventional address. Search operators and address lists are never
# accepted as sender input, even when Gmail would accept them in a filter.
ADDRESS = re.compile(r"[A-Za-z0-9_+%-]+(?:\.[A-Za-z0-9_+%-]+)*@"
                     r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,63}")
API = connectors.PROVIDERS["google"]["gmail_api"] + "/users/me"
PROFILE = "/profile"
DESTINATIONS = "/settings/forwardingAddresses"
FILTERS = "/settings/filters"


class ForwardingGrant(connectors.ConnectorStore):
    allowed_scopes = frozenset(SCOPES)


@contextmanager
def locked_grant():
    # OAuth replacement, disconnect, refresh and the final submission share
    # the lock across the web and worker processes.
    import fcntl

    store = ForwardingGrant(data_dir() / "gmail_forwarding_grant.json")
    with store.path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield store


def email_address(value):
    if not isinstance(value, str) or len(value) > 254 or not ADDRESS.fullmatch(value):
        raise ValueError("Enter one email address for the sender and one for the forwarding destination.")
    return value.lower()


def bot_allowed(owner, bot_id):
    import account_store
    import bots
    import policy

    if account_store.isolated(owner):
        account = account_store.get(owner)
        if not account_store.enabled() or not account or not account.get("active") or account.get("kind") == "managed":
            raise ValueError("Gmail forwarding requires an active personal account.")
    if not bot_id:
        return
    bot = bots.load_bots().get(bot_id) or {}
    if bot.get("owner") != owner or not bots.is_running(bot) or not isinstance(bot.get("policy"), dict):
        raise ValueError("Choose a running assistant you own to prepare this rule.")
    for operation, tier in (("mail:read", 0), ("gmail:read", 0), ("mail:forward", 1)):
        result = policy.evaluate(bot["policy"], operation, tier)
        if result["matched_rule"] and result["effective_tier"] != tier:
            raise ValueError("This assistant restricts Gmail forwarding. Choose an eligible assistant.")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class RejectedWrite(ValueError):
    """A definitive Google rejection permits a new review."""


def request(token, path, *, rule=None):
    if (rule is None and path not in {PROFILE, DESTINATIONS, FILTERS}) or (
            rule is not None and path != FILTERS):
        raise ValueError("Unsupported Gmail forwarding operation.")
    data = json.dumps(rule).encode() if rule is not None else None
    req = urllib.request.Request(API + path, data=data, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/json", "Content-Type": "application/json",
    })
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=12) as response:
            raw = response.read(2_097_153)
            if len(raw) > 2_097_152:
                raise ValueError()
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError()
            return result
    except urllib.error.HTTPError as exc:
        if rule is not None and exc.code in {400, 401, 403, 404, 429}:
            raise RejectedWrite("Gmail rejected the filter. Recheck the verified address and Google permission.") from None
    except (OSError, ValueError):
        pass
    raise ValueError("Gmail could not verify the response. Check Gmail before trying again.") from None


def begin(owner, redirect_uri):
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    with locked_grant() as grant:
        result = grant.begin_oauth(owner, scopes=SCOPES, pkce=True, redirect_uri=redirect_uri)
    parts = urlsplit(result["authorization_url"])
    query = dict(parse_qsl(parts.query))
    query.update(state="forward_" + result["state"], prompt="consent select_account")
    return {"authorization_url": urlunsplit(parts._replace(query=urlencode(query)))}


def complete(state, code, redirect_uri, exchange=None):
    if not re.fullmatch(r"forward_[a-f0-9]{64}", state):
        raise connectors.OAuthStateError("Invalid forwarding authorization state.")
    with locked_grant() as grant:
        saved = grant.complete_oauth(None, state.removeprefix("forward_"), code,
                                     redirect_uri=redirect_uri, exchange=exchange)
        owner = saved["owner"]
        try:
            bot_allowed(owner, "")
            authorized(grant, owner)
        except (ValueError, connectors.ConnectorError):
            grant.disconnect(owner)
            raise connectors.ConnectorUnavailable("The Gmail forwarding account could not be verified.") from None


def disconnect(owner):
    with locked_grant() as grant:
        grant.disconnect(owner)


def authorized(grant, owner, expected=None):
    status = grant.status(owner)
    revision = status["connected_at"]
    if not revision or not set(SCOPES).issubset(status["scopes"]) or (
            expected is not None and revision != expected["revision"]):
        raise ValueError("Connect Gmail forwarding in Connections, then ask Kyrex to prepare the rule again.")
    token = grant.access_token(owner)
    if not all(grant.scope_granted(owner, scope) for scope in SCOPES):
        raise ValueError("Reconnect Gmail forwarding to restore its Google permissions.")
    mailbox = email_address(request(token, PROFILE).get("emailAddress"))
    connection = {"mailbox": mailbox, "revision": revision}
    if expected is not None and connection != expected:
        raise ValueError("The Gmail account changed. Prepare a new forwarding review.")
    return connection, token


def destinations(token):
    values = request(token, DESTINATIONS).get("forwardingAddresses", [])
    return sorted({row["forwardingEmail"].lower() for row in values
                   if isinstance(row, dict) and row.get("verificationStatus") == "accepted"
                   and isinstance(row.get("forwardingEmail"), str)
                   and ADDRESS.fullmatch(row["forwardingEmail"])})


def status(owner):
    with locked_grant() as grant:
        if not grant.scope_granted(owner, SETTINGS):
            return {"connected": False, "mailbox": "", "destinations": []}
        connection, token = authorized(grant, owner)
        return {"connected": True, **connection, "destinations": destinations(token)}


def resolve_destination(owner, target, accepted):
    if target != "zoho":
        return email_address(target)
    import email_accounts

    accounts = email_accounts.default_store().view(owner)["accounts"]
    matches = {row.get("address", "").lower() for row in accounts
               if row.get("provider") == "zoho" and row.get("status") == "connected"}
    matches.intersection_update(accepted)
    if len(matches) != 1:
        raise ValueError("Specify the email address of your Zoho inbox in the request.")
    return matches.pop()


def filter_body(sender, destination):
    return {"criteria": {"from": sender}, "action": {"forward": destination}}


def matches_filter(candidate, rule):
    if not isinstance(candidate, dict) or not isinstance(candidate.get("id"), str) or not candidate["id"]:
        return False
    criteria, action = candidate.get("criteria"), candidate.get("action")
    return isinstance(criteria, dict) and {
        key: value for key, value in criteria.items() if value
    } == rule["criteria"] and isinstance(action, dict) and {
        key: value for key, value in action.items() if value
    } == rule["action"]


def find_filter(token, rule):
    page = request(token, FILTERS)
    filters = page.get("filter", [])
    if not isinstance(filters, list):
        raise ValueError("Gmail could not verify its existing filters.")
    return next((item["id"] for item in filters if matches_filter(item, rule)), None)


class ForwardingStore:
    def __init__(self, tasks=None):
        self.tasks = tasks if tasks is not None else CloudTaskStore()

    def prepare(self, owner, conversation, bot, sender, target, request_id):
        bot_allowed(owner, bot)
        sender = email_address(sender)
        task_id = "gmail-forwarding-" + hashlib.sha256(
            json.dumps([owner, conversation, request_id]).encode()
        ).hexdigest()[:32]
        existing = self.tasks.get(task_id)
        if existing is not None:
            _, saved = self.review(owner, task_id)
            if saved["sender"] != sender or saved["target"] != target:
                raise ValueError("This request already belongs to a different forwarding review.")
            return task_id
        with locked_grant() as grant:
            connection, token = authorized(grant, owner)
            accepted = destinations(token)
            destination = resolve_destination(owner, target, accepted)
            if destination not in accepted:
                raise ValueError(f"Verify {destination} as a forwarding address in Gmail settings first, then ask again.")
            if destination == connection["mailbox"]:
                raise ValueError("Choose a forwarding destination different from the Gmail mailbox.")
            payload = {"connection": connection, "sender": sender, "destination": destination,
                       "target": target, "conversation": conversation, "bot": bot}
            try:
                self.tasks.submit(session_key=bot or owner, task_text=connectors.seal_tokens(payload),
                                  chat_id=owner, bot_id=bot or None, conversation_id=conversation,
                                  executor_prefix=PREFIX, task_id=task_id, resolve_bot=bool(bot))
            except DuplicateTaskId:
                _, saved = self.review(owner, task_id)
                if saved != payload:
                    raise ValueError("This request already belongs to a different forwarding review.") from None
        return task_id

    def review(self, owner, task_id):
        task = self.tasks.get(task_id) if TASK_ID.fullmatch(task_id) else None
        if not task or task["chat_id"] != owner or task["executor_prefix"] != PREFIX:
            raise ValueError("Gmail forwarding review is unavailable.")
        payload = connectors.unseal_tokens(task["task_text"])
        if (not payload or payload["conversation"] != task["conversation_id"]
                or payload["bot"] != (task.get("bot_id") or "")):
            raise ValueError("Gmail forwarding review is unavailable.")
        return task, payload

    def view(self, owner, task_id):
        task, payload = self.review(owner, task_id)
        approval = self.tasks.get_pending_approval(task_id) if task["status"] == "awaiting_approval" else None
        result = task.get("result") or {}
        if isinstance(result, str):
            result = json.loads(result)
        state = result.get("forwarding_state") or task["status"]
        receipt = self.attempt(task_id)
        if receipt:
            if receipt["filter_id"]:
                state = "active"
                result = {**result, "filter_id": receipt["filter_id"],
                          "final_response": "Gmail confirmed the forwarding filter. It applies to new matching mail."}
            elif state in {"failed", "cancelled"}:
                state = "unknown"
        return {"mailbox": payload["connection"]["mailbox"], "sender": payload["sender"],
                "destination": payload["destination"], "state": state,
                "detail": result.get("final_response", ""), "filter_id": result.get("filter_id"),
                "approval_id": approval["approval_id"] if approval and approval["operator_reply"] is None else None}

    def decide(self, owner, task_id, approval_id, approve):
        task, payload = self.review(owner, task_id)
        bot_allowed(owner, payload["bot"])
        if task["status"] != "awaiting_approval":
            raise ValueError("This forwarding review is no longer pending.")
        if not self.tasks.record_operator_reply(task_id, "y" if approve else "n", approval_id=approval_id):
            raise ValueError("This forwarding review has already been answered or expired.")
        return self.view(owner, task_id)

    @contextmanager
    def claims(self):
        db = sqlite3.connect(self.tasks.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS gmail_forwarding_claims (
                        task_id TEXT PRIMARY KEY, rule_key TEXT NOT NULL, filter_id TEXT
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS gmail_forwarding_unresolved_rule
                        ON gmail_forwarding_claims(rule_key) WHERE filter_id IS NULL;
                """)
                yield db
        finally:
            db.close()

    def attempt(self, task_id):
        with self.claims() as db:
            return db.execute("SELECT filter_id FROM gmail_forwarding_claims WHERE task_id=?", (task_id,)).fetchone()

    def claim(self, task, payload):
        # This durable attempt marker survives a worker restart or transport
        # timeout. The same rule cannot be re-submitted while it is unresolved.
        key = hashlib.sha256(json.dumps([
            task["chat_id"], payload["connection"]["mailbox"], payload["sender"], payload["destination"],
        ]).encode()).hexdigest()
        with self.claims() as db:
            inserted = db.execute("""INSERT OR IGNORE INTO gmail_forwarding_claims(rule_key, task_id)
                SELECT ?, ? FROM tasks
                WHERE task_id=? AND chat_id=? AND executor_prefix=? AND status='running'
                  AND cancel_requested=0 AND run_id=? AND claimed_by=?""",
                (key, task["task_id"], task["task_id"], task["chat_id"], PREFIX,
                 task["run_id"], task["claimed_by"])).rowcount
        if not inserted:
            raise ValueError("This rule has an unresolved attempt or the task stopped. Check Gmail before trying again.")

    def rejected(self, task_id):
        with self.claims() as db:
            db.execute("DELETE FROM gmail_forwarding_claims WHERE task_id=? AND filter_id IS NULL", (task_id,))

    def confirm(self, task_id, filter_id):
        with self.claims() as db:
            db.execute("UPDATE gmail_forwarding_claims SET filter_id=? WHERE task_id=?", (filter_id, task_id))


def run(ctx, owner, text, task_id, send, *, on_result=None, on_approval=None, on_approval_resolved=None):
    import serve

    store = ForwardingStore()
    task, payload = store.review(owner, task_id)
    rule = filter_body(payload["sender"], payload["destination"])

    def check_task():
        live, _ = store.review(owner, task_id)
        if (live["task_text"] != text or live["status"] != "running" or live["cancel_requested"]
                or not task["run_id"] or live["run_id"] != task["run_id"]
                or live["claimed_by"] != task["claimed_by"]
                or (payload["bot"] and (ctx.bot_id != payload["bot"] or ctx.bot_owner != owner))):
            raise ValueError("The forwarding task stopped or its worker changed.")
        bot_allowed(owner, payload["bot"])

    def verify(grant):
        _, token = authorized(grant, owner, payload["connection"])
        if payload["destination"] not in destinations(token):
            raise ValueError("The forwarding address is no longer verified in Gmail.")
        return token

    def finish(state, detail, filter_id=None):
        result = {"status": "ok", "mode": PREFIX, "forwarding_state": state, "final_response": detail}
        if filter_id:
            result["filter_id"] = filter_id
        if on_result:
            on_result(result)

    try:
        check_task()
        with locked_grant() as grant:
            token = verify(grant)
            existing = find_filter(token, rule)
        if existing:
            finish("active", "Gmail already has this forwarding filter.", existing)
            return
        attempt = store.attempt(task_id)
        if attempt:
            if attempt["filter_id"]:
                finish("active", "Gmail confirmed this forwarding filter during the earlier attempt.", attempt["filter_id"])
            else:
                finish("unknown", "Gmail has not confirmed the earlier attempt. Check Filters and Blocked Addresses in Gmail.")
            return
        summary = (f"Forward new mail in {payload['connection']['mailbox']} from {payload['sender']} "
                   f"to {payload['destination']} and keep the original in Gmail?")
        if not serve._request_in_process_approval(
                ctx, owner, send, tier=1, summary=summary, detail="",
                on_approval=on_approval, on_approval_resolved=on_approval_resolved):
            finish("cancelled", "Forwarding review declined or expired.")
            return
        with locked_grant() as grant:
            check_task()
            token = verify(grant)
            existing = find_filter(token, rule)
            if existing:
                finish("active", "Gmail already has this forwarding filter.", existing)
                return
            store.claim(task, payload)
            try:
                created = request(token, FILTERS, rule=rule)
            except RejectedWrite:
                store.rejected(task_id)
                raise
            except ValueError:
                # A lost response can be reconciled with a read of the exact
                # Gmail filter. Never send the create request a second time.
                created = {}
            if not matches_filter(created, rule):
                checked = find_filter(token, rule)
                if not checked:
                    raise ValueError("Gmail did not confirm the exact filter.")
                created = {"id": checked}
            store.confirm(task_id, created["id"])
            finish("active", "Gmail confirmed the forwarding filter. It applies to new matching mail.", created["id"])
    except (ValueError, connectors.ConnectorError) as exc:
        if store.attempt(task_id):
            finish("unknown", "Gmail may have received the rule. Check Filters and Blocked Addresses before trying again.")
        else:
            finish("blocked", str(exc))
