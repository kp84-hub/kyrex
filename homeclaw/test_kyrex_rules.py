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
    from custom_components.kyrex_rules.rules import propose, validate


class TestRules(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name, 'kyrex_rules.yaml')
        self.path.write_text('[]')
        self.live = []
        self.fail = False

        async def job(fn, *args):
            return fn(*args)

        async def reload(*args, **kwargs):
            self.live = [] if self.fail else [
                NS(attributes={'id': r['id']}, state='on') for r in self.rows()]

        hass = MagicMock()
        hass.config.path.return_value = self.path
        hass.config.time_zone = 'America/New_York'
        hass.states.get.return_value = NS(name='Porch', state='off')
        hass.states.async_all.side_effect = lambda domain: self.live
        hass.services.async_call = reload
        hass.async_add_executor_job = job
        await async_setup(hass, {'kyrex_rules': {'entities': ['light.porch'], 'user_id': 'owner'}})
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
        self.fail = True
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
