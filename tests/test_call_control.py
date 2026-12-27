"""Lifecycle tests with synthetic AT/AMI, never a real modem or SIP target."""
import fcntl
from pathlib import Path
import sys
import tempfile
import unittest
import time

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE), str(HERE.parent)]
from call_control import Controller, read_voice_calls


def line(name, sub, radio):
    return {"name": name, "sip_user": "5801" if name == "sim1" else "5802",
            "sim_present": True, "at_sub_id": sub, "diag_radio_id": radio,
            "diag_rx_flags": 8, "cellular_uplink_ready": False}


class Modem:
    def __init__(self):
        self.status = {1: [], 2: []}
        self.commands = []
        self.unavailable = False
        self.lose_response = None
        self.numbers = {}

    def at(self, command, sub):
        self.commands.append((command, sub))
        if command == "AT+CLCC":
            if self.unavailable:
                return "ERROR\r\n"
            # Persistent data calls must never be mistaken for voice calls.
            data = "+CLCC: 90,0,0,1,0\r\n"
            return data + "".join(f"+CLCC: {index},{direction},{state},0,0" +
                                 (f',"{self.numbers[sub]}"' if sub in self.numbers else '') + "\r\n"
                                 for index, direction, state in self.status[sub]) + "OK\r\n"
        if command == "ATA":
            self.status[sub] = [(self.status[sub][0][0], 1, 0)]
        if command.startswith("ATD"):
            self.status[sub] = [(7, 0, 2)]
            self.numbers[sub] = command[3:-1]
        if command == "ATH":
            self.status[sub] = []
        if self.lose_response and command.startswith(self.lose_response):
            self.lose_response = None
            raise TimeoutError("AT response lost after command was sent")
        return "OK\r\n"


