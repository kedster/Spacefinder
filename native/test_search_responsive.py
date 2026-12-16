import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from reports import file_rows
from searches import RESULT_LIMIT, SearchWorker
from spacefinder import App, Scanner


class StreamedSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        base = Path(temp.name)
        cls.index = str(base / "test #1.sqlite")
        root = base / "fixture"
        root.mkdir()
        for n in range(RESULT_LIMIT + 3):
            ext = "log" if n % 3 else "txt"
            (root / f"résumé-{n:04}.{ext}").write_bytes(b"x" * (1 + n % 10))
        scanner = Scanner(str(root), db_path=cls.index, backend="crawl")
        scanner.run()
        if scanner.error:
            raise RuntimeError(scanner.error)

    def setUp(self):
        self.app = App(self.index)
        self.addCleanup(self.close)
        self.app.tabs.select(self.app.results_tab)
        self.settle()

    def close(self):
        worker = self.app._search_worker
        for pending in self.app.tk.splitlist(self.app.tk.call("after", "info")):
            self.app.after_cancel(pending)
        self.app.close()
        self.app.thumbs.pool.shutdown(wait=True)
        if worker:
            worker.join(2)

    def pump_until(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), deadline, "Tk search stalled")
            self.app.update()
            time.sleep(0.001)

    def settle(self):
        self.pump_until(lambda: not self.app._search_worker and not self.app._search_job)
        self.app.update_idletasks()

    def test_order_limits_history_and_errors(self):
        app = self.app
        self.assertEqual(len(app._result_rows), RESULT_LIMIT)
        for query in ("RÉSUMÉ 00", "résumé-0?00.txt", "re:01[0-9]+", "absent"):
            app.q.set(query)
            app.run_search()
            self.settle()
            expected = list(file_rows(app.db, query=query, limit=RESULT_LIMIT))
            self.assertEqual(list(app._result_rows.values()), expected)
            self.assertEqual(app.search_store.recent()[0].query, query)
        app.q.set("re:(")
        app.run_search()
        self.settle()
        self.assertIn("Invalid search expression", app.status.get())
        self.assertEqual(app.search_store.recent()[0].query, "absent")
        self.assertTrue(app.stop_search.instate(["disabled"]))

    def test_typing_filters_and_stop_while_reader_is_blocked(self):
        app = self.app
        release = threading.Event()
        self.addCleanup(release.set)

        def slow(db, **args):
            rows = file_rows(db, **args)
            yield next(rows)
            release.wait(5)
            yield from rows

        with patch("searches.file_rows", slow):
            app.search()
            first = app._search_worker
            self.pump_until(lambda: len(app._result_rows) == 1)
            app.after(0, app.q.set, "000")
            self.pump_until(first.cancelled.is_set)
            self.pump_until(lambda: app._search_worker is not None)
            second = app._search_worker
            app.cat.set("Documents")
            app.search()
            self.assertTrue(second.cancelled.is_set())
            third = app._search_worker
            self.pump_until(lambda: len(app._result_rows) == 1)
            app.stop_search.invoke()
            self.assertTrue(third.cancelled.is_set())
            self.assertFalse(app._search_job)
            self.assertIsNone(app._search_worker)
        app.search()
        self.settle()
        release.set()
        for worker in (first, second, third):
            worker.join(2)
            self.assertFalse(worker.is_alive())
        app.update()
        expected = list(file_rows(app.db, **app.search_args(), limit=RESULT_LIMIT))
        self.assertEqual(list(app._result_rows.values()), expected)

    def test_no_match_sqlite_scan_interrupts_before_first_row(self):
        started = threading.Event()
        interrupted = threading.Event()

        def long_scan(db, **args):
            started.set()
            try:
                db.execute("SELECT count(*) FROM files a, files b, files c").fetchone()
            except sqlite3.OperationalError as exc:
                if "interrupt" in str(exc).lower():
                    interrupted.set()
                raise
            return ()

        with patch("searches.file_rows", long_scan):
            worker = SearchWorker(self.index, {})
            worker.start()
            self.assertTrue(started.wait(2))
            worker.cancelled.set()
            worker.join(2)
            self.assertTrue(interrupted.is_set())
            self.assertFalse(worker.is_alive())
            self.assertIsNone(worker.rows.get_nowait())


if __name__ == "__main__":
    unittest.main()
