"""Private durable summaries tolerate truncation, bad paths and write failures."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from call_journal import CallJournal, LIMIT, MAX_BYTES


def row(i=1, outcome='answered'):
    return {'id': str(i), 'time': 1000 + i, 'direction': 'incoming', 'line': 'sim1',
            'caller_id': '+34600000000', 'result': 'ended', 'outcome': outcome,
            'duration_seconds': 10, 'secret': 'must-not-be-written'}


class Journal(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'data/calls.json'

    def tearDown(self):
        self.temp.cleanup()

    def test_atomic_private_summary_and_deduplicated_finish(self):
        journal = CallJournal(self.path)
        journal.record(row(outcome='in_progress'))
        journal.record(row())
        restored = CallJournal(self.path)
        self.assertEqual(len(restored.records), 1)
        self.assertEqual(restored.records[0]['outcome'], 'answered')
        self.assertNotIn('secret', self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.path.parent.glob('.calls-*')), [])

    def test_interrupted_call_is_not_fabricated_as_completed(self):
        CallJournal(self.path).record(row(outcome='in_progress'))
        restored = CallJournal(self.path)
        self.assertEqual(restored.records[0]['outcome'], 'unknown_after_restart')
        self.assertIsNone(restored.records[0]['duration_seconds'])

    def test_retention_and_serialized_size_are_bounded(self):
        journal = CallJournal(self.path)
        for n in range(60): journal.record(row(n))
        self.assertEqual(len(journal.records), LIMIT)
        self.assertEqual(journal.records[0]['id'], '30')
        self.assertLess(self.path.stat().st_size, MAX_BYTES)
        self.assertEqual(len(CallJournal(self.path).records), LIMIT)

    def test_corrupt_file_is_reported_and_preserved(self):
        self.path.parent.mkdir(); self.path.write_text('{truncated')
        journal = CallJournal(self.path)
        self.assertEqual(journal.error, 'history_read_failed')
        journal.record(row())
        self.assertEqual(self.path.read_text(), '{truncated')

    def test_symlink_file_or_parent_is_not_followed(self):
        target = Path(self.temp.name) / 'target'; target.mkdir()
        secret = target / 'private'; secret.write_text('untouched')
        self.path.parent.symlink_to(target, target_is_directory=True)
        journal = CallJournal(self.path); journal.record(row())
        self.assertIsNotNone(journal.error)
        self.assertFalse((target / 'calls.json').exists())
        self.path.parent.unlink(); self.path.parent.mkdir(); self.path.symlink_to(secret)
        journal = CallJournal(self.path); journal.record(row())
        self.assertIsNotNone(journal.error)
        self.assertEqual(secret.read_text(), 'untouched')

    def test_failed_replace_preserves_previous_record_and_cleans_temp(self):
        journal = CallJournal(self.path); journal.record(row())
        before = self.path.read_bytes()
        with patch('call_journal.os.replace', side_effect=OSError('storage unavailable')):
            journal.record(row(2))
        self.assertEqual(journal.error, 'history_write_failed')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.glob('.calls-*')), [])

    def test_long_multiline_diagnostic_is_bounded_without_crashing(self):
        item = row(); item['result'] = 'X' * 2000 + '\nnot-a-new-record'
        journal = CallJournal(self.path); journal.record(item)
        self.assertEqual(len(journal.records[0]['result']), 160)
        self.assertIsNone(journal.error)

    def test_filter_and_number_type_evidence_survives_restart(self):
        item = dict(row(), policy='block_es_400', reason='caller_es_400',
                    caller_number_type=0, caller_normalization='type_unconfigured')
        journal = CallJournal(self.path);journal.record(item)
        restored = CallJournal(self.path)
        for key in ('policy','reason','caller_number_type','caller_normalization'):
            self.assertEqual(restored.records[0][key],item[key])

    def test_number_type_metadata_is_a_bounded_optional_byte(self):
        journal = CallJournal(self.path)
        for kind in (None, 0, 255):
            journal.record(dict(row(),caller_number_type=kind))
        for kind in (-1,256,True,'0'):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                journal.record(dict(row(),caller_number_type=kind))

    def test_non_regular_oversize_and_invalid_schema_are_rejected(self):
        self.path.parent.mkdir()
        for raw in ('X' * (MAX_BYTES + 1), '{"schema":true,"records":[]}', '{"schema":1,"records":{}}'):
            self.path.write_text(raw)
            self.assertEqual(CallJournal(self.path).error, 'history_read_failed')
        self.path.unlink(); os.mkfifo(self.path)
        self.assertEqual(CallJournal(self.path).error, 'history_read_failed')


if __name__ == '__main__':
    unittest.main()
