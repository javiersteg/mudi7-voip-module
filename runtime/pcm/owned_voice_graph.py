#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Offline candidate for an owned SIM 1 voice graph; not a verified TX backend.

The four tags, VSID, module types and port conventions are recovered contracts.
Their combination into this minimal four-subgraph topology is experimental.
No existing native MIID is addressed. This file performs no router access.
"""
import json
import struct
from owned_pcm_graph import APM, apm_payload, param, prop, words

SIM1_VSID = 0x11C05000
SIM2_VSID = 0x11DC5000


def audio_layout():
    """Eight TX/eight RX slots; preserve the OPEN page at 8192..12287.

    Spare decoder destinations absorb host scheduling bursts. Completed RX
    is returned immediately; these slots are not an extra playout delay.
    """
    return dict(size=28672,tx=(0,1024,2048,3072,12288,13312,14336,15360),
                tx_metadata=(4096,4352,4608,4864,16384,16640,16896,17152),
                rx=(5120,6144,18432,19456,20480,21504,22528,23552),
                rx_metadata=(7168,7680,17408,17920,24576,25088,25600,26112),
                open=(8192,12288))


def identifiers(sg, container, wr, rd):
    if (container, wr, rd) != (sg + 1, sg + 2, sg + 3):
        raise ValueError('expected contiguous fresh graph identifiers')
    ids = dict(tx_stream=sg, tx_container=container, wr=wr, rd=rd,
               tx_mailbox_sg=sg+4, rx_mailbox_sg=sg+5, rx_stream=sg+6,
               rx_container=sg+7, encoder=sg+8, decoder=sg+9,
               tx_mailbox=sg+10, rx_mailbox=sg+11)
    if any(not 0x7D000000 <= i <= 0x7DFFFFFF for i in ids.values()):
        raise ValueError('all identifiers must be owned by this graph')
    return ids


def graph_open(sg, container, wr, rd, *, include_tty=False, include_rat=False,
               include_pp=False, pp_perf_mode=2, vsid=SIM1_VSID):
    if type(vsid) is not int or vsid not in (SIM1_VSID, SIM2_VSID):
        raise ValueError('only recovered native subscription VSIDs are allowed')
    if pp_perf_mode not in (1, 2):
        raise ValueError('only native low-power/low-latency performance modes are valid')
    i = identifiers(sg, container, wr, rd)
    if include_tty:
        i.update(ctm_tx=sg+12, lte_tx=sg+13, lte_rx=sg+14,
                 ctm_rx=sg+15, one_x_rx=sg+16)
        if max(i.values()) > 0x7DFFFFFF:
            raise ValueError('TTY identifiers exceed the owned graph range')
    if include_rat:
        if not include_tty:
            raise ValueError('RAT candidate requires the complete stream tags')
        i.update(tx_rat=sg+17, rx_rat=sg+18)
        if max(i.values()) > 0x7DFFFFFF:
            raise ValueError('RAT identifiers exceed the owned graph range')
    if include_pp:
        if not include_rat:
            raise ValueError('PP candidate requires real RAT endpoint identities')
        i.update(tx_pp_sg=sg+19, rx_pp_sg=sg+20,
                 tx_pp_container=sg+21, rx_pp_container=sg+22)
        if max(i.values()) > 0x7DFFFFFF:
            raise ValueError('PP identifiers exceed the owned graph range')
    tx_modules = ((0x07001000, wr), (0x07001008, i['encoder']))
    rx_modules = ((0x07001009, i['decoder']), (0x07001001, rd))
    tx_tags = ((0x08001177, i['encoder']),)
    rx_tags = ((0x0800117B, i['decoder']),)
    if include_tty:
        # Matching static AMDB + native wrappers select RX=0 and TX=1.
        tx_modules = ((0x07001000, wr), (0x07001089, i['ctm_tx']),
                      (0x07001095, i['lte_tx']), (0x07001008, i['encoder']))
        rx_modules = ((0x07001009, i['decoder']), (0x07001096, i['lte_rx']),
                      (0x07001088, i['ctm_rx']), (0x07001074, i['one_x_rx']),
                      (0x07001001, rd))
        tx_tags += ((0x080011E1, i['ctm_tx']), (0x0800117A, i['lte_tx']))
        rx_tags += ((0x0800117E, i['lte_rx']), (0x080011E2, i['ctm_rx']),
                    (0x080011E3, i['one_x_rx']))
    if include_rat:
        # RAT implements the module-instance-info intent expressly for mailbox.
        tx_modules = tx_modules[:1] + ((0x07001041, i['tx_rat']),) + tx_modules[1:]
        rx_modules = rx_modules[:-1] + ((0x07001041, i['rx_rat']),) + rx_modules[-1:]
    groups = ((i['tx_stream'], 1, i['tx_container'],
               tx_modules, tx_tags),
              (i['tx_mailbox_sg'], 1, i['tx_container'],
               ((0x07001056, i['tx_mailbox']),), ((0x08001178, i['tx_mailbox']),)),
              (i['rx_mailbox_sg'], 2, i['rx_container'],
               ((0x07001057, i['rx_mailbox']),), ((0x0800117C, i['rx_mailbox']),)),
              (i['rx_stream'], 2, i['rx_container'],
               rx_modules, rx_tags))
    if include_pp:
        # Keep native codec/TTY/mailboxes in stream containers; put the
        # Linux PCM endpoints and real timer modules in separate PP containers.
        groups = ((i['tx_pp_sg'], 1, i['tx_pp_container'], tx_modules[:2], ()),
                  (i['tx_stream'], 1, i['tx_container'], tx_modules[2:], tx_tags),
                  groups[1], groups[2],
                  (i['rx_stream'], 2, i['rx_container'], rx_modules[:-2], rx_tags),
                  (i['rx_pp_sg'], 2, i['rx_pp_container'], rx_modules[-2:], ()))
    subgraphs = list(dict.fromkeys((g, direction) for g, direction, *_ in groups))
    sg_cfg = words(len(subgraphs)) + b''.join(words(g, 4) + b''.join((
        prop(0x0800100E, words(pp_perf_mode if include_pp and
             g in (i['tx_pp_sg'], i['rx_pp_sg']) else 2)),
        prop(0x0800100F, words(direction)),
        prop(0x08001010, words(3)), prop(0x080010CC, words(vsid))))
        for g, direction in subgraphs)
    containers = [(i['tx_container'], 1, 0x0B001001),
                  (i['rx_container'], 1, 0x0B001001)]
    if include_pp:
        containers += [(i['tx_pp_container'], 2, 0x0B001001),
                       (i['rx_pp_container'], 2, 0x0B001001)]
    cont_cfg = words(len(containers)) + b''.join(words(c, 4) + b''.join((
        prop(0x08001011, words(1, container_type)),
        prop(0x08001012, words(position)), prop(0x08001013, words(16384)),
        prop(0x08001014, words(0xFFFFFFFF))))
        for c, position, container_type in containers)
    modules = words(len(groups)) + b''.join(words(g, c, len(mods)) +
        b''.join(words(mid, miid) for mid, miid in mods)
        for g, _, c, mods, *_ in groups)
    counts = tuple((m, 1, 1) for _, m in tx_modules+rx_modules) + (
              (i['tx_mailbox'], 1, 0), (i['rx_mailbox'], 0, 1))
    ports = words(len(counts)) + b''.join(words(m, 1) + prop(0x08001015, words(ins, outs))
                              for m, ins, outs in counts)
    tx_chain = [m for _, m in tx_modules] + [i['tx_mailbox']]
    rx_chain = [i['rx_mailbox']] + [m for _, m in rx_modules]
    links = [(a, 1, b, 2) for chain in (tx_chain, rx_chain)
             for a, b in zip(chain, chain[1:])]
    connections = words(len(links)) + b''.join(words(*link) for link in links)
    tagged_groups = [g for g in groups if g[4]]
    tags = words(len(tagged_groups)) + b''.join(words(g, 1) +
        prop(0x080011B2, words(len(tags)) + b''.join(words(*tag) for tag in tags))
        for g, _, _, _, tags in tagged_groups)
    configs = b''.join(param(APM, pid, data) for pid, data in (
        (0x08001001, sg_cfg), (0x08001000, cont_cfg),
        (0x08001002, modules), (0x08001003, ports),
        (0x08001004, connections)))
    if include_rat:
        # Only identities, not fabricated DSP drift pointers. Framework delivers
        # OPEN/CLOSE to both real module instances. Control port IDs are local
        # to their modules and distinct from RAT's three fixed input ports.
        controls = words(2) + b''.join(
            words(i[r], 0x80000001, i[m], 0x80000001, 1) +
            prop(0x08001062, words(1, 0x08001089))
            for r, m in (('tx_rat', 'tx_mailbox'), ('rx_rat', 'rx_mailbox')))
        configs += param(APM, 0x08001061, controls)
    configs += param(4, 0x08001162, tags)
    if len(configs) > 4096:
        raise ValueError('candidate exceeds the owned command page')
    return apm_payload(configs)


def rat_media_format(miid, sample_rate=8000):
    """Recovered RAT parameter: mono S16/Q15, channel FRONT_CENTER."""
    if sample_rate not in (8000,16000):raise ValueError('unsupported native PCM rate')
    body = struct.pack('<IHHIIHH', sample_rate, 16, 15, 1, 1, 3, 0)
    return param(miid, 0x080010D0, body)


def rat_frame_duration(miid):
    """20 ms scalar consumed by the original RAT, before its media format.

    Native dc96e2b4 handles a00104e as a 4-byte duration at instance+0x78;
    dc1b09f4 uses it to raise the PCM threshold. No pointer/event is supplied.
    """
    return param(miid, 0x0A00104E, words(20000))


def pcm_input_format(wr, sample_rate=8000):
    """Native packed PCM candidate for the Linux-facing WR format API.

    The original RAT needs unpacked CAPI PCM; direct interleaved input was
    rejected. WR's public 09001000 parser accepts only interleaved PCM. The
    native offload branch da8df83c accepts 09001011, also emitted by da8e2850.
    It uses the same packed PCM layout and container conversion. This still
    requires live format-propagation verification. Mono sample bytes agree.
    """
    if sample_rate not in (8000,16000):raise ValueError('unsupported native PCM rate')
    body = struct.pack('<IHBBHHHH', sample_rate, 16, 1, 2, 16, 15, 1, 1) + b'\x03\0\0\0'
    return apm_payload(param(wr, 0x0800100C, words(1, 0x09001011, 17) + body))


def graph_list(sg, *, include_pp=False):
    ids = [sg, sg+4, sg+5, sg+6]
    if include_pp:
        ids += [sg+19, sg+20]
    return apm_payload(param(APM, 0x08001005, words(len(ids), *ids)))
