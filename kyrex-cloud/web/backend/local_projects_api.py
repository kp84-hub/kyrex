"""Authenticated Chat controls and outbound paired-project device endpoints."""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

import chat_service
from email_inbox_api import owner as inbox_owner
from local_project_protocol import MAX_RESULT_BODY, ProjectError
from local_projects import LocalProjects, account_allowed
from voice_api import read_bytes

router = APIRouter(prefix="/api/local-projects")


class Body(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Begin(Body):
    name: str = Field(min_length=1, max_length=48)


class Pair(Body):
    code: str = Field(min_length=1, max_length=64)


class Poll(Body):
    allow_edits: bool


class Result(Body):
    status: str = Field(pattern=r"^(read|applied|blocked|changed|unknown)$")
    text: str | None = None
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    detail: str | None = Field(default=None, max_length=240)


class Complete(Body):
    task_id: str = Field(pattern=r"^local-(read|apply)-[a-f0-9]{32}$")
    run_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    result: Result


class Review(Body):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


def store():
    return LocalProjects(chat_service._task_store())


def owner(request, mutation=False):
    user = inbox_owner(request, mutation)
    try:
        account_allowed(user)
    except ProjectError as exc:
        raise HTTPException(403, str(exc)) from None
    return user


def respond(fn, *args, invalid=409):
    try:
        return JSONResponse(fn(*args), headers={"Cache-Control": "no-store"})
    except ProjectError as exc:
        raise HTTPException(invalid, str(exc)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Local Projects is unavailable. Check the saved request before trying again.") from None


def device_token(request):
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer ") or len(header) != 50:
        raise HTTPException(401, "Pair the local runner in Connections → Local Projects.")
    return header[7:]


def authenticate(saved, token, allow_edits=None):
    try:
        return saved.device(token, allow_edits)
    except ProjectError:
        raise HTTPException(401, "This Local Projects pairing is unavailable.") from None


@router.get("")
def projects(request: Request):
    return respond(lambda user: {"projects": store().projects(user)}, owner(request))


@router.post("/pairing")
def begin(request: Request, body: Begin):
    return respond(store().begin, owner(request, True), body.name)


@router.post("/projects/{identity}/disconnect")
def disconnect(request: Request, identity: str):
    def remove(user):
        saved = store()
        saved.disconnect(user, identity)
        return {"projects": saved.projects(user)}
    return respond(remove, owner(request, True))


@router.post("/device/pair")
def pair(body: Pair):
    return respond(store().redeem, body.code, invalid=401)


@router.post("/device/poll")
def poll(request: Request, body: Poll):
    token = device_token(request)
    saved = store()
    project = authenticate(saved, token, body.allow_edits)
    return respond(lambda: {"job": saved.claim(project)})


@router.post("/device/result")
async def complete(request: Request):
    token = device_token(request)
    try:
        body = Complete.model_validate_json(await read_bytes(request, MAX_RESULT_BODY))
    except ValidationError:
        raise HTTPException(400, "The local file response was invalid.") from None

    def accept():
        saved = store()
        project = authenticate(saved, token)
        saved.result(project, body.task_id, body.run_id, body.result.model_dump(exclude_none=True))
        return {"received": True}

    return await run_in_threadpool(respond, accept)


@router.get("/reviews/{identity}")
def review(request: Request, identity: str):
    return respond(store().view, owner(request), identity)


@router.post("/reviews/{identity}/approve")
def approve(request: Request, identity: str, body: Review):
    return respond(store().approve, owner(request, True), identity, body.revision)
