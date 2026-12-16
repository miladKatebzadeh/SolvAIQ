import os
import tempfile
import unittest
from pathlib import Path

from .filesystem import read_protected, private_ledger_identity
from .gateway import decode


class ProtectedFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config"
        self.path.write_bytes(b'{}')
        self.path.chmod(0o600)

    def test_bounded_read_and_nonfinite_json(self):
        self.assertEqual(read_protected(self.path, 2), b'{}')
        with self.assertRaises(ValueError):
            read_protected(self.path, 1)
        for raw in (b'{"a":NaN}', b'{"a":Infinity}', b'{"a":-Infinity}', b'{"a":1,"a":2}'):
            with self.assertRaises(ValueError):
                decode(raw)

    def test_untrusted_writer_and_parent_are_rejected(self):
        self.path.chmod(0o622)
        with self.assertRaises(ValueError):
            read_protected(self.path, 100)
        self.path.chmod(0o600)
        self.path.parent.chmod(0o777)
        try:
            with self.assertRaises(ValueError):
                read_protected(self.path, 100)
            with self.assertRaises(ValueError):
                private_ledger_identity(self.path)
        finally:
            self.path.parent.chmod(0o700)

    def test_symlink_fifo_and_hardlink_are_rejected(self):
        other = self.path.with_suffix(".other")
        other.symlink_to(self.path)
        with self.assertRaises(OSError):
            read_protected(other, 100)
        other.unlink()
        os.mkfifo(other, 0o600)
        with self.assertRaises(ValueError):
            read_protected(other, 100)
        other.unlink()
        os.link(self.path, other)
        with self.assertRaises(ValueError):
            read_protected(self.path, 100)
