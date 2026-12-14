# SPDX-License-Identifier: MIT
"""Pinned RG650V subscription routes; SIM2 is an explicit laboratory opt-in.

UBUS sub_id is one-based. Zero preserves the modem's current AT selection and
must not be used to identify a physical card. DIAG radio IDs and VSIDs belong
to separate namespaces. SIM2 AT/RX, PCM graph and audible TX tones were observed on the target.
Human bidirectional Android voice and WAN continuity still require acceptance
before the opt-in becomes a default.
"""

ROUTES = {
    'sim1': dict(sip_user='5801', at_sub_id=1, diag_radio_id=1,
                 diag_rx_flags=8, vsid=0x11C05000),
    'sim2': dict(sip_user='5802', at_sub_id=2, diag_radio_id=2,
                 diag_rx_flags=8, vsid=0x11DC5000),
}


def mapped_route(line):
    name = line.get('name')
    route = ROUTES.get(name)
    if not route or line.get('sim_present') is not True:
        return None
    if name == 'sim2' and line.get('owned_voice_experimental_sim2') is not True:
        return None
    if any(type(line.get(key)) is not type(value) or line[key] != value
           for key, value in route.items() if key != 'vsid'):
        return None
    return dict(route)


def owner_route(owner):
    route = ROUTES.get(owner.get('line'))
    if not route or type(owner.get('at_sub_id')) is not int or owner['at_sub_id'] != route['at_sub_id']:
        raise RuntimeError('controller subscription does not match the pinned voice route')
    return dict(route)
