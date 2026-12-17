"""Exercise private mode with temporary, generated media and no enrolled sources."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import features
import media_library as lib
import session_store
from ebook_review import ReviewStore
from review_analysis import current_review, analyze_review
from scan_core import Scanner, connect
from searches import SearchCriteria, SearchStore, SearchWorker
from spacefinder import App, main


class PrivateWindow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "files"
        self.dest = self.root / "album"
        self.dest.mkdir(parents=True)
        self.file = self.root / "sample.epub"
        self.file.write_bytes(b"fixture")
        self.stop = threading.Event()
        self.original = self.base/"normal.db"
        self.original.write_bytes(b"normal database sentinel")
        home = patch("session_store.Path.home", return_value=self.base)
        home.start()
        self.addCleanup(home.stop)
        self.index = session_store.begin()
        self.addCleanup(session_store.end, self.index)

    def scan(self):
        job = Scanner(str(self.root), db_path=self.index, backend="crawl", enrich=True)
        job.run()
        self.assertIsNone(job.error)
        self.assertFalse(job.enricher.error)

    def test_all_databases_are_memory_only_and_late_workers_cannot_reopen(self):
        before = set(self.base.rglob("*"))
        self.scan()
        with closing(connect(self.index)) as db, lib.library(self.index) as side:
            for handle in db, side:
                self.assertEqual(handle.execute("PRAGMA database_list").fetchone()[2], "")
                self.assertEqual(handle.execute("PRAGMA temp_store").fetchone()[0], 2)
            row, = lib.Selection(self.index, {}).rows(side, self.stop)
            self.assertIsNotNone(lib.enrichment(side, row))
        store = SearchStore(self.index)
        criteria = SearchCriteria("sample")
        store.remember(criteria)
        store.save("example", criteria)
        self.assertEqual(store.recent(), [criteria])
        self.assertEqual(store.saved(), [("example", criteria)])
        worker = SearchWorker(self.index, {})
        worker.start()
        worker.join(5)
        self.assertEqual(worker.rows.get_nowait().name, self.file.name)
        self.assertIsNone(worker.rows.get_nowait())
        books = current_review(self.index)
        with ReviewStore(analyze_review(books, probe=False)) as review:
            self.assertEqual(review.db.execute("PRAGMA database_list").fetchone()[2], "")
            self.assertEqual(review.db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0], 1)
        other = session_store.begin()
        self.addCleanup(session_store.end, other)
        self.assertFalse(SearchStore(other).recent())
        with closing(connect(other)) as blank:
            self.assertIsNone(blank.execute("SELECT 1 FROM sqlite_master").fetchone())
        session_store.end(self.index)
        for late in (lambda: connect(self.index), lambda: store.remember(criteria), lambda: current_review(self.index)):
            with self.assertRaises(sqlite3.OperationalError):
                late()
        self.assertEqual(before, set(self.base.rglob("*")))
        self.assertEqual(self.original.read_bytes(), b"normal database sentinel")

    @unittest.skipUnless(os.name == "nt", "Windows transfers")
    def test_private_move_and_copy_update_view_without_disk_index_or_rescan(self):
        self.scan()
        with lib.library(self.index) as db:
            row, = lib.Selection(self.index, {}).rows(db, self.stop)
        noop = lambda message: None
        lib.edit(self.index, [row], "Keep", "local", self.stop, noop)
        with patch("media_reindex.reindex_moves", side_effect=AssertionError), \
                patch("scan_core.Scanner.run", side_effect=AssertionError):
            for retain in (True, False):
                rows, plan, _ = lib.prepare(self.index, [row], str(self.dest), self.stop, noop, retain=retain)
                result, receipt = lib.migrate(self.index, rows, plan, self.stop, noop)
                self.assertEqual(result[0].status, "duplicated" if retain else "moved")
                self.assertEqual(receipt["state"], "private")
                self.assertEqual(self.file.exists(), retain)
                with lib.library(self.index) as side:
                    listed = list(lib.Selection(self.index, {}, tag="local").rows(side, self.stop))
                    self.assertEqual(len(listed), 2)
                    for item in listed:
                        self.assertEqual(Path(item.path).read_bytes(), b"fixture")
            self.assertIsNone(lib.repair(self.index))
            session_store.forget_recycled(self.index, [str(self.dest)])
            with closing(connect(self.index)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone()[0], 0)
        self.assertFalse(Path(self.index).parent.exists())
        self.assertEqual(len(list(self.dest.iterdir())), 2)

    def test_private_ui_does_not_load_preferences_cache_thumbnails_or_launch_schedules(self):
        cache = self.base / "thumbnail-cache"
        with patch("features.THUMB_DIR", str(cache)), patch("features._render", return_value=b"fixture"):
            self.assertEqual(features.render_thumb(str(self.file), 32, private=True), b"fixture")
            self.assertFalse(cache.exists())
        app = App(self.original, private=True)
        app.withdraw()
        token = app.db_path
        try:
            app.update_idletasks()
            self.assertIn("PRIVATE", app.title())
            menu = app.nametowidget(app["menu"])
            menus = {menu.entrycget(i, "label") for i in range(menu.index("end")+1)
                     if menu.type(i) == "cascade"}
            self.assertNotIn("Sources", menus)
            scan = menu.nametowidget(menu.entrycget("Scan", "menu"))
            labels = {scan.entrycget(i, "label") for i in range(scan.index("end")+1)
                      if scan.type(i) != "separator"}
            self.assertNotIn("Schedule scans…", labels)
            self.assertNotIn("Live NTFS updates", labels)
            self.assertFalse(app.read_targets())
            app.set_targets([str(self.root)])
            app.start_scan(scheduled=True)
            app.start_scan(journal_only=True)
            self.assertIsNone(app.scanner)
            app.save_preferences()
            with patch("desktop_tools.filedialog.asksaveasfilename", side_effect=AssertionError):
                app.save_index_snapshot()
            self.assertTrue(session_store.private(token))
        finally:
            app.close()
            app.thumbs.pool.shutdown(wait=True)
        self.assertFalse(Path(token).parent.exists())
        self.assertEqual(self.original.read_bytes(), b"normal database sentinel")
        with self.assertRaises(sqlite3.OperationalError):
            connect(token)

    def test_launch_is_explicit_and_never_passes_current_targets_or_index(self):
        with patch("spacefinder.subprocess.Popen") as launch:
            App.open_private(None)
            args = launch.call_args.args[0]
            self.assertEqual(args[-1], "--private")
            self.assertNotIn(str(self.original), args)
        with patch("spacefinder.App") as app:
            main(["--private"])
            app.assert_called_once_with(private=True)
            app.return_value.mainloop.assert_called_once()

    def test_abrupt_exit_never_creates_index_or_recovery_files(self):
        before = set(self.base.rglob("*"))
        worker = """
