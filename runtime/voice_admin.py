# SPDX-License-Identifier: AGPL-3.0-only
"""Bounded administrative operations for the community voice service."""

import argparse
from contextlib import contextmanager, suppress
import fcntl
import hashlib
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time

from call_control import SIP_JITTER_PROFILES, TELEPHONY_DEFAULTS
from call_control_client import control
from pcm_report import FAILURE_LABELS
from configure import CONFIG, build_settings, lan_address, private_directory, render_configuration
from supervise import CONTAINER, IMAGE, RAM, SUPERVISOR_LOCK
from target import validate_target

INIT = Path('/etc/init.d/mudi7-voip')
BOOT_LINK = Path('/etc/rc.d/S99mudi7-voip')
SETTINGS_FIELDS = ('default_country_code', 'national_trunk_prefix', 'incoming_ring_seconds',
                   'maximum_call_seconds', 'sip_jitterbuffer_profile', 'rx_playout_profile')
LINE_NAMES = ('sim1', 'sim2')


class Busy(RuntimeError):
    """The owner must finish a call or wait for the service before changing it."""


@contextmanager
def management_lock():
    private_directory(RAM)
    with (RAM / 'management.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Busy('Another administrator is applying changes. Try again shortly.') from error
        yield


def fields(data, keys):
    if not isinstance(data, dict) or set(data) != set(keys):
        raise ValueError('The request does not match the panel settings.')
    return data


def settings_request(payload, interface):
    data = fields(payload, ('revision', 'sim2', 'directions', *SETTINGS_FIELDS))
    if not isinstance(data['revision'], str) or not re.fullmatch(r'(?:[a-f0-9]{64}|new)', data['revision']):
        raise ValueError('The settings revision is invalid. Refresh the settings.')
    if type(data['sim2']) is not bool:
        raise ValueError('Choose whether to enable SIM 2.')
    directions = fields(data['directions'], LINE_NAMES)
    for values in directions.values():
        if any(type(value) is not bool for value in fields(values, ('incoming', 'outgoing')).values()):
            raise ValueError('Choose which directions to enable for each SIM.')
    if not isinstance(data['sip_jitterbuffer_profile'], str) or data['sip_jitterbuffer_profile'] not in SIP_JITTER_PROFILES:
        raise ValueError('Choose a supported SIP jitter buffer profile.')
    return build_settings(interface, directions=directions, sim2=data['sim2'],
                          country_code=data['default_country_code'], trunk_prefix=data['national_trunk_prefix'],
                          ring_seconds=data['incoming_ring_seconds'],
                          voice_policy={key: data[key] for key in SETTINGS_FIELDS[3:]})


def register_counts(output):
    counts = dict.fromkeys(LINE_NAMES, 0)
    for line in output.splitlines():
        match = re.match(r'^\s*Contact:\s+(580[12])/', line)
        if match:
            counts['sim' + match[1][-1]] += 1
    return counts


def short_text(value, size=48):
    return ''.join(ch for ch in str(value or '') if ch.isprintable())[:size]


class VoiceAdmin:
    def __init__(self, directory=CONFIG):
        self.directory = directory
        self._contacts_guard = threading.Lock()
        self._contacts_cache = ({}, 0.)
        self._history = []

    def registered_service(self):
        result = subprocess.run(['ubus', 'call', 'service', 'list', '{"name":"mudi7-voip"}'],
                                check=True, capture_output=True, text=True, timeout=3)
        services = json.loads(result.stdout)
        return bool(services.get('mudi7-voip', {}).get('instances'))

    def health(self):
        try:
            return control('health', None, timeout=2)
        except (OSError, RuntimeError, ValueError):
            return {}

    def configuration(self):
        try:
            raw = (self.directory / 'lines.json').read_bytes()
            return json.loads(raw), hashlib.sha256(raw).hexdigest()
        except FileNotFoundError:
            return {}, 'new'

    def contacts(self, available):
        if not available:
            return {}
        with self._contacts_guard:
            cached, expires = self._contacts_cache
            if time.monotonic() < expires:
                return cached
            try:
                reply = subprocess.run(['docker', 'exec', CONTAINER, 'asterisk', '-rx', 'pjsip show contacts'],
                                       check=True, capture_output=True, text=True, timeout=4)
                points = register_counts(reply.stdout) if 'Objects found:' in reply.stdout or 'No objects found.' in reply.stdout else {}
            except (OSError, subprocess.SubprocessError):
                points = {}
            self._contacts_cache = (points, time.monotonic() + 10)
            return points

    def snapshot(self):
        stored, revision = self.configuration()
        running = self.registered_service()
        health = self.health() if running else {}
        session = health.get('session') or {}
        status = 'stopped' if not running else 'ready' if health.get('ami_connected') else 'starting'
        points = self.contacts(status == 'ready')
        settings = {'revision': revision, 'sim2': False, 'directions': {},
                    **{key: stored.get('telephony', {}).get(key, TELEPHONY_DEFAULTS[key]) for key in SETTINGS_FIELDS}}
        if revision == 'new':
            settings['incoming_ring_seconds'] = 35
        lines = []
        for index, name in enumerate(LINE_NAMES, 1):
            raw = next((line for line in stored.get('lines', ()) if line['name'] == name), {})
            enabled = bool(raw.get('sim_present'))
            if index == 2:
                settings['sim2'] = enabled and raw.get('owned_voice_experimental_sim2') is True
            settings['directions'][name] = {'incoming': raw.get('incoming_enabled', True),
                                            'outgoing': raw.get('outgoing_enabled', True)}
            lines.append({'id': name, 'account': f'580{index}', 'enabled': enabled,
                          'contacts': points.get(name) if enabled else None,
                          **settings['directions'][name]})
        if 'call_history' in health:
            self._history = [{key: value for key, value in (
                ('time', row.get('time')),
                ('line', short_text(row.get('line'), 8)), ('direction', short_text(row.get('direction'), 10)),
                ('number', short_text(row.get('caller_id'), 22)),
                ('outcome', short_text(row.get('result') if row.get('result') in FAILURE_LABELS.values()
                                       else row.get('outcome') or row.get('result'))),
                ('duration', row.get('duration_seconds')),
            )} for row in health['call_history'][-30:] if isinstance(row, dict)]
        return {'configured': revision != 'new', 'status': status, 'autostart': BOOT_LINK.is_symlink(),
                'pcm': bool(health.get('backend_tx_verified')), 'address': stored.get('address'),
                'settings': settings, 'lines': lines, 'history': self._history,
                'active': {'line': short_text(session.get('line'), 8),
                           'direction': short_text(session.get('direction'), 10),
                           'state': short_text((session.get('cellular') or {}).get('state') or session.get('phase')),
                           'audio': bool(session.get('media_started')), 'held': bool(session.get('sip_held'))}
                           if session else None}

    def sip_account(self, line_name):
        if line_name not in LINE_NAMES:
            raise ValueError('Select a SIM account.')
        stored, _ = self.configuration()
        line = next((row for row in stored.get('lines', ()) if row.get('name') == line_name), {})
        if line.get('sim_present') is not True:
            raise ValueError('Enable this SIM before retrieving its account.')
        return {'username': line['sip_user'], 'password':
                json.loads((self.directory / 'sip-credentials.json').read_text())[line['sip_user']],
                'server': stored['address'], 'port': 5060, 'transport': 'UDP'}

    def init_command(self, command):
        subprocess.run([str(INIT), command], check=True, capture_output=True, timeout=10)

    def wait_stopped(self):
        deadline = time.monotonic() + 18
        while time.monotonic() < deadline:
            if not self.registered_service():
                with SUPERVISOR_LOCK.open('a') as guard:
                    try:
                        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        return
            time.sleep(.25)
        raise Busy('The voice service is still stopping. Refresh its status before trying again.')

    def stop_idle(self):
        try:
            token = control('config_begin', None, timeout=22)['uuid']
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            raise Busy('Wait until the voice service is ready and both SIMs are idle.') from error
        try:
            self.init_command('stop')
            self.wait_stopped()
        finally:
            with suppress(OSError, ValueError, RuntimeError):
                control('config_end', token, timeout=2)

    def save(self, payload):
        interface = lan_address()
        settings = settings_request(payload, interface)
        with management_lock():
            stored, revision = self.configuration()
            if payload['revision'] != revision:
                raise Busy('The settings changed in another session. Refresh before saving.')
            # Keep gateway policy options that have no corresponding panel control.
            policy = dict(stored.get('telephony', {}), **settings['telephony'])
            settings['telephony'] = policy
            running = self.registered_service()
            root = self.directory.parent
            with tempfile.TemporaryDirectory(prefix='.mudi-voice-', dir=root) as work:
                staged = Path(work) / 'new'
                previous = Path(work) / 'previous'
                if self.directory.exists():
                    if self.directory.is_symlink():
                        raise ValueError('The configuration directory is unsafe.')
                    shutil.copytree(self.directory, staged, symlinks=True)
                render_configuration(staged, interface, settings)
                if running:
                    self.stop_idle()
                commit = False
                try:
                    if self.directory.exists():
                        self.directory.rename(previous)
                    staged.rename(self.directory)
                    commit = True
                    if running:
                        self.init_command('start')
                except BaseException:
                    if commit:
                        self.directory.rename(staged)
                    if previous.exists():
                        previous.rename(self.directory)
                    if running:
                        with suppress(OSError, subprocess.SubprocessError):
                            self.init_command('start')
                    raise
            self._contacts_cache = ({}, 0.)
        return {'message': 'Settings saved. The voice service is starting.' if running else 'Settings saved.'}

    def service(self, action):
        if action not in ('start', 'stop', 'enable', 'disable'):
            raise ValueError('Choose a supported service action.')
        messages = {'start': 'Voice startup requested.', 'stop': 'Voice service stopped.',
                    'enable': 'Voice will start automatically.', 'disable': 'Automatic voice startup disabled.'}
        with management_lock():
            if action in ('start', 'enable') and not (self.directory / 'lines.json').is_file():
                raise ValueError('Save your line settings before starting the voice service.')
            if action == 'stop':
                if self.registered_service():
                    self.stop_idle()
            elif action != 'start' or not self.registered_service():
                self.init_command(action)
        return {'message': messages[action]}

    def diagnostics(self):
        result = []
        try:
            validate_target()
        except (OSError, ValueError, RuntimeError):
            result.append({'name': 'Firmware and PCM files', 'status': 'attention',
                           'detail': 'Check the stock firmware build, modem readiness and installation bundle.'})
        else:
            result.append({'name': 'Firmware and PCM files', 'status': 'passed',
                           'detail': 'The installed kernel, modem catalogue and PCM files passed preflight.'})
        try:
            image = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Architecture}}', IMAGE],
                                   check=True, capture_output=True, text=True, timeout=4)
            available = image.stdout.strip() == 'arm64'
        except (OSError, subprocess.SubprocessError):
            available = False
        result.append({'name': 'Asterisk image', 'status': 'passed' if available else 'attention',
                       'detail': 'ARM64 image available.' if available else 'Run mudi7-voip build-asterisk over SSH.'})
        health = self.health()
        has_ami = bool(health.get('ami_connected'))
        result.append({'name': 'Asterisk control channel', 'status': 'passed' if has_ami else 'pending',
                       'detail': 'The call controller is connected.' if has_ami else 'Start the voice service to check AMI.'})
        try:
            with socket.create_connection(('127.0.0.1', 9092), timeout=1):
                pass
        except OSError:
            result.append({'name': 'Local PCM socket', 'status': 'pending', 'detail': 'Waiting for the voice service.'})
        else:
            result.append({'name': 'Local PCM socket', 'status': 'passed',
                           'detail': 'AudioSocket is listening. Dial 601 to test a complete audio round trip.'})
        return {'checks': result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'stop', 'enable', 'disable'))
    try:
        print(VoiceAdmin().service(parser.parse_args().action)['message'])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(f'VoIP: {error}') from None


if __name__ == '__main__':
    main()
