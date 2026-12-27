#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Per-call worker connecting managed softphone media to an owned DSP graph."""

import argparse
from collections import Counter
import contextlib
import ctypes
import itertools
import json
import os
from pathlib import Path
import queue
import select
import signal
import socket
import struct
import sys
import threading
import time
import uuid

SOURCE = Path(__file__).resolve().parent
sys.path.insert(0, str(SOURCE.parent))
import owned_pcm_graph as graph
import owned_voice_graph as voice
import owned_ttr_metadata as ttr
from owned_audio_shared_dma import SharedAudioBuffer
from voice_diagnostics import DrainRejected, VoiceDiagnostics
from call_control import read_voice_calls
from call_control_client import control
from pcm_framing import (MicrophoneBuffer, PcmSignalStats, ringback_frame,
                         rx_record, RX_AUDIO, RX_ACTIVE, RX_END)
from pcm_rates import PcmRateConverter
from owned_voice_media import validate_start_calls
from owned_voice_routes import owner_route
from target import native_artifact
from trace_buffer import RecentList
from pcm_tick_budget import run_tick, drain_pending, service_idle_rx
from native_voice_setup import (timing_message, prepare_native_rate, prepare_first_native,
                                native_setup_settled, firmware_profile)

CALL_RESULT = {}
OWNED_IDS = {}
OWNED_BUFFER = None
OWNED_MAP = None
NATIVE_READY = threading.Event()
MEDIA_READY = threading.Event()
TIMING_READY = threading.Event()
NATIVE_EVIDENCE = {}
CONTROL_OPENED = False
ENDPOINT_RESULT = []
QTIMER = None
MANAGED_SESSION = None
MEDIA_SOCKET = None
MIC_AUDIO = None
MAXIMUM_CALL_SECONDS = 0
CONTROL_PREPARED = False
ACTIVE_DIAG = None
SIGNAL_CHECKPOINT = None
INITIAL_PCM_RATE = 8000
VOICE_VSID = voice.SIM1_VSID
LAYOUT = voice.audio_layout()
RESOURCE_ALLOCATION_ATTEMPTED = False
GET_CFG, GET_CFG_REPLY = 0x01001007, 0x02001000


class TrackedSharedBuffer(SharedAudioBuffer):
    def __init__(self, size):
        global OWNED_BUFFER
        super().__init__(max(size, LAYOUT['size']))
        OWNED_BUFFER = self


def send_rx_audio(data):
    MEDIA_SOCKET.sendall(rx_record(RX_AUDIO, data))


def observe_codec(media_id):
    """Never keep an earlier AMR announcement valid after a codec change."""
    NATIVE_EVIDENCE['media_id'] = hex(media_id)
    codecs = {0x10FC6: ('AMR-NB', 8000), 0x10FC7: ('AMR-WB', 16000)}
    if media_id not in codecs:
        MEDIA_READY.clear()
        NATIVE_READY.clear()
        for key in ('native_codec', 'media_amr_nb', 'media_observed_at'):
            NATIVE_EVIDENCE.pop(key, None)
        NATIVE_EVIDENCE['pcm_sample_rate'] = None
        return
    codec, rate = codecs[media_id]
    NATIVE_EVIDENCE.update(native_codec=codec, pcm_sample_rate=rate,
                           media_amr_nb=rate == 8000, media_observed_at=time.monotonic())
    MEDIA_READY.set()


def await_native_setup():
    """Retry only an explicitly refused DIAG drain, never dialing or DSP commands."""
    wait_started = time.monotonic()
    deadline = wait_started + 25
    next_drain = wait_started
    drains = refusals = 0
    CALL_RESULT.update(phase='native-setup', diag_startup_drains=0)
    while True:
        now = time.monotonic()
        CALL_RESULT['native_setup_wait_seconds'] = now - wait_started
        if MIC_AUDIO.closed.is_set():
            raise RuntimeError('SIP disconnected before native codec/timing arrived')
        if now >= deadline:
            if not MEDIA_READY.is_set():
                phase = 'unsupported-codec' if 'media_id' in NATIVE_EVIDENCE else 'missing-codec'
            elif not TIMING_READY.is_set():
                phase = 'missing-timing'
            else:
                phase = 'native-setup'
            CALL_RESULT['phase'] = phase
            raise RuntimeError('native codec/timing did not settle within 25s')
        if now >= next_drain and refusals < 3:
            CALL_RESULT['phase'] = 'diag-drain'
            try:
                ACTIVE_DIAG.drain_modem_diagnostics()
            except DrainRejected:
                refusals += 1
                CALL_RESULT['diag_drain_refusals'] = refusals
                if refusals == 3 and drains < 2:
                    raise
            else:
                drains += 1
                CALL_RESULT['diag_startup_drains'] = drains
            CALL_RESULT['phase'] = 'native-setup'
            next_drain = time.monotonic() + (.5 if drains < 2 else 1.)
            # Give the callback thread a turn after flushing buffered records.
        elif (MEDIA_READY.is_set() and TIMING_READY.is_set() and
              native_setup_settled(NATIVE_EVIDENCE, now, wait_started, drains)):
            return NATIVE_EVIDENCE['pcm_sample_rate']
        time.sleep(.05)


