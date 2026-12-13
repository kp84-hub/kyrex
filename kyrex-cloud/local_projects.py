"""Owner-bound project pairing, file snapshots and exact edit reviews."""

import difflib
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager

import connectors
from local_project_protocol import (
    EXECUTOR, HASH, IDENTITY, LABEL, ProjectError, digest, file_parts, file_text, revised_text,
)
from task_store import DuplicateTaskId

ONLINE_SECONDS = 15
READ_SECONDS = 20
EDIT_SECONDS = 45
REVIEW_SECONDS = 15 * 60


def secret_hash(value):
    return digest(value.encode("utf-8"))


def account_allowed(owner):
    import account_store

    if account_store.isolated(owner):
        account = account_store.get(owner)
        if not account_store.enabled() or not account or not account.get("active") or account.get("kind") == "managed":
            raise ProjectError("Local Projects requires an active personal Kyrex account.")


def bot_allowed(owner, bot_id, *, edit=False):
    import bots
    import policy
    import serve

    account_allowed(owner)
    if not bot_id:
        return
    bot = bots.get_bot(bot_id) or {}
    if bot.get("owner") != owner or not bots.is_running(bot) or not serve.coordinator_granted(bot):
        raise ProjectError("Open your Overwatcher chat to use a local project.")
    operations = [("fs:read", 0)]
    if edit:
        operations.append(("fs:write", 1))
    for operation, tier in operations:
        decision = policy.evaluate(bot["policy"], operation, tier)
        if decision["matched_rule"] and decision["effective_tier"] != tier:
            raise ProjectError("This Bot restricts access to local project files.")


def project_key(identity):
    return "local-project-" + identity


def read_id(owner, conversation, request):
    return "local-read-" + digest(json.dumps([owner, conversation, request]).encode())[:32]


def apply_id(identity):
    return "local-apply-" + identity.removeprefix("local-read-")


def view_project(row):
    return {"id": row["id"], "name": row["name"], "online": row["last_seen"] > time.time() - ONLINE_SECONDS,
            "allow_edits": bool(row["allow_edits"])}


