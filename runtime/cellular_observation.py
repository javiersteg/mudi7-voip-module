# SPDX-License-Identifier: MIT
"""Small, read-only per-call RAT/IMS observations, without subscriber IDs."""
import json
import re
import subprocess
import time

COMMANDS=('AT+QNWINFO','AT+QIMSCFG="ims_status"')


def query_status(command,subscription):
    if command not in COMMANDS or type(subscription) is not int or subscription not in (1,2):
        raise ValueError('only selected-subscription radio status queries are allowed')
    payload=json.dumps({'cmd':command,'timeout':1,'sub_id':subscription})
    result=subprocess.run(['ubus','call','modem.CPU.AT','get_result_AT',payload],
                          capture_output=True,text=True,timeout=3,check=True)
    data=json.loads(result.stdout)
    if not data.get('channel_status'):raise RuntimeError('AT status unavailable')
    return data.get('data','')


def observe(subscription,*,query=query_status,stopped=lambda:False):
    row={'monotonic':time.monotonic(),'at_sub_id':subscription}
    for command in COMMANDS:
        if stopped():break
        key='network' if command==COMMANDS[0] else 'ims'
        try:
            data=query(command,subscription)
            if not re.search(r'(?m)^\s*OK\s*$',data):raise RuntimeError('incomplete radio status')
            if key=='network':
                # Exclude operator IDs, cell IDs, phone numbers and addresses.
                technologies=re.findall(r'(?m)^\s*\+QNWINFO:\s*"([A-Z0-9 /-]{1,32})"',data)
                row['technologies']=technologies
                row['lte_present']=any('LTE' in t for t in technologies)
            else:
                match=re.search(r'\+QIMSCFG:\s*"ims_status"\s*,\s*([0-9, ]+)',data)
                values=[int(x.strip()) for x in match[1].split(',')] if match else []
                if len(values)!=6:raise RuntimeError('unsupported IMS status layout')
                row['ims_status_codes']=values
                row['ims_registered']=values[2]==2
                row['ims_voice_available']=values[4]==2
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as error:
            row[key+'_error']=type(error).__name__
    return row
