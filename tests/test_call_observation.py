"""Caller identity, hold and waiting observation without unintended ATH."""
import sys,unittest
from pathlib import Path
sys.path[:0]=[str(Path(__file__).resolve().parents[1]),str(Path(__file__).resolve().parent)]
from call_control import read_voice_details,read_voice_snapshot
import test_call_control as fixtures
class Observation(unittest.TestCase):
 setUp=fixtures.Lifecycle.setUp
 tearDown=fixtures.Lifecycle.tearDown
 ring=fixtures.Lifecycle.ring
 ready=fixtures.Lifecycle.ready
 def test_real_international_caller_in_originate(self):
  self.modem.numbers[1]='+34123456789';session=self.ring()
  self.assertIn('<+34123456789>',self.manager.actions[-1]['CallerID'])
  self.assertEqual(session.cellular_details['number'],'+34123456789')
 def test_held_call_is_observed_and_can_end(self):
  session=self.ring();self.ready(session);self.modem.status[1]=[(4,1,1)]
  self.controller.monitor();self.assertIs(self.controller.current,session)
  self.assertEqual(self.controller.rpc({'method':'status','uuid':session.token})['state'],'held')
  self.controller.finish(session);self.assertIn(('ATH',1),self.modem.commands)
 def test_waiting_call_does_not_end_owned_call(self):
  session=self.ring();self.ready(session);self.modem.status[1]=[(4,1,0),(5,1,5)]
  self.controller.monitor();self.assertIs(self.controller.current,session)
  self.assertEqual(session.cellular_details['waiting_calls'],[5])
  self.assertNotIn(('ATH',1),self.modem.commands)
 def test_remote_hangup_ends_sip_after_two_confirmed_empty_polls(self):
  session=self.ring();self.ready(session);self.modem.status[1]=[]
  self.controller.monitor();self.assertIs(self.controller.current,session)
  self.controller.monitor();self.assertIsNone(self.controller.current)
  self.assertTrue(any(x['Action']=='Hangup' for x in self.manager.actions))
class Parsing(unittest.TestCase):
 def test_international_type_and_privacy(self):
  calls,nums,details=read_voice_details(1,lambda *_:'+CLCC: 4,1,0,0,1,"34123456789",145\r\nOK\r\n')
  self.assertEqual(nums[4],'+34123456789');self.assertTrue(details[4]['multiparty'])
  with self.assertRaisesRegex(RuntimeError,'multiparty'):read_voice_snapshot(1,lambda *_:'+CLCC: 4,1,0,0,1\r\nOK\r\n')
  _,nums,d=read_voice_details(1,lambda *_:'+CLCC: 4,1,4,0,0,"",128\r\nOK\r\n')
  self.assertEqual(nums,{});self.assertEqual(d[4]['presentation'],'unavailable')
if __name__=='__main__':unittest.main()
