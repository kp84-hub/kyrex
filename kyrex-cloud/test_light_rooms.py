import json
import unittest
from unittest.mock import patch

import home_assistant as ha
import home_devices as hd


class RoomRouting(unittest.TestCase):
    def setUp(self):
        self.ids = ['light.a', 'light.b', 'light.c', 'light.d']
        self.conn = ha.Connection('owner', 'bot', 'Desk', 'switch.desk', 'base', 'proxy', 'token',
                                  discovery=True, light_rooms=json.dumps({'living room': self.ids}))
        self.request = hd.command('Turn on the living room lights')
        self.rows = [[k, 'The lights', 'off', None, None, None, False, {}]
                     for k in self.ids + ['light.fireplace']]

    def test_duplicate_names_exact_targets_and_readback(self):
        with patch.object(ha, '_inventory', return_value=self.rows) as inv:
            selected = ha._targets(None, self.conn, self.request)
            self.assertEqual([d.entity for d in selected], self.ids)
            inv.assert_called_once_with(None, self.conn, False)
            with patch.object(ha, '_call') as call:
                def switch(*args):
                    for row in self.rows[:4]:
                        row[2] = 'on'
                    return response
                response = call.return_value
                response.__enter__.return_value.status_code = 200
                call.side_effect = switch
                result = ha._execute_devices(self.conn, self.request, hd.binding(selected), lambda: True)
                self.assertIn('confirms', result)
                self.assertEqual(call.call_count, 1)
                self.assertEqual(call.call_args.args[-1]['entity_id'], self.ids)
                self.assertTrue(all(not c.args[-1] for c in inv.call_args_list))

    def test_missing_or_offline(self):
        with patch.object(ha, '_inventory', return_value=self.rows):
            self.rows[0][2] = 'unavailable'
            with self.assertRaises(hd.DeviceError):
                ha._targets(None, self.conn, self.request)
            self.rows.pop(0)
            with self.assertRaises(hd.DeviceError):
                ha._targets(None, self.conn, self.request)
