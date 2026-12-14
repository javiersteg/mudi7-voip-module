# SPDX-License-Identifier: AGPL-3.0-only
import ipaddress
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from configure import setup
from modem_at import at
from owned_voice_media import verified_line
from voice_diagnostics import crc16_x25, get_mask, mask_reply, records, set_mask


class CommunitySetup(unittest.TestCase):
    def test_setup_gives_each_enabled_sim_its_own_local_credentials(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            lan = ipaddress.IPv4Interface('192.0.2.1/24')
            setup(root, lan)
            saved = (root / 'sip-credentials.json').read_bytes()
            settings = json.loads((root / 'lines.json').read_text())
            self.assertTrue(verified_line(settings['lines'][0]))
            self.assertFalse(verified_line(settings['lines'][1]))
            initial = (root / 'asterisk/pjsip.conf').read_text()
            self.assertIn('bind=192.0.2.1:5060', initial)
            self.assertIn('permit=192.0.2.0/24', initial)
            self.assertNotIn('[5802]', initial)
            setup(root, lan, sim2=True)
            self.assertEqual((root / 'sip-credentials.json').read_bytes(), saved)
            settings = json.loads((root / 'lines.json').read_text())
            self.assertTrue(all(verified_line(line) for line in settings['lines']))
            self.assertIn('[5802]', (root / 'asterisk/pjsip.conf').read_text())
            dialplan = (root / 'asterisk/extensions.conf').read_text()
            self.assertIn('outgoing/sim2', dialplan)
            self.assertEqual(dialplan.count('601,1,Goto(diagnostics,601,1)'), 2)
            for path in (root / 'softphone.txt', root / 'controller-credentials.json', root / 'asterisk/pjsip.conf'):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_unrelated_at_mutations_are_rejected_before_io(self):
        with patch('modem_at.subprocess.run') as run:
            for value, slot in (('AT+CFUN=0', 1), ('ATD+12025550123;\nATH', 1), ('AT+CLCC', 0)):
                with self.assertRaises(ValueError):
                    at(value, slot)
            run.assert_not_called()

    def test_fragmented_callback_verifies_crc_and_exact_mask(self):
        from collections import Counter
        import struct
        payload = b'\x99\x01\x7e\x7d' + bytes(18)
        wire = payload + struct.pack('<H', crc16_x25(payload))
        escaped = wire.replace(b'\x7d', b'\x7d\x5d').replace(b'\x7e', b'\x7d\x5e') + b'\x7e'
        pending, counters = bytearray(), Counter()
        self.assertEqual(list(records(pending, escaped[:5], counters)), [])
        self.assertEqual(list(records(pending, escaped[5:], counters)), [payload])
        self.assertEqual(list(records(pending, b'bad\x7e', counters)), [])
        self.assertEqual(counters['callback_frame_errors'], 1)
        request = set_mask(17, 6)
        self.assertTrue(mask_reply(request[:6] + b'\x01\x00' + struct.pack('<I', 6), request, 6, readback=False))
        query = get_mask(17)
        self.assertFalse(mask_reply(query + b'\x01\x00\x00' + struct.pack('<I', 0), query, 6, readback=True))
        self.assertIsNone(mask_reply(payload, query, 6, readback=True))


if __name__ == '__main__':
    unittest.main()
