import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from .gateway import Ledger
from .reconcile import compare, run


def claim(status):
    return {'request_id': str(uuid.uuid4()), 'resource': 'api', 'container_id': 'a'*64, 'status': status}


class ReconcileTests(unittest.TestCase):
    def test_receipts_unknown_and_missing(self):
        row = claim('acknowledged')
        gateway = dict(row, status='submitted')
        self.assertEqual(compare([row], [gateway])['consistent_receipts'], 1)
        self.assertEqual(compare([dict(row, status='unknown')], [gateway])['unresolved'], 1)
        self.assertEqual(compare([row], [])['django_only'], 1)
        self.assertEqual(compare([], [gateway])['gateway_only'], 1)
        self.assertEqual(compare([row], [dict(gateway, container_id='b'*64)])['identity_mismatch'], 1)
        with self.assertRaises(ValueError):
            compare([row, row], [])

    def test_snapshot_comparison_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / 'ledger.sqlite3'
            Ledger.initialize(ledger)
            row = claim('acknowledged')
            with sqlite3.connect(ledger) as db:
                db.execute('INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (row['request_id'], row['resource'], row['container_id'], 'a'*64,
                     '2026-01-01', 'submitted', '2026-01-01'))
            export = root / 'claims.json'
            export.write_text(json.dumps({'version': 1, 'claims': [row]}))
            export.chmod(0o600)
            before = ledger.read_bytes()
            self.assertEqual(run(export, ledger)['consistent_receipts'], 1)
            self.assertEqual(ledger.read_bytes(), before)
