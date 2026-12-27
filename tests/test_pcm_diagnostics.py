# SPDX-License-Identifier: AGPL-3.0-only
"""Loopback, synthetic modem and RAM report tests. No cellular calls."""
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import owned_voice_worker as worker
import pcm_report
import pcm_service
from voice_diagnostics import DrainRejected


class AudioSocket(unittest.TestCase):
    def greeting(self, payload):
        server, peer = socket.socketpair()
        with server, peer, patch.object(pcm_service, 'control') as rpc:
            peer.sendall(payload)
            peer.shutdown(socket.SHUT_WR)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                pcm_service.serve_client(server, SimpleNamespace())
            rpc.assert_not_called()
            return output.getvalue()

    def test_empty_health_check_and_partial_greeting(self):
        self.assertEqual(self.greeting(b''), '')
        for line in (b'\x01', b'\x01\x00\x10', b'\x01\x00\x10abc'):
            self.assertIn('truncated AudioSocket greeting', self.greeting(line))
        self.assertIn('UUID required', self.greeting(b'\x01\x00\x01a'))

    def test_echo_601_and_peer_endings_never_claim_a_modem(self):
        for end, counter in ((b'\0\0\0', 'peer_hangup'), (b'', 'peer_disconnected')):
            server, peer = socket.socketpair()
            with server, peer, patch.object(pcm_service, 'control') as rpc:
                peer.settimeout(2)
                session = pcm_service.Connection(server)
                peer.sendall(b'\x01\x00\x10' + pcm_service.ECHO_SESSION.bytes)
                session.greet()
                peer.sendall(b'\x10\x01\x40' + bytes(320))
                self.assertEqual(session.audio.get(timeout=2), bytes(320))
                peer.sendall(end)
                peer.shutdown(socket.SHUT_WR)
                self.assertTrue(session.stop.wait(2))
                self.assertEqual(session.counters[counter], 1)
                session.close()
                rpc.assert_not_called()


