"""Saturated RX work cannot run ahead of TX; deferrals retain owned buffers."""
from collections import Counter
import importlib
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / 'runtime/pcm')]
from pcm_tick_budget import drain_pending, run_tick, service_idle_rx


class Clock:
    def __init__(self):
        self.now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Budget(unittest.TestCase):
    def test_burst_preserves_unconsumed_tokens_and_never_consumes_foreign_completions(self):
        clock = Clock()
        pending = [('owned', token) for token in range(4)] + [('foreign', 99)]
        tokens = set(range(4))
        consumed = []

        def receive(*, deadline):
            def consume(message):
                pending.remove(message)
                tokens.remove(message[1])
                consumed.append(message[1])
                clock.sleep(.006)
            return drain_pending(pending, lambda message: message[0] == 'owned', consume,
                                 deadline=deadline, clock=clock.monotonic)

        transmitted = []

        def transmit():
            transmitted.append(clock.now)
            clock.sleep(.001)
            return 0, 100.020

        self.assertEqual(run_tick(transmit, receive), (0, 100.020))
        self.assertEqual(transmitted, [100.0])
        self.assertEqual(consumed, [0, 1, 2])
        self.assertEqual(tokens, {3})
        self.assertEqual(pending, [('owned', 3), ('foreign', 99)])
        receive(deadline=100.04)
        self.assertEqual(consumed, [0, 1, 2, 3])
        self.assertEqual(pending, [('foreign', 99)])

    def test_expired_budget_performs_no_owned_operation(self):
        pending = [('owned', 1)]
        def forbidden(_):
            self.fail('No DMA completion may be consumed after the RX budget')
        self.assertEqual(drain_pending(pending, lambda _: True, forbidden, deadline=1,
                                       clock=lambda: 1), (0, 1))
        self.assertEqual(pending, [('owned', 1)])


class IdleService(unittest.TestCase):
    def test_late_rx_arrival_is_serviced_before_next_tx_without_waiting_for_tick(self):
        now=[100.001];arrivals=[100.010,100.017];consumed=[]
        def wait(timeout):
            if arrivals and arrivals[0]<now[0]+timeout:
                now[0]=arrivals.pop(0);return True
            now[0]+=timeout;return False
        def receive(*,deadline):
            self.assertLess(now[0],deadline);consumed.append(now[0]);now[0]+=.0002
        count=service_idle_rx(100.020,receive,wait,clock=lambda:now[0])
        self.assertEqual(count,2);self.assertEqual(consumed,[100.010,100.017])
        self.assertAlmostEqual(now[0],100.018)
    def test_continuous_peer_traffic_is_bounded_and_expired_budget_performs_no_io(self):
        calls=[]
        self.assertEqual(service_idle_rx(1,lambda **kw:calls.append(kw),lambda t:True,clock=lambda:0),8)
        self.assertEqual(len(calls),8)
        self.assertEqual(service_idle_rx(1,lambda **kw:self.fail(),lambda t:self.fail(),clock=lambda:1),0)


