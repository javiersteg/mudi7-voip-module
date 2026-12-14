"""Sparse, privacy-filtered radio observations; no modem is accessed."""
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from cellular_observation import observe,query_status

class RadioObservations(unittest.TestCase):
    def test_network_and_ims_are_read_for_the_selected_sim_without_identifiers(self):
        calls=[]
        def query(command,sub):
            calls.append((command,sub))
            if command=='AT+QNWINFO':return '\r\n+QNWINFO: "FDD LTE","99999","LTE BAND 3",1234\r\n+QNWINFO: "NR5G","99999","NR5G BAND 28",5678\r\nOK\r\n'
            return '\r\n+QIMSCFG: "ims_status",0,0,2,2,2,2\r\nOK\r\n'
        r=observe(2,query=query)
        self.assertEqual({s for c,s in calls},{2});self.assertEqual(len(calls),2)
        self.assertEqual(r['technologies'],['FDD LTE','NR5G']);self.assertTrue(r['ims_registered'])
        self.assertTrue(r['ims_voice_available']);self.assertNotIn('99999',str(r))
    def test_missing_ims_or_failed_query_is_unknown_not_registered(self):
        r=observe(1,query=lambda *_:'\r\nERROR\r\n')
        self.assertNotIn('ims_registered',r);self.assertNotIn('lte_present',r)
        self.assertIn('ims_error',r)
    def test_stopped_session_does_not_issue_any_queries(self):
        def forbidden(*_):raise AssertionError('query after shutdown')
        r=observe(1,query=forbidden,stopped=lambda:True)
        self.assertEqual(set(r),{'monotonic','at_sub_id'})
    def test_command_or_implicit_subscription_cannot_be_injected(self):
        for c,s in [('ATD112;',1),('AT+QNWINFO',0),('AT+QNWINFO',True)]:
            with self.assertRaises(ValueError):query_status(c,s)

if __name__=='__main__':unittest.main()