def stream_pcm(gpr):
    global SIGNAL_CHECKPOINT, CONTROL_PREPARED
    native_rate = await_native_setup()
    CALL_RESULT['phase'] = 'prepare'
    configured_rate = INITIAL_PCM_RATE
    if not CALL_RESULT.get('hlos_prepared'):
        configured_rate = prepare_first_native(gpr, OWNED_IDS, native_rate, CALL_RESULT)
        CONTROL_PREPARED = True
    b = OWNED_BUFFER
    if b is None or not b.shared or not OWNED_MAP:
        raise RuntimeError('owned prepared PCM page missing')
    if len(ENDPOINT_RESULT) != 2:
        raise RuntimeError('audio requires verified RAT peers')
    close_list = voice.graph_list(OWNED_IDS['tx_stream'], include_pp=True)
    if not CALL_RESULT.get('hlos_prepared'):
        raise RuntimeError('Linux PCM must be prepared before HLOS START')
    rate=NATIVE_EVIDENCE['pcm_sample_rate']
    prepare_native_rate(gpr, OWNED_IDS, configured_rate, rate, CALL_RESULT,
                        experimental_reprepare=False)
    frame_bytes=rate//50*2
    tx_converter=PcmRateConverter(8000,rate)
    rx_converter=PcmRateConverter(rate,8000)
    CALL_RESULT.update(native_codec=NATIVE_EVIDENCE['native_codec'],pcm_sample_rate=rate,
                       native_frame_bytes=frame_bytes,sip_sample_rate=8000,
                       initial_pcm_sample_rate=configured_rate,tx_slots=len(LAYOUT['tx']),rx_slots=len(LAYOUT['rx']),
                       conversion_backend=tx_converter.backend)
    if MIC_AUDIO.closed.is_set() or NATIVE_EVIDENCE.get('pcm_sample_rate') != rate:
        raise RuntimeError('SIP ended or native codec changed before START')
    CALL_RESULT['phase'] = 'start'
    gpr.command(graph.START, close_list)
    CALL_RESULT['hlos_started'] = True
    CALL_RESULT['phase'] = 'stream'
    # DIAG delivery is buffered: the previous capture proved native START0
    # on every container, but ENABLE arrived at the host only during DeInit.
    # Use GPR completions for buffer ownership; retain DIAG ENABLE as audit
    # evidence, never as a claim that the far end heard the audio.
    CALL_RESULT['native_enable_seen_before_pcm'] = NATIVE_READY.is_set()
    # Drain the separately owned RX endpoint so its container cannot block
    # the native decoder/mailbox while TX runs. Native VS mailbox memory is
    # never addressed: both slots lie in this process's prepared DMA buffer.
    rx_tokens = {}
    signals={name:PcmSignalStats() for name in ('sip_microphone','native_tx','native_rx','sip_speaker')}
    timing={'write_wait_max_ms':0.,'conversion_max_ms':0.,'producer_late_max_ms':0.,
            'rx_drain_max_ms':0.,'dma_write_max_ms':0.,'gpr_send_max_ms':0.,
            'timeline_frames_skipped':0,'timeline_recoveries':0,
            'rx_pump_max_ms':0.,'rx_metadata_read_max_ms':0.,'rx_pcm_read_max_ms':0.,
            'rx_socket_send_max_ms':0.,'rx_requeue_max_ms':0.,'rx_processing_max_ms':0.,
            'rx_completion_max_ms':0.,'rx_budget_deferrals':0,'rx_completed_in_budget':0,
            'ttr_lead_min_us':None}
    # Referenced by the final report even if the producer exits abnormally.
    CALL_RESULT['signals']={}
    CALL_RESULT['producer_timing']=timing
    microphone_startup = dict(MIC_AUDIO.counters)
    active_started = None
    active_frozen = False
    last_rx_arrival = None
    if MANAGED_SESSION:
        CALL_RESULT['microphone_startup'] = microphone_startup

    def checkpoint(*, active_end_reason=None):
        nonlocal active_frozen
        if not active_frozen:
            CALL_RESULT['microphone_active'] = {
                key: value - microphone_startup.get(key, 0)
                for key, value in dict(MIC_AUDIO.counters).items()}
            # Keep the existing lifetime timing object intact. A terminal READ
            # can wait for the controller while microphone PCM still arrives;
            # that cleanup interval is not an active-media scheduling failure.
            CALL_RESULT['producer_timing_active'] = dict(timing)
            CALL_RESULT['active_duration_seconds'] = (
                max(0., time.monotonic()-active_started) if active_started is not None else 0.)
            if active_end_reason is not None:
                CALL_RESULT['active_end_reason'] = active_end_reason
                active_frozen = True
                if active_started is not None:
                    try:
                        MEDIA_SOCKET.sendall(rx_record(RX_END, struct.pack('!d', time.monotonic())))
                    except OSError as error:
                        CALL_RESULT['rx_end_event_error'] = str(error)
        CALL_RESULT['signals'].update((name,stats.snapshot()) for name,stats in signals.items())
        CALL_RESULT.update(pcm_rx_peak=signals['native_rx'].peak,
                           pcm_rx_nonzero_samples=signals['native_rx'].nonzero,
                           pcm_rx_rms=signals['native_rx'].snapshot()['rms'])
        CALL_RESULT['rx_signal_state']=(
            'nonzero-pcm-observed' if signals['native_rx'].nonzero else
            'zero-pcm-only' if signals['native_rx'].frames>=250 else 'insufficient-observation')
    SIGNAL_CHECKPOINT=checkpoint

    def queue_rx(offset):
        md_offset=LAYOUT['rx_metadata'][LAYOUT['rx'].index(offset)]
        md = (b.physical + md_offset, 0, OWNED_MAP, 512)
        token = gpr.send(OWNED_IDS['rd'], graph.READ,
            graph.words(b.physical + offset, 0, OWNED_MAP, frame_bytes, *md))
        rx_tokens[token] = offset

    def consume_rx(message):
        nonlocal last_rx_arrival
        source, token, opcode, data = message
        gpr.pending.remove(message)
        gpr.tokens.discard(token)
        offset = rx_tokens.pop(token)
        if opcode != graph.READ_DONE or len(data) != 56:
            raise RuntimeError('owned RX completion differs')
        values = struct.unpack('<14I', data)
        md_offset=LAYOUT['rx_metadata'][LAYOUT['rx'].index(offset)]
        expected_md = (0, b.physical + md_offset, 0, OWNED_MAP)
        if (values[:4] != (0, b.physical + offset, 0, OWNED_MAP) or values[4] != frame_bytes or
                values[9:13] != expected_md or not 0 <= values[13] <= 512):
            # A remote hangup can return a short/cancelled buffer before
            # AudioSocket EOF. Keep its wire values and ask the exact
            # controller owner; never read it as PCM or accept foreign DMA.
            terminal=dict(source=hex(source),token=token,words=list(values),
                          expected_address=b.physical+offset,expected_map=OWNED_MAP,
                          observed_at=time.monotonic())
            CALL_RESULT.setdefault('non_audio_rx_completions',[]).append(terminal)
            if values[1:4]==(b.physical+offset,0,OWNED_MAP) and 0<=values[4]<=frame_bytes:
                # The modem can cancel READ before the next two CLCC polls
                # establish remote hangup. Do not recycle this buffer; wait
                # a bounded interval for that independent ownership witness.
                checkpoint(active_end_reason='owned-rx-terminal-completion')
                deadline=time.monotonic()+2.5
                ended=False
                while True:
                    ended=control('status',MANAGED_SESSION).get('ended') is True
                    if ended or MIC_AUDIO.closed.is_set() or time.monotonic()>=deadline:break
                    time.sleep(.1)
                terminal['controller_ended']=ended
                if ended or MIC_AUDIO.closed.is_set():
                    MIC_AUDIO.closed.set()
                    CALL_RESULT['media_end']='owned-rx-return-after-hangup'
                    return
            raise RuntimeError('owned RX buffer/status differs')
        if values[5] or values[6] or values[13]:
            before=time.monotonic()
            metadata=b.read(md_offset, values[13]) if values[13] else b''
            timing['rx_metadata_read_max_ms']=max(timing['rx_metadata_read_max_ms'],(time.monotonic()-before)*1000)
            CALL_RESULT.setdefault('rx_timing', RecentList(128)).append(dict(
                timestamp_us=values[5]+(values[6]<<32), flags=hex(values[7]),
                metadata_hex=metadata.hex(),
                counter_us=QTIMER.mudi_counter_us()))
        CALL_RESULT['pcm_rx_completions'] = CALL_RESULT.get('pcm_rx_completions', 0) + 1
        arrival=time.monotonic()
        if last_rx_arrival is not None:
            gap_ms=max(0.,(arrival-last_rx_arrival)*1000)
            timing['rx_arrival_gap_max_ms']=max(timing.get('rx_arrival_gap_max_ms',0.),gap_ms)
            bucket=next((limit for limit in (25,50,100,200,400) if gap_ms<=limit),'over400')
            key='rx_arrival_gap_le_'+str(bucket)+'_ms'
            timing[key]=timing.get(key,0)+1
        last_rx_arrival=arrival
        CALL_RESULT['pcm_rx_bytes'] = CALL_RESULT.get('pcm_rx_bytes', 0) + values[4]
        if values[4] % 2:
            raise RuntimeError('owned RX PCM has an odd byte length')
        before=time.monotonic()
        data = b.read(offset, values[4])
        timing['rx_pcm_read_max_ms']=max(timing['rx_pcm_read_max_ms'],(time.monotonic()-before)*1000)
        # DMA is no longer referenced: data and any metadata are Python byte
        # copies, and all ownership/status checks above have passed. Return
        # this slot before conversion or a potentially slow local socket send.
        if not MIC_AUDIO.closed.is_set():
            before=time.monotonic()
            queue_rx(offset)
            timing['rx_requeue_max_ms']=max(timing['rx_requeue_max_ms'],(time.monotonic()-before)*1000)
        before=time.monotonic()
        signals['native_rx'].add(data)
        converted=None
        if not MIC_AUDIO.closed.is_set():
            converted=rx_converter.convert(data)
            signals['sip_speaker'].add(converted)
        timing['rx_processing_max_ms']=max(timing['rx_processing_max_ms'],(time.monotonic()-before)*1000)
        if converted is not None:
            before=time.monotonic()
            try:send_rx_audio(converted)
            except (BrokenPipeError,ConnectionResetError):
                # The SIP owner already closed its media socket. CLOSE
                # will return any remaining owned DSP buffers below.
                MIC_AUDIO.closed.set()
            finally:
                timing['rx_socket_send_max_ms']=max(timing['rx_socket_send_max_ms'],(time.monotonic()-before)*1000)

    def drain_rx(*, deadline=None):
        drain_started=time.monotonic()
        def eligible(message):
            return message[0] == OWNED_IDS['rd'] and message[1] in rx_tokens
        def measured_consume(message):
            before=time.monotonic()
            try:consume_rx(message)
            finally:
                timing['rx_completion_max_ms']=max(timing['rx_completion_max_ms'],(time.monotonic()-before)*1000)
        completed,deferred=drain_pending(gpr.pending,eligible,measured_consume,
            deadline=deadline,limit=len(LAYOUT['rx']),clock=time.monotonic)
        # Recycle known completions before draining more tracking/TX events.
        # A full event burst used to exhaust the budget while all decoder
        # destinations remained in pending, leaving no free RX buffer.
        if completed<len(LAYOUT['rx']) and (deadline is None or time.monotonic()<deadline):
            pump_started=time.monotonic()
            pumped=gpr.pump(limit=4, deadline=deadline)
            timing['rx_pump_max_ms']=max(timing['rx_pump_max_ms'],(time.monotonic()-pump_started)*1000)
            timing['gpr_packets_pumped']=timing.get('gpr_packets_pumped',0)+pumped
            extra,deferred=drain_pending(gpr.pending,eligible,measured_consume,
                deadline=deadline,limit=len(LAYOUT['rx'])-completed,clock=time.monotonic)
            completed+=extra
        timing['rx_completed_in_budget']+=completed
        if deferred:timing['rx_budget_deferrals']+=1
        timing['rx_drain_max_ms']=max(timing['rx_drain_max_ms'],(time.monotonic()-drain_started)*1000)

    for offset in LAYOUT['rx']:
        queue_rx(offset)
    started = time.monotonic()
    first_ttr = None
    if QTIMER is not None:
        refs = NATIVE_EVIDENCE.get('timing_references')
        if not refs or refs['vfr_mode'] != 0 or refs['cycle_us'] != 20000:
            raise RuntimeError('native software VFR/20ms timing not observed')
        now = QTIMER.mudi_counter_us()
        first_ttr, reference, age = ttr.first_delivery(now, refs['tx_reference_low'])
        CALL_RESULT['ttr_schedule'] = dict(counter_now_us=now, first_ttr_us=first_ttr,
            native_reference_us=reference, reference_age_us=age, frame_us=20000,
            lead_us=first_ttr-now, clock_source='cntvct_el0/cntfrq_el0')
    count = 0
    tx_tokens = {}

    def complete_tx(offset):
        nonlocal count, active_started
        token = tx_tokens.pop(offset)
        wait_started=time.monotonic()
        opcode, payload = gpr.wait(OWNED_IDS['wr'], token, graph.WRITE, timeout=2)
        timing['write_wait_max_ms']=max(timing['write_wait_max_ms'],(time.monotonic()-wait_started)*1000)
        md_offset=LAYOUT['tx_metadata'][LAYOUT['tx'].index(offset)]
        expected_md = (b.physical+md_offset, 0, OWNED_MAP, 0)
        if opcode != graph.WRITE_DONE or len(payload) != 32 or struct.unpack('<8I', payload) != (
                b.physical + offset, 0, OWNED_MAP, 0, *expected_md):
            raise RuntimeError('owned voice PCM write completion mismatch')
        count += 1
        CALL_RESULT['pcm_frames_consumed'] = count
        if count == 1:
            active_started = time.monotonic()
        # Mark media active only after the first validated DMA completion.
        if count == 1:
            MEDIA_SOCKET.sendall(rx_record(RX_ACTIVE, struct.pack('!d', time.monotonic())))

    def submit_frame(submitted,frame):
        # Slot ownership follows submissions, independent of skipped times.
        offset = LAYOUT['tx'][submitted%len(LAYOUT['tx'])]
        if offset in tx_tokens:
            complete_tx(offset)
        microphone = MIC_AUDIO.pop()
        signals['sip_microphone'].add(microphone)
        convert_started=time.monotonic()
        input_pcm=tx_converter.convert(microphone)
        timing['conversion_max_ms']=max(timing['conversion_max_ms'],(time.monotonic()-convert_started)*1000)
        signals['native_tx'].add(input_pcm)
        if len(input_pcm) != frame_bytes:raise RuntimeError('native PCM frame length differs')
        dma_started=time.monotonic()
        b.write(offset, input_pcm)
        timing['dma_write_max_ms']=max(timing['dma_write_max_ms'],(time.monotonic()-dma_started)*1000)
        md_words = (0, 0, 0, 0)
        if QTIMER is not None:
            now=QTIMER.mudi_counter_us()
            frame,delivery,skipped=ttr.next_delivery(first_ttr,frame,now)
            if skipped:
                timing['timeline_frames_skipped']+=skipped
                timing['timeline_recoveries']+=1
            lead=delivery-now
            timing['ttr_lead_min_us']=lead if timing['ttr_lead_min_us'] is None else min(lead,timing['ttr_lead_min_us'])
            md_offset = LAYOUT['tx_metadata'][submitted%len(LAYOUT['tx'])]
            tracking_token = submitted+1
            b.write(md_offset, ttr.metadata(delivery, tracking_token))
            gpr.ttr_submitted[tracking_token] = delivery
            if len(gpr.ttr_submitted)>512:
                raise RuntimeError('metadata tracking stalled for over 512 outstanding submissions')
            md_words = (b.physical+md_offset, 0, OWNED_MAP, ttr.SIZE)
        send_started=time.monotonic()
        token = gpr.send(OWNED_IDS['wr'], graph.WRITE,
            graph.words(b.physical + offset, 0, OWNED_MAP, frame_bytes, 0, 0, 0x10, *md_words))
        timing['gpr_send_max_ms']=max(timing['gpr_send_max_ms'],(time.monotonic()-send_started)*1000)
        tx_tokens[offset] = token
        gpr.ttr_commands[tracking_token] = token
        CALL_RESULT['pcm_frames_submitted'] = submitted + 1
        return frame, started + (frame + 1) * .02

    frame = 0
    for submitted in itertools.count():
        if MAXIMUM_CALL_SECONDS and time.monotonic()-started>=MAXIMUM_CALL_SECONDS:
            CALL_RESULT['media_end']='configured-duration-limit'
            break
        if MIC_AUDIO.closed.is_set():
            break
        if NATIVE_EVIDENCE.get('pcm_sample_rate') != rate:
            raise RuntimeError('native codec changed during active PCM; close for renegotiation')
        # Give TX its existing 20 ms deadline before spending any spare time
        # on RX. Deferred completions retain their token and owned DMA slot.
        frame,next_tick=run_tick(lambda:submit_frame(submitted,frame),drain_rx)
        if MIC_AUDIO.closed.is_set():break
        idle_passes=service_idle_rx(next_tick,drain_rx,
            lambda timeout:bool(select.select([gpr.fd],[],[],timeout)[0]))
        timing['rx_idle_service_passes']=timing.get('rx_idle_service_passes',0)+idle_passes
        # A cancelled READ may have waited for independent remote-hangup
        # confirmation inside this idle pass. Its elapsed cleanup time is
        # not a cadence failure, and no more PCM may be submitted afterward.
        if MIC_AUDIO.closed.is_set():break
        delay = next_tick - time.monotonic()
        timing['producer_late_max_ms']=max(timing['producer_late_max_ms'],max(0,-delay*1000))
        if frame%50==0 or delay<-.2:checkpoint()
        if delay > 0:
            time.sleep(delay)
        elif delay < -.2:
            raise RuntimeError('PCM producer fell behind the 20 ms cadence')
        frame+=1
    for offset in list(tx_tokens):
        if MIC_AUDIO.closed.is_set():break
        complete_tx(offset)
        drain_rx()
    if MIC_AUDIO.closed.is_set():
        CALL_RESULT.setdefault('media_end','sip-disconnected')
        CALL_RESULT['tx_slots_pending_at_close']=len(tx_tokens)
    # DIAG mask restoration belongs to the outer lifetime, also on failure.
    CALL_RESULT.update(pcm_bytes=count*frame_bytes, pcm_duration_seconds=count*.02)
    checkpoint(active_end_reason='pcm-loop-ended')


