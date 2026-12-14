"""Recovered timing variants and safe NB/WB transitions, without hardware."""
import sys
import unittest
import tempfile
import hashlib
from unittest.mock import patch
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime/pcm'))
import native_voice_setup as setup
import owned_pcm_graph as graph
import owned_voice_graph as voice

class FirmwareProfiles(unittest.TestCase):
    def test_each_profile_accepts_only_its_timing_ids_and_selected_sim(self):
        profiles=list(setup.FIRMWARE_PROFILES.values())
        for profile in profiles:
            for vsid in (voice.SIM1_VSID,voice.SIM2_VSID):
                values=[123,vsid,0,20000,39400,20000]
                for wire in profile['scoped']:
                    result=setup.timing_message(wire,values,vsid,3,40000,profile)
                    self.assertEqual(result['tx_reference_low'],20000)
                    self.assertTrue(result['vsid_matched'])
                    self.assertIsNone(setup.timing_message(wire,values,0,3,40000,profile))
                    other=next(p for p in profiles if p is not profile)
                    self.assertIsNone(setup.timing_message(wire,values,vsid,3,40000,other))
                for wire,size in profile['unscoped'].items():
                    args=[20000,39400,0,20]+[0]*(size-4)
                    self.assertEqual(setup.timing_message(wire,args,vsid,3,40000,profile)['cycle_us'],20000)
                    self.assertIsNone(setup.timing_message(wire,args[:-1],vsid,3,40000,profile))

    def test_missing_unknown_or_symlinked_catalogue_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'catalogue.qdb'
            with self.assertRaises(RuntimeError):setup.firmware_profile(path)
            path.write_bytes(b'unknown firmware catalogue')
            with self.assertRaisesRegex(RuntimeError,'Unsupported DSP'):setup.firmware_profile(path)
            fingerprint=hashlib.sha256(path.read_bytes()).hexdigest()
            fixture={'name':'fixture','scoped':frozenset(),'unscoped':{},'media':1,'enable':2}
            with patch.dict(setup.FIRMWARE_PROFILES,{fingerprint:fixture}):
                self.assertEqual(setup.firmware_profile(path)['sha256'],fingerprint)
                link=path.with_name('link');link.symlink_to(path)
                with self.assertRaises(RuntimeError):setup.firmware_profile(link)

class NativeSetup(unittest.TestCase):
    def test_transition_stops_then_repropagates_before_prepare_and_never_starts(self):
        ids=voice.identifiers(0x7D001000,0x7D001001,0x7D001002,0x7D001003)
        ids.update(tx_rat=0x7D001011,rx_rat=0x7D001012)
        for initial,native in ((8000,16000),(16000,8000)):
            commands=[]
            class Gpr:
                def command(self,op,payload):commands.append((op,payload))
            report={'hlos_prepared':True}
            self.assertTrue(setup.reprepare_rate(Gpr(),ids,initial,native,report))
            self.assertEqual([x[0] for x in commands],[graph.STOP,graph.SET_CFG,graph.SET_CFG,graph.PREPARE])
            self.assertEqual(commands[0][1],voice.graph_list(ids['tx_stream'],include_pp=True))
            self.assertEqual(commands[-1][1],commands[0][1])
            self.assertEqual(commands[2][1],voice.pcm_input_format(ids['wr'],native))
            self.assertTrue(report['rate_reprepare']['prepare_acknowledged'])
            with self.assertRaises(RuntimeError):setup.reprepare_rate(Gpr(),ids,initial,native,report)
    def test_started_or_inflight_pcm_cannot_be_stopped_by_rate_adaptation(self):
        class Gpr:
            def command(self,*_):raise AssertionError('hardware command forbidden')
        for report in ({},{'hlos_prepared':True,'hlos_started':True},
                       {'hlos_prepared':True,'pcm_frames_submitted':1}):
            with self.assertRaises(RuntimeError):setup.reprepare_rate(Gpr(),{},8000,16000,report)
        self.assertFalse(setup.reprepare_rate(Gpr(),{},8000,8000,{}))
    def test_rejected_stop_does_not_configure_or_start(self):
        ids={'tx_stream':0x7D001000};commands=[]
        class Gpr:
            def command(self,op,payload):commands.append(op);raise RuntimeError('rejected')
        report={'hlos_prepared':True}
        with self.assertRaises(RuntimeError):setup.reprepare_rate(Gpr(),ids,8000,16000,report)
        self.assertEqual(commands,[graph.STOP]);self.assertFalse(report['rate_reprepare']['stop_acknowledged'])

    def test_production_mismatch_rejects_without_any_dsp_command(self):
        class Gpr:
            def command(self,*args):raise AssertionError('production mismatch must not stop DSP streams')
        report={}
        with self.assertRaisesRegex(RuntimeError,'not voice-validated'):
            setup.prepare_native_rate(Gpr(),{},16000,8000,report)
        self.assertFalse(report['rate_mismatch']['automatic_reprepare'])
        self.assertFalse(setup.prepare_native_rate(Gpr(),{},8000,8000,{}))

