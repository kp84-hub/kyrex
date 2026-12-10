"""Verify LinkedIn review and publishing through the real Chat and API routes."""
import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import chat_api
import chat_service
import connections_api
import linkedin_post
import linkedin_post_api


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv('KYREX_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('WEB_SESSION_SECRET', 'fixture-for-local-test')
    monkeypatch.setenv('KYREX_LINKEDIN_CLIENT_ID', 'local-fixture')
    monkeypatch.setenv('KYREX_LINKEDIN_CLIENT_SECRET', 'local-fixture')
    monkeypatch.setenv('KYREX_LINKEDIN_REDIRECT_URI', 'https://kyrex.example.invalid' + linkedin_post.CALLBACK)
    calls = []
    release = {'status': 201, 'receipt': 'urn:li:share:123456'}

    def request(method, url, **kwargs):
        if url == linkedin_post.TOKEN:
            return 200, '', {'access_token': 'temporary-fixture', 'expires_in': 3600,
                             'scope': 'openid profile w_member_social'}
        if url == linkedin_post.USERINFO:
            return 200, '', {'sub': 'fixture-member', 'name': 'Test Member'}
        assert method == 'POST' and url == linkedin_post.POSTS
        calls.append(kwargs['body'])
        if release.get('timeout'):
            raise requests.Timeout()
        return release['status'], release['receipt'], {}

    def owner(req):
        if req.headers.get('x-owner') not in ('alice', 'bob'):
            raise HTTPException(401)
        return req.headers['x-owner']

    monkeypatch.setattr(linkedin_post, '_request', request)
    monkeypatch.setattr(connections_api, '_require_user', owner)
    monkeypatch.setattr(chat_api, '_require_user', owner)
    app = FastAPI()
    app.include_router(chat_api.router)
    app.include_router(linkedin_post_api.router)
    cid = chat_service.create_conversation('alice')['conversation_id']
    with TestClient(app, headers={'x-owner': 'alice'}) as client:
        yield client, cid, calls, release


def begin(client):
    url = client.post('/api/connections/linkedin/connect').json()['authorization_url']
    parsed = urlsplit(url)
    assert parsed.netloc == 'www.linkedin.com' and parsed.path == '/oauth/v2/authorization'
    args = parse_qs(parsed.query)
    assert set(args['scope'][0].split()) == linkedin_post.SCOPES
    return {'state': args['state'][0], 'code': 'fixture-code'}


def connect(client):
    params = begin(client)
    assert client.get(linkedin_post.CALLBACK, params=params).status_code == 200
    assert client.get(linkedin_post.CALLBACK, params=params).status_code == 409


def chat(client, cid, text, request_id):
    response = client.post('/api/chat', json={
        'conversation_id': cid, 'message': text, 'request_id': request_id,
    })
    assert response.status_code == 200
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
    assert frames[-1]['type'] == 'done', frames
    return frames[-1]


def test_oauth_review_and_owner_confirmed_publish_are_separate(rig):
    client, cid, calls, _ = rig
    params = begin(client)
    assert client.get(linkedin_post.CALLBACK, params=params, headers={'x-owner': 'bob'}).status_code == 409
    assert client.get(linkedin_post.CALLBACK, params=params).status_code == 200
    view = client.get('/api/connections/linkedin').json()
    assert view == {'configured': True, 'connected': True, 'account': 'Test Member'}

    text = 'Draft a connections-only LinkedIn post:\nBuilt a fixture.\n\nHere is the update.'
    review = chat(client, cid, text, 'one-review')['linkedin_post']
    assert chat(client, cid, text, 'one-review')['linkedin_post'] == review
    transcript = chat_service.get_conversation('alice', cid)['messages']
    assert sum(m.get('linkedin_post') == review for m in transcript) == 1
    assert not calls
    path = '/api/linkedin-posts/' + review['id']
    assert client.get(path, headers={'x-owner': 'bob'}).status_code == 409
    draft = client.get(path).json()
    assert draft['body'] == 'Built a fixture.\n\nHere is the update.'
    assert draft['audience'] == 'connections'
    approval = {'decision': 'publish', 'revision': draft['revision']}
    assert client.post(path + '/decision', json=approval, headers={'Origin': 'https://unrelated.invalid'}).status_code == 403
    assert client.post(path + '/decision', json=dict(approval, revision='f' * 32)).status_code == 409
    assert not calls
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: client.post(path + '/decision', json=approval), range(2)))
    assert all(r.status_code == 200 for r in replies)
    published = client.get(path).json()
    assert published['state'] == 'published' and published['url'].endswith('/urn:li:share:123456/')
    body, = calls
    assert body['author'] == 'urn:li:person:fixture-member'
    assert body['visibility']['com.linkedin.ugc.MemberNetworkVisibility'] == 'CONNECTIONS'
    assert body['specificContent']['com.linkedin.ugc.ShareContent']['shareCommentary']['text'] == draft['body']


@pytest.mark.parametrize('reason', ['account_changed', 'discarded', 'timeout', 'missing_receipt'])
def test_old_discarded_and_uncertain_posts_cannot_be_submitted_again(rig, reason):
    client, cid, calls, release = rig
    connect(client)
    identity = chat(client, cid, 'Draft a LinkedIn post: Test update', 'another-review')['linkedin_post']['id']
    path = f'/api/linkedin-posts/{identity}'
    draft = client.get(path).json()
    approval = {'revision': draft['revision'], 'decision': 'publish'}
    if reason == 'account_changed':
        connect(client)
        assert client.get(path).json()['state'] == 'expired'
        assert client.post(path + '/decision', json=approval).status_code == 409
        assert not calls
        return
    if reason == 'discarded':
        result = client.post(path + '/decision', json=dict(approval, decision='discard')).json()
        expected, count = 'discarded', 0
    else:
        release.update(timeout=reason == 'timeout', receipt='')
        result = client.post(path + '/decision', json=approval).json()
        expected, count = 'unknown', 1
    assert result['state'] == expected
    assert client.post(path + '/decision', json=approval).json()['state'] == expected
    assert len(calls) == count