def managed_call(gpr):
    """Open before ATA/ATD, then first PREPARE at the observed native rate."""
    try:
        if len(ENDPOINT_RESULT) != 2:
            raise RuntimeError('both native RAT peer identities are required')
        CALL_RESULT['prepare_policy'] = 'native-first'
        MEDIA_READY.clear(); TIMING_READY.clear(); NATIVE_EVIDENCE.clear()
        CALL_RESULT['phase'] = 'call-setup'
        response = control('ready', MANAGED_SESSION)
        if response.get('rx_only') is not False:
            raise RuntimeError('controller did not authorize full media')
        CALL_RESULT['managed_direction'] = response['direction']
        CALL_RESULT['phase'] = 'await-answer'
        deadline = time.monotonic()+90
        progress_frame=0
        next_status=0
        status={}
        while time.monotonic() < deadline and not MIC_AUDIO.closed.is_set():
            if time.monotonic()>=next_status:
                status = control('status', MANAGED_SESSION)
                next_status=time.monotonic()+.2
            if status.get('ended'):
                raise RuntimeError(status.get('error') or 'cellular setup ended')
            if status.get('active'):
                CALL_RESULT['answered'] = True
                stream_pcm(gpr)
                break
            # A local tone is admitted only after CLCC reports alerting;
            # it stops before native PCM starts when the call is answered.
            if response['direction']=='outgoing' and status.get('alerting'):
                send_rx_audio(ringback_frame(progress_frame))
                progress_frame+=1
                CALL_RESULT['ringback_frames']=progress_frame
            MIC_AUDIO.closed.wait(.02)
        else:
            raise RuntimeError('cellular answer timed out or SIP disconnected')
    except Exception:
        stage = CALL_RESULT.get('phase', 'unspecified')
        CALL_RESULT['failure_stage'] = stage
        if not MIC_AUDIO.closed.is_set():
            with contextlib.suppress(Exception):
                control('media_failed', MANAGED_SESSION, failure_stage=stage)
        raise
    finally:
        if SIGNAL_CHECKPOINT is not None:SIGNAL_CHECKPOINT()
        control('release', MANAGED_SESSION)
        CALL_RESULT['managed_released'] = True
        time.sleep(.8)


