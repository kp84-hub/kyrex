"""Outbound, folder-scoped Local Projects runner for Linux or Windows via WSL."""

import argparse
from contextlib import contextmanager
import getpass
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from local_project_protocol import (
    HASH, IDENTITY, MAX_FILE, MAX_RESULT_BODY, ProjectError,
    digest, file_parts, file_text, revised_text,
)

DEFAULT_SERVER = "https://chat.kyrex.dev"


class Workspace:
    def __init__(self, root, *, allow_edits=False):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir() or self.root == Path(self.root.anchor) or self.root == Path.home().resolve():
            raise ProjectError("Choose one project folder instead of the home directory or a drive root.")
        self.allow_edits = allow_edits
        self.directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def close(self):
        os.close(self.directory)

    @contextmanager
    def parent(self, path):
        *directories, name = file_parts(path)
        fd = os.dup(self.directory)
        try:
            for part in directories:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd, name
        finally:
            os.close(fd)

    @staticmethod
    def read_at(directory, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ProjectError("Choose a regular file with a single link.")
            data = source.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            raise ProjectError("This file exceeds the local project text limit of 192 KiB.")
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            raise ProjectError("Local projects support UTF-8 text files.") from None
        file_text(text)
        return text, info

    def execute(self, job):
        try:
            with self.parent(job.get("path")) as (directory, name):
                text, info = self.read_at(directory, name)
                current = digest(file_text(text))
                if job.get("operation") == "read":
                    return {"status": "read", "sha256": current, "text": text}
                if job.get("operation") != "apply" or not self.allow_edits:
                    raise ProjectError("This local runner is read-only.")
                if current != job.get("original_sha256"):
                    return {"status": "changed"}
                updated = file_text(revised_text(text, job.get("before"), job.get("after")))
                if not HASH.fullmatch(str(job.get("updated_sha256") or "")) or digest(updated) != job["updated_sha256"]:
                    raise ProjectError("The reviewed edit does not match the proposed file.")
                return self.replace_at(directory, name, info, current, updated)
        except ProjectError:
            raise
        except OSError:
            raise ProjectError("The file is unavailable, outside the project, or protected.") from None

    def replace_at(self, directory, name, info, expected, updated):
        temp = ".kyrex-edit-" + secrets.token_hex(12)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(updated)
                target.flush()
                os.fchmod(target.fileno(), stat.S_IMODE(info.st_mode) & 0o777)
                os.fsync(target.fileno())
            current, latest = self.read_at(directory, name)
            if (latest.st_ino, latest.st_dev, latest.st_mode, latest.st_mtime_ns, digest(file_text(current))) != (
                    info.st_ino, info.st_dev, info.st_mode, info.st_mtime_ns, expected):
                return {"status": "changed"}
            os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
            try:
                saved, _ = self.read_at(directory, name)
                receipt = digest(file_text(saved))
            except (OSError, ProjectError):
                return {"status": "unknown"}
            return {"status": "applied", "sha256": receipt} if receipt == digest(updated) else {"status": "unknown"}
        finally:
            try:
                os.unlink(temp, dir_fd=directory)
            except FileNotFoundError:
                pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def origin(value):
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and not (
                url.username or url.password or url.query or url.fragment or url.path not in ("", "/")):
            return value.rstrip("/")
    except ValueError:
        pass
    raise ProjectError("Use the HTTPS origin of your Kyrex Chat server.")


class Server:
    def __init__(self, server, token=""):
        self.base = origin(server)
        self.token = token
        self.opener = build_opener(NoRedirect)

    def post(self, path, data):
        req = Request(self.base + "/api/local-projects/device/" + path, json.dumps(data).encode("utf-8"),
                      headers={"Content-Type": "application/json",
                               **({"Authorization": "Bearer " + self.token} if self.token else {})})
        with self.opener.open(req, timeout=12) as response:
            body = response.read(MAX_RESULT_BODY + 1)
            if len(body) > MAX_RESULT_BODY:
                raise ProjectError("The Local Projects response was too large.")
            return json.loads(body)


def config_file(root, server):
    directory = Path.home() / ".config" / "kyrex" / "local-projects"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory / (digest((str(root) + "\n" + server).encode())[:32] + ".json")


def save_pairing(path, result):
    if (not isinstance(result.get("token"), str) or not isinstance(result.get("id"), str)
            or not IDENTITY.fullmatch(result["id"])):
        raise ProjectError("The pairing response was invalid.")
    temporary = path.with_suffix("." + secrets.token_hex(8))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"token": result["token"], "id": result["id"]}, handle)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def run_agent(server, workspace):
    print("Local project connected. Leave this running while using your project in Chat.", flush=True)
    while True:
        try:
            job = server.post("poll", {"allow_edits": workspace.allow_edits}).get("job")
            if not job:
                time.sleep(2)
                continue
            if not (IDENTITY.fullmatch(str(job.get("run_id") or "")) and job.get("task_id")
                    and type(job.get("expires")) in (int, float) and time.time() < job["expires"]):
                continue
            try:
                result = workspace.execute(job)
            except ProjectError as exc:
                result = {"status": "blocked", "detail": str(exc)}
            server.post("result", {"task_id": job["task_id"], "run_id": job["run_id"], "result": result})
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise ProjectError("This project pairing is unavailable. Pair it again in Kyrex Chat.") from None
            time.sleep(4)
        except (URLError, TimeoutError):
            # A lost result never causes the agent to repeat an edit.
            time.sleep(4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", help="An existing Windows/WSL project folder")
    parser.add_argument("--server", default=DEFAULT_SERVER)
    parser.add_argument("--pair", action="store_true", help="Redeem a code from Connections → Local Projects")
    parser.add_argument("--allow-edits", action="store_true", help="Permit edits reviewed and approved in Chat")
    args = parser.parse_args()
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        parser.error("Run this version in WSL on Windows.")
    workspace = None
    try:
        workspace = Workspace(args.folder, allow_edits=args.allow_edits)
        server = Server(args.server)
        config = config_file(workspace.root, server.base)
        if args.pair:
            code = getpass.getpass("Kyrex Local Projects pairing code: ").strip()
            save_pairing(config, server.post("pair", {"code": code}))
        if not config.is_file():
            raise ProjectError("Create a code in Connections → Local Projects and start again with --pair.")
        server.token = json.loads(config.read_text(encoding="utf-8"))["token"]
        run_agent(server, workspace)
    except KeyboardInterrupt:
        print("\nLocal project disconnected.")
    except (ProjectError, OSError, URLError, ValueError) as exc:
        print(str(exc) if isinstance(exc, ProjectError)
              else "The local project could not connect. Check the folder, pairing code and server.", file=sys.stderr)
        return 1
    finally:
        if workspace is not None:
            workspace.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
