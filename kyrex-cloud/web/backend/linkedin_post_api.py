"""Private LinkedIn connection settings and exact post decisions."""
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

import connectors
import linkedin_post
from email_inbox_api import owner


router = APIRouter()


def _call(method, *args):
    try:
        result = getattr(linkedin_post.PostStore(), method)(*args)
    except connectors.ConnectorError as exc:
        raise HTTPException(409, str(exc), headers={'Cache-Control': 'no-store'}) from None
    except Exception:
        raise HTTPException(503, 'LinkedIn is unavailable. Check the post status before taking another action.',
                            headers={'Cache-Control': 'no-store'}) from None
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


@router.get('/api/connections/linkedin')
def status(request: Request):
    return _call('status', owner(request))


@router.post('/api/connections/linkedin/connect')
def begin(request: Request):
    return _call('begin', owner(request, True))


@router.post('/api/connections/linkedin/disconnect')
def disconnect(request: Request):
    return _call('disconnect', owner(request, True))


@router.get(linkedin_post.CALLBACK)
async def callback(request: Request):
    state, code = request.query_params.get('state'), request.query_params.get('code')
    # Remove the single-use authorization parameters from application access logs.
    request.scope['query_string'] = b''
    user = owner(request)
    headers = {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
               'Content-Security-Policy': "default-src 'none'; base-uri 'none'; frame-ancestors 'none'"}
    try:
        await run_in_threadpool(_call, 'connect', user, state, code)
    except HTTPException:
        return HTMLResponse('<title>LinkedIn connection incomplete</title><p>Return to Connections to start LinkedIn authorization again.</p>'
                            '<a href="/">Return to Kyrex Chat</a>', status_code=409, headers=headers)
    return HTMLResponse('<title>LinkedIn connected</title><p>LinkedIn is connected. Return to Kyrex Chat to prepare a post.</p>'
                        '<a href="/">Return to Kyrex Chat</a>', headers=headers)


class Decision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str = Field(pattern=r'^[0-9a-f]{32}$')
    decision: Literal['publish', 'discard']


@router.get('/api/linkedin-posts/{post_id}')
def review(request: Request, post_id: str):
    return _call('view', owner(request), post_id)


@router.post('/api/linkedin-posts/{post_id}/decision')
def decide(request: Request, post_id: str, decision: Decision):
    return _call('decide', owner(request, True), post_id, decision.revision, decision.decision)