import os, sys
sys.path.insert(0, sys.argv[1])
def audit(event, args):
    if event == 'sqlite3.connect' and 'mode=memory' not in str(args[0]) and str(args[0]) != ':memory:':
        os._exit(42)
sys.addaudithook(audit)
from spacefinder import App
from scan_core import Scanner
from searches import SearchCriteria
from review_analysis import current_review
from media_library import library
app = App(private=True)
app.withdraw()
job = Scanner(sys.argv[2], db_path=app.db_path, backend='crawl', enrich=True)
job.run()
assert not job.error and not job.enricher.error
app.search_store.remember(SearchCriteria('sample'))
app.save_preferences()
current_review(app.db_path)
with library(app.db_path) as db:
    assert db.execute('SELECT count(*) FROM enriched').fetchone()[0] == 1
    os._exit(17)
"""
        env = dict(os.environ, USERPROFILE=str(self.base), HOME=str(self.base),
                   TEMP=str(self.base), TMP=str(self.base))
        result = subprocess.run([sys.executable, "-B", "-c", worker, str(Path(__file__).resolve().parent),
                                 str(self.root)], env=env, cwd=self.base, timeout=30, capture_output=True)
        self.assertEqual(result.returncode, 17)
        self.assertEqual(before, set(self.base.rglob("*")))
        self.assertEqual(self.original.read_bytes(), b"normal database sentinel")
