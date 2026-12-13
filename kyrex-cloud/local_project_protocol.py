"""Shared file and payload limits for the Cloud and the local project agent."""

import hashlib
import re
from pathlib import PurePosixPath

EXECUTOR = "local_project"
MAX_FILE = 192 * 1024
MAX_CHANGE = 12_000
MAX_RESULT_BODY = MAX_FILE * 6 + 8192
HASH = re.compile(r"[a-f0-9]{64}")
IDENTITY = re.compile(r"[a-f0-9]{32}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,47}")
PATH_PART = re.compile(r"[A-Za-z0-9_+=@., ()-]{1,150}")
PRIVATE = {
    "node_modules", "venv", ".venv", "credentials", "secrets", "id_rsa", "id_ed25519",
    "private", "kubeconfig", "known_hosts", "authorized_keys",
}
PRIVATE_FILE = re.compile(r"(?:^|[._-])(?:secret|secrets|credential|credentials|password|passwords|token|tokens|private[_-]?key|api[_-]?key)(?:[._-]|$)", re.I)
PRIVATE_SUFFIX = {".pem", ".p12", ".pfx", ".key", ".keystore", ".kdbx", ".jks", ".crt", ".db", ".sqlite", ".sqlite3"}


class ProjectError(ValueError):
    """An actionable failure safe to display in Chat."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_parts(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 350:
        raise ProjectError("Use a file path relative to the shared project folder.")
    parts = value.split("/")
    if len(parts) > 16 or any(not PATH_PART.fullmatch(part) or part.startswith(".")
                             or part.casefold() in PRIVATE or part != part.strip()
                             for part in parts):
        raise ProjectError("Use a visible file inside the shared project folder.")
    if (any(PRIVATE_FILE.search(part) for part in parts)
            or PurePosixPath(parts[-1]).suffix.lower() in PRIVATE_SUFFIX):
        raise ProjectError("This path is excluded from local project access.")
    return parts


def file_text(value):
    if not isinstance(value, str) or "\0" in value:
        raise ProjectError("Local projects support UTF-8 text files.")
    try:
        data = value.encode("utf-8")
    except UnicodeError:
        raise ProjectError("Local projects support UTF-8 text files.") from None
    if len(data) > MAX_FILE:
        raise ProjectError("This file exceeds the local project text limit of 192 KiB.")
    return data


def revised_text(text, before, after):
    if (not isinstance(before, str) or not isinstance(after, str) or not before
            or before == after or len(before) > MAX_CHANGE or len(after) > MAX_CHANGE):
        raise ProjectError("Prepare one bounded replacement in the selected file.")
    first = text.find(before)
    if first < 0 or text.find(before, first + 1) >= 0:
        raise ProjectError("The text to replace must occur exactly once in the file.")
    updated = text[:first] + after + text[first + len(before):]
    file_text(updated)
    return updated
