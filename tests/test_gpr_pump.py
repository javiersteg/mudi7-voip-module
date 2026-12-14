"""Exercise asynchronous RX delivery independently of TX waits; no DSP access."""
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime/pcm'))
import owned_pcm_graph as graph

class GprPump(unittest.TestCase):
    def setUp(self):
        self.host,self.peer=socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
        self.gpr=graph.Gpr(self.host.fileno())
        self.gpr.record=lambda entry:self.gpr.log.append(entry)

    def tearDown(self):
        self.host.close();self.peer.close()

    def reply(self,source,token,opcode,payload=b''):
        self.peer.sendall(graph.words(((24+len(payload))<<8)|0x60,
            3|(graph.DOMAIN<<8),source,self.gpr.port,token,opcode)+payload)

    def test_rx_can_be_received_before_a_tx_wait_and_remains_attributed(self):
        self.gpr.tokens.update((101,102))
        self.reply(0x7d000004,101,graph.READ_DONE,b'owned-rx')
        self.reply(0x7d000003,102,graph.WRITE_DONE,b'owned-tx')
        self.assertEqual(self.gpr.pump(),2)
        self.assertEqual(self.gpr.pending[0],(0x7d000004,101,graph.READ_DONE,b'owned-rx'))
        self.assertEqual(self.gpr.wait(0x7d000003,102,graph.WRITE),
                         (graph.WRITE_DONE,b'owned-tx'))
        self.assertEqual(len(self.gpr.pending),1)
        self.assertEqual(self.gpr.pump(),0)

    def test_work_is_bounded_and_foreign_tokens_are_rejected(self):
        self.gpr.tokens.add(101)
        for _ in range(3):self.reply(0x7d000004,101,graph.READ_DONE)
        self.assertEqual(self.gpr.pump(2),2)
        self.assertEqual(self.gpr.pump(),1)
        self.reply(0x7d000004,999,graph.READ_DONE)
        with self.assertRaisesRegex(ValueError,'foreign token'):self.gpr.pump()
        with self.assertRaises(ValueError):self.gpr.pump(0)

    def test_deadline_keeps_unread_replies_for_the_next_media_tick(self):
        self.gpr.tokens.update((101,102))
        self.reply(0x7d000004,101,graph.READ_DONE)
        self.reply(0x7d000004,102,graph.READ_DONE)
        with patch.object(graph.time,'monotonic',side_effect=(1.0,1.020)):
            self.assertEqual(self.gpr.pump(deadline=1.018),1)
        self.assertEqual(len(self.gpr.pending),1)
        self.assertIn(102,self.gpr.tokens)
        self.assertEqual(self.gpr.pump(),1)
        self.assertEqual({message[1] for message in self.gpr.pending},{101,102})

if __name__=='__main__':unittest.main()
