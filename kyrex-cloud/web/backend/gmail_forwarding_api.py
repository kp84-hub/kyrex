"""Authenticated forwarding connection and task-bound review decisions."""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

import chat_service
from email_inbox_api import owner as inbox_owner
import gmail_forwarding as forwarding

router = APIRouter(prefix="/api/gmail-forwarding")


def owner(request, mutation=False):
    user = inbox_owner(request, mutation)
    try:
        forwarding.bot_allowed(user, "")
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from None
    return user


def respond(fn, *args):
    try:
        return JSONResponse(fn(*args), headers={"Cache-Control": "no-store"})
    except (ValueError, forwarding.connectors.ConnectorError) as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception:
        raise HTTPException(503, "Gmail forwarding is unavailable. Refresh its saved status.") from None


@router.get("")
def status(request: Request):
    return respond(forwarding.status, owner(request))


@router.post("/connect")
def connect(request: Request):
    from connections_api import _configured_redirect_uri
    return respond(forwarding.begin, owner(request, True), _configured_redirect_uri())


@router.post("/disconnect")
def disconnect(request: Request):
    def remove(user):
        forwarding.disconnect(user)
        return forwarding.status(user)
    return respond(remove, owner(request, True))


@router.get("/reviews/{task_id}")
def review(request: Request, task_id: str):
    return respond(forwarding.ForwardingStore(chat_service._task_store()).view, owner(request), task_id)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    approval_id: str = Field(min_length=1, max_length=128)
    approve: bool


@router.post("/reviews/{task_id}/decision")
def decide(request: Request, task_id: str, body: Decision):
    return respond(forwarding.ForwardingStore(chat_service._task_store()).decide,
                   owner(request, True), task_id, body.approval_id, body.approve)
