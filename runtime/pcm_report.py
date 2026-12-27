#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Summarize one local PCM attempt. Also runs standalone on v0.2.0-beta.1."""
import json
import os
from pathlib import Path
import stat


ROOT = Path('/tmp/mudi7-voip/sessions')
LIMIT = 2 * 1024 * 1024
FAILURE_LABELS = {
    'unspecified': 'cellular PCM failed; see the session audio report',
    'call-setup': 'Cellular call setup failed',
    'await-answer': 'Call ended before active voice',
    'diag-drain': 'Modem diagnostic drain failed',
    'native-setup': 'Native audio setup did not settle',
    'missing-codec': 'No native codec observed',
    'unsupported-codec': 'Unsupported native codec observed',
    'missing-timing': 'No valid native timing observed',
    'prepare': 'PCM preparation failed',
    'start': 'PCM start failed',
    'stream': 'PCM stream failed',
}


def _object(value):
    return value if isinstance(value, dict) else {}


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else None


def _label(value, choices):
    return value if isinstance(value, str) and value in choices else None


def _legacy_hint(result, call):
    # Older workers stored free text, sometimes wrapped in a post-OPEN error.
    # Only output fixed categories. Never copy text, paths or scalar traces.
    error = result.get('error')
    message = _object(error).get('message') if isinstance(error, dict) else error
    if not isinstance(message, str):
        return None
    if 'ATD did not return OK' in message:
        return 'dial-not-acknowledged'
    if 'ATA did not return OK' in message:
        return 'answer-not-acknowledged'
    if 'native codec/timing not observed' in message:
        if call.get('diag_startup_drain_error'):
            return 'native-timeout-with-drain-error'
        return 'native-timeout'
    if 'SIP disconnected' in message:
        return 'sip-ended-or-answer-timeout'
    if 'Unsupported DSP message catalogue' in message:
        return 'unsupported-catalogue'
    return 'unclassified'


def summarize(result, media):
    call = _object(result.get('call'))
    native = _object(result.get('native_setup'))
    timing = _object(native.get('timing_references'))
    socket = _object(media.get('audiosocket_counters'))
    stage = _label(call.get('failure_stage'), FAILURE_LABELS)
    hint = _legacy_hint(result, call)
    rate = native.get('pcm_sample_rate')
    return {
        'worker_report': bool(result),
        'media_report': bool(media),
        'profile': _label(call.get('firmware_profile'), ('RG650V-EU', 'RG650V-NA')),
        'direction': _label(call.get('managed_direction'), ('incoming', 'outgoing')),
        'failure_stage': stage,
        'error_hint': None if stage and hint == 'unclassified' else hint,
        'graph_opened': result.get('graph_opened') is True,
        'answer_observed': call.get('answered') is True,
        'diag_drains': _count(call.get('diag_startup_drains')),
        'diag_refusals': _count(call.get('diag_drain_refusals')),
        'diag_callback_error': bool(result.get('callback_errors')),
        'diag_dropped_chunks': _count(_object(result.get('diag')).get('dropped_callback_chunks')),
        'media_id_observed': 'media_id' in native,
        'codec': _label(native.get('native_codec'), ('AMR-NB', 'AMR-WB'))
                 if type(rate) is int and rate in (8000, 16000) else None,
        'vfr_20ms': timing.get('vfr_mode') == 0 and timing.get('cycle_us') == 20000,
        'prepared': call.get('hlos_prepared') is True,
        'started': call.get('hlos_started') is True,
        'tx_completions': _count(call.get('pcm_frames_consumed')),
        'rx_completions': _count(call.get('pcm_rx_completions')),
        'sip_pcm_messages': _count(socket.get('sip_pcm_messages')),
        'peer_hangup': _count(socket.get('peer_hangup')),
        'peer_disconnected': _count(socket.get('peer_disconnected')),
        'rx_stream_error': bool(media.get('rx_stream_error')),
        'media_error': bool(media.get('error')),
        'control_verified': result.get('control_verified') is True,
        'cleanup_confirmed': media.get('cleanup_confirmed') if type(media.get('cleanup_confirmed')) is bool else None,
    }


def _read(directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT:
            raise ValueError('invalid report')
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError('oversize report')
    report = json.loads(data)
    if not isinstance(report, dict):
        raise ValueError('invalid report')
    return report


def latest(root=ROOT):
    # Never substitute a previous completed call for a newer incomplete one.
    try:
        if root.is_symlink():
            return {'status': 'unavailable'}
        candidates = [p for p in root.glob('owned-voice-*') if not p.is_symlink() and p.is_dir()]
        if not candidates:
            return {'status': 'no-session'}
        path = max(candidates, key=lambda p: p.stat().st_mtime_ns)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            result = _read(fd, 'result.json')
            media = _read(fd, 'media.json')
        finally:
            os.close(fd)
        if not (result or media):
            return {'status': 'incomplete'}
        return {'status': 'available' if result and media else 'incomplete',
                **summarize(result, media)}
    except (OSError, ValueError, RecursionError):
        return {'status': 'unavailable'}


if __name__ == '__main__':
    print(json.dumps(latest(), indent=2))