class WorkerScheduling(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        with patch.dict(os.environ, {'MUDI_VOICE_STATE': cls.directory.name}):
            cls.worker = importlib.import_module('owned_voice_worker')

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_native_first_setup_does_not_prepare_before_controller_ready(self):
        worker=self.worker;events=[];report={};closed=threading.Event()
        class Gpr:
            def command(self,*args):raise AssertionError('no provisional PREPARE or format')
        def control(action,owner):
            events.append(action)
            return {'rx_only':False,'direction':'incoming'} if action=='ready' else {'active':True}
        def inject(gpr):
            events.append('first-native-prepare-and-audio')
            self.assertFalse(worker.MEDIA_READY.is_set())
            self.assertEqual(worker.NATIVE_EVIDENCE,{})
            self.assertNotIn('hlos_prepared',report)
        with patch.multiple(worker,ENDPOINT_RESULT=[{},{}],
                            CALL_RESULT=report,MANAGED_SESSION='owned-session',
                            MIC_AUDIO=type('Mic',(),{'closed':closed})(),
                            NATIVE_EVIDENCE={'pcm_sample_rate':8000},SIGNAL_CHECKPOINT=None), \
             patch.object(worker,'control',side_effect=control), \
             patch.object(worker,'stream_pcm',side_effect=inject):
            worker.MEDIA_READY.set();worker.TIMING_READY.set()
            worker.managed_call(Gpr())
        self.assertEqual(events,['ready','status','first-native-prepare-and-audio','release'])
        self.assertEqual(report['prepare_policy'],'native-first')

    def simulate(self, fault=None, with_ttr=True, mutate_requeued_dma=False, framed_rx=True, answer_codec_update=False):
        worker = self.worker
        clock = Clock()
        ids = {'tx_stream': 0x7D010000, 'wr': 0x7D010002, 'rd': 0x7D010003,
               'tx_rat':0x7D010011,'rx_rat':0x7D010012}
        layout = worker.voice.audio_layout()
        pcm = struct.pack('<160h', *([1000] * 160))
        read_offsets = []
        map_id = 7

        class Buffer:
            physical = 0x88C00000
            shared = True

            def __init__(self):
                self.contents = {offset: bytearray(pcm) for offset in layout['rx']}

            def read(self, offset, length):
                if length == 0:
                    raise AssertionError('Zero-byte metadata must not trigger DMA synchronization')
                read_offsets.append(offset)
                clock.sleep(.006)
                return bytes(self.contents[offset][:length])

            def write(self, offset, data):
                pass

        buffer = Buffer()

        class Microphone:
            def __init__(self):
                self.closed = threading.Event()
                self.counters = Counter(bytes_received=320000, old_frames_dropped=300)

            def pop(self):
                self.counters['frames_played'] += 1
                self.counters['bytes_received'] += 320
                return pcm

        microphone = Microphone()

        class Media:
            def sendall(self, data):
                if framed_rx:
                    for kind, payload in gpr.rx_decoder.feed(data):
                        if kind != 'audio':
                            gpr.rx_events.append((kind, payload))
                        else:
                            gpr.speaker_frames.append(payload)
                            gpr.requeued_before_speaker.append(len(gpr.reads) > len(layout['rx']))
                    return
                gpr.speaker_frames.append(data)
                gpr.requeued_before_speaker.append(len(gpr.reads) > len(layout['rx']))

        class Gpr:
            def __init__(self):
                self.pending, self.writes, self.reads = [], [], []
                self.commands=[]
                self.tokens = set()
                self.counter = 0
                self.write_payloads = {}
                self.ttr_submitted, self.ttr_commands = {}, {}
                self.speaker_frames, self.requeued_before_speaker = [], []
                from pcm_framing import RxStreamDecoder
                self.rx_decoder, self.rx_events = RxStreamDecoder(), []

            def command(self, *args):
                self.commands.append(args)

            def pump(self, limit=64, *, deadline=None):
                if fault == 'event_flood' and deadline is not None:
                    clock.sleep(max(0,deadline-clock.now))
                    return limit
                return 0

            def send(self, destination, opcode, payload):
                self.counter += 1
                token = self.counter
                self.tokens.add(token)
                words = struct.unpack('<' + 'I' * (len(payload) // 4), payload)
                if opcode == worker.graph.READ:
                    offset = words[0] - buffer.physical
                    self.reads.append(offset)
                    if mutate_requeued_dma and self.reads.count(offset) > 1:
                        # DSP may immediately reuse a returned slot. A Python
                        # snapshot must remain stable even through two writes.
                        buffer.contents[offset][:] = bytes(320)
                        buffer.contents[offset][:] = struct.pack('<160h', *([2000]*160))
                    address = words[0] + (1024 if fault == 'foreign' and len(self.reads) == 1 else 0)
                    length = 0 if fault in ('cancel', 'cancel_delayed') and len(self.reads) == 1 else 320
                    extra = ([round(clock.now * 1000000), 0, 1, 0, 0, words[4], 0, map_id, 0]
                             if with_ttr else [0] * 9)
                    response = worker.graph.words(0, address, 0, map_id, length, *extra)
                    self.pending.append((ids['rd'], token, worker.graph.READ_DONE, response))
                elif opcode == worker.graph.WRITE:
                    self.writes.append(clock.now)
                    metadata = [words[7], 0, map_id, 0] if with_ttr else [0] * 4
                    self.write_payloads[token] = worker.graph.words(words[0], 0, map_id, 0, *metadata)
                    clock.sleep(.001)
                else:
                    raise AssertionError('Unexpected simulated GPR operation')
                return token

            def wait(self, source, token, opcode, timeout=2):
                self.tokens.discard(token)
                return worker.graph.WRITE_DONE, self.write_payloads.pop(token)

        gpr = Gpr()
        gpr.microphone = microphone
        ready = threading.Event()
        ready.set()
        result = {} if answer_codec_update else {'hlos_prepared': True}
        class Qtimer:
            def mudi_counter_us(self):
                return round(clock.now * 1000000)

        values = dict(MEDIA_READY=ready, TIMING_READY=ready, QTIMER=Qtimer(),
                      ENDPOINT_RESULT=[{}, {}], OWNED_BUFFER=buffer, OWNED_MAP=map_id,
                      OWNED_IDS=ids, LAYOUT=layout,
                      NATIVE_EVIDENCE={'pcm_sample_rate': 8000, 'native_codec': 'AMR-NB',
                                       'media_observed_at': 99.0,
                                       'timing_references': {'vfr_mode': 0, 'cycle_us': 20000,
                                                             'tx_reference_low': 100800000}},
                      CALL_RESULT=result, MANAGED_SESSION='synthetic-session', MIC_AUDIO=microphone,
                      MEDIA_SOCKET=Media(), MAXIMUM_CALL_SECONDS=1,
                      INITIAL_PCM_RATE=8000, SIGNAL_CHECKPOINT=None)
        evidence=values['NATIVE_EVIDENCE']
        if answer_codec_update:evidence.update(pcm_sample_rate=16000,native_codec='AMR-WB',media_observed_at=99)
        class Diag:
            def __init__(self):self.drains=[]
            def drain_modem_diagnostics(self):
                self.drains.append(clock.now)
                if fault == 'first_drain' and len(self.drains) == 1:
                    raise worker.DrainRejected()
                if answer_codec_update and len(self.drains) == (3 if fault == 'first_drain' else 2):
                    evidence.update(pcm_sample_rate=8000,native_codec='AMR-NB',media_observed_at=clock.now)
        diag=Diag();values['ACTIVE_DIAG']=diag
        def control_status(*args):
            if fault == 'cancel_delayed' and clock.now < 101.9:
                # Asterisk has not received the controller's hangup yet. Its
                # mic reader continues receiving/dropping five frames per poll.
                microphone.counters['bytes_received'] += 1600
                microphone.counters['old_frames_dropped'] += 5
                return {'ended': False}
            return {'ended': True}
        with patch.object(worker, 'service_idle_rx', return_value=0), patch.multiple(worker, **values), patch.object(worker.time, 'monotonic', clock.monotonic), \
                patch.object(worker.time, 'sleep', clock.sleep), \
                patch.object(worker, 'control', side_effect=control_status):
            worker.stream_pcm(gpr)
        return result, gpr, read_offsets

    def test_answer_buffered_codec_update_is_drained_before_first_prepare(self):
        result,gpr,_=self.simulate(answer_codec_update=True)
        self.assertEqual(result['native_first_prepare']['native_hz'],8000)
        self.assertEqual(result['native_codec'],'AMR-NB')
        self.assertEqual([op for op,_ in gpr.commands],
                         [self.worker.graph.SET_CFG,self.worker.graph.SET_CFG,self.worker.graph.PREPARE,self.worker.graph.START])
        self.assertGreaterEqual(gpr.writes[0],101)
        self.assertNotIn('rate_reprepare',result)

    def test_recovered_drain_uses_final_codec_and_starts_exactly_once(self):
        result, gpr, _ = self.simulate(fault='first_drain', answer_codec_update=True)
        self.assertEqual(result['native_first_prepare']['native_hz'], 8000)
        self.assertEqual(result['diag_drain_refusals'], 1)
        self.assertEqual(result['diag_startup_drains'], 2)
        self.assertGreaterEqual(gpr.writes[0], 101.4)
        self.assertGreater(result['pcm_frames_consumed'], 0)
        self.assertGreater(result['pcm_rx_completions'], 0)
        self.assertEqual([op for op, _ in gpr.commands],
                         [self.worker.graph.SET_CFG, self.worker.graph.SET_CFG,
                          self.worker.graph.PREPARE, self.worker.graph.START])

    def test_actual_worker_transmits_each_tick_before_processing_continuous_rx_bursts(self):
        result, gpr, _ = self.simulate()
        self.assertGreaterEqual(len(gpr.writes), 50)
        for index, timestamp in enumerate(gpr.writes):
            self.assertAlmostEqual(timestamp, gpr.writes[0] + index * .02, places=6)
        self.assertGreater(result['producer_timing']['rx_budget_deferrals'], 0)
        self.assertGreater(result['pcm_rx_completions'], 0)
        self.assertEqual(result['microphone_startup']['old_frames_dropped'], 300)
        self.assertEqual(result['microphone_active']['old_frames_dropped'], 0)
        self.assertEqual(result['microphone_active']['frames_played'], result['pcm_frames_submitted'])
        # Deferred RX records are still represented by a token in the GPR owner.
        self.assertTrue(all(message[1] in gpr.tokens for message in gpr.pending))

    def test_owned_cancelled_rx_is_not_read_or_requeued_after_remote_hangup(self):
        result, gpr, read_offsets = self.simulate('cancel')
        first_rx = self.worker.voice.audio_layout()['rx'][0]
        self.assertNotIn(first_rx, read_offsets)
        self.assertEqual(gpr.reads.count(first_rx), 1)
        self.assertTrue(result['non_audio_rx_completions'][0]['controller_ended'])
        self.assertEqual(len(gpr.writes), 1)

    def test_existing_ttr_phase_and_lead_remain_stable_and_empty_metadata_skips_dma(self):
        result, gpr, read_offsets = self.simulate(with_ttr=True)
        self.assertIn(result['ttr_schedule']['lead_us'], range(60000, 80000))
        self.assertEqual(result['producer_timing']['timeline_frames_skipped'], 0)
        self.assertGreaterEqual(result['producer_timing']['ttr_lead_min_us'], 60000)
        self.assertTrue(all(offset in self.worker.voice.audio_layout()['rx'] for offset in read_offsets))
        self.assertEqual(result['producer_timing']['rx_metadata_read_max_ms'], 0)
        self.assertEqual(len(gpr.ttr_submitted), len(gpr.writes))

    def test_terminal_controller_wait_does_not_inflate_active_media_metrics(self):
        result, gpr, _ = self.simulate('cancel_delayed')
        self.assertTrue(result['non_audio_rx_completions'][0]['controller_ended'])
        self.assertEqual(result['active_end_reason'], 'owned-rx-terminal-completion')
        self.assertEqual(result['active_duration_seconds'], 0)  # No TX completion before cancellation.
        self.assertEqual(result['microphone_active']['bytes_received'], 320)
        self.assertEqual(result['microphone_active']['old_frames_dropped'], 0)
        self.assertEqual(result['microphone_active']['frames_played'], 1)
        self.assertGreater(gpr.microphone.counters['old_frames_dropped'], 300)
        self.assertGreater(result['producer_timing']['rx_drain_max_ms'], 800)
        self.assertGreater(result['producer_timing']['rx_completion_max_ms'], 800)
        self.assertLess(result['producer_timing_active']['rx_drain_max_ms'], 20)
        self.assertLess(result['producer_timing_active']['rx_completion_max_ms'], 20)
        self.assertEqual(len(gpr.writes), 1)

    def test_rx_slot_is_requeued_before_socket_send_and_copied_pcm_survives_dma_reuse(self):
        result, gpr, _ = self.simulate(mutate_requeued_dma=True)
        self.assertTrue(gpr.requeued_before_speaker[0])
        self.assertEqual(gpr.speaker_frames[0], struct.pack('<160h', *([1000]*160)))
        self.assertIn(struct.pack('<160h', *([2000]*160)), gpr.speaker_frames)
        self.assertGreater(result['pcm_rx_completions'], 4)

    def test_worker_framed_rx_orders_phase_markers_and_ends_before_terminal_wait(self):
        result, gpr, _ = self.simulate(framed_rx=True)
        self.assertEqual([kind for kind, _ in gpr.rx_events], ['active', 'ended'])
        self.assertGreater(len(gpr.speaker_frames), 0)
        gpr.rx_decoder.finish()
        result, gpr, _ = self.simulate('cancel_delayed', framed_rx=True)
        # Cancellation before the first validated TX completion is startup,
        # not an active PCM interval. No END can precede an ACTIVE marker.
        self.assertEqual(gpr.rx_events, [])
        self.assertEqual(result.get('pcm_frames_consumed',0),0)
        self.assertEqual(result['active_duration_seconds'],0)
        self.assertGreater(result['producer_timing']['rx_drain_max_ms'], 800)

    def test_foreign_dma_completion_remains_an_error(self):
        with self.assertRaisesRegex(RuntimeError, 'owned RX buffer/status differs'):
            self.simulate('foreign')

    def test_pending_rx_recycles_before_a_busy_event_pump_exhausts_the_tick(self):
        result,gpr,offsets=self.simulate('event_flood',with_ttr=True)
        self.assertGreater(len(offsets),0)
        self.assertGreater(result['pcm_rx_completions'],len(self.worker.voice.audio_layout()['rx']))
        self.assertGreaterEqual(len(gpr.writes),45)
        self.assertEqual(result['producer_timing']['timeline_frames_skipped'],0)


if __name__ == '__main__':
    unittest.main()
