# SPDX-License-Identifier: AGPL-3.0-only
"""Bounded AT call-control requests via the router's native subscription API."""

import json
import re
import subprocess

CALL_COMMAND = re.compile(r'AT(?:\+CLCC|A|H|D\+?[0-9]{3,15};)\Z')


def at(command, subscription):
    if type(subscription) is not int or subscription not in (1, 2):
        raise ValueError('explicit UBUS subscription 1 or 2 required')
    if not CALL_COMMAND.fullmatch(command):
        raise ValueError('only call status, answer, dial and hangup are supported')
    payload = json.dumps({'cmd': command, 'timeout': 3, 'sub_id': subscription})
    result = subprocess.run(['ubus', 'call', 'modem.CPU.AT', 'get_result_AT', payload],
                            capture_output=True, text=True, timeout=8, check=True)
    data = json.loads(result.stdout)
    if not data.get('channel_status') or not isinstance(data.get('data'), str):
        raise RuntimeError('AT channel unavailable for the selected SIM')
    return data['data']
