import asyncio
import json
from types import SimpleNamespace

import pytest
import requests

import bots
import chat_service
import home_assistant as ha
import serve
import task_store


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    monkeypatch.delenv(ha.ENV_PREFIX + "DISCOVERY", raising=False)
    values = {
        'OWNER': 'alice', 'BOT': 'chief', 'SWITCH_NAME': 'Desk Lamp',
        'ENTITY': 'switch.desk_lamp', 'URL': 'http://100.64.0.99:8123',
        'PROXY': 'http://ha-bridge.railway.internal:1055', 'TOKEN': 'fixture-only-bearer-value',
    }
    for key, value in values.items():
        monkeypatch.setenv(ha.ENV_PREFIX + key, value)
    monkeypatch.setenv('KYREX_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(task_store, 'DATA_DIR', tmp_path)
    chief = {'owner': 'alice', 'id': 'chief', 'status': 'running',
             'rift': str(tmp_path), 'policy': serve.coordinator_preset_policy()}
    monkeypatch.setattr(bots, 'load_bots', lambda: {'chief': chief})
    store = task_store.CloudTaskStore()
    monkeypatch.setattr(chat_service, '_task_store', lambda: store)
    conv = chat_service.create_conversation('alice', 'Coordinator', chief['id'])
    yield SimpleNamespace(values=values, chief=chief, store=store, conv=conv['conversation_id'])
    store.close()


class Response:
    def __init__(self, state=None, status=200):
        self.status_code = status
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def iter_content(self, **_):
        yield json.dumps({'entity_id': 'switch.desk_lamp', 'state': self.state}).encode()


class SwitchTransport:
    def __init__(self, pilot, state='off', *, applies=True, timeout=False):
        self.values = pilot.values
        self.state = state
        self.calls = []
        self.applies = applies
        self.timeout = timeout

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def request(self, method, url, *, json, timeout, allow_redirects, stream, proxies, headers):
        assert not self.trust_env and not allow_redirects and stream
        assert timeout == (3, 3)
        assert proxies == {'http': self.values['PROXY']}
        assert headers['Authorization'] == 'Bearer ' + self.values['TOKEN']
        self.calls.append(method)
        if method == 'GET':
            assert url == self.values['URL'] + '/api/states/switch.desk_lamp'
            assert json is None
            return Response(self.state)
        assert method == 'POST' and json == {'entity_id': self.values['ENTITY']}
        assert url == self.values['URL'] + '/api/services/switch/turn_' + ('on' if self.state == 'off' else 'off')
        if self.applies:
            self.state = url.rsplit('_', 1)[1]
        if self.timeout:
            raise requests.Timeout('Provider response lost')
        return Response()


@pytest.mark.parametrize('text', [
    'Um, whatever happened to our home assistant integration?',
    'We have any home integrate home assistant integration in your code.',
    'Is Home Assistant connected?',
    'Why isn’t our Home Assistant integration working?',
    'What can Kyrex do with Home Assistant?',
    'Does Kyrex support Home Assistant?',
    'Is Kyrex ready for HomeClaw?',
    'What do we need for Home Assistant?',
    'Check HomeClaw prerequisites',
])
def test_setup_questions_answer_locally_without_dispatch(pilot, monkeypatch, text):
    monkeypatch.delenv(ha.ENV_PREFIX + 'BOT')
    monkeypatch.delenv(ha.ENV_PREFIX + 'TOKEN')
    monkeypatch.setattr(ha.requests, 'Session', lambda: pytest.fail('Unexpected network access'))

    async def ask():
        return [frame async for frame in chat_service.stream_chat(
            'alice', pilot.conv, text, request_id='setup', voice_reply=True)]

    result = asyncio.run(ask())[-1]
    assert result['status'] == 'complete'
    assert 'Kyrex bot ID and Home Assistant access token' in result['content']
    assert asyncio.run(ask())[-1] == result
    messages = chat_service.get_conversation('alice', pilot.conv)['messages']
    assert [m['content'] for m in messages] == [text, result['content']]
    assert not pilot.store.list_tasks()


def test_summary_discloses_only_authorized_switch_and_no_live_state(pilot, monkeypatch):
    import home_assistant_chat
    for text in ('Turn on the desk lamp', 'Is the desk lamp on?', 'Is Home Assistant connected and turn it on?',
                 'Text Bob: Do we have Home Assistant?', 'Add Home Assistant integration to your code'):
        assert not home_assistant_chat.setup_question(text)
    answer = ha.setup_summary('alice', pilot.chief)
    assert 'Desk Lamp' in answer and 'haven’t checked connectivity' in answer
    assert all(pilot.values[key] not in answer for key in ('TOKEN', 'ENTITY', 'PROXY', 'URL'))
    assert 'Desk Lamp' not in ha.setup_summary('bob', dict(pilot.chief, owner='bob'))
    assert 'Desk Lamp' not in ha.setup_summary('alice', dict(pilot.chief, id='other'))
    assert 'Desk Lamp' not in ha.setup_summary('alice', dict(pilot.chief, owner='bob'))
    pilot.chief['policy']['home:switch'] = 'deny'
    assert 'state checks only' in ha.setup_summary('alice', pilot.chief)
    pilot.chief['policy']['home:read'] = 'deny'
    assert 'Desk Lamp' not in ha.setup_summary('alice', pilot.chief)


def test_chat_controls_and_verifies_one_switch_with_normal_worker(pilot, monkeypatch):
    transport = SwitchTransport(pilot)
    monkeypatch.setattr(ha.requests, 'Session', lambda: transport)

    async def turn(text, identity):
        return [frame async for frame in chat_service.stream_chat(
            'alice', pilot.conv, text, request_id=identity)]

    worker = task_store.TaskWorker(pilot.store, worker_id='home-assistant-test', idle_sleep=0.01)
    worker.start()
    try:
        assert asyncio.run(turn('Is the desk lamp on?', 'r'))[-1]['content'] == 'Home Assistant reports Desk Lamp is off.'
        first = asyncio.run(turn('Hey Kyrex, turn on the desk lamp.', 'a'))
        repeated = asyncio.run(turn('Hey Kyrex, turn on the desk lamp.', 'a'))
        assert first[-1]['content'] == repeated[-1]['content'] == 'Home Assistant confirms Desk Lamp is now on.'
        assert asyncio.run(turn('Turn on the desk lamp.', 'b'))[-1]['content'] == 'Desk Lamp is already on.'
        assert asyncio.run(turn('Switch the desk lamp off.', 'c'))[-1]['content'] == 'Home Assistant confirms Desk Lamp is now off.'
    finally:
        worker.stop()
    assert transport.calls == ['GET', 'GET', 'POST', 'GET', 'GET', 'GET', 'POST', 'GET']
    assert len(pilot.store.list_tasks()) == 4
    transcript = chat_service.get_conversation('alice', pilot.conv)['messages']
    assert sum(m.get('content') == 'Home Assistant confirms Desk Lamp is now on.' for m in transcript) == 1
    assert pilot.values['TOKEN'] not in json.dumps(pilot.store.list_tasks()) + json.dumps(transcript)


@pytest.mark.parametrize('text', [
    'Do not turn on the desk lamp.', 'Turn on the desk lamp and email me.',
    'Turn off the garage heater.', 'Toggle the desk lamp.',
    'Test Home Assistant and turn the desk lamp on.', 'Do not test HomeClaw.',
    'How do I turn off the desk lamp?', 'Turn off the desk lamp at 8.',
])
def test_only_explicit_single_switch_commands_route(text):
    assert ha.requested(text, 'Desk Lamp') is None


@pytest.mark.parametrize('key,value', [
    ('URL', 'http://192.168.1.20:8123'), ('URL', 'http://100.64.0.99:8123/api/'),
    ('PROXY', 'http://public.example:1055'), ('ENTITY', 'script.everything'),
])
def test_only_private_pinned_switch_configuration_is_accepted(pilot, monkeypatch, key, value):
    monkeypatch.setenv(ha.ENV_PREFIX + key, value)
    with pytest.raises(ha.HomeAssistantError, match='private Home Assistant connection'):
        ha.submit('alice', pilot.chief, pilot.conv, 'Turn on the desk lamp', 'turn', pilot.store)
    assert not pilot.store.list_tasks()


def test_owner_bot_and_policy_checked_at_submission_and_at_execution(pilot, monkeypatch):
    args = (pilot.conv, 'Turn on the desk lamp', 'turn', pilot.store)
    with pytest.raises(ha.HomeAssistantError):
        ha.submit('bob', pilot.chief, *args)
    with pytest.raises(ha.HomeAssistantError):
        ha.submit('alice', {**pilot.chief, 'id': 'other'}, *args)
    task = ha.submit('alice', pilot.chief, *args)
    pilot.chief['policy']['home:switch'] = 'deny'
    with pytest.raises(ha.HomeAssistantError, match='policy blocks'):
        ha.submit('alice', pilot.chief, *args)
    monkeypatch.setattr(ha.requests, 'Session', lambda: pytest.fail('Unauthorized network request'))
    worker = task_store.TaskWorker(pilot.store, worker_id='test')
    assert worker.claim_and_execute_once()
    result = pilot.store.get(task)
    assert result['status'] == 'failed' and 'policy blocks' in result['result']['errors'][0]


def test_changed_switch_invalidates_queued_action(pilot, monkeypatch):
    task = ha.submit('alice', pilot.chief, pilot.conv, 'Turn on the desk lamp', 'turn', pilot.store)
    monkeypatch.setenv(ha.ENV_PREFIX + 'ENTITY', 'switch.different_outlet')
    monkeypatch.setattr(ha.requests, 'Session', lambda: pytest.fail('Stale task reached the network'))
    assert task_store.TaskWorker(pilot.store, worker_id='test').claim_and_execute_once()
    assert 'connection changed' in pilot.store.get(task)['result']['errors'][0]


def test_job_cannot_arrive_through_generic_executor_prefix():
    assert serve.resolve_executor('home_assistant: turn off') == (None, None, 'home_assistant')


def test_policy_revoked_during_state_read_prevents_the_post(pilot, monkeypatch):
    class RevokedTransport(SwitchTransport):
        def request(self, method, *args, **kwargs):
            response = super().request(method, *args, **kwargs)
            pilot.chief['policy']['home:switch'] = 'deny'
            return response

    transport = RevokedTransport(pilot)
    monkeypatch.setattr(ha.requests, 'Session', lambda: transport)
    task = ha.submit('alice', pilot.chief, pilot.conv, 'Turn on the desk lamp', 'turn', pilot.store)
    assert task_store.TaskWorker(pilot.store, worker_id='test').claim_and_execute_once()
    assert transport.calls == ['GET']
    assert 'policy blocks' in pilot.store.get(task)['result']['errors'][0]


@pytest.mark.parametrize('applies', [True, False])
def test_timed_out_action_is_never_retried_and_requires_a_state_read(pilot, monkeypatch, applies):
    transport = SwitchTransport(pilot, applies=applies, timeout=True)
    monkeypatch.setattr(ha.requests, 'Session', lambda: transport)
    task = ha.submit('alice', pilot.chief, pilot.conv, 'Turn on the desk lamp', 'turn', pilot.store)
    assert task_store.TaskWorker(pilot.store, worker_id='test').claim_and_execute_once()
    result = pilot.store.get(task)
    assert transport.calls.count('POST') == 1 and transport.calls[-1] == 'GET'
    if applies:
        assert result['status'] == 'done' and 'confirms' in result['result']['final_response']
    else:
        assert result['status'] == 'failed' and 'could not verify' in result['result']['errors'][0]


def test_read_only_commissioning(pilot, monkeypatch):
    monkeypatch.setenv(ha.ENV_PREFIX + 'MODE', 'read_only')
    transport = SwitchTransport(pilot)
    monkeypatch.setattr(ha.requests, 'Session', lambda: transport)
    assert 'Read-only mode' in ha.setup_summary('alice', pilot.chief)
    with pytest.raises(ha.HomeAssistantError, match='read-only'):
        ha.submit('alice', pilot.chief, pilot.conv, 'Turn on the desk lamp', 'write', pilot.store)

    async def ask():
        return [frame async for frame in chat_service.stream_chat(
            'alice', pilot.conv, 'Test Home Assistant', request_id='probe', voice_reply=True)]

    worker = task_store.TaskWorker(pilot.store, worker_id='probe', idle_sleep=0.01)
    worker.start()
    try:
        assert asyncio.run(ask())[-1]['content'] == 'Home Assistant reports Desk Lamp is off.'
    finally:
        worker.stop()
    assert transport.calls == ['GET']
    assert ha.requested('Hey Kyrex, test my HomeClaw connection.', 'Desk Lamp') == 'read'


def test_mode_change_invalidates_pending_write(pilot, monkeypatch):
    task = ha.submit('alice', pilot.chief, pilot.conv, 'Turn on the desk lamp', 'turn', pilot.store)
    monkeypatch.setenv(ha.ENV_PREFIX + 'MODE', 'read_only')
    monkeypatch.setattr(ha.requests, 'Session', lambda: pytest.fail('Stale task reached the network'))
    assert task_store.TaskWorker(pilot.store, worker_id='test').claim_and_execute_once()
    assert 'connection changed' in pilot.store.get(task)['result']['errors'][0]
    monkeypatch.setenv(ha.ENV_PREFIX + 'MODE', 'typo')
    with pytest.raises(ha.HomeAssistantError, match='mode'):
        ha.submit('alice', pilot.chief, pilot.conv, 'Turn on the desk lamp', 'bad', pilot.store)


@pytest.mark.parametrize('response, hint', [
    (Response(status=401), 'token'), (Response(status=404), 'entity ID'),
    (Response(status=502), 'proxy'), (Response('unavailable'), 'dashboard'),
    (requests.Timeout, 'timed out'), (requests.ConnectionError, 'Tailscale'),
])
def test_probe_diagnostics_are_redacted(pilot, monkeypatch, response, hint):
    class FailedProbe(SwitchTransport):
        def request(self, method, *args, **kwargs):
            assert method == 'GET'
            if isinstance(response, type):
                raise response(self.values['TOKEN'])
            return response

    monkeypatch.setattr(ha.requests, 'Session', lambda: FailedProbe(pilot))
    with pytest.raises(ha.HomeAssistantError, match=hint) as error:
        ha._execute(ha._connection('alice'), 'read', lambda: pytest.fail('Unexpected write'))
    assert all(pilot.values[key] not in str(error.value) for key in ('TOKEN', 'URL', 'PROXY', 'ENTITY'))


def inventory():
    return [
        ['switch.desk_lamp', 'Desk Lamp', 'off', None, 'Office', 'desk', False],
        ['switch.wall', 'Wall Outlet', 'off', 'outlet', 'Downstairs', 'wall', False],
        ['light.table', 'Table Lamp', 'on', None, 'Downstairs', 'table', False],
        ['light.landing', 'Landing', 'off', None, 'Downstairs', 'landing', False],
        ['light.bed', 'Table Lamp', 'off', None, 'Bedroom', 'bed', False],
        ['light.group', 'Group', 'on', None, 'Downstairs', 'group', True],
        ['switch.reboot', 'Reboot', 'on', 'switch', 'Downstairs', 'router', False],
        ['lock.front', 'Lock', 'on', None, 'Downstairs', 'front', False],
    ]


def test_discovery_scope_and_language(pilot, monkeypatch):
    from home_assistant_chat import requested
    assert not requested('alice', 'List home devices')
    monkeypatch.setenv(ha.ENV_PREFIX + 'DISCOVERY', '1')
    assert requested('alice', 'List home devices')
    assert requested('alice', '“List my home devices.”')
    assert requested('alice', '"List my home devices".')
    assert not requested('alice', '“Turn off the downstairs lights.”')
    assert not requested('alice', 'Explain “List my home devices.”')
    assert not requested('bob', 'List home devices')
    assert not requested('alice', 'Do not turn on the lights.')
    assert not requested('alice', 'Turn off the lights tomorrow')
    assert not requested('alice', 'Turn off everything')
    conn = ha._connection('alice')
    def targets(text):
        return [d.entity for d in ha.hd.select(inventory(), conn, ha.hd.command(text))]
    assert targets('Can you turn off all the downstairs lights?') == ['light.landing', 'light.table']
    assert targets('Turn off everything downstairs') == ['light.landing', 'light.table', 'switch.wall']
    assert targets('Turn on the desk lamp and the wall outlet') == ['switch.desk_lamp', 'switch.wall']
    assert targets('Which lights are still on?') == ['light.bed', 'light.landing', 'light.table']
    assert targets('Switch the bedroom table lamp off') == ['light.bed']
    with pytest.raises(ha.hd.DeviceError):
        targets('Turn off the table lamp')


def test_discovery_guard_and_partial_receipt(pilot, monkeypatch):
    monkeypatch.setenv(ha.ENV_PREFIX + 'DISCOVERY', '1')
    conn = ha._connection('alice')
    rows = inventory()
    request = ha.hd.command('Turn on everything downstairs')
    monkeypatch.setattr(ha, '_inventory', lambda *a: rows)
    monkeypatch.setattr(ha.time, 'sleep', lambda _: None)
    calls = []
    def send(session, connection, method, path, payload):
        calls.append((path, payload))
        rows[1][2] = 'on'
        raise requests.Timeout()
    monkeypatch.setattr(ha, '_call', send)
    digest = ha.hd.binding(ha.hd.select(rows, conn, request))
    rows[1][4] = 'Office'
    with pytest.raises(ha.HomeAssistantError, match='changed'):
        ha._execute_devices(conn, request, digest, lambda: True)
    rows[1][4] = 'Downstairs'
    rows[1][2] = 'unavailable'
    with pytest.raises(ha.hd.DeviceError, match='unavailable'):
        ha._execute_devices(conn, request, digest, lambda: True)
    rows[1][2] = 'off'
    assert ha._execute_devices(conn, request, digest, lambda: False) is None
    assert calls == []
    with pytest.raises(ha.HomeAssistantError, match='Confirmed on.*Wall Outlet.*Could not verify on.*Landing'):
        ha._execute_devices(conn, request, digest, lambda: True)
    assert calls == [('/api/services/homeassistant/turn_on', {'entity_id': ['light.landing', 'switch.wall']})]


def test_discovery_chat_worker(pilot, monkeypatch):
    monkeypatch.setenv(ha.ENV_PREFIX + 'DISCOVERY', '1')
    rows = inventory()
    changes = []
    class Body(Response):
        def iter_content(self, **kwargs):
            yield json.dumps(rows).encode()

    class InventoryTransport(SwitchTransport):
        def request(self, method, url, **kwargs):
            assert not self.trust_env and not kwargs['allow_redirects']
            assert kwargs['proxies'] == {'http': pilot.values['PROXY']}
            if url == pilot.values['URL'] + '/api/states':
                assert method == 'GET' and kwargs['json'] is None
                assert kwargs['headers']['Authorization'] == 'Bearer ' + pilot.values['TOKEN']
                class States(Response):
                    def iter_content(self, **kwargs):
                        yield json.dumps([
                            {'entity_id': row[0], 'state': row[2],
                             'attributes': {'friendly_name': row[1], 'device_class': row[3]}}
                            for row in rows if row[0] in ('switch.desk_lamp', 'switch.wall', 'switch.reboot', 'lock.front')
                        ]).encode()
                return States()
            assert method == 'POST'
            if url == pilot.values['URL'] + '/api/template':
                assert kwargs['json'] == {'template': ha.hd.INVENTORY}
                return Body()
            assert url == pilot.values['URL'] + '/api/services/homeassistant/turn_on'
            changes.append(kwargs['json']['entity_id'])
            for row in rows:
                if row[0] in changes[-1]:
                    row[2] = 'on'
            return Response()
    monkeypatch.setattr(ha.requests, 'Session', lambda: InventoryTransport(pilot))

    async def turn(text, identity):
        return [f async for f in chat_service.stream_chat('alice', pilot.conv, text, request_id=identity)]
    worker = task_store.TaskWorker(pilot.store, worker_id='home-inventory-test', idle_sleep=0.01)
    worker.start()
    try:
        reply = asyncio.run(turn('“List my home devices.”', 'list'))[-1]['content']
        assert 'Wall Outlet' in reply and 'Reboot' not in reply and 'Lock' not in reply
        reply = asyncio.run(turn('What lights are still on?', 'active'))[-1]['content']
        assert 'Table Lamp (Downstairs)' in reply and 'Landing' not in reply
        for _ in range(2):
            result = asyncio.run(turn('Turn on the desk lamp and wall outlet', 'group'))[-1]
            assert 'confirms on' in result['content']
        assert changes == [['switch.desk_lamp', 'switch.wall']]
    finally:
        worker.stop()


@pytest.mark.parametrize('code', [500, 502, 403, 405, 302, 200])
def test_inventory_states_fallback(pilot, monkeypatch, code):
    monkeypatch.setenv(ha.ENV_PREFIX + 'DISCOVERY', '1')
    calls = []

    class States(Response):
        def iter_content(self, **kwargs):
            yield json.dumps([
                {'entity_id': 'switch.wall', 'state': 'on',
                 'attributes': {'friendly_name': 'Wall Outlet', 'device_class': 'outlet'}},
                {'entity_id': 'lock.front'},
            ]).encode()

    class Transport(SwitchTransport):
        def request(self, method, url, **kwargs):
            assert not kwargs['allow_redirects']
            calls.append((method, url.removeprefix(pilot.values['URL'])))
            return Response(status=code) if method == 'POST' else States()

    conn = ha._connection('alice')
    rows = ha._inventory(Transport(pilot), conn)
    assert calls == [('POST', '/api/template'), ('GET', '/api/states')]
    assert [d.name for d in ha.hd.select(rows, conn, ha.hd.command('List my home devices'))] == ['Wall Outlet']
    with pytest.raises(ha.hd.DeviceError):
        ha.hd.select(rows, conn, ha.hd.command('Turn off everything downstairs'))


def test_inventory_dual_failure(pilot):
    class Failed(SwitchTransport):
        def request(self, method, url, **kwargs):
            return Response(status=500 if method == 'POST' else 403)

    with pytest.raises(ha.HomeAssistantError, match='template HTTP 500, states HTTP 403'):
        ha._inventory(Failed(pilot), ha._connection('alice'))


@pytest.mark.parametrize('text', ['List my home devices', '“List my home devices.”'])
def test_listing_only_uses_states(pilot, text):
    class Restricted(SwitchTransport):
        def request(self, method, url, **kwargs):
            self.calls.append((method, url))
            return Response(status=401)

    client = Restricted(pilot)
    with pytest.raises(ha.HomeAssistantError, match='states request failed .*401'):
        ha._targets(client, ha._connection('alice'), ha.hd.command(text))
    assert client.calls == [('GET', pilot.values['URL'] + '/api/states')]


@pytest.mark.parametrize('areas', [False, True])
def test_inventory_cold_route(pilot, areas):
    class Slow(SwitchTransport):
        def request(self, method, url, **kwargs):
            self.calls.append((method, url))
            assert kwargs['timeout'] == (3, 12)
            raise requests.Timeout('private transport details')

    client = Slow(pilot)
    with pytest.raises(ha.HomeAssistantError, match='inventory timed out') as exc:
        ha._inventory(client, ha._connection('alice'), include_areas=areas)
    assert 'private transport details' not in str(exc.value)
    assert len(client.calls) == 1


def test_inventory_invalid_response(pilot):
    class Invalid(SwitchTransport):
        def request(self, method, url, **kwargs):
            return Response()

    with pytest.raises(ha.HomeAssistantError, match='invalid inventory response'):
        ha._inventory(Invalid(pilot), ha._connection('alice'), include_areas=False)


def specialist_inventory():
    return [
        ['media_player.lounge', 'Living Room TV', 'playing', 'tv', 'Living Room', 'tv1', False,
         {'supported_features': 65535, 'volume_level': .2, 'is_volume_muted': False}],
        ['media_player.stereo', 'Stereo', 'on', 'speaker', 'Living Room', 'speaker', False, {}],
        ['light.fire', 'Fireplace bulb 1', 'on', None, 'Living Room', 'bulb', False,
         {'supported_color_modes': ['rgb', 'color_temp'], 'brightness': 255,
          'min_color_temp_kelvin': 2000, 'max_color_temp_kelvin': 6000}],
        ['switch.wall', 'Wall Outlet', 'on', 'outlet', 'Living Room', 'outlet', False, {}],
    ]


@pytest.mark.parametrize('phrase, service, data', [
    ('Turn off Android TV', 'homeassistant/turn_off', {}),
    ('Mute the TV', 'media_player/volume_mute', {'is_volume_muted': True}),
    ('Unmute my TV', 'media_player/volume_mute', {'is_volume_muted': False}),
    ('Turn the TV volume up', 'media_player/volume_up', {}),
    ('Turn down the volume on the TV', 'media_player/volume_down', {}),
    ('Set the living room TV volume to 30%', 'media_player/volume_set', {'volume_level': .3}),
    ('Pause the TV', 'media_player/media_pause', {}),
    ('Resume the TV', 'media_player/media_play', {}),
    ('Stop the TV', 'media_player/media_stop', {}),
    ('Launch Netflix on the TV', 'media_player/play_media',
     {'media_content_type': 'app', 'media_content_id': 'com.netflix.ninja'}),
    ('Dim the living room lights to 30%', 'light/turn_on', {'brightness_pct': 30}),
    ('Make the fireplace bulb 1 blue', 'light/turn_on', {'rgb_color': [0, 0, 255]}),
    ('Set the lights to warm white', 'light/turn_on', {'color_temp_kelvin': 2700}),
    ('Set the lights to 4100 K', 'light/turn_on', {'color_temp_kelvin': 4100}),
])
def test_specialist_actions(phrase, service, data):
    request = ha.hd.command(phrase)
    chosen = ha.hd.select(specialist_inventory(), SimpleNamespace(entity='switch.other'), request)
    assert len(chosen) == 1
    assert ha.specialist.plan(request, chosen) == (service, data)


def test_specialist_scope():
    rows = specialist_inventory()
    conn = SimpleNamespace(entity='switch.other')

    def select(phrase):
        return ha.hd.select(rows, conn, ha.hd.command(phrase))

    assert len(select('Turn everything off in the living room')) == 3
    assert len(select('Turn off the lights and outlets in the living room')) == 2
    answer = ha.hd.report(select('What’s still on in the house?'), 'active')
    assert 'volume 20%' in answer and 'Stereo' not in answer and '100% brightness' in answer
    assert ha.hd.command('“Turn off Android TV”') is None
    assert ha.hd.command('Turn off the TV tomorrow') is None
    assert ha.hd.command('Set TV volume to -20%') is None
    for phrase in ['Set TV volume to 101%', 'Open https://example.org on TV',
                   'Set lights to 9999K', 'Dim the lights to 0%']:
        with pytest.raises(ha.hd.DeviceError):
            ha.specialist.plan(ha.hd.command(phrase), select(phrase))
    rows[2][7]['supported_color_modes'] = ['brightness']
    with pytest.raises(ha.hd.DeviceError):
        ha.specialist.plan(ha.hd.command('Make lights red'), select('Make lights red'))
    rows[2][2] = 'unavailable'
    assert 'cause is unknown' in ha.hd.report(select('Why are my lights unavailable?'), 'diagnose')
    with pytest.raises(ha.hd.DeviceError, match='Fireplace bulb 1'):
        ha.hd.validate_write(select('Turn everything off in the living room'))
    rows.append(['media_player.bed', 'Bedroom TV', 'on', 'tv', 'Bedroom', 'tv2', False, {}])
    with pytest.raises(ha.hd.DeviceError):
        select('Turn off Android TV')
    assert select('Turn off the living room TV')[0].device == 'tv1'


def test_specialist_chat_worker(pilot, monkeypatch):
    monkeypatch.setenv(ha.ENV_PREFIX + 'DISCOVERY', '1')
    rows = specialist_inventory()
    calls = []
    monkeypatch.setattr(ha, '_inventory', lambda *args: rows)

    def service(session, connection, method, path, payload):
        calls.append((path, payload))
        assert method == 'POST'
        if path.endswith('volume_set'):
            rows[0][7]['volume_level'] = payload['volume_level']
        elif path.endswith('turn_off'):
            rows[0][2] = 'off'
        return Response()

    monkeypatch.setattr(ha, '_call', service)

    async def turn(phrase, key):
        frames = [f async for f in chat_service.stream_chat(
            'alice', pilot.conv, phrase, request_id=key, voice_reply=True)]
        return frames[-1]['content']

    worker = task_store.TaskWorker(pilot.store, worker_id='home-specialist', idle_sleep=0.01)
    worker.start()
    try:
        assert '20%' in asyncio.run(turn('What’s still on in the house?', 'live'))
        for _ in range(2):
            assert 'confirms volume 25%' in asyncio.run(turn('Set TV volume to 25%', 'volume'))
        assert calls == [('/api/services/media_player/volume_set',
                          {'entity_id': ['media_player.lounge'], 'volume_level': .25})]
        assert 'confirms off' in asyncio.run(turn('Turn off Android TV', 'power'))
        assert 'is off' in asyncio.run(turn('Mute the TV', 'blocked'))
        rows[0][2] = 'on'
        assert 'is off' in asyncio.run(turn('Mute the TV', 'blocked'))
        assert len(calls) == 2
    finally:
        worker.stop()


def test_specialist_no_replay_or_false_confirmation(pilot, monkeypatch):
    monkeypatch.setenv(ha.ENV_PREFIX + 'DISCOVERY', '1')
    rows = specialist_inventory()
    monkeypatch.setattr(ha, '_inventory', lambda *args: rows)
    monkeypatch.setattr(ha.time, 'sleep', lambda _: None)
    req = ha.hd.command('Pause the TV')
    conn = ha._connection('alice')
    digest = ha.hd.binding(ha.hd.select(rows, conn, req))
    calls = []

    def post(*args):
        calls.append(args[3])
        return Response()

    monkeypatch.setattr(ha, '_call', post)
    assert ha._execute_devices(conn, req, digest, lambda: False) is None
    assert 'could not verify' in ha._execute_devices(conn, req, digest, lambda: True)
    assert calls == ['/api/services/media_player/media_pause']
    rows[0][7]['supported_features'] = 0
    with pytest.raises(ha.hd.DeviceError):
        ha._execute_devices(conn, req, digest, lambda: True)
    assert len(calls) == 1
    monkeypatch.setenv(ha.ENV_PREFIX + 'MODE', 'read_only')
    with pytest.raises(ha.HomeAssistantError, match='read-only'):
        ha.prepare('alice', pilot.chief, 'Mute the TV')


def test_named_tv_states_only(pilot, monkeypatch):
    monkeypatch.setenv(ha.ENV_PREFIX + 'DISCOVERY', '1')
    conn = ha._connection('alice')
    calls = []

    class States(Response):
        def iter_content(self, **kwargs):
            yield json.dumps([{'entity_id': 'media_player.living_room_tv', 'state': 'on',
                               'attributes': {'friendly_name': 'Living Room TV', 'device_class': 'tv',
                                              'supported_features': 256}}]).encode()

    def call(session, connection, method, path, *args):
        calls.append((method, path))
        return States() if path == '/api/states' else Response(status=401)

    monkeypatch.setattr(ha, '_call', call)
    for phrase in ('Turn off android tv', 'Turn off the living room TV', 'Is the TV on?'):
        assert ha._targets(None, conn, ha.hd.command(phrase))[0].entity == 'media_player.living_room_tv'
    assert calls == [('GET', '/api/states')] * 3
    with pytest.raises(ha.HomeAssistantError, match='401'):
        ha._targets(None, conn, ha.hd.command('Turn everything off in the living room'))
    assert calls[-1] == ('POST', '/api/template')


def test_tv_class_override(pilot, monkeypatch):
    rows = specialist_inventory()
    rows[0][3] = None
    req = ha.hd.command('Turn off Android TV')
    monkeypatch.setenv(ha.ENV_PREFIX + 'TV_ENTITY', '')
    with pytest.raises(ha.hd.DeviceError, match='no supported TV'):
        ha.hd.select(rows, ha._connection('alice'), req)
    monkeypatch.setenv(ha.ENV_PREFIX + 'TV_ENTITY', 'media_player.lounge')
    conn = ha._connection('alice')
    assert ha.hd.select(rows, conn, req)[0].entity == 'media_player.lounge'
    rows[0][3] = 'speaker'
    with pytest.raises(ha.hd.DeviceError):
        ha.hd.select(rows, conn, req)
    monkeypatch.setenv(ha.ENV_PREFIX + 'TV_ENTITY', 'remote.lounge')
    with pytest.raises(ha.HomeAssistantError):
        ha._connection('alice')


def test_tv_delivery_and_readback(pilot, monkeypatch):
    monkeypatch.setenv(ha.ENV_PREFIX + 'DISCOVERY', '1')
    rows = specialist_inventory()
    rows[0][2] = 'on'
    rows[0][7] = {'supported_features': 153529}
    conn = ha._connection('alice')
    calls = []
    monkeypatch.setattr(ha, '_inventory', lambda *args: rows)
    monkeypatch.setattr(ha.time, 'sleep', lambda _: None)

    def post(*args):
        calls.append(args[3])
        return Response()

    monkeypatch.setattr(ha, '_call', post)

    def run(command):
        req = ha.hd.command(command)
        digest = ha.hd.binding(ha.hd.select(rows, conn, req))
        return ha._execute_devices(conn, req, digest, lambda: True)

    assert run('Pause the TV.').startswith('Sent pause to Living Room TV.')
    assert run('Mute the living room TV').startswith('Sent mute to Living Room TV.')
    rows[0][2] = 'paused'
    assert 'confirms pause' in run('Pause the TV.')
    assert len(calls) == 3
    monkeypatch.setattr(ha, '_call', lambda *args: Response(status=503))
    rows[0][2] = 'on'
    with pytest.raises(ha.HomeAssistantError, match='Could not verify'):
        run('Pause the TV.')


def test_old_unlinked_interruptions_stay_before_new_reply(monkeypatch):
    import coordinator_turn as turns

    def failure(key, second):
        return dict(run_id=key, task_id='job-' + key, status='failed', result={},
                    created_at=f'2026-12-28T14:00:0{second}Z')

    tasks = [failure('b', 2), failure('a', 1)]
    store = SimpleNamespace(tasks_for_conversation=lambda *a, **kw: tasks)
    monkeypatch.setattr(chat_service, '_task_store', lambda: store)
    messages = [
        dict(id='turn-c-user', role='user', content='Pause the TV.', created_at='2026-12-28T14:00:04Z'),
        dict(id='task-pause-result', role='assistant', content='Sent pause to Living Room TV.'),
    ]
    conv = dict(bot_id='chief', conversation_id='test', messages=messages)
    for _ in range(2):
        result = turns.project('alice', conv)['messages']
        assert result[1:] == messages
        assert result[0]['error'].startswith('2 Overwatcher requests')
        assert len(messages) == 2
    tasks.append(failure('c', 4))
    result = turns.project('alice', conv)['messages']
    assert result[2]['error'] == turns.INTERRUPTED
    assert result[2]['turn_user_id'] == 'turn-c-user'


def test_numbered_lights_use_states_through_readback(pilot, monkeypatch):
    import home_assistant_chat
    monkeypatch.setenv(ha.ENV_PREFIX + 'DISCOVERY', '1')
    conn = ha._connection('alice')
    monkeypatch.setattr(ha.time, 'sleep', lambda _: None)
    rows = [dict(entity_id=f'light.mb_{i}', state='on', attributes={
        'friendly_name': f'MB {i}', 'supported_color_modes': ['rgb', 'color_temp'],
        'brightness': 255, 'min_color_temp_kelvin': 2000, 'max_color_temp_kelvin': 6500,
    }) for i in range(1, 5)]
    sent = []

    class States(Response):
        def iter_content(self, **kwargs):
            yield json.dumps(rows).encode()

    def call(session, connection, method, path, payload=None):
        if method == 'GET':
            assert path == '/api/states'
            return States()
        assert method == 'POST' and path.startswith('/api/services/')
        sent.append((path, payload))
        rows[0]['state'] = 'off' if path.endswith('turn_off') else 'on'
        if 'brightness_pct' in payload:
            rows[0]['attributes']['brightness'] = 128
        return Response()

    monkeypatch.setattr(ha, '_call', call)
    for phrase in ('Home Assistant, turn off MB 1', 'Set MB 1 to 50%'):
        assert home_assistant_chat.requested('alice', phrase)
        req = ha.discovery_request('alice', phrase)
        digest = ha.hd.binding(ha._targets(None, conn, req))
        assert 'confirms' in ha._execute_devices(conn, req, digest, lambda: True)
    assert sent == [
        ('/api/services/homeassistant/turn_off', {'entity_id': ['light.mb_1']}),
        ('/api/services/light/turn_on', {'entity_id': ['light.mb_1'], 'brightness_pct': 50}),
    ]
    for phrase in ('Set MB 1 to red', 'Set MB 1 to warm white', 'Dim MB 1 to 30 percent',
                   'Turn MB 1 off', 'Is MB 1 on?'):
        assert ha._targets(None, conn, ha.hd.command(phrase))[0].entity == 'light.mb_1'
    assert len(ha._targets(None, conn, ha.hd.command('Set MB 1, MB 2, MB 3 and MB 4 to 30%'))) == 4
    assert not ha.hd.command('Set MB 1 to 50% tomorrow')
    assert not ha.hd.command('Set volume to 50%')
    rows[1]['attributes']['friendly_name'] = 'MB 1'
    with pytest.raises(ha.hd.DeviceError):
        ha._targets(None, conn, ha.hd.command('Turn off MB 1'))
    assert len(sent) == 2


def test_natural_group_and_delayed_plug(pilot, monkeypatch):
    monkeypatch.setenv(ha.ENV_PREFIX + 'DISCOVERY', '1')
    conn = ha._connection('alice')
    monkeypatch.setattr(ha.time, 'sleep', lambda _: None)
    rows = [[f'light.mb_{i}', f'MB {i}', 'on', None, '', '', False,
             {'supported_color_modes': ['rgb']}] for i in range(1, 5)]
    rows.append(['switch.string', 'Masterbed string Socket', 'off', 'outlet', '', '', False])
    calls, reads = [], []

    def inventory(session, connection, areas):
        assert not areas
        reads.append(1)
        if calls and len(reads) == 5:
            rows[-1][2] = 'on'
        return rows

    def send(session, connection, method, path, payload):
        calls.append((path, payload))
        return Response()

    monkeypatch.setattr(ha, '_inventory', inventory)
    monkeypatch.setattr(ha, '_call', send)
    for phrase in ('MB 1 to 1%', 'Can you turn MB1 down to 1 percent?', 'Set M B 1 to 1%'):
        req = ha.discovery_request('alice', phrase)
        assert req == ('adjust', 'brightness:1', 'mb 1')
        assert ha.specialist.plan(req, ha._targets(None, conn, req))[1] == {'brightness_pct': 1}
    assert not ha.hd.command('Do not set MB1 to 1%')
    assert not ha.hd.command('MB 1 to 1% tomorrow')
    req = ha.discovery_request('alice', 'Turn mb lights to green')
    bulbs = ha._targets(None, conn, req)
    assert [d.entity for d in bulbs] == [f'light.mb_{i}' for i in range(1, 5)]
    assert ha.specialist.plan(req, bulbs) == ('light/turn_on', {'rgb_color': [0, 255, 0]})
    for phrase in ('Make the M B lights green', 'Dim the MB lights to 30%', 'Turn all the MB lights off'):
        assert len(ha._targets(None, conn, ha.hd.command(phrase))) == 4
    for phrase in ('Turn the master bed string off', 'Can you switch the Masterbed string plug on?', 'Is Masterbed string Socket on?',
                   'Turn on Masterbed string.'):
        req = ha.discovery_request('alice', phrase)
        chosen = ha._targets(None, conn, req)
        assert [d.entity for d in chosen] == ['switch.string']
    reads.clear()
    digest = ha.hd.binding(chosen)
    assert 'confirms on' in ha._execute_devices(conn, req, digest, lambda: True)
    assert len(reads) == 5
    rows[-1][2] = 'off'
    assert 'accepted on but could not verify' in ha._execute_devices(conn, req, digest, lambda: True)
    assert len(calls) == 2
    assert all(payload == {'entity_id': ['switch.string']} for _, payload in calls)
    rows.append(['switch.second', 'Masterbed string Plug', 'off', 'outlet', '', '', False])
    with pytest.raises(ha.hd.DeviceError):
        ha._targets(None, conn, req)
    rows[1][1] = 'MB 1'
    with pytest.raises(ha.hd.DeviceError):
        ha._targets(None, conn, ha.hd.command('Make MB lights green'))
    assert not ha.hd.command('Do not turn on Masterbed string')
    assert not ha.hd.command('Turn off Masterbed string later')


def test_spoken_device_names():
    conn = SimpleNamespace(entity='switch.other')
    rows = [['switch.patio', 'Garden Fountain Socket', 'on', 'outlet', '', '', False],
            ['switch.string', 'Masterbed string Socket', 'on', 'outlet', '', '', False],
            ['light.lamp', 'Reading Lamp', 'on', None, '', '', False],
            ['light.mb', 'MB 1', 'on', None, '', '', False]]

    def select(text):
        return [d.entity for d in ha.hd.select(rows, conn, ha.hd.command(text))]

    for text in ('Please shut off the garden fountan for me', 'Switch the fountain garden plug off',
                 'Could you power on garden fountain?', 'Is garden fountain on or off?'):
        assert select(text) == ['switch.patio']
    for text in ('masterbed string off', 'Turn on master bedroom string lights',
                 'Hey Kyrex, turn the masterbed strng on, please'):
        assert select(text) == ['switch.string']
    assert select('Make the readng lamp blue') == ['light.lamp']
    assert select('Set MB one to one percent') == ['light.mb']
    assert ha.hd.command('Could you turn MB one down to fifty percent?') == ('adjust', 'brightness:50', 'mb 1')
    with pytest.raises(ha.hd.DeviceError):
        select('Turn MB 2 off')
    rows.append(['switch.other2', 'Garden Fountains Socket', 'off', 'outlet', '', '', False])
    with pytest.raises(ha.hd.DeviceError, match='Which device'):
        select('Turn on garden fountain')
    for text in ('Never switch garden fountain on', '“Turn off garden fountain”',
                 'Turn off garden fountain if it rains', 'Leave the reading lamp on'):
        assert ha.hd.command(text) is None
