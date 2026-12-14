#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Serve the real UI over loopback HTTPS using synthetic, disposable data."""

import argparse
import ipaddress
import json
from pathlib import Path
import signal
import sys
import tempfile
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from configure import render_configuration
from voice_admin import VoiceAdmin, settings_request, Busy
from voice_panel import PanelServer, Sessions, provision, tls_context

DEMO_LAN = ipaddress.IPv4Interface('192.0.2.1/24')
DEMO_EPOCH = 1780061700


class SampleRouter(VoiceAdmin):
    def __init__(self, path):
        super().__init__(path)
        render_configuration(path, DEMO_LAN, settings_request({
            'revision': 'new', 'sim2': True,
            'directions': {'sim1': {'incoming': True, 'outgoing': True},
                           'sim2': {'incoming': True, 'outgoing': False}},
            'default_country_code': '1', 'national_trunk_prefix': '', 'incoming_ring_seconds': 35,
            'maximum_call_seconds': 0, 'sip_jitterbuffer_profile': 'disabled', 'rx_playout_profile': 'robust',
        }, DEMO_LAN))
        self.online = True
        self.at_boot = True
        self.busy_call = False

    def registered_service(self):
        return self.online

    def health(self):
        if not self.online:
            return {}
        return {'ami_connected': True, 'backend_tx_verified': True,
                'call_history': [
                    {'line': 'sim1', 'time': DEMO_EPOCH - 1620, 'direction': 'incoming',
                     'caller_id': '+12025550129', 'outcome': 'answered', 'duration_seconds': 91},
                    {'line': 'sim2', 'time': DEMO_EPOCH - 780, 'direction': 'incoming',
                     'caller_id': '+12025550157', 'outcome': 'missed', 'duration_seconds': 0},
                    {'line': 'sim1', 'time': DEMO_EPOCH - 250, 'direction': 'outgoing',
                     'caller_id': '+12025550123', 'outcome': 'answered', 'duration_seconds': 46},
                ], 'session': {'line': 'sim1', 'direction': 'incoming', 'phase': 'active',
                               'media_started': True} if self.busy_call else None}

    def contacts(self, available):
        return {'sim1': 2, 'sim2': 1} if available else {}

    def snapshot(self):
        return dict(super().snapshot(), autostart=self.at_boot)

    def service(self, action):
        if action in ('start', 'stop'):
            if self.busy_call:
                raise Busy('Finish the current call before changing the service.')
            self.online = action == 'start'
            return {'message': 'Voice startup requested.' if self.online else 'Voice service stopped.'}
        if action in ('enable', 'disable'):
            self.at_boot = action == 'enable'
            return {'message': 'Automatic startup updated.'}
        raise ValueError('Choose a supported service action.')

    def save(self, payload):
        if self.busy_call:
            raise Busy('Finish the current call before changing settings.')
        _, revision = self.configuration()
        settings = settings_request(payload, DEMO_LAN)
        if payload['revision'] != revision:
            raise Busy('The settings changed in another session. Refresh before saving.')
        render_configuration(self.directory, DEMO_LAN, settings)
        return {'message': 'Settings saved.'}

    def diagnostics(self):
        return {'checks': [
            {'name': 'Firmware and PCM files', 'status': 'passed',
             'detail': 'The installed kernel, modem catalogue and PCM files passed preflight.'},
            {'name': 'Asterisk image', 'status': 'passed', 'detail': 'ARM64 image available.'},
            {'name': 'Asterisk control channel', 'status': 'passed', 'detail': 'The call controller is connected.'},
            {'name': 'Local PCM socket', 'status': 'passed', 'detail': 'AudioSocket is listening. Dial 601 to test a complete audio round trip.'},
        ]}


def start_fixture(work, address=('127.0.0.1', 0)):
    panel = work / 'panel'
    password = provision(panel, ipaddress.IPv4Address(address[0]))
    admin = SampleRouter(work / 'voice')
    login = json.loads((panel / 'login.json').read_text())
    server = PanelServer(address, ipaddress.IPv4Network('127.0.0.0/8'), None,
                         tls_context(panel), Sessions(login), admin)
    return server, password


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=9443)
    args = parser.parse_args()
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    with tempfile.TemporaryDirectory(prefix='mudi7-panel-fixture-') as name:
        work = Path(name)
        server, password = start_fixture(work, ('127.0.0.1', args.port))
        with server:
            print(json.dumps({'url': server.origin, 'disposable_password': password,
                              'certificate': str(work / 'panel/certificate.pem')}), flush=True)
            while not stopped.is_set():
                server.handle_request()


if __name__ == '__main__':
    main()
