"""Run from homeclaw with python3 -m unittest test_kyrex_rules."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

with patch.dict(sys.modules, {k: MagicMock() for k in (
        'voluptuous', 'homeassistant', 'homeassistant.core', 'homeassistant.exceptions',
        'homeassistant.helpers')}):
    sys.modules['homeassistant.exceptions'].HomeAssistantError = PermissionError
    from custom_components.kyrex_rules import async_setup
    from custom_components.kyrex_rules.rules import propose, validate, VACATION
    from custom_components.kyrex_rules.engineering import audit, load_ui, retarget
    from custom_components.kyrex_rules.insights import inventory, observe, review, suggestions


class TestRules(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name, 'kyrex_rules.yaml')
        self.path.write_text('[]')
        self.live = []
        self.reload_failure = False

        async def job(fn, *args):
            return fn(*args)

        async def reload(*args, **kwargs):
            self.live = [] if self.reload_failure else [
                NS(attributes={'id': r['id']}, state='on') for r in self.rows()]

        hass = self.hass = MagicMock()
        hass.config.path.return_value = self.path
        hass.config.time_zone = 'America/New_York'
        hass.states.get.return_value = NS(name='Porch', state='off')
        hass.states.async_all.side_effect = lambda domain=None: self.live
        hass.services.async_call = reload
        hass.async_add_executor_job = job
        await async_setup(hass, {'kyrex_rules': {'entities': ['light.porch'], 'sources': ['binary_sensor.motion'], 'user_id': 'owner'}})
        self.handle = hass.services.async_register.call_args.args[2]

    def rows(self):
        return json.loads(self.path.read_text())

    async def send(self, cmd, scope='a'*64, user='owner'):
        result = await self.handle(NS(context=NS(user_id=user), data={'command': cmd, 'scope': scope}))
        return result['answer']

    async def draft(self):
        preview = await self.send('create home automation turn on the porch at sunset and off at midnight')
        self.assertIn('00:00:00', preview)
        self.assertFalse(self.rows())
        return preview.split('exactly: ')[1]

    async def test_commit_and_undo(self):
        code = await self.draft()
        self.assertIn('expired', await self.send(code, 'b'*64))
        self.assertIn('Verified', await self.send(code))
        self.assertEqual(len(self.live), 2)
        self.assertIn('expired', await self.send(code))
        undo = await self.send('undo last automation')
        await self.send(undo.split('exactly: ')[1])
        self.assertFalse(self.rows())

    async def test_failure(self):
        self.reload_failure = True
        self.assertIn('failed', await self.send(await self.draft()))
        self.assertFalse(self.rows())

    async def test_owner_and_stale(self):
        code = await self.draft()
        with self.assertRaises(PermissionError):
            await self.send(code, user='other')
        rows = propose('turn off porch at 9 pm', [], {'light.porch': 'Porch'})
        self.path.write_text(json.dumps(rows))
        self.assertIn('expired', await self.send(code))
        self.assertEqual(self.rows(), rows)

    def test_restrictions(self):
        names = {'light.porch': 'Porch'}
        for cmd in ('turn on lock.front at noon', 'turn on porch at 5',
                    'turn on porch at noon and off at 12 pm', 'turn off porch at 25:00'):
            with self.assertRaises(ValueError):
                propose(cmd, [], names)
        rows = propose('turn off porch at sunrise', [], names)
        rows[0]['actions'].append({'action': 'lock.unlock'})
        with self.assertRaises(ValueError):
            validate(rows, names)

    def test_camera_with_conditions(self):
        names = {'light.porch': 'Porch', 'binary_sensor.porch_motion': 'Porch camera',
                 'person.keith': 'Keith', 'weather.home': 'Weather'}
        rows = propose('turn on porch when porch camera detects motion and keith is home '
                       'and after dark and weather is raining', [], names)
        self.assertEqual(rows[0]['triggers'][0]['entity_id'], 'binary_sensor.porch_motion')
        self.assertEqual([c['state'] for c in rows[0]['conditions']], ['home', 'below_horizon', 'rainy'])
        with self.assertRaises(ValueError):
            validate(rows, {'light.porch'})
        rows[0]['conditions'][0]['state'] = 'not_home'
        with self.assertRaises(ValueError):
            validate(rows, names)

    def test_event_boundaries(self):
        names = {'light.porch': 'Porch', 'person.keith': 'Keith', 'weather.home': 'Weather'}
        for cmd in ('turn on keith when weather is rainy', 'turn on porch when keith is rainy',
                    'turn on porch when weather is raining and weather is sunny',
                    'turn off porch when unknown detects motion', 'turn on porch when after sunset'):
            with self.assertRaises(ValueError):
                propose(cmd, [], names)
        rows = propose('turn on porch when keith arrives home and after sunset', [], names)
        self.assertEqual(rows[0]['triggers'][0]['to'], 'home')
        rows = propose('turn off porch when weather is sunny', rows, names)
        self.assertEqual(rows[1]['triggers'][0]['to'], 'sunny')
        with self.assertRaises(ValueError):
            propose('turn on porch when weather is sunny', rows, names)

    async def test_event_approval(self):
        preview = await self.send('create home automation turn on porch when binary_sensor.motion turns on and after dark')
        self.assertIn('binary_sensor.motion changes to on', preview)
        self.assertFalse(self.rows())
        self.assertIn('Verified', await self.send(preview.split('exactly: ')[1]))
        self.assertEqual(self.rows()[0]['conditions'][0]['entity_id'], 'sun.sun')

    async def test_revision(self):
        draft = await self.send('create home automation turn on porch for 5 minutes when binary_sensor.motion turns on')
        self.assertIn('off after 5 min', draft)
        revised = await self.send('make the timer 12 minutes')
        self.assertIn('off after 12 min', revised)
        self.assertFalse(self.rows())
        self.assertIn('Verified', await self.send(revised.split('exactly: ')[1]))
        row = self.rows()[0]
        self.assertEqual(row['mode'], 'restart')
        self.assertEqual(row['actions'][1], {'delay': {'minutes': 12}})
        self.assertEqual(row['actions'][2]['action'], 'light.turn_off')
        row['actions'][2]['target']['entity_id'] = 'lock.front'
        with self.assertRaises(ValueError):
            validate([row], ['light.porch', 'binary_sensor.motion'])

    async def test_old_code(self):
        draft = await self.send('create home automation turn on porch at sunset for 5 minutes')
        await self.send('make that timer 10 minutes')
        self.assertIn('expired', await self.send(draft.split('exactly: ')[1]))
        self.assertFalse(self.rows())

    async def test_diagnostics(self):
        code = await self.draft()
        await self.send(code)
        self.live.pop()
        self.live[0].state = 'off'
        report = await self.send('check home automations')
        self.assertIn('disabled', report)
        self.assertIn('missing', report)
        self.assertEqual(len(self.rows()), 2)

    def test_invalid_durations(self):
        for text in ('turn on porch at noon for 181 minutes', 'turn off porch at noon for 5 minutes',
                     'turn on porch at noon for 5 minutes for 6 minutes'):
            with self.assertRaises(ValueError):
                propose(text, [], {'light.porch': 'Porch'})

    async def test_edit_delete_and_undo(self):
        await self.send(await self.draft())
        old = self.rows()
        key = old[0]['id'][-8:]
        self.assertIn(key, await self.send('list home automations'))
        self.assertIn('sunset', await self.send('explain home automation ' + key))
        preview = await self.send(f'edit home automation {key} to turn on porch at 7 pm')
        self.assertIn('Remove', preview)
        self.assertEqual(self.rows(), old)
        await self.send(preview.split('exactly: ')[1])
        updated = self.rows()
        self.assertEqual(updated[-1]['triggers'][0]['at'], '19:00:00')
        bad = await self.send(f'delete home automation {key}')
        self.assertNotIn('exactly:', bad)
        deletion = await self.send('delete home automation ' + updated[-1]['id'][-8:])
        self.assertEqual(self.rows(), updated)
        await self.send(deletion.split('exactly: ')[1])
        self.assertEqual(len(self.rows()), 1)
        undo = await self.send('undo last automation')
        await self.send(undo.split('exactly: ')[1])
        self.assertEqual(self.rows(), updated)

    async def test_opt_in(self):
        for cmd in ('discover my home', 'build camera dashboard', 'suggest home automations'):
            self.assertNotIn('exactly:', await self.send(cmd))
        self.assertFalse(self.rows())

    def test_discovery(self):
        states = [NS(entity_id=f'sensor.test_{i}', state='private', attributes={'url': 'secret'})
                  for i in range(45)]
        page = inventory(states, True, 1)
        self.assertNotIn('private', page)
        self.assertNotIn('secret', page)
        self.assertIn('discover my home 2', page)
        self.assertNotIn('Next:', inventory(states, True, 2))

    def test_suggestions(self):
        from datetime import date, timedelta
        start = date(2026, 1, 1)
        history = {}
        for i in [0, 0, 1, 2]:
            self.assertEqual(observe(history, 'light.porch', 'on', start + timedelta(days=i), 18), i == 2)
        now = start + timedelta(days=2)
        names = {'light.porch': 'Porch'}
        self.assertFalse(suggestions(history, now, {}, []))
        suggestion, = suggestions(history, now, names, [])
        rows = propose(suggestion.split('create home automation ')[1], [], names)
        self.assertFalse(suggestions(history, now, names, rows))
        self.assertFalse(suggestions(history, start + timedelta(days=7), names, []))

    def test_conflicts(self):
        names = {'light.porch': 'Porch'}
        rows = propose('turn on porch at 23:50 for 15 minutes', [], names)
        rows = propose('turn on porch at 00:05', rows, names)
        self.assertIn('Overlapping', review(rows, [], None)[0])

    def test_vacation(self):
        names = {'light.porch': 'Porch', VACATION: 'Vacation'}
        rows = propose('in vacation mode turn on porch at sunset for 45 minutes', [], names)
        self.assertEqual(rows[0]['conditions'][0]['entity_id'], VACATION)
        with self.assertRaises(ValueError):
            validate(rows, ['light.porch'])
        rows[0]['conditions'][0]['state'] = 'off'
        with self.assertRaises(ValueError):
            validate(rows, names)

    async def test_busy_reload(self):
        code = await self.draft()
        self.live.append(NS(attributes={'current': 1}))
        self.assertIn('running', await self.send(code))
        self.assertFalse(self.rows())

    async def test_context_scope(self):
        await self.send(await self.draft())
        self.hass.states.get.return_value = NS(state='on', last_changed='today', name='Porch',
                                                context=NS(id='event', parent_id=None))
        for automation in self.live:
            automation.context = NS(id='event')
            automation.entity_id = 'automation.porch'
        self.live.append(NS(attributes={}, context=NS(id='event'), entity_id='automation.private'))
        report = await self.send('why did light.porch change')
        self.assertIn('automation.porch', report)
        self.assertNotIn('private', report)
        self.assertNotIn('event', await self.send('why did light.private change'))

    def test_ui_audit(self):
        ui = self.path.with_name('automations.yaml')
        row = propose('turn on porch at noon', [], {'light.porch': 'Porch'})[0]
        ui.write_text(json.dumps([dict(row, id='1'), dict(row, id='2')]))
        entries = load_ui(ui, {'1': 'automation.selected'})
        self.assertEqual(len(entries), 1)
        report = audit(entries + [('managed', row)], set())
        self.assertIn('Possible overlap', str(report))
        self.assertIn('removed entities', str(report))
        self.assertIn('can call', str(audit(entries, set(), 'light.porch')))
        ui.write_text('!include secrets.yaml')
        with self.assertRaises(ValueError):
            load_ui(ui, {})

    def test_repair(self):
        old = propose('turn on porch at noon for 5 minutes', [], {'light.porch': 'Porch'})
        key = old[0]['id'][-8:]
        new = retarget(old, key, 'switch.new', {'switch.new': 'New'})
        self.assertEqual(new[0]['actions'][2]['action'], 'switch.turn_off')
        self.assertEqual(new[0]['triggers'], old[0]['triggers'])
        with self.assertRaises(ValueError):
            retarget(old, key, 'lock.front', {'lock.front': 'Door'})

    async def test_dashboard(self):
        self.hass.config.path.return_value = self.path
        await async_setup(self.hass, {'kyrex_rules': {'user_id': 'owner', 'entities': [],
                          'dashboard': True, 'cameras': ['camera.porch']}})
        self.handle = self.hass.services.async_register.call_args.args[2]
        path = self.path.with_name('kyrex_cameras.yaml')
        empty = {'views': [{'title': 'Cameras', 'path': 'cameras', 'cards': []}]}
        path.write_text(json.dumps(empty))
        preview = await self.send('publish camera dashboard')
        code = preview.split('exactly: ')[1]
        self.assertEqual(json.loads(path.read_text()), empty)
        self.assertIn('Verified', await self.send(code))
        self.assertIn('camera.porch', path.read_text())
        undo = await self.send('undo camera dashboard')
        await self.send(undo.split('exactly: ')[1])
        self.assertEqual(json.loads(path.read_text()), empty)