def interrupted(*_):
    raise RuntimeError('interrupted; unwind owned voice graph')


class ControlGpr(graph.Gpr):
    def __init__(self, fd):
        super().__init__(fd)
        self.ttr_submitted = {}
        self.ttr_commands = {}
        self.data_log=RecentList(256)
        CALL_RESULT['recent_data_transactions']=self.data_log

    def handle_event(self, packet):
        source, token, opcode, payload = packet
        if opcode != ttr.TRACKING_EVENT:
            return False
        try:
            if source != OWNED_IDS['wr'] or (token and token not in self.tokens and token not in self.ttr_commands.values()):
                raise RuntimeError('metadata tracking event has a foreign GPR source/token')
            event = ttr.tracking_event(payload, OWNED_IDS['wr'], OWNED_IDS['tx_stream'], self.ttr_submitted, self.port)
        except (ValueError, RuntimeError) as error:
            # Preserve the rejected wire data before CLOSE, without accepting
            # the event or relaxing the source/token/owned-module checks.
            rejected=dict(source=hex(source), token=token, opcode=hex(opcode),
                          payload_bytes=len(payload),
                          owned_wr=hex(OWNED_IDS['wr']),
                          owned_base=hex(OWNED_IDS['tx_stream']),
                          client_port=hex(self.port),
                          submitted_count=len(self.ttr_submitted),
                          observed_at=time.monotonic(), error=str(error))
            CALL_RESULT.setdefault('rejected_tracking_events',[]).append(rejected)
            self.log.append(dict(rejected_metadata_tracking=rejected))
            raise
        event['observed_at'] = time.monotonic()
        self.ttr_submitted.pop(event['token'])
        self.ttr_commands.pop(event['token'],None)
        CALL_RESULT.setdefault('ttr_tracking_events', RecentList(128)).append(event)
        CALL_RESULT['ttr_tracking_event_count']=CALL_RESULT.get('ttr_tracking_event_count',0)+1
        if event['client_cancel_drop']:
            CALL_RESULT['client_cancel_drops']=CALL_RESULT.get('client_cancel_drops',0)+1
        return True

    def record(self, entry):
        # Keep every transaction for offline audit; avoid terminal I/O per
        # 20 ms data frame in the producer's timing loop.
        if entry.get('send') in ('0x400100a', '0x400100b') or entry.get('reply') in ('0x5001004', '0x5001005'):
            self.data_log.append(entry)
            return
        super().record(entry)

    def send(self, destination, opcode, payload=b''):
        if opcode == GET_CFG and destination in (
                OWNED_IDS.get('tx_mailbox'), OWNED_IDS.get('rx_mailbox')):
            return super().send(destination, opcode, payload)
        if opcode == graph.WRITE and destination == OWNED_IDS.get('wr'):
            return super().send(destination, opcode, payload)
        if opcode == graph.READ and destination == OWNED_IDS.get('rd'):
            return super().send(destination, opcode, payload)
        if destination != graph.APM or opcode not in (
                graph.GET_STATE, graph.MAP, graph.OPEN, graph.CLOSE, graph.UNMAP,
                graph.SET_CFG, graph.PREPARE, graph.START, graph.STOP):
            raise RuntimeError('command is outside the owned voice graph command set')
        return super().send(destination, opcode, payload)

    def command(self, opcode, payload=b'', destination=graph.APM):
        global OWNED_MAP, CONTROL_OPENED, CONTROL_PREPARED
        if opcode == graph.STOP and (
                CALL_RESULT.get('hlos_prepared') is not True or CALL_RESULT.get('hlos_started') or
                CALL_RESULT.get('pcm_frames_submitted') or
                payload != voice.graph_list(OWNED_IDS['tx_stream'],include_pp=True)):
            raise RuntimeError('STOP is limited to the never-started, prepared private graph')
        reply = super().command(opcode, payload, destination)
        if opcode == graph.MAP:
            OWNED_MAP = struct.unpack('<I', reply[1])[0]
        if opcode == graph.OPEN:
            CONTROL_OPENED = True
            try:
                self.after_open()
            except Exception as error:
                # OPEN already succeeded. A rejected later SET_CFG must not
                # look like OPEN rejection to the generic cleanup helper.
                raise RuntimeError('post-OPEN setup failed: ' + str(error)) from error
        return reply

    def after_open(self):
        global CONTROL_PREPARED
        # Allow native VCPM -> VS graph-open delivery before owned CLOSE.
        time.sleep(1)
        self.command(graph.SET_CFG, graph.apm_payload(b''.join(
            voice.rat_frame_duration(OWNED_IDS[name]) for name in ('tx_rat', 'rx_rat'))))
        for name in ('tx_mailbox', 'rx_mailbox'):
            miid = OWNED_IDS[name]
            pid = 0x08001085  # Mailbox peer identity parameter.
            token = self.send(miid, GET_CFG,
                graph.apm_payload(graph.param(miid, pid, graph.words(0))))
            op, data = self.wait(miid, token, GET_CFG, response=GET_CFG_REPLY)
            if op != GET_CFG_REPLY or len(data) not in (24, 28):
                raise RuntimeError('mailbox HW endpoint query response differs')
            status, got_miid, got_pid, size, error, value = struct.unpack_from('<6I', data)
            if (status, got_miid, got_pid, size, error) != (0, miid, pid, 4, 0):
                raise RuntimeError('mailbox HW endpoint query failed')
            ENDPOINT_RESULT.append(dict(module=name, miid=hex(miid),
                parameter=hex(pid), value=hex(value), status=status))
            expected = OWNED_IDS['tx_rat' if name == 'tx_mailbox' else 'rx_rat']
            if value != expected:
                raise RuntimeError('mailbox identity does not match its owned RAT peer')
        managed_call(self)


