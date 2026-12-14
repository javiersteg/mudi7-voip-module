"""RX reserve, output cadence and accounting under bursts and clock drift."""
from pathlib import Path
import socket
import struct
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pcm_framing import (PcmPlayoutBuffer, PcmPlayoutClock, RxStreamDecoder,
                         rx_record, RX_AUDIO, RX_ACTIVE, RX_END, RX_HEADER)
from pcm_service import Connection


def frame(index):
    return struct.pack('<160h', *([index] * 160))


class Playout(unittest.TestCase):
    def test_adaptive_reserve_grows_after_measured_active_gap_and_never_exceeds_existing_queue(self):
        now = [0.]
        buf = PcmPlayoutBuffer(8, adaptive=True, clock=lambda: now[0])
        buf.mark('active', 0.)
        buf.put(frame(1)); buf.put(frame(2))
        buf.take(); now[0] = .02; buf.take()
        now[0] = .04
        self.assertEqual(buf.take()[1], 'underflow')
        now[0] = .12476
        for index in range(3, 10):
            buf.put(frame(index))
        self.assertEqual(buf.target_frames, 7)
        self.assertEqual(buf.take(), (frame(3), 'audio'))
        self.assertEqual(buf.counters['target_increases'], 1)
        for index in range(4, 10):
            now[0] += .02
            self.assertEqual(buf.take(), (frame(index), 'audio'))
        self.assertEqual(buf.target_frames, 7)
        self.assertEqual(buf.counters['old_frames_dropped'], 0)
        self.assertLessEqual(buf.snapshot()['queue_high_water_frames'], 8)

    def test_phase_markers_isolate_ringback_active_audio_and_terminal_silence(self):
        now = [0.]
        buf = PcmPlayoutBuffer(8, adaptive=True, clock=lambda: now[0])
        buf.take(); buf.put(frame(10)); buf.put(frame(11))
        buf.mark('active', 1.)
        now[0] = 1.
        self.assertEqual(buf.qsize(), 0)  # Queued ringback cannot enter voice.
        buf.put(frame(20)); buf.put(frame(21))
        self.assertEqual(buf.take(), (frame(20), 'audio'))
        now[0] = 1.02
        buf.mark('ended', now[0])
        active = buf.snapshot()['phases']['active']
        for _ in range(100):
            now[0] += .02
            self.assertEqual(buf.take()[1], 'ended')
        stats = buf.snapshot()
        self.assertEqual(stats['phases']['active'], active)
        self.assertEqual(active['counters']['frames_played'], 1)
        self.assertEqual(active['counters']['tail_frames_discarded'], 1)
        self.assertEqual(stats['phases']['startup']['counters']['transition_frames_discarded'], 2)
        self.assertEqual(stats['phases']['ended']['counters']['ended_silence_frames'], 100)
        with self.assertRaises(ValueError): buf.put(frame(30))

    def test_stale_frame_waiting_for_reserve_is_not_replayed_after_a_long_gap(self):
        now = [0.]
        buf = PcmPlayoutBuffer(8, adaptive=True, clock=lambda: now[0])
        buf.mark('active', 0.)
        buf.put(frame(1))
        self.assertEqual(buf.take()[1], 'priming')
        now[0] = .3
        buf.put(frame(2)); buf.put(frame(3))
        self.assertEqual(buf.take(), (frame(2), 'audio'))
        self.assertEqual(buf.counters['stale_frames_dropped'], 1)
        self.assertEqual(buf.target_frames, 2)  # Startup silence is not adaptive evidence.

    def test_first_frame_waits_for_reserve_and_underflow_reprimes_without_reordering(self):
        buf = PcmPlayoutBuffer(8, clock=lambda: 0.)
        buf.put(frame(1))
        self.assertEqual(buf.take()[1], 'priming')
        self.assertEqual(buf.qsize(), 1)
        buf.put(frame(2))
        self.assertEqual(buf.take(), (frame(1), 'audio'))
        self.assertEqual(buf.take(), (frame(2), 'audio'))
        self.assertEqual(buf.take()[1], 'underflow')
        buf.put(frame(3))
        self.assertEqual(buf.take()[1], 'rebuffer')
        buf.put(frame(4))
        self.assertEqual(buf.take(), (frame(3), 'audio'))
        self.assertEqual(buf.take(), (frame(4), 'audio'))
        stats = buf.snapshot()
        self.assertEqual(stats['counters']['underflow_events'], 1)
        self.assertEqual(stats['counters']['silence_frames'], 3)
        self.assertEqual(stats['counters']['frames_played'], 4)
        self.assertNotIn('old_frames_dropped', stats['counters'])

    def test_reordered_arrival_intervals_do_not_insert_silence_after_priming(self):
        # Local DMA completion bursts retain sample order, but their arrival
        # spacing fluctuates. 15 ms late/early jitter fits the explicit reserve.
        now = [0.]
        buf = PcmPlayoutBuffer(8, clock=lambda: now[0])
        arrivals = [i*.02 + (0., .015, -.003, .012)[i % 4] for i in range(250)]
        received = []
        next_frame = 0
        for tick in range(251):
            now[0] = .04 + tick*.02
            while next_frame < len(arrivals) and arrivals[next_frame] <= now[0] + 1e-9:
                buf.put(frame(next_frame))
                next_frame += 1
            data, kind = buf.take()
            if kind == 'audio':
                received.append(struct.unpack_from('<h', data)[0])
            if len(received) == 250:
                break
            self.assertEqual(kind, 'audio')
        self.assertEqual(received, list(range(250)))
        self.assertNotIn('old_frames_dropped', buf.counters)
        self.assertNotIn('underflow_events', buf.counters)
        self.assertLessEqual(buf.snapshot()['queue_high_water_frames'], 4)

    def test_large_burst_drops_only_oldest_and_reports_exact_loss_with_same_capacity(self):
        buf = PcmPlayoutBuffer(8)
        for index in range(12):
            buf.put(frame(index))
        self.assertEqual(buf.qsize(), 8)
        self.assertEqual(buf.counters['old_frames_dropped'], 4)
        self.assertEqual([struct.unpack_from('<h', buf.take()[0])[0] for _ in range(8)],
                         list(range(4, 12)))

    def test_long_clock_drift_is_bounded_and_losses_or_underflows_remain_visible(self):
        # Stress an intentionally exaggerated ±500 ppm over five minutes.
        # Priming is not a resampler: accounting must expose genuine mismatch,
        # never turn it into unbounded delay or silently claim perfect audio.
        for ratio in (.9995, 1.0005):
            with self.subTest(ratio=ratio):
                now = [0.]
                buf = PcmPlayoutBuffer(8, clock=lambda: now[0])
                incoming = 0
                played = []
                for tick in range(15000):
                    now[0] = .04 + tick*.02
                    while incoming*.02*ratio <= now[0] + 1e-9:
                        buf.put(frame(incoming))
                        incoming += 1
                    data, kind = buf.take()
                    if kind == 'audio':
                        played.append(struct.unpack_from('<h', data)[0])
                    self.assertLessEqual(buf.qsize(), 8)
                self.assertEqual(played, sorted(set(played)))
                self.assertEqual(incoming, len(played)+buf.qsize()+buf.counters['old_frames_dropped'])
                if ratio < 1:
                    self.assertGreater(buf.counters['old_frames_dropped'], 0)
                else:
                    self.assertGreater(buf.counters['underflow_events'], 0)

    def test_delayed_sender_reanchors_once_instead_of_emitting_a_catchup_burst(self):
        clock = PcmPlayoutClock(0.)
        sent = []
        for tick in range(20):
            now = clock.due + (.08 if tick == 5 else 0.)
            sent.append(now)
            clock.sent(now)
        self.assertEqual(clock.reanchors, 1)
        self.assertGreaterEqual(clock.missed_periods, 3)
        self.assertTrue(all(b-a >= .019999 for a,b in zip(sent, sent[1:])))
        with self.assertRaisesRegex(RuntimeError, 'scheduling stalled'):
            clock.sent(clock.due + .25)

    def test_tcp_nodelay_is_enabled_for_audiosocket_but_not_unix_media(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp:
            Connection(tcp)
            self.assertEqual(tcp.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY), 1)
        left, right = socket.socketpair()
        try:
            Connection(left)  # IPPROTO_TCP on AF_UNIX would fail here.
            right.sendall(b'check')
            self.assertEqual(left.recv(5), b'check')
        finally:
            left.close(); right.close()


