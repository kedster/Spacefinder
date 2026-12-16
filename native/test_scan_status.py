import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import spacefinder
import windows_disk
from scan_core import Scanner


class ScanStatusTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "fixture"
        self.child = self.root / "nested"
        self.child.mkdir(parents=True)
        (self.child / "stable.txt").write_text("fixture")
        self.index = str(self.root.parent / "temp.db")
        self.scan()

    def scan(self, **kwargs):
        scanner = Scanner(str(self.root), db_path=self.index, backend="crawl", **kwargs)
        scanner.run()
        self.assertIsNone(scanner.error)
        return scanner

    def snapshot(self):
        with closing(sqlite3.connect(self.index)) as db:
            return (db.execute("SELECT scanned FROM meta").fetchone()[0],
                    db.execute("SELECT name FROM files ORDER BY name").fetchall())

    def test_unreadable_subtree_cannot_replace_complete_index(self):
        before = self.snapshot()
        (self.root / "new.txt").touch()
        crawl = windows_disk.crawl

        def disconnected(path, ref):
            if Path(path) == self.child:
                raise PermissionError("synthetic disconnect")
            yield from crawl(path, ref)

        with patch.object(windows_disk, "crawl", disconnected):
            for incremental, changed in ((True, ()), (False, ()), (True, [str(self.child)])):
                with self.subTest(incremental=incremental, changed=bool(changed)):
                    scanner = Scanner(str(self.root), db_path=self.index, backend="crawl",
                                      incremental=incremental, changed=changed)
                    scanner.run()
                    self.assertEqual(scanner.skipped, 1)
                    self.assertIsNotNone(scanner.error)
                    self.assertEqual(self.snapshot(), before)
        self.scan(incremental=True)
        self.assertEqual(self.snapshot()[1], [("new.txt",), ("stable.txt",)])

    def test_first_scan_with_unreadable_entries_is_partial_until_retry(self):
        self.index = str(self.root.parent / "first.db")
        with patch.object(windows_disk, "crawl", side_effect=PermissionError):
            self.assertEqual(self.scan().skipped, 1)
        with closing(sqlite3.connect(self.index)) as db:
            skipped = spacefinder.scan_details(db)[1]
            self.assertEqual(skipped, 1)
            self.assertIn("Partial index", spacefinder.App._index_stamp(self.snapshot()[0], skipped))
        self.assertEqual(self.scan(incremental=True).skipped, 0)
        self.assertEqual(self.snapshot()[1], [("stable.txt",)])

    def test_cancel_at_final_checkpoint_rolls_back_and_resume_commits(self):
        before = self.snapshot()
        (self.root / "new.txt").touch()

        class AtCommit(Scanner):
            def _rollup(self, db):
                super()._rollup(db)
                self.pause()

        for cancel in (True, False):
            scanner = AtCommit(str(self.root), db_path=self.index, backend="crawl", incremental=True)
            worker = threading.Thread(target=scanner.run, daemon=True)
            worker.start()
            try:
                self.assertTrue(scanner.waiting.wait(5))
                self.assertEqual(self.snapshot(), before)
            finally:
                if cancel:
                    scanner.stop()
                else:
                    scanner.resume()
                worker.join(5)
            self.assertTrue(scanner.done)
            self.assertIsNone(scanner.error)
            self.assertEqual(scanner.cancelled, cancel)
            if cancel:
                self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot()[1], [("new.txt",), ("stable.txt",)])

    def test_desktop_reports_worker_acknowledgement_and_keeps_cached_search(self):
        reached = threading.Event()
        proceed = threading.Event()

        class SlowScan(Scanner):
            def _rollup(self, db):
                reached.set()
                if not proceed.wait(5):
                    raise TimeoutError
                super()._rollup(db)

        app = spacefinder.App(self.index)
        app.withdraw()

        def until(condition):
            end = time.monotonic() + 5
            while not condition() and time.monotonic() < end:
                app.update()
                time.sleep(0.01)
            self.assertTrue(condition())

        try:
            app.update()
            self.assertIsNone(app.scanner)
            self.assertIsNone(app.schedule_job)
            self.assertIsNone(app.journal_job)
            (self.child / "stable.txt").unlink()
            (self.child / "new.txt").touch()
            with patch.object(spacefinder, "Scanner", SlowScan):
                app.scan_btn.invoke()
            self.assertTrue(reached.wait(5))
            app.pause_btn.invoke()
            self.assertTrue(app.status.get().startswith("Pausing"))
            proceed.set()
            until(lambda: app.status.get().startswith("Paused"))
            self.assertTrue(app.scanner.waiting.is_set())
            app.q.set("stable")
            app.run_search()
            self.assertEqual([row.name for row in app._result_rows.values()], ["stable.txt"])
            app.cancel_btn.invoke()
            until(lambda: app.scanner is None)
            self.assertIn("Scan canceled", app.status.get())
            self.assertIn("Last refresh", app.status.get())
            self.assertEqual(self.snapshot()[1], [("stable.txt",)])
            app.scan_btn.invoke()
            until(lambda: app.scanner is None)
            self.assertEqual(self.snapshot()[1], [("new.txt",)])
            self.assertIn("Last refresh", app.status.get())
        finally:
            proceed.set()
            for job in app.tk.splitlist(app.tk.call("after", "info")):
                app.after_cancel(job)
            app.close()
