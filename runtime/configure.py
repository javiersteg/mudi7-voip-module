#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Generate private call routes and fresh SIP credentials on the router."""

import argparse
from contextlib import nullcontext
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile

from call_control import load_settings, telephony_settings
from owned_voice_routes import ROUTES

CONFIG = Path('/etc/mudi7-voip')
STATIC = Path(__file__).resolve().parent / 'asterisk'


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise ValueError(f'unsafe configuration directory: {path}')
    path.chmod(0o700)


def private_write(path, content):
    private_directory(path.parent)
    if path.is_symlink():
        raise ValueError(f'unsafe configuration symlink: {path}')
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.new-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def secrets_at(path, names):
    if path.is_symlink():
        raise ValueError('unsafe credential file')
    if path.exists():
        if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
            raise ValueError('credential file must belong to the operator and use mode 0600')
        values = json.loads(path.read_text())
        if set(values) != set(names) or not all(isinstance(value, str) and
                re.fullmatch(r'[A-Za-z0-9_-]{24,128}', value) for value in values.values()):
            raise ValueError('invalid existing credential file')
        return values
    values = {name: secrets.token_urlsafe(32) for name in names}
    private_write(path, json.dumps(values, indent=2) + '\n')
    return values


def lan_interface():
    payload = subprocess.check_output(['ubus', 'call', 'network.interface.lan', 'status'], text=True, timeout=6)
    lan = json.loads(payload)
    if lan.get('up') is not True or not lan.get('ipv4-address'):
        raise RuntimeError('the OpenWrt lan interface must be up with an IPv4 address')
    addresses = lan['ipv4-address']
    if len(addresses) != 1:
        raise RuntimeError('the OpenWrt lan interface must have one primary IPv4 subnet')
    row = addresses[0]
    address = ipaddress.IPv4Interface(f"{row['address']}/{row['mask']}")
    device = lan.get('l3_device') or lan.get('device')
    if not isinstance(device, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,15}', device):
        raise RuntimeError('the OpenWrt LAN device is unavailable')
    return address, device


def lan_address():
    return lan_interface()[0]


def pjsip_content(interface, accounts):
    lines = f'''[global]
type=global
user_agent=Mudi7-VoIP
endpoint_identifier_order=username,auth_username

[lan-udp]
type=transport
protocol=udp
bind={interface.ip}:5060
allow_reload=no
'''
    for user, password in accounts.items():
        name = next(name for name, line in ROUTES.items() if line['sip_user'] == user)
        lines += f'''
[{user}]
type=endpoint
transport=lan-udp
context=from-{name}
auth={user}-auth
aors={user}
disallow=all
allow=alaw,ulaw
direct_media=no
rtp_symmetric=yes
force_rport=yes
rewrite_contact=yes
media_address={interface.ip}
bind_rtp_to_media_address=yes
identify_by=username,auth_username
allow_subscribe=no
allow_transfer=no
deny=0.0.0.0/0
permit={interface.network}

[{user}-auth]
type=auth
auth_type=userpass
username={user}
password={password}

[{user}]
type=aor
max_contacts=4
remove_unavailable=yes
qualify_frequency=30
minimum_expiration=60
default_expiration=300
maximum_expiration=300
'''
    return lines


def extensions(accounts, ring_seconds):
    body = '''[general]
static=yes
writeprotect=yes

[diagnostics]
exten => 600,1,Answer()
 same => n,Echo()
 same => n,Hangup()
exten => 601,1,Answer()
 same => n,AudioSocket(00000000-0000-4000-8000-000000000601,127.0.0.1:9092)
 same => n,Hangup()

[mudi-incoming]
exten => s,1,AGI(agi://127.0.0.1:9093/incoming/${MUDI_SESSION})
 same => n,Hangup()

[mudi-cellular-ring]
'''
    for user in accounts:
        body += (f'exten => {user},1,Set(MUDI_CONTACTS=${{PJSIP_DIAL_CONTACTS({user})}})\n'
                 ' same => n,GotoIf($[${LEN(${MUDI_CONTACTS})} = 0]?done)\n'
                 f' same => n,Dial(${{MUDI_CONTACTS}},{ring_seconds})\n'
                 ' same => n(done),Hangup()\n')
    for name, route in ROUTES.items():
        if route['sip_user'] in accounts:
            body += (f'\n[from-{name}]\n'
                     'exten => 600,1,Goto(diagnostics,600,1)\n'
                     'exten => 601,1,Goto(diagnostics,601,1)\n'
                     f'exten => _X.,1,AGI(agi://127.0.0.1:9093/outgoing/{name})\n'
                     ' same => n,Hangup()\n'
                     f'exten => _+X.,1,AGI(agi://127.0.0.1:9093/outgoing/{name})\n'
                     ' same => n,Hangup()\n')
    return body


