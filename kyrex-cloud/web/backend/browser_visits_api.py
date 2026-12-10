"""Owner-only readback and private viewer control for Chat browser visits."""
import hashlib
import json
import re
import uuid

from fastapi import APIRouter, HTTPException, Request, Response

import browser_diagnostics_api as diagnostics
import browser_reconnect_contract as reconnect
import browser_visit
import browser_visit_chat

router = APIRouter(prefix='/api/browser-visits', tags=['browser-visits'])


def _owned(reference, request):
    owner, store = diagnostics._services(request)
    row = browser_visit_chat.row_for(store, owner, reference)
    if not row:
        raise HTTPException(404, 'Browser page not found.')
    bot = diagnostics._bot(owner, row['bot_id'])
    url = browser_visit.url_from_wire(row['task_text'])
    if not browser_visit_chat.allowed(bot, url):
        raise HTTPException(403, 'This website is outside your Browser Bot permissions.')
    return owner, row, url


@router.get('/{reference}')
def result(reference: str, request: Request, response: Response):
    owner, row, _ = _owned(reference, request)
    response.headers['Cache-Control'] = 'no-store'
    try:
        diagnostics._reconnect_channel(owner, row['bot_id'], expected_host_id=row['host_id'])
        viewer_available = True
    except HTTPException:
        viewer_available = False
    return {**browser_visit_chat.describe(row), 'bot_id': row['bot_id'],
            'host_id': row['host_id'], 'viewer_available': viewer_available}


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


async def _viewer(owner, row, action, url='', lease='', client_id=''):
    channel = diagnostics._reconnect_channel(owner, row['bot_id'], expected_host_id=row['host_id'])
    prefix = _digest('browser-visit', owner, row['dispatch_id'])[:16]
    if action == 'status':
        ident = uuid.uuid4().hex
    elif action == 'start':
        if row['status'] in {'pending', 'executing'}:
            raise HTTPException(409, 'Wait for the page inspection to finish before opening its private viewer.')
        ident = prefix + _digest(action, client_id)[:16]
    else:
        if not reconnect.REQUEST.fullmatch(lease) or not lease.startswith(prefix):
            raise HTTPException(409, 'Select this page’s private browser window.')
        ident = _digest(prefix, action, lease, client_id)[:32]
    spec = reconnect.command({'request_id': ident, 'owner': owner, 'bot_id': row['bot_id'],
                              'action': action, 'url': url, 'lease': lease})
    result = reconnect.public_result(await diagnostics._control_reconnect(channel, spec))
    if action == 'status' and not result['lease'].startswith(prefix):
        return {'state': 'idle'}
    return result


@router.get('/{reference}/viewer')
async def viewer_status(reference: str, request: Request, response: Response):
    owner, row, _ = _owned(reference, request)
    response.headers['Cache-Control'] = 'no-store'
    return await _viewer(owner, row, 'status')


@router.post('/{reference}/viewer')
async def viewer_control(reference: str, request: Request):
    owner, row, url = _owned(reference, request)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if (not isinstance(body, dict) or set(body) != {'action', 'lease', 'request_id'}
            or body['action'] not in ('start', 'end') or not isinstance(body['lease'], str)
            or body['action'] == 'start' and body['lease']
            or not isinstance(body['request_id'], str)
            or not re.fullmatch(r'[a-f0-9-]{32,36}', body['request_id'])):
        raise HTTPException(400, 'Choose this page’s private browser action.')
    return await _viewer(owner, row, body['action'],
                         url if body['action'] == 'start' else '', body['lease'], body['request_id'])