class LocalProjects:
    def __init__(self, tasks):
        self.tasks = tasks
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS local_project_codes (
                    owner TEXT PRIMARY KEY, code TEXT UNIQUE, name TEXT, expires REAL
                );
                CREATE TABLE IF NOT EXISTS local_project_devices (
                    id TEXT PRIMARY KEY, owner TEXT, name TEXT COLLATE NOCASE,
                    token TEXT UNIQUE, last_seen REAL DEFAULT 0, allow_edits INTEGER DEFAULT 0,
                    expires REAL, UNIQUE(owner, name)
                );
                CREATE TABLE IF NOT EXISTS local_project_reviews (
                    read_task TEXT PRIMARY KEY, owner TEXT, expires REAL, revision TEXT, sealed TEXT
                );
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.tasks.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def begin(self, owner, name):
        account_allowed(owner)
        if not isinstance(name, str) or not LABEL.fullmatch(name.strip()):
            raise ProjectError("Enter a project name of up to 48 letters, numbers, spaces or underscores.")
        code = secrets.token_urlsafe(24)
        expires = time.time() + 600
        with self.db() as db:
            db.execute("DELETE FROM local_project_codes WHERE expires <= ?", (time.time(),))
            db.execute("INSERT OR REPLACE INTO local_project_codes VALUES (?, ?, ?, ?)",
                       (owner, secret_hash(code), name.strip(), expires))
        return {"code": code, "expires": expires}

    def redeem(self, code):
        if not isinstance(code, str) or not 28 <= len(code) <= 64:
            raise ProjectError("This Local Projects pairing code is invalid or expired.")
        token, identity = secrets.token_urlsafe(32), secrets.token_hex(16)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            code_row = db.execute("SELECT * FROM local_project_codes WHERE code = ? AND expires > ?",
                                  (secret_hash(code), time.time())).fetchone()
            if not code_row:
                raise ProjectError("This Local Projects pairing code is invalid or expired.")
            account_allowed(code_row["owner"])
            db.execute("DELETE FROM local_project_codes WHERE owner = ?", (code_row["owner"],))
            db.execute("""INSERT OR REPLACE INTO local_project_devices(id,owner,name,token,expires)
                          VALUES (?, ?, ?, ?, ?)""",
                       (identity, code_row["owner"], code_row["name"], secret_hash(token), time.time() + 90 * 86400))
        return {"id": identity, "token": token}

    def device(self, token, allow_edits=None):
        if not isinstance(token, str) or len(token) != 43:
            raise ProjectError("This Local Projects pairing is unavailable.")
        with self.db() as db:
            if allow_edits is not None:
                db.execute("""UPDATE local_project_devices SET last_seen = ?, allow_edits = ?
                              WHERE token = ? AND expires > ?""",
                           (time.time(), int(allow_edits), secret_hash(token), time.time()))
            row = db.execute("SELECT * FROM local_project_devices WHERE token = ? AND expires > ?",
                             (secret_hash(token), time.time())).fetchone()
        if not row:
            raise ProjectError("This Local Projects pairing is unavailable.")
        account_allowed(row["owner"])
        return row

    def projects(self, owner):
        with self.db() as db:
            return [view_project(row) for row in db.execute(
                "SELECT * FROM local_project_devices WHERE owner = ? AND expires > ? ORDER BY name",
                (owner, time.time()))]

    def project(self, owner, *, identity=None, name=None):
        with self.db() as db:
            row = db.execute("""SELECT * FROM local_project_devices WHERE owner = ? AND expires > ?
                                AND (id = ? OR name = ?)""",
                             (owner, time.time(), identity, name)).fetchone()
        if not row:
            raise ProjectError("Pair that folder in Connections → Local Projects first.")
        return row

    def disconnect(self, owner, identity):
        with self.db() as db:
            db.execute("DELETE FROM local_project_devices WHERE owner = ? AND id = ?", (owner, identity))

    def task(self, owner, identity):
        task = self.tasks.get(identity)
        if not task or task["chat_id"] != owner or task["executor_prefix"] != EXECUTOR:
            raise ProjectError("This local file request is unavailable.")
        payload = connectors.unseal_tokens(task["task_text"])
        if not payload or task["session_key"] != project_key(payload["project"]):
            raise ProjectError("The local file request could not be verified.")
        return task, payload

    def enqueue(self, owner, conversation, identity, payload):
        try:
            self.tasks.submit(session_key=project_key(payload["project"]), task_text=connectors.seal_tokens(payload),
                              chat_id=owner, conversation_id=conversation, executor_prefix=EXECUTOR,
                              task_id=identity, resolve_bot=False)
        except DuplicateTaskId:
            row, prior = self.task(owner, identity)
            if row["conversation_id"] != conversation or {
                    k: v for k, v in prior.items() if k != "expires"} != {
                    k: v for k, v in payload.items() if k != "expires"}:
                raise ProjectError("This request identity belongs to a different local file operation.") from None
        return identity

    def read(self, owner, conversation, bot, name, path, request, purpose):
        bot_allowed(owner, bot, edit=purpose == "edit")
        file_parts(path)
        project = self.project(owner, name=name)
        if not view_project(project)["online"]:
            raise ProjectError("The local project is offline. Start its runner on your PC.")
        if purpose == "edit" and not project["allow_edits"]:
            raise ProjectError("Start the local runner with edit access before preparing a change.")
        identity = read_id(owner, conversation, request)
        return self.enqueue(owner, conversation, identity, {
            "original_request": purpose, "operation": "read", "project": project["id"],
            "name": project["name"], "bot": bot, "path": path, "expires": time.time() + READ_SECONDS,
        })

    def claim(self, device):
        owner = device["owner"]
        key = project_key(device["id"])
        worker = "device:" + device["id"]
        self.tasks.register_worker(worker)
        for active in self.tasks.list_tasks(status="running", session_key=key, limit=1):
            if active["chat_id"] != owner or active["executor_prefix"] != EXECUTOR:
                continue
            _, pending = self.task(owner, active["task_id"])
            if pending["expires"] <= time.time():
                state = "unknown" if pending["operation"] == "apply" else "expired"
                self.tasks.complete(active["task_id"], {"local_state": state}, expected_run=active["run_id"])
        task = self.tasks.claim_next(worker, local_project=(owner, key))
        if not task:
            return None
        try:
            _, payload = self.task(owner, task["task_id"])
            current = self.project(owner, identity=device["id"])
            file_parts(payload["path"])
            edits = payload["operation"] == "apply"
            bot_allowed(owner, payload["bot"], edit=edits)
            if (payload["expires"] <= time.time() or self.tasks.is_cancel_requested(task["task_id"])
                    or (edits and not current["allow_edits"])):
                raise ProjectError("This local file request expired or the project access changed.")
        except ProjectError as exc:
            self.tasks.complete(task["task_id"], {"local_state": "blocked", "detail": str(exc)},
                                expected_run=task["run_id"])
            return None
        return {**payload, "task_id": task["task_id"], "run_id": task["run_id"]}

    def result(self, device, identity, run_id, result):
        task, payload = self.task(device["owner"], identity)
        if (not IDENTITY.fullmatch(run_id) or task["status"] != "running" or task["run_id"] != run_id
                or task["claimed_by"] != "device:" + device["id"] or payload["project"] != device["id"]):
            raise ProjectError("This local project attempt is no longer active.")
        status = result.get("status")
        if status == "read" and payload["operation"] == "read":
            text = result.get("text")
            sha = digest(file_text(text))
            if sha != result.get("sha256"):
                raise ProjectError("The local file response could not be verified.")
            saved = {"local_state": "read", "sealed": connectors.seal_tokens({"text": text, "sha256": sha})}
        elif status == "applied" and payload["operation"] == "apply" and result.get("sha256") == payload["updated_sha256"]:
            saved = {"local_state": "applied", "detail": "The PC confirmed the reviewed edit was applied."}
        else:
            texts = {
                "changed": "The file changed after review. Prepare a fresh edit.",
                "blocked": "The PC could not access the requested file with this project’s permissions.",
                "unknown": "The PC could not verify the saved file. Read the current file before trying another edit.",
            }
            state = status if status in texts else "unknown"
            saved = {"local_state": state, "detail": texts[state]}
        if not self.tasks.complete(identity, saved, expected_run=run_id):
            raise ProjectError("This local project attempt is no longer active.")

    def snapshot(self, task, payload):
        result = task.get("result") or {}
        if task["status"] == "done" and result.get("local_state") == "read" and time.time() < payload["expires"] + REVIEW_SECONDS:
            return connectors.unseal_tokens(result["sealed"])
        return None

    def saved_review(self, owner, identity):
        with self.db() as db:
            row = db.execute("SELECT * FROM local_project_reviews WHERE owner = ? AND read_task = ?",
                             (owner, identity)).fetchone()
        return row

    def prepare_review(self, owner, identity, before, after, summary):
        task, payload = self.task(owner, identity)
        if payload.get("original_request") != "edit":
            raise ProjectError("Ask for an edit before preparing a local file change.")
        snapshot = self.snapshot(task, payload)
        if not snapshot:
            raise ProjectError("Read the latest local file before preparing an edit.")
        updated = revised_text(snapshot["text"], before, after)
        changes = "\n".join(difflib.unified_diff(
            snapshot["text"].split("\n"), updated.split("\n"), payload["path"], payload["path"], lineterm=""
        ))
        if not changes or len(changes) > 16_000:
            raise ProjectError("Ask for a smaller edit so the whole diff can be reviewed.")
        revision = digest(json.dumps([identity, snapshot["sha256"], before, after]).encode())
        sealed = connectors.seal_tokens({
            "operation": "apply", "name": payload["name"], "project": payload["project"],
            "path": payload["path"], "bot": payload["bot"], "original_sha256": snapshot["sha256"],
            "updated_sha256": digest(file_text(updated)), "before": before, "after": after,
            "diff": changes, "summary": summary,
        })
        expires = min(time.time() + REVIEW_SECONDS, payload["expires"] + REVIEW_SECONDS)
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO local_project_reviews VALUES (?, ?, ?, ?, ?)",
                       (identity, owner, expires, revision, sealed))
        return self.view(owner, identity)

    def approve(self, owner, identity, revision):
        task, original = self.task(owner, identity)
        saved = self.saved_review(owner, identity)
        if not saved or saved["revision"] != revision or saved["expires"] <= time.time():
            raise ProjectError("This edit review changed or expired. Prepare a fresh review.")
        payload = connectors.unseal_tokens(saved["sealed"])
        bot_allowed(owner, payload["bot"], edit=True)
        project = self.project(owner, identity=original["project"])
        if not view_project(project)["online"] or not project["allow_edits"]:
            raise ProjectError("Start this project’s local runner with edit access before approving.")
        self.enqueue(owner, task["conversation_id"], apply_id(identity), {
            key: value for key, value in payload.items() if key not in ("diff", "summary")
        } | {"expires": time.time() + EDIT_SECONDS})
        return self.view(owner, identity)

    def view(self, owner, identity):
        task, payload = self.task(owner, identity)
        if payload["operation"] != "read":
            raise ProjectError("This local file request is unavailable.")
        self.project(owner, identity=payload["project"])
        view = {"id": identity, "project": payload["name"], "path": payload["path"], "state": task["status"]}
        review = self.saved_review(owner, identity)
        if review:
            applied = self.tasks.get(apply_id(identity))
            if applied:
                _, request = self.task(owner, applied["task_id"])
                result = applied.get("result") or {}
                if not result and request["expires"] <= time.time():
                    state = "unknown" if applied.get("claimed_by") else "expired"
                else:
                    state = result.get("local_state") or applied["status"]
                    if state in ("failed", "cancelled") and applied.get("claimed_by"):
                        state = "unknown"
                return {**view, "state": state, "detail": result.get("detail", "")}
            if review["expires"] <= time.time():
                return {**view, "state": "expired"}
            change = connectors.unseal_tokens(review["sealed"])
            return {**view, "state": "review", "revision": review["revision"],
                    "diff": change["diff"], "summary": change["summary"]}
        result = task.get("result") or {}
        snapshot = self.snapshot(task, payload)
        if snapshot and payload.get("original_request") == "read":
            return {**view, "state": "read", "text": snapshot["text"]}
        if result.get("local_state") == "read" and not snapshot:
            return {**view, "state": "expired"}
        return {**view, "state": result.get("local_state") or view["state"], "detail": result.get("detail", "")}
