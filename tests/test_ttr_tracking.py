"""Validate firmware cancellation metadata against the exact owned endpoint."""
import struct,sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime/pcm'))
import owned_ttr_metadata as md
class Tracking(unittest.TestCase):
 def event(self,consumer,status=1,source=0x7d522b33,token=3022):
  return struct.pack('<7I',md.TTR_ID,source,consumer,1,token,0,status)
 def check(self,payload):return md.tracking_event(payload,0x7d522b33,0x7d522b31,{3022:1},0x7c600ea8)
 def test_recorded_client_cancellation_is_accepted(self):
  raw=bytes.fromhex('3c10000a332b527da80e607c01000000ce0b00000000000001000000')
  self.assertTrue(self.check(raw)['client_cancel_drop'])
 def test_ordinary_owned_mailbox_and_zero_drop(self):
  self.assertFalse(self.check(self.event(0x7d522b3b))['client_cancel_drop'])
  self.assertEqual(self.check(self.event(0))['status'],1)
 def test_foreign_client_and_unknown_submission_are_rejected(self):
  for data in (self.event(0x7c600ea9),self.event(0x7c600ea8,status=0),self.event(0x7d522b3b,source=0x7d522b34),self.event(0x7d522b3b,token=3023),self.event(0x7d522b3b,status=2),b''):
   with self.subTest(data=data.hex()):
    with self.assertRaises(ValueError):self.check(data)
if __name__=='__main__':unittest.main()
