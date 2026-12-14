import sys,unittest
from pathlib import Path
sys.path[:0]=[str(Path(__file__).resolve().parents[1]),str(Path(__file__).resolve().parent)]
from call_control import rtcp_observation,sip_quality_snapshot
import test_call_control as fixtures

class Quality(unittest.TestCase):
 def event(self,kind='RTCPReceived'):
  return {'Event':kind,'ReportCount':'1','Report0SourceSSRC':'0x0000007b','Report0IAJitter':'160','Report0FractionLost':'8','Report0CumulativeLost':'3','RTT':'0.125','From':'private-address','CallerIDNum':'private-caller'}
 def test_direction_and_units_are_receiver_based(self):
  r=rtcp_observation(self.event());self.assertEqual(r['jitter_ms'],20);self.assertEqual(r['rtt_ms'],125)
  self.assertEqual(r['interval_loss_percent'],3.125);self.assertEqual(r['direction'],'cellular_to_linphone')
  self.assertEqual(rtcp_observation(self.event('RTCPSent'))['direction'],'linphone_to_cellular')
  self.assertNotIn('private',str(r));self.assertNotIn('From',r)
  self.assertEqual(r['source_ssrc'],123)
 def test_missing_malformed_multiple_streams_and_nonfinite_are_unknown(self):
  for field,value in [('ReportCount','0'),('ReportCount','2'),('Report0IAJitter','NaN'),('Report0FractionLost','256'),('Report0SourceSSRC',''),('Report0CumulativeLost','x'*50000)]:
   event=self.event();event[field]=value;self.assertIsNone(rtcp_observation(event))
  event=self.event();event.pop('RTT');self.assertIsNone(rtcp_observation(event)['rtt_ms'])
 def test_maximums_are_bounded_and_reset_on_ssrc_change(self):
  event=self.event();first=rtcp_observation(event);event['Report0IAJitter']='0'
  second=rtcp_observation(event,first);self.assertEqual(second['max_jitter_ms'],20);self.assertEqual(second['reports_observed'],2)
  event['Report0SourceSSRC']='124';third=rtcp_observation(event,second);self.assertEqual(third['max_jitter_ms'],0);self.assertEqual(third['reports_observed'],1)


class ScopedQuality(unittest.TestCase):
 setUp=fixtures.Lifecycle.setUp
 tearDown=fixtures.Lifecycle.tearDown
 ring=fixtures.Lifecycle.ring
 def test_reports_never_fill_control_queue_and_foreign_channels_are_ignored(self):
  s=self.ring();event=Quality().event();event.update(Channel='PJSIP/5801-12345678',Linkedid=s.token)
  for _ in range(300):self.controller.on_event(event)
  self.assertEqual(self.controller.events.qsize(),0);self.assertEqual(sip_quality_snapshot(s)[0]['reports_observed'],300)
  event['Linkedid']='other-call';event['Report0IAJitter']='8000';self.controller.on_event(event)
  self.assertEqual(sip_quality_snapshot(s)[0]['jitter_ms'],20)
  self.controller.finish(s);self.assertEqual(self.controller.call_history[-1]['sip_quality'][0]['reports_observed'],300)

if __name__=='__main__':unittest.main()