class Manager:
    def __init__(self):
        self.actions = []

    def action(self, request):
        self.actions.append(request)
        # Asterisk 22 rejects Application=AGI for this minimal AMI user.
        if request.get("Action") == "Originate" and request.get("Application") == "AGI":
            raise RuntimeError("Originate Access Forbidden: app or data blacklisted")
        return {"Response": "Success"}


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.modem, self.manager = Modem(), Manager()
        self.lines = {"sim1": line("sim1", 1, 1), "sim2": line("sim2", 2, 2)}
        self.controller = Controller(self.lines, {"incoming_mode": "rx-lab", "outgoing_enabled": True, "telephony":{"sim1_only":False}},
            self.manager, self.modem.at, str(Path(self.directory.name) / "owner.lock"))

    def tearDown(self):
        self.controller.stop()
        self.directory.cleanup()

    def ring(self, name="sim1", index=4):
        self.modem.status[self.lines[name]["at_sub_id"]] = [(index, 1, 4)]
        self.controller.incoming_scan()
        return self.controller.current

    def ready(self, session):
        self.controller.attach_sip(session.token, "PJSIP/test-0001")
        claim = self.controller.rpc({"method": "claim", "uuid": session.token})
        self.assertTrue(claim["rx_only"])
        return self.controller.rpc({"method": "ready", "uuid": session.token})

    def test_ring_correct_identity_and_never_answer_until_media_ready(self):
        session = self.ring("sim2")
        self.assertEqual(self.manager.actions[0]["Channel"], "Local/5802@mudi-cellular-ring/n")
        self.assertEqual(self.manager.actions[0]["Context"], "mudi-incoming")
        self.assertEqual(self.manager.actions[0]["Variable"], "__MUDI_SESSION=" + session.token)
        self.assertNotIn(("ATA", 2), self.modem.commands)
        self.ready(session)
        self.assertIn(("ATA", 2), self.modem.commands)
        self.assertNotIn(("ATA", 1), self.modem.commands)

    def test_tx_json_flag_cannot_enable_external_dialing(self):
        self.lines["sim1"]["cellular_uplink_ready"] = True
        with self.assertRaisesRegex(RuntimeError, "TX is unverified"):
            self.controller.outgoing("sim1", "+34123456789")
        self.assertFalse(any(command.startswith("ATD") for command, sub in self.modem.commands))

    def test_sim1_protection_blocks_both_sim2_call_directions_without_answering(self):
        self.controller.options['telephony']['sim1_only'] = True
        self.assertIsNone(self.ring('sim2'))
        self.assertEqual(self.manager.actions,[])
        with self.assertRaisesRegex(RuntimeError,'SIM 1 protection'):
            self.controller.outgoing('sim2','123456789')
        self.assertFalse(any(command == 'ATA' or command.startswith('ATD') for command,sub in self.modem.commands))
        self.assertEqual(self.modem.commands.count(('ATH',2)),1)
        self.assertEqual(self.controller.call_history[-1]['reason'],'sim2_calls_disabled')
        self.controller.options['telephony']['sim1_only'] = False
        self.ring('sim2')
        self.assertEqual(self.controller.current.line['name'],'sim2')

    def test_sim2_protection_rechecks_sole_ringing_call_and_current_policy(self):
        for change in ('active','index','other_sim','unprotected'):
            with self.subTest(change=change):
                self.controller.options['telephony']['sim1_only'] = True
                self.modem.status = {1: [],2: [(4,1,4)]}
                self.controller.suppressed.clear()
                counts = {1:0,2:0}
                def at(command, sub):
                    if command == 'AT+CLCC':
                        counts[sub] += 1
                        if counts[sub] == 2 and sub == (1 if change == 'other_sim' else 2):
                            if change == 'active': self.modem.status[2] = [(4,1,0)]
                            if change == 'index': self.modem.status[2] = [(8,1,4)]
                            if change == 'other_sim': self.modem.status[1] = [(3,0,0)]
                            if change == 'unprotected': self.controller.options['telephony']['sim1_only'] = False
                    return self.modem.at(command, sub)
                self.controller.at_command = at
                before = self.modem.commands.count(('ATH',2))
                self.controller.incoming_scan()
                self.assertEqual(self.modem.commands.count(('ATH',2)),before)
                self.assertIsNone(self.controller.current)
                self.assertEqual(self.manager.actions,[])

    def test_sim2_rejection_uncertain_result_is_bounded_and_visible(self):
        self.controller.options['telephony']['sim1_only'] = True
        def at(command, sub):
            if command == 'ATH':
                self.modem.commands.append((command,sub))
                return 'ERROR\r\n'
            return self.modem.at(command,sub)
        self.controller.at_command = at
        self.ring('sim2')
        for _ in range(5): self.controller.incoming_scan()
        self.assertEqual(self.modem.commands.count(('ATH',2)),1)
        self.assertFalse(self.controller.call_history[-1]['rejected'])
        self.assertIsNone(self.controller.current)

    def test_sim2_rejection_never_takes_a_busy_ownership_lock(self):
        self.controller.options['telephony']['sim1_only'] = True
        with open(self.controller.lock_path,'a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.ring('sim2')
        self.assertNotIn(('ATH',2),self.modem.commands)
        self.assertEqual(self.manager.actions,[])

    def test_sim2_rejection_does_not_interrupt_owned_sim1_call(self):
        session = self.ring('sim1')
        self.controller.options['telephony']['sim1_only'] = True
        self.modem.status[2] = [(4,1,4)]
        self.controller.incoming_scan()
        self.assertIs(self.controller.current,session)
        self.assertFalse(any(cmd=='ATH' for cmd,sub in self.modem.commands))

    def test_pcm_readiness_requires_claim_owned_answer_and_correct_session(self):
        self.manager.connected=__import__('threading').Event()
        session = self.ring()
        with self.assertRaises(RuntimeError):
            self.controller.rpc({'method':'media_started','uuid':session.token})
        self.ready(session)
        with self.assertRaises(RuntimeError):
            self.controller.rpc({'method':'media_started','uuid':session.token})
        self.controller.monitor()
        self.assertFalse(self.controller.rpc({'method':'status','uuid':session.token})['media_started'])
        self.assertTrue(self.controller.rpc({'method':'media_started','uuid':session.token})['media_started'])
        self.assertTrue(self.controller.rpc({'method':'health'})['session']['media_started'])
        with self.assertRaises((ValueError,RuntimeError)):
            self.controller.rpc({'method':'media_started','uuid':'unrelated'})

    def test_pcm_failure_is_retained_in_history_instead_of_clean_end(self):
        session = self.ring()
        with self.assertRaises(RuntimeError):
            self.controller.rpc({'method':'media_failed','uuid':session.token})
        self.ready(session)
        self.controller.monitor()
        self.controller.rpc({'method':'media_failed','uuid':session.token})
        self.controller.rpc({'method':'release','uuid':session.token})
        row = self.controller.call_history[-1]
        self.assertIn('cellular PCM failed',row['result'])
        self.assertFalse(row['media_started'])

    def test_audio_stage_survives_rpc_and_only_accepts_fixed_labels(self):
        import threading
        from call_control import ThreadedUnix, server_classes
        from call_control_client import control

        session = self.ring()
        self.ready(session)
        path = str(Path(self.directory.name) / 'test.sock')
        _, handler = server_classes(self.controller)
        with ThreadedUnix(path, handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
            thread.start()
            try:
                for bad in ('private information', ['start']):
                    with self.assertRaisesRegex(RuntimeError, 'unknown media failure stage'):
                        control('media_failed', session.token, path, failure_stage=bad)
                self.assertIsNone(session.error)
                control('media_failed', session.token, path, failure_stage='missing-timing')
                control('media_failed', session.token, path)
                control('release', session.token, path)
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual(self.controller.call_history[-1]['result'], 'No valid native timing observed')

    def test_sip_hold_is_scoped_to_owned_channel_and_keeps_cellular_call(self):
        self.manager.connected=__import__('threading').Event()
        session=self.ring();self.ready(session)
        self.controller.process_event({'Event':'Hold','Channel':'PJSIP/foreign'})
        self.assertFalse(session.sip_held)
        self.controller.process_event({'Event':'Hold','Channel':session.channel})
        self.assertTrue(self.controller.rpc({'method':'health'})['session']['sip_held'])
        self.assertFalse(session.ended)
        self.controller.process_event({'Event':'Unhold','Channel':session.channel})
        self.assertFalse(session.sip_held)
        self.assertFalse(any(command=='ATH' for command,sub in self.modem.commands))

    def test_long_cellular_hold_resume_keeps_owned_media(self):
        session=self.ring();self.ready(session)
        self.modem.status[1]=[(4,1,1)]
        session.ready_at=time.monotonic()-300
        for _ in range(12):self.controller.monitor()
        self.assertIs(self.controller.current,session)
        self.assertEqual(session.phase,'held')
        self.assertEqual(len(session.state_history),1)
        self.modem.status[1]=[(4,1,0)]
        self.controller.monitor()
        self.assertEqual(session.phase,'active')
        self.assertEqual(len(session.state_history),2)
        self.assertNotIn(('ATH',1),self.modem.commands)
        self.modem.status[1]=[]
        self.controller.monitor();self.controller.monitor()
        self.assertIsNone(self.controller.current)
        self.assertEqual(len(self.controller.call_history[-1]['state_history']),2)

    def test_state_timeline_is_bounded_and_remote_conference_is_unknown(self):
        self.manager.connected=__import__('threading').Event()
        session=self.ring();self.ready(session)
        for n in range(20):
            self.controller.process_event({'Event':'Hold' if n%2 else 'Unhold','Channel':session.channel})
        health=self.controller.rpc({'method':'health'})['session']
        self.assertEqual(len(health['state_history']),8)
        self.assertEqual(health['remote_conference'],'not_observable')
        self.assertFalse(session.ended)

    def test_single_owned_multiparty_flag_does_not_end_call(self):
        session=self.ring();self.ready(session)
        original=self.modem.at
        self.controller.at_command=lambda cmd,sub:original(cmd,sub).replace(',0,0\r\n',',0,1\r\n') if cmd=='AT+CLCC' else original(cmd,sub)
        self.controller.monitor()
        self.assertIs(self.controller.current,session)
        self.assertTrue(session.cellular_details['multiparty'])
        self.assertNotIn(('ATH',1),self.modem.commands)

    def test_incoming_local_owner_survives_losing_contact_and_tracks_winner_hold(self):
        session=self.ring()
        parent='Local/5801@mudi-cellular-ring-00000001;1'
        self.controller.process_event({'Event':'Newchannel','Uniqueid':session.token,'Channel':parent})
        self.controller.process_event({'Event':'Hangup','Channel':'PJSIP/5801-00000002','Linkedid':session.token})
        self.assertFalse(session.ended)
        self.assertEqual(session.channel,parent)
        event={'Event':'Hold','Channel':'PJSIP/5801-00000003','Linkedid':session.token,'ChannelStateDesc':'Up'}
        self.controller.process_event(dict(event,Linkedid='unrelated'));self.assertFalse(session.sip_held)
        self.controller.process_event(event);self.assertTrue(session.sip_held)
        self.controller.process_event(dict(event,Event='Unhold'));self.assertFalse(session.sip_held)
        self.controller.process_event({'Event':'Hangup','Channel':parent});self.assertTrue(session.ended)

    def test_injection_rejected_before_any_at(self):
        with self.assertRaises(ValueError):
            self.controller.outgoing("sim1", "123;ATH")
        self.assertEqual(self.modem.commands, [])

    def test_outgoing_media_preparation_is_not_a_cellular_hangup(self):
        self.lines['sim1']['cellular_uplink_ready'] = True
        self.controller.backend_tx_verified = True
        session = self.controller.outgoing('sim1', '+34123456789')
        self.controller.attach_sip(session.token, 'PJSIP/test-0001')
        self.controller.rpc({'method':'claim','uuid':session.token})
        for _ in range(5): self.controller.monitor()
        self.assertIs(self.controller.current, session)
        self.assertEqual(session.missing, 0)
        self.assertFalse(any(c.startswith('ATD') for c,s in self.modem.commands))
        self.controller.rpc({'method':'ready','uuid':session.token})
        self.assertIn(('ATD+34123456789;',1),self.modem.commands)
        self.controller.monitor()
        self.assertIs(self.controller.current, session)

    def test_unowned_call_during_outgoing_preparation_is_not_hung_up(self):
        self.lines['sim1']['cellular_uplink_ready'] = True
        self.controller.backend_tx_verified = True
        session=self.controller.outgoing('sim1','+34123456789')
        self.modem.status[1]=[(9,1,4)]
        self.controller.monitor()
        self.assertIsNone(self.controller.current)
        self.assertEqual(session.error,'selected SIM became busy before dialing')
        self.assertNotIn(('ATH',1),self.modem.commands)

    def test_double_claim_is_rejected(self):
        session = self.ring()
        self.controller.attach_sip(session.token, "PJSIP/test-0001")
        self.controller.rpc({"method": "claim", "uuid": session.token})
        with self.assertRaisesRegex(RuntimeError, "already claimed"):
            self.controller.rpc({"method": "claim", "uuid": session.token})

    def test_caller_disappeared_before_ready_does_not_answer(self):
        session = self.ring()
        self.modem.status[1] = []
        with self.assertRaisesRegex(RuntimeError, "disappeared"):
            self.ready(session)
        self.assertNotIn(("ATA", 1), self.modem.commands)

    def test_sip_release_hangs_up_only_sole_owned_voice(self):
        session = self.ring()
        self.ready(session)
        self.controller.rpc({"method": "release", "uuid": session.token})
        self.assertIn(("ATH", 1), self.modem.commands)
        self.assertFalse(self.controller.rpc({"method": "release", "uuid": session.token})["released"])

    def test_ambiguous_call_set_skips_ath(self):
        session = self.ring()
        self.ready(session)
        self.modem.status[1].append((8, 0, 0))
        self.controller.finish(session)
        self.assertNotIn(("ATH", 1), self.modem.commands)

    def test_call_waiting_and_other_sim_busy_do_not_ring(self):
        self.modem.status[1] = [(4, 1, 5)]
        self.controller.incoming_scan()
        self.assertIsNone(self.controller.current)
        self.modem.status[1] = [(4, 1, 4)]
        self.modem.status[2] = [(7, 0, 0)]
        self.controller.incoming_scan()
        self.assertIsNone(self.controller.current)

    def test_unknown_at_status_is_not_idle(self):
        self.modem.unavailable = True
        with self.assertRaisesRegex(RuntimeError, "cannot be assumed"):
            read_voice_calls(1, self.modem.at)

    def test_global_process_lock_blocks_ring(self):
        lock = open(self.controller.lock_path, "a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaisesRegex(RuntimeError, "another process"):
                self.ring()
        finally:
            lock.close()
        self.assertIsNone(self.controller.current)

    def test_rejected_ring_is_not_repeated_until_cellular_call_disappears(self):
        session = self.ring()
        self.controller.finish(session)
        self.controller.incoming_scan()
        self.assertIsNone(self.controller.current)
        self.modem.status[1] = []
        self.controller.incoming_scan()
        self.modem.status[1] = [(4, 1, 4)]
        self.controller.incoming_scan()
        self.assertIsNotNone(self.controller.current)

    def test_lost_ata_response_recovers_only_exact_incoming_index(self):
        session = self.ring()
        self.modem.lose_response = "ATA"
        with self.assertRaises(TimeoutError):
            self.ready(session)
        self.controller.finish(session)
        self.assertIn(("ATH", 1), self.modem.commands)

    def test_lost_ata_response_does_not_hang_up_replacement_call(self):
        session = self.ring()
        self.modem.lose_response = "ATA"
        with self.assertRaises(TimeoutError):
            self.ready(session)
        self.modem.status[1] = [(9, 1, 0)]
        self.controller.finish(session)
        self.assertNotIn(("ATH", 1), self.modem.commands)

    def lost_dial(self):
        self.lines["sim1"]["cellular_uplink_ready"] = True
        self.controller.backend_tx_verified = True
        session = self.controller.outgoing("sim1", "+34123456789")
        self.controller.attach_sip(session.token, "PJSIP/test-0001")
        self.controller.rpc({"method": "claim", "uuid": session.token})
        self.modem.lose_response = "ATD"
        with self.assertRaises(TimeoutError):
            self.controller.rpc({"method": "ready", "uuid": session.token})
        return session

    def test_lost_atd_response_requires_exact_clcc_number(self):
        session = self.lost_dial()
        self.controller.finish(session)
        self.assertIn(("ATH", 1), self.modem.commands)

    def test_lost_atd_response_does_not_hang_up_different_number(self):
        session = self.lost_dial()
        self.modem.numbers[1] = "+34999999999"
        self.controller.finish(session)
        self.assertNotIn(("ATH", 1), self.modem.commands)

    def test_sip_rejected_does_not_answer_and_does_not_re_ring(self):
        session = self.ring()
        self.controller.on_event({"Event": "OriginateResponse", "ActionID": session.token,
                                  "Response": "Failure", "Channel": "PJSIP/test-0001"})
        self.controller.monitor()
        self.controller.incoming_scan()
        self.assertIsNone(self.controller.current)
        self.assertNotIn(("ATA", 1), self.modem.commands)
        self.assertEqual(len([a for a in self.manager.actions if a["Action"] == "Originate"]), 1)

    def test_unrelated_ami_load_cannot_fill_the_cellular_control_queue(self):
        session = self.ring()
        self.ready(session)
        for _ in range(10000):
            self.controller.on_event({'Event': 'VarSet', 'Uniqueid': session.token})
            self.controller.on_event({'Event': 'Hangup', 'Channel': 'PJSIP/foreign'})
        self.assertEqual(self.controller.events.qsize(), 0)
        self.assertFalse(session.ended)
        self.controller.on_event({'Event': 'Hangup', 'Channel': session.channel})
        self.controller.monitor()
        self.assertIsNone(self.controller.current)
        self.assertIn(('ATH', 1), self.modem.commands)

    def test_ami_overflow_is_bounded_and_cannot_silently_leave_a_call_owned(self):
        session = self.ring()
        self.ready(session)
        before = list(self.modem.commands)
        for _ in range(300):
            self.controller.on_event({'Event': 'Hold', 'Channel': session.channel})
        self.assertLessEqual(self.controller.events.qsize(), 256)
        self.assertTrue(session.ended)
        self.assertEqual(self.modem.commands, before)  # Reader never issues AT.
        self.controller.monitor()
        self.assertIsNone(self.controller.current)
        self.assertIn(('ATH', 1), self.modem.commands)
        self.assertEqual(self.controller.last_end[1], 'AMI control event queue overflow')

    def test_ami_ingress_never_waits_for_the_controller_lock(self):
        import threading
        session = self.ring()
        with self.controller.guard:
            worker = threading.Thread(target=self.controller.on_event, args=({'Event': 'Newchannel',
                'Uniqueid': session.token, 'Channel': 'Local/5801@mudi-cellular-ring-00000001;1'},), daemon=True)
            worker.start(); worker.join(timeout=1)
            self.assertFalse(worker.is_alive())
        self.assertEqual(self.controller.events.qsize(), 1)

    def test_future_verified_backend_tracks_outgoing_index_for_immediate_cancel(self):
        self.lines["sim1"]["cellular_uplink_ready"] = True
        self.controller.backend_tx_verified = True  # Synthetic fixture, main stays False.
        session = self.controller.outgoing("sim1", "+34123456789")
        self.controller.attach_sip(session.token, "PJSIP/test-0001")
        self.controller.rpc({"method": "claim", "uuid": session.token})
        self.controller.rpc({"method": "ready", "uuid": session.token})
        self.assertEqual(session.call_index, 7)
        self.controller.finish(session)
        self.assertIn(("ATD+34123456789;", 1), self.modem.commands)
        self.assertIn(("ATH", 1), self.modem.commands)

    def test_alerting_progress_stops_on_answer_and_keeps_setup_timeout(self):
        self.lines['sim1']['cellular_uplink_ready']=True
        self.controller.backend_tx_verified=True
        session=self.controller.outgoing('sim1','+34123456789')
        self.controller.attach_sip(session.token,'PJSIP/test-0001')
        self.controller.rpc({'method':'claim','uuid':session.token})
        self.controller.rpc({'method':'ready','uuid':session.token})
        self.modem.status[1]=[(7,0,3)];self.controller.monitor()
        self.assertTrue(self.controller.rpc({'method':'status','uuid':session.token})['alerting'])
        self.modem.status[1]=[(7,0,0)];self.controller.monitor()
        status=self.controller.rpc({'method':'status','uuid':session.token})
        self.assertTrue(status['active']);self.assertFalse(status['alerting'])
        session.phase='alerting';session.ready_at=time.monotonic()-91
        self.modem.status[1]=[(7,0,3)];self.controller.monitor()
        self.assertTrue(session.ended)
        self.assertEqual(session.error,'cellular setup timed out')


if __name__ == "__main__":
    unittest.main()
