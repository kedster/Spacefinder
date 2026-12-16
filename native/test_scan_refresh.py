import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import spacefinder
from scan_core import Scanner


class ScanRefreshTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name) / "source"
        self.source.mkdir()
        self.offline = self.source.with_name("offline")
        self.index = str(self.source.with_name("fixture.db"))
        (self.source / "cached.txt").touch()
        worker = Scanner(str(self.source), db_path=self.index, backend="crawl")
        worker.run()
        self.assertIsNone(worker.error)

    def snapshot(self):
        with closing(sqlite3.connect(self.index)) as db:
            return (db.execute("SELECT generation, revision, scanned FROM inventory_receipt").fetchone(),
                    db.execute("SELECT name FROM files ORDER BY name").fetchall())

    def open_app(self):
        app = spacefinder.App(self.index)
        app.withdraw()

        def close():
            if app.scanner:
                app.cancel_scan()
                self.until(app, lambda: app.scanner is None)
            for job in app.tk.splitlist(app.tk.call("after", "info")):
                app.after_cancel(job)
            app.close()
            app.thumbs.pool.shutdown(wait=True)

        self.addCleanup(close)
        app.update()
        return app

    def until(self, app, condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            app.update()
            time.sleep(0.01)
        self.assertTrue(condition())

    def test_disconnect_or_replacement_during_rollup_rolls_back_receipt_and_rows(self):
        before = self.snapshot()
        (self.source / "cached.txt").unlink()
        for replace in (False, True):
            with self.subTest(replace=replace):
                worker = Scanner(str(self.source), db_path=self.index, backend="crawl", incremental=True)
                rollup = worker._rollup

                def disconnect(db):
                    rollup(db)
                    self.source.rename(self.offline)
                    if replace:
                        self.source.mkdir()

                with patch.object(worker, "_rollup", disconnect):
                    worker.run()
                self.assertIsInstance(worker.error, OSError)
                self.assertEqual(worker.unavailable_root, str(self.source))
                self.assertEqual(worker.skipped, 1)
                self.assertEqual(self.snapshot(), before)
                if replace:
                    self.source.rmdir()
                self.offline.rename(self.source)

    def test_scheduled_disconnect_stale_then_manual_reconnect(self):
        before = self.snapshot()
        self.source.rename(self.offline)
        with patch.object(spacefinder, "Scanner") as start:
            app = self.open_app()
            self.assertIsNone(app.schedule_job)
            self.assertIsNone(app.journal_job)
            self.assertFalse(app.follow_journal.get())
            self.assertIsNone(app.scanner)
            start.assert_not_called()
        with patch.object(spacefinder.messagebox, "showerror") as modal:
            app.schedule_minutes = 1
            app.scheduled_scan()
            self.until(app, lambda: app.scanner is None)
            modal.assert_not_called()
            self.assertIsNotNone(app.schedule_job)
            for text in ("Scheduled scan", "Stale", "unavailable", "1 unreadable", "Last refresh"):
                self.assertIn(text, app.status.get())
            self.assertEqual(self.snapshot(), before)
            app.q.set("cached")
            app.run_search()
            self.until(app, lambda: bool(app._result_rows))
            self.assertEqual([row.name for row in app._result_rows.values()], ["cached.txt"])
            self.offline.rename(self.source)
            (self.source / "added.txt").touch()
            app.scan_btn.invoke()
            self.until(app, lambda: app.scanner is None)
            self.assertNotIn("Stale", app.status.get())
            self.assertIn("Rescan", app.status.get())
            self.assertIn("0 unreadable", app.status.get())
            self.assertEqual(self.snapshot()[1], [("added.txt",), ("cached.txt",)])
            modal.assert_not_called()

    def test_buttons_resume_and_cancel_while_last_good_snapshot_remains_visible(self):
        before = self.snapshot()
        (self.source / "added.txt").touch()
        app = self.open_app()
        for cancel in (True, False):
            entered, proceed = threading.Event(), threading.Event()

            class ControlledScan(Scanner):
                def _rollup(self, db):
                    entered.set()
                    if not proceed.wait(5):
                        raise TimeoutError
                    super()._rollup(db)

            with patch.object(spacefinder, "Scanner", ControlledScan):
                app.scan_btn.invoke()
            try:
                self.assertTrue(entered.wait(5))
                app.pause_btn.invoke()
                self.assertTrue(app.status.get().startswith("Pausing"))
            finally:
                proceed.set()
            self.until(app, lambda: app.status.get().startswith("Paused"))
            self.assertTrue(app.scanner.waiting.is_set())
            self.assertIn("Last refresh", app.status.get())
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(app.pause_btn.cget("text"), "Resume")
            (app.cancel_btn if cancel else app.pause_btn).invoke()
            self.until(app, lambda: app.scanner is None)
            self.assertTrue(app.pause_btn.instate(["disabled"]))
            self.assertTrue(app.cancel_btn.instate(["disabled"]))
            if cancel:
                self.assertIn("Scan canceled", app.status.get())
                self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot()[1], [("added.txt",), ("cached.txt",)])