class RxProtocol(unittest.TestCase):
    def stream(self):
        return (rx_record(RX_AUDIO, frame(1)) +
                rx_record(RX_ACTIVE, struct.pack('!d', 10.)) +
                rx_record(RX_AUDIO, frame(2)) +
                rx_record(RX_END, struct.pack('!d', 11.)))

    def test_fragmented_headers_payloads_and_coalesced_records_preserve_order(self):
        expected = [('audio', frame(1)), ('active', 10.), ('audio', frame(2)), ('ended', 11.)]
        data = self.stream()
        for size in (1, 5, 17, len(data)):
            decoder = RxStreamDecoder()
            records = []
            for offset in range(0, len(data), size):
                records.extend(decoder.feed(data[offset:offset+size]))
                self.assertLessEqual(len(decoder.pending), 325)
            decoder.finish()
            self.assertEqual(records, expected)

    def test_bad_version_unknown_marker_size_and_truncated_eof_are_rejected(self):
        for header in (RX_HEADER.pack(b'XX', 1, RX_AUDIO, 320),
                       RX_HEADER.pack(b'MR', 2, RX_AUDIO, 320),
                       RX_HEADER.pack(b'MR', 1, 99, 320),
                       RX_HEADER.pack(b'MR', 1, RX_AUDIO, 8192)):
            with self.subTest(header=header):
                with self.assertRaises(ValueError): RxStreamDecoder().feed(header)
        for cut in (1, 5, 20, len(self.stream())-1):
            decoder = RxStreamDecoder(); decoder.feed(self.stream()[:cut])
            with self.assertRaises(ValueError): decoder.finish()
        with self.assertRaises(ValueError): RxStreamDecoder().feed(bytes(8193))

    def test_out_of_order_markers_nonfinite_time_and_audio_after_end_are_rejected(self):
        active = rx_record(RX_ACTIVE, struct.pack('!d', 10.))
        for data in (rx_record(RX_END, struct.pack('!d', 11.)), active+active,
                     active+rx_record(RX_END, struct.pack('!d', 9.)),
                     rx_record(RX_ACTIVE, struct.pack('!d', float('nan'))),
                     self.stream()+rx_record(RX_AUDIO, frame(3))):
            with self.subTest(bytes=len(data)):
                with self.assertRaises(ValueError): RxStreamDecoder().feed(data)


if __name__ == '__main__':
    unittest.main()
