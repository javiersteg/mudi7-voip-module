# SPDX-License-Identifier: MIT
"""Scalar setup messages and pre-START rate changes for the owned voice graph.

The message addresses and layouts come from the original RG650V QDB. This
module neither accesses native mailbox memory nor invents a VFR reference.
"""
import hashlib
from pathlib import Path
import owned_pcm_graph as graph
import owned_voice_graph as voice


# Firmware-specific diagnostic catalogue identifiers for audio timing and codec selection.
QDB_PATH = Path('/firmware/image/pinnacles/qdsp6m.qdb')
FIRMWARE_PROFILES = {
    '9298e9a9ddf00b5968cd4316b71786ee7735f2bbaf4067bf1cb0aa749fbe2450': {
        'name': 'RG650V-EU',
        'scoped': frozenset((0xd9eece2c, 0xd9eecf80, 0xd9eed0f4, 0xda899530, 0xda8996b4)),
        'unscoped': {0xd9eea3f8: 4, 0xd9eea2e4: 6, 0xd9eea47c: 6},
        'media': 0xd9eea68c, 'enable': 0xda896ad0,
    },
    '6720e8065dc2a10142dc4699bd55869ebec1d55b33e1bdb856b24619eb4de2c9': {
        'name': 'RG650V-NA',
        'scoped': frozenset((0xd9cdaa04, 0xd9cdab58, 0xd9cdaccc, 0xda5f4fec, 0xda5f5170)),
        'unscoped': {0xd9cd7fd0: 4, 0xd9cd7ebc: 6, 0xd9cd8054: 6},
        'media': 0xd9cd8264, 'enable': 0xda5f2584,
    },
}


def firmware_profile(path=QDB_PATH):
    """Read the immutable modem catalogue once per worker, with bounded memory."""
    if path.is_symlink() or not path.is_file():
        raise RuntimeError('DSP message catalogue is missing or unsafe')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    fingerprint = digest.hexdigest()
    profile = FIRMWARE_PROFILES.get(fingerprint)
    if profile is None:
        raise RuntimeError('Unsupported DSP message catalogue; audio setup refused')
    return dict(profile, sha256=fingerprint)


def timing_message(wire, values, vsid, observed_at, counter_us, profile):
    """Return a validated, real soft-VFR/20 ms reference, or no match.

    Unscoped messages are only a fallback within the controller's single
    cellular ownership lease. Callers must prefer a VSID-matched message.
    """
    scoped_ids, unscoped_ids = profile['scoped'], profile['unscoped']
    if wire in scoped_ids:
        if len(values) != 6 or values[1] != vsid:
            return None
        mode, tx, rx, cycle = values[2:6]
        scoped = True
    elif wire in unscoped_ids and len(values) == unscoped_ids[wire]:
        tx, rx, mode, cycle_ms = values[:4]
        cycle = cycle_ms * 1000
        scoped = False
    else:
        return None
    if (mode != 0 or cycle != 20000 or
            not all(type(v) is int and 0 < v < 2**32 for v in (tx, rx))):
        return None
    return dict(vfr_mode=mode, tx_reference_low=tx, rx_reference_low=rx,
                cycle_us=cycle, observed_at=observed_at, counter_us=counter_us,
                source=hex(wire), vsid_matched=scoped)


def reprepare_rate(gpr, ids, initial_rate, native_rate, report):
    """Re-propagate formats before START; never while PCM DMA is in flight.

    Merely SET_CFG after PREPARE previously left RX silent. STOP puts the
    owned subgraphs back into the state where PREPARE propagates their media
    formats. All commands address precisely the same private graph IDs.
    There is at most one such transition in a call, with normal CLOSE on
    any rejected/ambiguous command. No native graph IDs or call AT commands.
    """
    if native_rate not in (8000, 16000) or initial_rate not in (8000, 16000):
        raise ValueError('only recovered AMR NB/WB PCM rates are supported')
    if native_rate == initial_rate:
        return False
    if (report.get('hlos_prepared') is not True or report.get('hlos_started') or
            report.get('pcm_frames_submitted') or report.get('rate_reprepare')):
        raise RuntimeError('rate reprepare requires a prepared, never-started owned graph')
    report['rate_reprepare'] = dict(from_hz=initial_rate, to_hz=native_rate,
                                    stop_acknowledged=False, prepare_acknowledged=False)
    change = report['rate_reprepare']
    payload = voice.graph_list(ids['tx_stream'], include_pp=True)
    gpr.command(graph.STOP, payload)
    change['stop_acknowledged'] = True
    gpr.command(graph.SET_CFG, graph.apm_payload(b''.join(
        voice.rat_media_format(ids[n], native_rate) for n in ('tx_rat', 'rx_rat'))))
    gpr.command(graph.SET_CFG, voice.pcm_input_format(ids['wr'], native_rate))
    gpr.command(graph.PREPARE, payload)
    change['prepare_acknowledged'] = True
    return True


def prepare_native_rate(gpr, ids, initial_rate, native_rate, report, *, experimental_reprepare=False):
    """Admit matching production rates; mismatch reprepare is laboratory-only.

    A real r3 call returned only zero PCM despite STOP/PREPARE ACKs. Do not
    interrupt the voice stream automatically based on those ACKs. Production
    cancels setup through normal cleanup rather than declaring silent media ready.
    """
    if initial_rate not in (8000,16000) or native_rate not in (8000,16000):
        raise ValueError('only recovered AMR NB/WB PCM rates are supported')
    if initial_rate == native_rate:return False
    if not experimental_reprepare:
        report['rate_mismatch']={'prepared_hz':initial_rate,'native_hz':native_rate,
                                 'automatic_reprepare':False}
        raise RuntimeError('Native PCM rate '+str(native_rate)+' Hz differs from prepared '+
                           str(initial_rate)+' Hz; automatic rate reprepare is not voice-validated')
    return reprepare_rate(gpr,ids,initial_rate,native_rate,report)


def prepare_first_native(gpr, ids, native_rate, report):
    """First PREPARE at the observed codec rate; never STOP an existing stream."""
    if type(native_rate) is not int or native_rate not in (8000,16000):
        raise ValueError('only recovered AMR NB/WB PCM rates are supported')
    if report.get('hlos_prepared') or report.get('hlos_started') or report.get('pcm_frames_submitted'):
        raise RuntimeError('native-first setup requires an unprepared, never-started owned graph')
    report['native_first_prepare']={'native_hz':native_rate,'prepare_acknowledged':False}
    gpr.command(graph.SET_CFG,graph.apm_payload(b''.join(
        voice.rat_media_format(ids[n],native_rate) for n in ('tx_rat','rx_rat'))))
    gpr.command(graph.SET_CFG,voice.pcm_input_format(ids['wr'],native_rate))
    gpr.command(graph.PREPARE,voice.graph_list(ids['tx_stream'],include_pp=True))
    report['native_first_prepare']['prepare_acknowledged']=True
    report['hlos_prepared']=True
    return native_rate


def native_setup_settled(evidence, now, barrier_started, drains):
    """Allow answer-time codec updates to cross the modem DIAG buffer first.

    A successful drain is not itself a fresh codec witness. Keep the observed
    codec, wait at least one second after answer, perform two real drains and
    require 400 ms without a codec announcement. Never manufacture a rate.
    """
    observed=evidence.get('media_observed_at')
    return (drains>=2 and now-barrier_started>=1. and
            type(observed) in (int,float) and now-observed>=.4 and
            evidence.get('pcm_sample_rate') in (8000,16000))