def build_settings(interface, *, sim2=False, country_code='', trunk_prefix='', ring_seconds=35,
                   directions=None, voice_policy=None):
    lan = interface.network
    if (not interface.ip.is_private or interface.ip.is_loopback or interface.ip.is_link_local or
            interface.ip in (lan.network_address, lan.broadcast_address) or lan.prefixlen < 8):
        raise ValueError('SIP must be bound to a private LAN IPv4 host address')
    settings = {'schema_version': 1, 'address': str(interface.ip), 'subnet': str(lan), 'lines': [],
                'call_control': {'incoming_mode': 'full', 'outgoing_enabled': True},
                'telephony': {'sim1_only': not sim2, 'default_country_code': country_code,
                              'national_trunk_prefix': trunk_prefix, 'incoming_ring_seconds': ring_seconds}}
    settings['telephony'].update(voice_policy or {})
    telephony_settings(settings)
    for name, route in ROUTES.items():
        enabled = name == 'sim1' or sim2
        line = {key: value for key, value in route.items() if key != 'vsid'}
        if directions is not None:
            line.update(incoming_enabled=directions[name]['incoming'], outgoing_enabled=directions[name]['outgoing'])
        settings['lines'].append(dict(line, name=name, sim_present=enabled,
                                     cellular_uplink_ready=enabled,
                                     owned_voice_experimental_sim2=name == 'sim2' and sim2))
    return settings


def render_configuration(directory, interface, settings):
    """Render managed Asterisk and gateway settings into a private directory."""
    private_directory(directory)
    stored = secrets_at(directory / 'sip-credentials.json', ('5801', '5802'))
    ami = secrets_at(directory / 'ami-secret.json', ('secret',))['secret']
    active = {line['sip_user']: stored[line['sip_user']] for line in settings['lines'] if line['sim_present']}
    ring_seconds = settings['telephony']['incoming_ring_seconds']
    private_write(directory / 'lines.json', json.dumps(settings, indent=2) + '\n')
    load_settings(directory / 'lines.json')
    private_write(directory / 'controller-credentials.json', json.dumps({
        'username': 'mudi-controller', 'secret': ami,
    }, indent=2) + '\n')
    asterisk = directory / 'asterisk'
    for item in sorted(STATIC.glob('*.conf')):
        private_write(asterisk / item.name, item.read_text())
    private_write(asterisk / 'pjsip.conf', pjsip_content(interface, active))
    private_write(asterisk / 'extensions.conf', extensions(active, ring_seconds))
    private_write(asterisk / 'manager.conf', f'''[general]
enabled=yes
port=5038
bindaddr=127.0.0.1
webenabled=no
allowmultiplelogin=no

[mudi-controller]
secret={ami}
deny=0.0.0.0/0.0.0.0
permit=127.0.0.1/255.255.255.255
read=call,reporting
write=originate,call
''')
    guide = (f'SIP server: {interface.ip}:5060/UDP\nMedia: G.711 PCMA/PCMU, RTP on LAN\n'
             'Use each username as its authentication ID. Do not share this file.\n\n')
    for user, password in active.items():
        guide += f'SIM {int(user[-1])}\nUsername: {user}\nPassword: {password}\n\n'
    private_write(directory / 'softphone.txt', guide)


def setup(directory, interface, *, sim2=False, country_code='', trunk_prefix='', ring_seconds=35):
    settings = build_settings(interface, sim2=sim2, country_code=country_code,
                              trunk_prefix=trunk_prefix, ring_seconds=ring_seconds)
    render_configuration(directory, interface, settings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config-dir', type=Path, default=CONFIG)
    parser.add_argument('--enable-sim2', action='store_true', help='opt into the second SIM voice route')
    parser.add_argument('--country-code', default='', help='optional country code for incoming caller ID')
    parser.add_argument('--trunk-prefix', default='', help='optional national prefix, such as 0')
    parser.add_argument('--ring-seconds', default=35, type=int, help='maximum SIP ring time, 5 to 180 seconds')
    args = parser.parse_args()
    from voice_admin import VoiceAdmin, management_lock
    system_config = args.config_dir.resolve() == CONFIG.resolve()
    with management_lock() if system_config else nullcontext():
        if system_config and VoiceAdmin().registered_service():
            parser.error('Stop the voice service while idle before reconfiguring from SSH.')
        setup(args.config_dir, lan_address(), sim2=args.enable_sim2, country_code=args.country_code,
              trunk_prefix=args.trunk_prefix, ring_seconds=args.ring_seconds)
    print(f'SIP credentials saved on the router to {args.config_dir / "softphone.txt"} (mode 0600)')


if __name__ == '__main__':
    main()
