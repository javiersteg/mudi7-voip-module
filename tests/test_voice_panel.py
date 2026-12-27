# SPDX-License-Identifier: AGPL-3.0-only
from contextlib import nullcontext
import http.client
import ipaddress
import json
from pathlib import Path
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from panel_fixture import start_fixture, DEMO_LAN
from voice_admin import Busy, VoiceAdmin, register_counts, settings_request
from voice_panel import COOKIE, ABSOLUTE_SECONDS, IDLE_SECONDS, Sessions, password_record


class PanelApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.server, cls.password = start_fixture(Path(cls.directory.name))
        cls.tls = ssl.create_default_context(cafile=str(Path(cls.directory.name) / 'panel/certificate.pem'))
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=10)
        cls.server.server_close()
        cls.directory.cleanup()

    def request(self, method, path, body=None, cookie='', csrf='', origin=None, host=None):
        conn = http.client.HTTPSConnection('127.0.0.1', self.server.server_port, context=self.tls, timeout=7)
        headers = {}
        if cookie:
            headers['Cookie'] = cookie
        if csrf:
            headers['X-CSRF-Token'] = csrf
        if host:
            headers['Host'] = host
        try:
            if body is not None:
                headers.update({'Content-Type': 'application/json', 'Origin': origin or self.server.origin})
            conn.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = conn.getresponse()
            raw = response.read()
            parsed = json.loads(raw) if response.getheader('Content-Type', '').startswith('application/json') else raw
            return response.status, parsed, dict(response.getheaders())
        finally:
            conn.close()

    def sign_in(self):
        status, data, headers = self.request('POST', '/api/login', {'password': self.password})
        self.assertEqual(status, 200)
        cookie = headers['Set-Cookie']
        self.assertRegex(cookie, rf'^{COOKIE}=[\w-]+; Path=/; Secure; HttpOnly; SameSite=Strict$')
        return cookie.split(';')[0], data['csrf']

    def test_authentication_headers_and_scoped_credentials(self):
        status, html, headers = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn(b'VoIP administration', html)
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(self.request('GET', '/api/state')[0], 401)
        self.assertEqual(self.request('POST', '/api/account', {'line': 'sim1'})[0], 401)
        cookie, csrf = self.sign_in()
        status, snapshot, _ = self.request('GET', '/api/state', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertNotIn('password', snapshot)
        self.assertNotIn('password', json.dumps(snapshot))
        status, account, _ = self.request('POST', '/api/account', {'line':'sim1'}, cookie, csrf)
        self.assertEqual(status, 200)
        self.assertEqual(account['username'], '5801')
        self.assertNotEqual(account['password'], self.password)
        self.assertEqual(self.request('GET', '/api/account', cookie=cookie)[0], 404)
        self.assertEqual(self.request('POST', '/api/logout', {}, cookie, csrf)[0], 200)
        self.assertEqual(self.request('GET', '/api/state', cookie=cookie)[0], 401)

    def test_host_origin_and_csrf_checks(self):
        self.assertEqual(self.request('GET', '/', host='fixture.invalid')[0], 400)
        self.assertEqual(self.request('POST', '/api/login', {'password': self.password}, origin='https://fixture.invalid')[0], 403)
        cookie, csrf = self.sign_in()
        self.assertEqual(self.request('POST', '/api/service', {'action': 'stop'}, cookie)[0], 403)
        self.assertEqual(self.request('POST', '/api/service', {'action': 'stop'}, cookie, csrf,
                                      origin='https://fixture.invalid')[0], 403)
        self.assertTrue(self.server.admin.online)

    def test_settings_conflict_and_diagnostics(self):
        cookie, csrf = self.sign_in()
        state = self.request('GET', '/api/state', cookie=cookie)[1]
        settings = dict(state['settings'], incoming_ring_seconds=33)
        self.assertEqual(self.request('POST', '/api/settings', settings, cookie, csrf)[0], 200)
        self.assertEqual(self.request('POST', '/api/settings', settings, cookie, csrf)[0], 409)
        self.assertEqual(self.request('POST', '/api/settings', dict(settings, shell='echo'), cookie, csrf)[0], 400)
        self.assertEqual(self.request('GET', '/api/state', cookie=cookie)[1]['settings']['incoming_ring_seconds'], 33)
        state['settings']['revision'] = self.request('GET', '/api/state', cookie=cookie)[1]['settings']['revision']
        self.assertEqual(self.request('POST', '/api/settings', state['settings'], cookie, csrf)[0], 200)
        self.assertEqual(self.request('POST', '/api/diagnostics', {}, cookie, csrf)[1]['checks'][0]['status'], 'passed')


class SessionPolicy(unittest.TestCase):
    def test_idle_limit_failed_attempts_and_peer(self):
        now = [0.]
        sessions = Sessions(password_record('fixture-operator-login'), lambda: now[0])
        for _ in range(5):
            self.assertEqual(sessions.login('fixture-wrong-login', 'peer-a'), (None, False))
        self.assertEqual(sessions.login('fixture-operator-login', 'peer-a'), (None, True))
        now[0] += 60
        token, limited = sessions.login('fixture-operator-login', 'peer-a')
        self.assertFalse(limited)
        self.assertIsNone(sessions.get(token, 'peer-b'))
        self.assertIsNotNone(sessions.get(token, 'peer-a'))
        now[0] += IDLE_SECONDS
        self.assertIsNone(sessions.get(token, 'peer-a'))
        token, _ = sessions.login('fixture-operator-login', 'peer-a')
        for _ in range(ABSOLUTE_SECONDS // (IDLE_SECONDS // 2) - 1):
            now[0] += IDLE_SECONDS // 2
            self.assertIsNotNone(sessions.get(token, 'peer-a', touch=True))
        now[0] += IDLE_SECONDS // 2
        self.assertIsNone(sessions.get(token, 'peer-a', touch=True))


class VoiceSettings(unittest.TestCase):
    def test_pcm_failure_is_visible_even_if_the_network_answered(self):
        admin = VoiceAdmin()
        rows = [{'outcome': 'answered', 'result': 'PCM start failed'},
                {'outcome': 'failed', 'result': 'private debug text'}]
        with patch.object(admin, 'configuration', return_value=({}, 'new')), \
                patch.object(admin, 'registered_service', return_value=True), \
                patch.object(admin, 'health', return_value={'call_history': rows}), \
                patch.object(admin, 'contacts', return_value={}):
            history = admin.snapshot()['history']
        self.assertEqual([row['outcome'] for row in history], ['PCM start failed', 'failed'])

    def form(self, revision):
        return {'revision': revision, 'sim2': True,
                'directions': {'sim1': {'incoming': True, 'outgoing': True},
                               'sim2': {'incoming': True, 'outgoing': False}},
                'default_country_code': '1', 'national_trunk_prefix': '', 'incoming_ring_seconds': 35,
                'maximum_call_seconds': 0, 'sip_jitterbuffer_profile': 'disabled', 'rx_playout_profile': 'robust'}

    def test_setup_preserves_sip_credentials_and_refuses_busy_changes(self):
        with tempfile.TemporaryDirectory() as name:
            admin = VoiceAdmin(Path(name) / 'voice')
            with patch('voice_admin.lan_address', return_value=DEMO_LAN), \
                    patch('voice_admin.management_lock', return_value=nullcontext()), \
                    patch.object(admin, 'registered_service', return_value=False):
                admin.save(self.form('new'))
                stored, revision = admin.configuration()
                first = admin.sip_account('sim1')
                admin.save(dict(self.form(revision), sim2=False))
                self.assertEqual(first, admin.sip_account('sim1'))
                self.assertFalse(admin.configuration()[0]['lines'][1]['sim_present'])
                with self.assertRaises(ValueError):
                    admin.sip_account('sim2')
                with self.assertRaises(Busy):
                    admin.save(self.form(revision))
                saved, revision = admin.configuration()
                with patch.object(admin, 'registered_service', return_value=True), \
                        patch.object(admin, 'stop_idle', side_effect=Busy('Call in progress')):
                    with self.assertRaises(Busy):
                        admin.save(self.form(revision))
                self.assertEqual(admin.configuration(), (saved, revision))
                self.assertTrue(stored['lines'][1]['sim_present'])

    def test_failed_restart_restores_configuration(self):
        with tempfile.TemporaryDirectory() as name:
            admin = VoiceAdmin(Path(name) / 'voice')
            with patch('voice_admin.lan_address', return_value=DEMO_LAN), \
                    patch('voice_admin.management_lock', return_value=nullcontext()), \
                    patch.object(admin, 'registered_service', return_value=False):
                admin.save(self.form('new'))
                previous, revision = admin.configuration()
                with patch.object(admin, 'registered_service', return_value=True), \
                        patch.object(admin, 'stop_idle'), \
                        patch.object(admin, 'init_command', side_effect=[subprocess.CalledProcessError(1, 'init'), None]) as command:
                    with self.assertRaises(subprocess.CalledProcessError):
                        admin.save(dict(self.form(revision), incoming_ring_seconds=60))
                self.assertEqual(command.call_count, 2)
                self.assertEqual(admin.configuration(), (previous, revision))

    def test_validation_and_contact_counts(self):
        with self.assertRaises(ValueError):
            settings_request(dict(self.form('new'), incoming_ring_seconds=999), DEMO_LAN)
        with self.assertRaises(ValueError):
            settings_request(dict(self.form('new'), default_country_code='1\n'), DEMO_LAN)
        self.assertEqual(register_counts('   Contact:  5801/sip:5801@example.invalid abc Avail\n'
                                         '   Contact:  5802/sip:5802@example.invalid def Unavail'),
                         {'sim1': 1, 'sim2': 1})
        self.assertEqual(str(DEMO_LAN.network), str(ipaddress.IPv4Network('192.0.2.0/24')))
