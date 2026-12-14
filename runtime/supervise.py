#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Start the LAN-only Asterisk container, FastAGI and AudioSocket as one service."""

import argparse
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time

from call_control_client import control
from configure import CONFIG, lan_address, private_directory
from modem_at import at
from owned_voice_media import preflight

ROOT = Path(__file__).resolve().parent
RAM = Path('/tmp/mudi7-voip')
CONTAINER = 'mudi7-voip-asterisk'
IMAGE = 'mudi7-voip-asterisk:22'
SERVICE_ID = 'org.mudi7.voip.community'
SUPERVISOR_LOCK = RAM / 'supervisor.lock'
STOP = threading.Event()


def docker(*arguments, **kwargs):
    return subprocess.run(['docker', *arguments], timeout=20, **kwargs)


def owned_container():
    result = docker('inspect', '--format', '{{index .Config.Labels "org.mudi7.service"}}', CONTAINER,
                    capture_output=True, text=True)
    if result.returncode:
        return False
    if result.stdout.strip() != SERVICE_ID:
        raise RuntimeError('the Asterisk container name is already in use')
    return True


def ready():
    ready_status = control('health', None)
    if not ready_status.get('ami_connected') or not ready_status.get('backend_tx_verified'):
        raise RuntimeError('the call controller is waiting for Asterisk or the PCM backend')
    with socket.create_connection(('127.0.0.1', 9092), timeout=1):
        pass
    return ready_status


def check_local():
    preflight()
    configured = json.loads((CONFIG / 'lines.json').read_text())
    interface = lan_address()
    if (str(interface.ip), str(interface.network)) != (configured['address'], configured['subnet']):
        raise RuntimeError('LAN address changed; rerun the configuration before starting the service')
    result = docker('image', 'inspect', '--format', '{{.Architecture}}', IMAGE,
                    check=True, capture_output=True, text=True)
    if result.stdout.strip() != 'arm64':
        raise RuntimeError('build or load the ARM64 Asterisk image first')
    for line in configured['lines']:
        if line['sim_present']:
            from call_control import AT_OK
            if not AT_OK.search(at('AT+CLCC', line['at_sub_id'])):
                raise RuntimeError('cellular call status unavailable for ' + line['name'])
    return ipaddress.IPv4Address(configured['address'])


def stop_child(child, timeout):
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        print('service process did not complete normal shutdown', file=sys.stderr, flush=True)


def run():
    os.umask(0o077)
    private_directory(RAM)
    with SUPERVISOR_LOCK.open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        supervise_voice()


def supervise_voice():
    for event in (signal.SIGTERM, signal.SIGINT):
        signal.signal(event, lambda *_: STOP.set())
    # procd can start the service before Docker, LAN or firmware are ready.
    deadline = time.monotonic() + 100
    while not STOP.is_set():
        try:
            address = check_local()
            break
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError('startup readiness check failed: ' + str(error)) from error
            STOP.wait(3)
    else:
        return
    if owned_container():
        docker('stop', '--time', '5', CONTAINER, check=True, stdout=subprocess.DEVNULL)
    processes = []
    try:
        processes.append(subprocess.Popen(['docker', 'run', '--pull=never', '--rm', '--name', CONTAINER,
            '--label', 'org.mudi7.service=' + SERVICE_ID, '--network', 'host', '--log-driver', 'none',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--read-only', '--pids-limit', '128',
            '--ulimit', 'nofile=1024:1024',
            '--tmpfs', '/var/run/asterisk:rw,noexec,nosuid,nodev,size=2m',
            '--tmpfs', '/var/lib/mudi-registrations:rw,noexec,nosuid,nodev,size=2m',
            '-v', str(CONFIG / 'asterisk') + ':/etc/asterisk:ro', IMAGE]))
        processes.append(subprocess.Popen([sys.executable, '-B', str(ROOT / 'call_control.py'),
                                           '--experimental-owned-voice']))
        processes.append(subprocess.Popen([sys.executable, '-B', str(ROOT / 'pcm_service.py')]))
        deadline = time.monotonic() + 35
        while not STOP.is_set():
            if any(child.poll() is not None for child in processes):
                raise RuntimeError('a voice service exited during startup')
            try:
                ready()
            except (OSError, ValueError, RuntimeError):
                if time.monotonic() >= deadline:
                    raise RuntimeError('Asterisk, FastAGI and AudioSocket did not become ready')
                STOP.wait(1)
            else:
                print(f'Mudi 7 voice ready on {address}:5060/UDP', flush=True)
                break
        while not STOP.wait(2):
            if any(child.poll() is not None for child in processes):
                raise RuntimeError('a voice service exited unexpectedly')
    finally:
        for child, timeout in reversed(list(zip(processes[1:], (15, 75)))):
            stop_child(child, timeout)
        if owned_container():
            docker('stop', '--time', '5', CONTAINER, stdout=subprocess.DEVNULL)
        if processes:
            stop_child(processes[0], 5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'status', 'preflight'))
    args = parser.parse_args()
    if args.action == 'run':
        run()
    elif args.action == 'preflight':
        print(f'Compatible runtime ready on LAN {check_local()}')
    else:
        status = ready()
        print(json.dumps({
            'asterisk': 'connected', 'audio_backend': 'qualified',
            'call_active': bool(status.get('session')),
            'call_log': status.get('call_history_storage'),
        }, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