class FirstNativePrepare(unittest.TestCase):
    def test_answer_time_codec_change_must_settle_after_real_drains(self):
        preliminary={'pcm_sample_rate':16000,'media_observed_at':90}
        self.assertFalse(setup.native_setup_settled(preliminary,100,100,0))
        self.assertFalse(setup.native_setup_settled(preliminary,100.6,100,2))
        changed={'pcm_sample_rate':8000,'media_observed_at':100.8}
        self.assertFalse(setup.native_setup_settled(changed,101,100,2))
        self.assertTrue(setup.native_setup_settled(changed,101.21,100,2))
        self.assertFalse(setup.native_setup_settled(changed,105,100,1))
        self.assertFalse(setup.native_setup_settled({},105,100,2))
    def test_observed_rate_is_configured_before_first_prepare_without_stop(self):
        ids=voice.identifiers(0x7D001000,0x7D001001,0x7D001002,0x7D001003)
        ids.update(tx_rat=0x7D001011,rx_rat=0x7D001012)
        for rate in (8000,16000):
            commands=[]
            class Gpr:
                def command(self,*args):commands.append(args)
            report={}
            self.assertEqual(setup.prepare_first_native(Gpr(),ids,rate,report),rate)
            self.assertEqual([x[0] for x in commands],[graph.SET_CFG,graph.SET_CFG,graph.PREPARE])
            self.assertEqual(commands[1][1],voice.pcm_input_format(ids['wr'],rate))
            self.assertEqual(commands[2][1],voice.graph_list(ids['tx_stream'],include_pp=True))
            self.assertTrue(report['hlos_prepared'])
            with self.assertRaises(RuntimeError):setup.prepare_first_native(Gpr(),ids,rate,report)
    def test_prepared_or_inflight_media_and_invalid_rate_are_rejected_before_commands(self):
        class Gpr:
            def command(self,*args):raise AssertionError('must not issue a DSP command')
        for report in ({'hlos_prepared':True},{'hlos_started':True},{'pcm_frames_submitted':1}):
            with self.assertRaises(RuntimeError):setup.prepare_first_native(Gpr(),{},8000,report)
        for rate in (True,0,48000):
            with self.assertRaises(ValueError):setup.prepare_first_native(Gpr(),{},rate,{})
    def test_prepare_rejection_does_not_claim_ready(self):
        ids={'tx_stream':0x7D001000,'tx_rat':0x7D001011,'rx_rat':0x7D001012,'wr':0x7D001002}
        class Gpr:
            def command(self,op,*args):
                if op==graph.PREPARE:raise RuntimeError('rejected')
        report={}
        with self.assertRaises(RuntimeError):setup.prepare_first_native(Gpr(),ids,16000,report)
        self.assertNotIn('hlos_prepared',report)
        self.assertFalse(report['native_first_prepare']['prepare_acknowledged'])

if __name__=='__main__':unittest.main()
