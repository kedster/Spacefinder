import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scan_core import Scanner


class InventoryKeyTests(unittest.TestCase):
    def test_identity_and_receipt_commit_with_the_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "native.db"
            root = Path(tmp) / "input"
            root.mkdir()
            (root / "before").touch()

            def run(cancel=False, incremental=True):
                scan = Scanner(root, db_path=index, backend="crawl", incremental=incremental)
                if cancel:
                    scan.stop()
                scan.run()
                self.assertIsNone(scan.error)
                with closing(sqlite3.connect(index)) as db:
                    return (db.execute("SELECT source,generation,revision FROM inventory_receipt").fetchone(),
                            db.execute("SELECT name,identity FROM inventory_keys").fetchall())

            first, rows = run()
            self.assertTrue(rows[0][1])
            (root / "before").rename(root / "after")
            self.assertEqual(run(cancel=True), (first, rows))
            second, updated = run()
            self.assertEqual(updated, [("after", rows[0][1])])
            self.assertEqual(second[:2], (first[0], 2))
            self.assertNotEqual(first[2], second[2])
            self.assertEqual(run(incremental=False)[1], updated)
            (root / "after").unlink()
            self.assertEqual(run()[1], [])
