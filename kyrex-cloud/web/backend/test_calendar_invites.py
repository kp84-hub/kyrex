"""Offline fixtures for trusted Gmail calendar forwards."""
import base64
import unittest

import calendar_invites as invites
import cal_writer

ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
METHOD:REQUEST
BEGIN:VEVENT
UID:one
DTSTART:20300109T220000Z
DTEND:20300109T230000Z
SUMMARY:Science fair
LOCATION:Hall 4
END:VEVENT
END:VCALENDAR
"""


class TestForward(unittest.TestCase):
    def read(self, raw=ICS, sender='family@example.test', auth='pass', since=1, external=False):
        headers = [('From', 'Family <family@example.test>'), ('Subject', 'Fwd: school'),
                   ('Authentication-Results', f'mx.google.com; dkim={auth} header.i=@example.test header.s=x; dmarc=pass header.from=example.test')]
        data = base64.urlsafe_b64encode(raw).decode()
        body = dict(size=len(raw), **({'attachmentId':'abc'} if external else {'data':data}))
        payload = dict(headers=[dict(name=k,value=v) for k,v in headers], parts=[dict(filename='event.ics',body=body)])
        return invites.extract(dict(internalDate='2000',payload=payload), (sender,since), lambda aid: {'data':data})

    def test_trust(self):
        self.assertIsNone(self.read(sender='other@example.test'))
        self.assertIsNone(self.read(auth='fail'))
        self.assertIsNone(self.read(since=3))

    def test_timed(self):
        self.assertEqual(self.read()['fields']['start'], '17:00')
        self.assertEqual(self.read(external=True), self.read())

    def test_all_day(self):
        raw = ICS.replace(b':20300109T220000Z', b';VALUE=DATE:20300109').replace(b':20300109T230000Z', b';VALUE=DATE:20300110')
        self.assertTrue(self.read(raw)['intent']['all_day'])

    def test_review(self):
        for prop in ('SEQUENCE:2','RRULE:FREQ=DAILY','STATUS:CANCELLED','UID:two','DTSTART:20300109T220000Z'):
            self.assertIsNone(self.read(ICS.replace(b'UID:one', b'UID:one\n'+prop.encode()))['intent'])
        self.assertIsNone(self.read(ICS+ICS)['intent'])

    def test_overlap(self):
        event = cal_writer.to_google_event(self.read()['intent'])
        self.assertTrue(invites.conflict(event, [event]))
        self.assertFalse(invites.conflict(event, [dict(event,status='cancelled')]))
        self.assertTrue(invites.conflict(event, [{}]))
        self.assertTrue(invites.conflict(event, [dict(start={'date':'2030-01-09'},end={'date':'2030-01-10'})]))
        self.assertFalse(invites.conflict(event, [dict(start={'dateTime':'2030-01-09T23:00:00Z'},end={'dateTime':'2030-01-10T00:00:00Z'})]))


class FamilyWindow(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(family_organizer='parent@example.test', organizer_name='Sam',
                        child_terms='Alex, school, dance', family_since=100,
                        family_binding={'calendar': 'primary'}, bot_id='bot')
        self.event = dict(id='one', iCalUID='series', updated='2030-01-01T00:00:00Z',
                          organizer={'email': 'Parent@example.test'}, attendees=[{'self': True}],
                          start={'date': '2030-01-02'}, end={'date': '2030-01-03'}, summary='Dance')

    def test_labels(self):
        for title, label in [('Family dance','🟣 Alex'), ('Family dinner','🟢 Family'),
                             ('Alexandra','🔴 Sam'), ('School','🟣 Alex')]:
            self.assertEqual(invites.family_label(title, self.cfg), label)

    def test_matching_and_busy(self):
        event = self.event
        for changes in [dict(status='cancelled'), dict(organizer={'email':'other@example.test'}),
                        dict(updated='1970-01-01T00:00:01Z'), dict(attendees=[]),
                        dict(attendees=[{'self':True,'responseStatus':'declined'}])]:
            self.assertFalse(list(invites.family_alerts([event | changes], self.cfg)))
        other = dict(id='two', start=event['start'], end=event['end'])
        for changes, expected in [({},True), (dict(transparency='transparent'),False),
                                  (dict(start=event['end'],end={'date':'2030-01-04'}),False)]:
            result = list(invites.family_alerts([event, event | dict(id='repeat'), other | changes], self.cfg))
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0][1], expected)

    def test_replay_and_binding(self):
        import tempfile
        from unittest.mock import Mock, patch
        import calendar_watch as watch
        import chat_notifications
        import connectors
        conn = Mock()
        more = []
        def transport(method, url, token, params):
            self.assertEqual(method, 'GET')
            self.assertTrue(url.endswith('/calendars/primary/events'))
            if 'pageToken' in params:
                return {'items': more}
            return {'items': [self.event], 'nextPageToken':'next'}
        conn.calendar.return_value = connectors.CalendarRead(conn, 'owner', transport=transport)
        with tempfile.TemporaryDirectory() as tmp:
            inbox = chat_notifications.NotificationStore(tmp + '/test.db')
            with patch.object(chat_notifications, 'NotificationStore', return_value=inbox), \
                    patch.object(watch, 'context_bot'), patch.object(connectors, 'default_store', return_value=conn), \
                    patch.object(watch, 'destination', return_value=self.cfg['family_binding']) as dest:
                def scan():
                    return watch.check_family('owner', self.cfg, 1893456000, lambda: None)
                self.assertIn('1.', scan())
                self.assertIn('0.', scan())
                more.append(dict(id='busy', start=self.event['start'], end=self.event['end']))
                self.assertIn('1.', scan())
                self.assertIn('0.', scan())
                dest.side_effect = [self.cfg['family_binding'], {}]
                with self.assertRaises(watch.ScanStopped):
                    scan()
                conn.calendar_writer.assert_not_called()
                with inbox.db() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM inbox').fetchone()[0], 2)