class NativeSetup(unittest.TestCase):
    def setUp(self):
        self.now = 0.
        self.diag = Mock()
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.advance)
        patcher = patch.multiple(worker, time=clock, ACTIVE_DIAG=self.diag,
                                 CALL_RESULT={}, NATIVE_EVIDENCE={}, ENDPOINT_RESULT=[{}, {}],
                                 MEDIA_READY=threading.Event(), TIMING_READY=threading.Event(),
                                 NATIVE_READY=threading.Event(), CONTROL_PREPARED=False,
                                 MIC_AUDIO=SimpleNamespace(closed=threading.Event()))
        patcher.start()
        self.addCleanup(patcher.stop)

    def advance(self, seconds):
        self.now += seconds

    def test_one_refusal_does_not_permanently_stop_diagnostic_draining(self):
        for order, codec, rate in (([DrainRejected(), None, None], 0x10FC7, 16000),
                                   ([None, DrainRejected(), None], 0x10FC6, 8000)):
            self.diag.reset_mock()
            self.now = 0.
            worker.observe_codec(codec)
            worker.TIMING_READY.set()
            self.diag.drain_modem_diagnostics.side_effect = order
            self.assertEqual(worker.await_native_setup(), rate)
            self.assertGreaterEqual(self.now, 1.)
            self.assertEqual(self.diag.drain_modem_diagnostics.call_count, 3)
            self.assertEqual(worker.CALL_RESULT['diag_startup_drains'], 2)
            self.assertEqual(worker.CALL_RESULT['diag_drain_refusals'], 1)

    def test_refusals_are_bounded_and_unexpected_failures_propagate(self):
        worker.observe_codec(0x10FC7)
        worker.TIMING_READY.set()
        for error, attempts in ((DrainRejected(), 3), (OSError(), 1)):
            self.diag.reset_mock()
            self.diag.drain_modem_diagnostics.side_effect = error
            with patch.object(worker, 'prepare_first_native') as prepare:
                with self.assertRaises(type(error)):
                    worker.stream_pcm(None)
                prepare.assert_not_called()
            self.assertEqual(self.diag.drain_modem_diagnostics.call_count, attempts)
            self.assertEqual(worker.CALL_RESULT['phase'], 'diag-drain')

    def test_unknown_codec_clears_previous_rate_and_never_prepares(self):
        worker.observe_codec(0x10FC6)
        worker.observe_codec(0xffff)
        self.assertFalse(worker.MEDIA_READY.is_set())
        self.assertNotIn('native_codec', worker.NATIVE_EVIDENCE)
        worker.TIMING_READY.set()
        with self.assertRaisesRegex(RuntimeError, '25s'):
            worker.await_native_setup()
        self.assertEqual(worker.CALL_RESULT['phase'], 'unsupported-codec')

    def test_missing_timing_and_missing_codec_are_distinct(self):
        for phase in ('missing-codec', 'missing-timing'):
            if phase == 'missing-timing':
                worker.observe_codec(0x10FC6)
            with self.assertRaisesRegex(RuntimeError, '25s'):
                worker.await_native_setup()
            self.assertEqual(worker.CALL_RESULT['phase'], phase)

    def test_hangup_stops_retries(self):
        def decline():
            worker.MIC_AUDIO.closed.set()
            raise DrainRejected()
        self.diag.drain_modem_diagnostics.side_effect = decline
        with self.assertRaisesRegex(RuntimeError, 'SIP disconnected'):
            worker.await_native_setup()
        self.diag.drain_modem_diagnostics.assert_called_once()

    def test_dial_failure_is_not_reported_as_stream_failure_or_retried(self):
        with patch.object(worker, 'control', side_effect=[RuntimeError('ATD did not return OK'),
                                                       {}, {}]) as rpc:
            with self.assertRaisesRegex(RuntimeError, 'ATD'):
                worker.managed_call(None)
        self.assertEqual([c.args[0] for c in rpc.call_args_list], ['ready', 'media_failed', 'release'])
        self.assertEqual(rpc.call_args_list[1].kwargs, {'failure_stage': 'call-setup'})
        self.diag.drain_modem_diagnostics.assert_not_called()


class Reports(unittest.TestCase):
    def test_beta1_timeout_and_sensitive_fields(self):
        secret = 'never-copy-this'
        call = {'firmware_profile': 'RG650V-NA', 'diag_startup_drain_error': secret,
                'managed_direction': secret, 'failure_stage': secret,
                'pcm_frames_consumed': secret, 'answered': True}
        result = {'error': {'message': 'post-OPEN setup failed: native codec/timing not observed ' + secret},
                  'call': call, 'managed_session': secret, 'native_setup': {'native_codec': secret}}
        report = pcm_report.summarize(result, {'state': secret, 'radio_observations': [secret]})
        self.assertNotIn(secret, json.dumps(report))
        self.assertEqual(report['profile'], 'RG650V-NA')
        self.assertEqual(report['error_hint'], 'native-timeout-with-drain-error')
        self.assertTrue(report['answer_observed'])
        self.assertIsNone(report['failure_stage'])

    def test_no_fallback_to_previous_session_or_following_links(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            self.assertEqual(pcm_report.latest(root)['status'], 'no-session')
            old = root / 'owned-voice-old'
            old.mkdir()
            (old / 'media.json').write_text('{"cleanup_confirmed":true}')
            (old / 'result.json').write_text('{"error":"ATD did not return OK"}')
            self.assertEqual(pcm_report.latest(root)['error_hint'], 'dial-not-acknowledged')
            os.utime(old, (10, 10))
            new = root / 'owned-voice-current'
            new.mkdir()
            self.assertEqual(pcm_report.latest(root), {'status': 'incomplete'})
            (new / 'media.json').symlink_to(old / 'media.json')
            self.assertEqual(pcm_report.latest(root), {'status': 'unavailable'})
