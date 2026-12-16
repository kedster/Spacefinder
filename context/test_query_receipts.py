"""Exercise saved evidence searches with generated, explicitly enrolled content."""
from contextlib import closing
import sqlite3
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path

from context_sources import Sources
from source_preview import EvidenceWindow, LIMIT


class RerunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve() / "sample"
        self.folder.mkdir()
        self.db = self.folder.parent / "context.sqlite"
        self.sources = Sources(self.db)
        self.addCleanup(self.sources.close)
        (self.folder / "copper.txt").write_text("evidence never stored in the receipt", encoding="utf8")
        self.sources.register("demo", "folder", self.folder, body=True)
        self.sources.refresh("demo")
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.window = EvidenceWindow(self.root, self.db, "demo")

    def wait(self):
        end = time.monotonic() + 4
        while self.window.stop and time.monotonic() < end:
            self.root.update()
            time.sleep(.01)
        self.assertIsNone(self.window.stop)
        self.root.update()

    def save(self, question):
        w = self.window
        w.input.set(question)
        w.submit.invoke()
        self.wait()
        self.assertTrue(w.save_button.instate(["!disabled"]))
        w.save_button.invoke()
        return w.tests[w.saved.current()]

    def test_restore_compare_and_forget_without_copying_evidence(self):
        question = "  EvIdEnCe  "
        self.assertFalse(self.window.store.path.exists())
        first = self.save(question)
        self.assertEqual(first.latest.count, 1)
        self.assertIn("never stored", self.window.detail.get("1.0", "end"))
        self.window.destroy()
        self.window = w = EvidenceWindow(self.root, self.db, "demo")
        self.assertIn(question, w.summary.get("1.0", "end"))
        self.assertIn("600 characters", w.summary.get("1.0", "end"))
        self.assertNotIn(b"never stored", w.store.path.read_bytes())
        w.input.set("different")
        w.rerun_button.invoke()
        self.wait()
        self.assertEqual(w.entry.get(), question)
        self.assertIn("Same shown evidence", w.summary.get("1.0", "end"))
        previous = w.tests[0].latest
        self.sources.catalog.exclude("source:demo", "copper.txt")
        w.rerun_button.invoke()
        self.wait()
        self.assertFalse(w.hits)
        self.assertEqual(w.tests[0].latest.reason, "no matches")
        self.assertEqual(w.tests[0].previous, previous)
        self.assertNotIn("never stored", w.detail.get("1.0", "end"))
        w.delete_button.invoke()
        self.assertFalse(w.store.load())
        self.assertNotIn(question.encode(), w.store.path.read_bytes())

    def test_paused_changed_and_cancelled_runs_preserve_history(self):
        w = self.window
        first = self.save("copper")
        w.rerun_button.invoke()
        w.submit.invoke()
        self.assertFalse(w.hits)
        self.assertEqual(w.store.load(), [first])
        self.sources.set_paused("demo", True)
        w.rerun_button.invoke()
        self.wait()
        self.assertEqual(w.store.load(), [first])
        self.assertFalse(w.hits)
        self.sources.set_paused("demo", False)
        self.sources.refresh("demo")
        w.rerun_button.invoke()
        self.sources.catalog.exclude("source:demo", "copper.txt")
        self.wait()
        self.assertFalse(w.hits)
        self.assertEqual(w.store.load(), [first])

    def test_limit_receipt_and_mismatched_configuration(self):
        for i in range(LIMIT + 3):
            (self.folder / f"sample-{i}.txt").touch()
        self.sources.refresh("demo")
        w = self.window
        test = self.save("sample-")
        self.assertEqual(test.latest.count, LIMIT)
        self.assertEqual(test.latest.reason, "match limit")
        with closing(sqlite3.connect(w.store.path)) as db, db:
            db.execute("UPDATE tests SET settings='{}'")
        w.load_tests()
        self.assertTrue(w.rerun_button.instate(["disabled"]))
        self.assertIn("different search settings", w.summary.get("1.0", "end"))

    def test_no_unrelated_store_writes(self):
        path = self.window.store.path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE unrelated(value TEXT)")
        before = path.read_bytes()
        self.window.input.set("absent")
        self.window.submit.invoke()
        self.wait()
        self.window.save_button.invoke()
        self.assertIn("could not be saved", self.window.notice["text"])
        self.assertEqual(path.read_bytes(), before)