def main(state):
    global VOICE_VSID, ACTIVE_DIAG, INITIAL_PCM_RATE, MAXIMUM_CALL_SECONDS
    global RESOURCE_ALLOCATION_ATTEMPTED, QTIMER, MANAGED_SESSION, MEDIA_SOCKET, MIC_AUDIO
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupted)
    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument('--managed-session', required=True, type=uuid.UUID)
    arguments.add_argument('--media-fd', required=True, type=int)
    arguments.add_argument('--initial-pcm-rate', type=int, choices=(8000,16000), default=8000)
    arguments.add_argument('--maximum-call-seconds', type=int, default=0)
    args = arguments.parse_args()
    native_profile = firmware_profile()
    CALL_RESULT['firmware_profile'] = native_profile['name']
    INITIAL_PCM_RATE = args.initial_pcm_rate
    if not 0 <= args.maximum_call_seconds <= 86400:
        raise ValueError('invalid call duration limit')
    MAXIMUM_CALL_SECONDS = args.maximum_call_seconds
    MANAGED_SESSION = str(args.managed_session)
    owner = control('status', MANAGED_SESSION)
    route = owner_route(owner)
    VOICE_VSID = route['vsid']
    validate_start_calls(read_voice_calls(route['at_sub_id']), owner)
    QTIMER = ctypes.CDLL(str(native_artifact('pcm/qtimer_read.so')))
    for name in ('mudi_counter_us', 'mudi_counter_ticks', 'mudi_counter_frequency'):
        getattr(QTIMER, name).restype = ctypes.c_uint64
    if QTIMER.mudi_counter_frequency() != 19200000 or not QTIMER.mudi_counter_us():
        raise RuntimeError('counter frequency/read differs from the qualified platform')

    def open_payload(*ids):
        OWNED_IDS.update(voice.identifiers(*ids))
        OWNED_IDS.update(tx_rat=ids[0]+17, rx_rat=ids[0]+18)
        return voice.graph_open(*ids, include_tty=True, include_rat=True, include_pp=True,
                                pp_perf_mode=2, vsid=VOICE_VSID)

    stop = threading.Event()
    counts = Counter()
    callback_errors = []
    result = {}
    MEDIA_SOCKET = socket.socket(fileno=args.media_fd)
    MEDIA_SOCKET.settimeout(.2)
    MIC_AUDIO = MicrophoneBuffer(MEDIA_SOCKET)

    def drain(diag):
        try:
            while not stop.is_set() or not diag.queue.empty():
                try:
                    packet = diag.queue.get(timeout=.05)
                except queue.Empty:
                    continue
                counts['setup_records'] += 1
                if len(packet) >= 18 and packet[0] == 0x99:
                    width, nargs = packet[2] >> 4, packet[2] & 15
                    wire = struct.unpack_from('<I', packet, 12)[0]
                    # QSR4 compacts arguments to any width; these native
                    # setup messages use three bytes, not a C integer size.
                    if 1 <= width <= 8 and 18 + width*nargs <= len(packet):
                        values = [int.from_bytes(packet[18+n*width:18+(n+1)*width], 'little')
                                  for n in range(nargs)]
                        # Bounded scalar setup evidence, using the masks
                        # already required for codec/VFR. No voice payload.
                        if wire in native_profile['scoped'] or wire in native_profile['unscoped'] or wire==native_profile['media']:
                            CALL_RESULT.setdefault('native_setup_messages',RecentList(32)).append(
                                dict(wire=hex(wire),values=values,observed_at=time.monotonic()))
                        if wire == native_profile['media'] and len(values)==1:
                            observe_codec(values[0])
                            if not MEDIA_READY.is_set():
                                continue
                        refs=timing_message(wire,values,VOICE_VSID,time.monotonic(),
                                            QTIMER.mudi_counter_us() if QTIMER else None,native_profile)
                        old_refs=NATIVE_EVIDENCE.get('timing_references',{})
                        if refs and (refs['vsid_matched'] or not old_refs.get('vsid_matched')):
                            NATIVE_EVIDENCE['timing_references']=refs
                            TIMING_READY.set()
                        if wire == native_profile['enable'] and values == [0x132BF, 0, 0x20]:
                            NATIVE_EVIDENCE['enable_response_zero'] = True
                            NATIVE_EVIDENCE['enable_observed_at'] = time.monotonic()
                        if all(NATIVE_EVIDENCE.get(k) for k in
                               ('native_codec', 'enable_response_zero')):
                            NATIVE_READY.set()
        except Exception as error:
            callback_errors.append(str(error))

    try:
        with contextlib.redirect_stdout(sys.stderr), VoiceDiagnostics() as diag:
            ACTIVE_DIAG = diag
            worker = threading.Thread(target=drain, args=(diag,), daemon=True)
            worker.start()
            try:
                diag.configure_voice()
                RESOURCE_ALLOCATION_ATTEMPTED = True
                result = graph.run_owned_graph(open_payload, lambda sg: voice.graph_list(sg, include_pp=True),
                                               TrackedSharedBuffer, ControlGpr)
                time.sleep(2)
            finally:
                try:
                    diag.quiet()
                except Exception as error:
                    callback_errors.append('quiet masks: '+str(error))
                diag.close()
                stop.set()
                worker.join(timeout=3)
                result['diag'] = diag.stats()
                result['diag_counters'] = dict(diag.counters)
                if worker.is_alive():
                    callback_errors.append('diagnostic callback worker still running')
    except Exception as error:
        result['error'] = str(error)
    finally:
        MIC_AUDIO.closed.set()
        try:
            MEDIA_SOCKET.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        MEDIA_SOCKET.close()
        MIC_AUDIO.reader.join(timeout=1)
    if callback_errors:
        result['callback_errors'] = callback_errors
    parameters = result.get('open_parameter_results', [])
    result.update(graph_opened=CONTROL_OPENED, resource_allocation_attempted=RESOURCE_ALLOCATION_ATTEMPTED,
                  audio_started=bool(CALL_RESULT.get('hlos_started')), native_setup=NATIVE_EVIDENCE,
                  endpoint_queries=ENDPOINT_RESULT, parser=dict(counts), call=CALL_RESULT,
                  managed_session=MANAGED_SESSION, microphone=dict(MIC_AUDIO.counters))
    valid = (not any(key in result for key in ('error', 'callback_errors')) and
             len(parameters) == 7 and all(row['error'] == 0 for row in parameters) and
             all(result.get(key) is True for key in ('graph_opened', 'graph_closed',
                  'buffer_unmapped', 'dma_unshared', 'endpoint_restored')) and
             result.get('diag', {}).get('dropped_callback_chunks') == 0 and
             CALL_RESULT.get('pcm_frames_consumed', 0) > 0 and
             CALL_RESULT.get('answered') is True and CALL_RESULT.get('managed_released') is True)
    result['control_verified'] = valid
    (state / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    return 0 if valid else 2


if __name__ == '__main__':
    state = Path(os.environ['MUDI_VOICE_STATE'])
    try:
        result = main(state)
    except Exception as error:
        if RESOURCE_ALLOCATION_ATTEMPTED:
            raise
        (state / 'result.json').write_text(json.dumps({
            'control_verified': False, 'resource_allocation_attempted': False,
            'error': {'type': type(error).__name__, 'message': str(error)},
        }, indent=2) + '\n')
        result = 2
    raise SystemExit(result)
