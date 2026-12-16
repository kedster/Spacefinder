"""Drive the source browser against generated inputs and a private catalog."""
import hashlib
import sqlite3
import tempfile
import threading
import time
import tkinter as tk
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from context_sources_gui import SourcesWindow
from context_sources import STRATEGIES


class SourceControlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.ui = SourcesWindow(self.root, self.base / "catalog.sqlite")
        self.root.update()

    def click(self, label):
        button = next(b for b in self.ui.buttons if b.cget("text") == label)
        self.assertFalse(button.instate(["disabled"]))
        button.invoke()
        self.root.update()

    def select(self, name):
        self.ui.tree.selection_set(name)
        self.root.update()

    def refresh(self, label="Refresh selected"):
        self.click(label)
        end = time.monotonic() + 5
        while self.ui.busy and time.monotonic() < end:
            self.root.update()
            time.sleep(0.01)
        self.assertFalse(self.ui.busy)

    def details(self):
        with patch("context_sources_gui.messagebox.showinfo") as show:
            self.click("Details")
        return show.call_args.args[1]

    def test_folder_pause_disconnect_reconnect_remove_and_reenroll(self):
        folder = self.base / "input"
        folder.mkdir()
        original = folder / "stable.txt"
        original.write_text("original")

        def enroll():
            with patch.object(self.ui, "ask", side_effect=["folder", "demo"]), \
                    patch("context_sources_gui.filedialog.askdirectory", return_value=str(folder)), \
                    patch("context_sources_gui.messagebox.askyesno", return_value=False):
                self.click("Add source")
            self.select("demo")
            self.assertEqual(self.ui.rows["demo"]["state"], "never")
            self.assertIn("Metadata only", self.details())
            self.assertIn("Metadata only", self.ui.scope.cget("text"))

        enroll()
        self.refresh()
        first = self.ui.rows["demo"]["last_success"]
        self.assertTrue(first)
        self.click("Resume")
        self.assertEqual(self.ui.rows["demo"]["state"], "current")
        self.click("Pause")
        self.refresh("Refresh all")
        self.assertIn("Skipped", self.ui.notice.get())
        self.assertEqual(self.ui.tree.set("demo", "run"), "Skipped")
        self.click("Resume")
        offline = self.base / "offline"
        folder.rename(offline)
        self.refresh()
        row = self.ui.rows["demo"]
        self.assertEqual((row["state"], row["records"], row["last_success"]), ("stale", 1, first))
        self.assertIn("stale", self.ui.notice.get())
        offline.rename(folder)
        self.refresh()
        self.assertEqual(self.ui.rows["demo"]["state"], "current")
        with patch("context_sources_gui.messagebox.askyesno", return_value=True):
            self.click("Remove")
        self.assertEqual(self.ui.rows["demo"]["records"], 0)
        self.assertNotIn(str(folder), self.details())
        self.assertNotIn(str(folder), self.ui.scope.cget("text"))
        self.assertEqual(original.read_text(), "original")
        enroll()
        self.refresh()
        self.assertEqual(self.ui.rows["demo"]["records"], 1)

    def test_allowed_view_and_vault_scope_and_mixed_refresh(self):
        path = self.base / "view.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE sample(id INTEGER PRIMARY KEY, title TEXT, hidden TEXT);
                INSERT INTO sample VALUES(1, 'allowed', 'secret fixture');
                CREATE VIEW selected AS SELECT * FROM sample;
            """)
        digest = hashlib.sha256(path.read_bytes()).digest()
        with patch.object(self.ui, "ask", side_effect=["relational", "books", "selected", "id", "title"]), \
                patch("context_sources_gui.filedialog.askopenfilename", return_value=str(path)):
            self.click("Add source")
        self.select("books")
        detail = self.details()
        for item in ("selected", "id", "title"):
            self.assertIn(item, detail)
        self.assertNotIn("hidden", detail)
        vault = self.base / "vault"
        vault.mkdir()
        (vault / "one.md").touch()
        (vault / "other.md").touch()
        self.ui.use(lambda s: s.register("notes", "vault", vault, include=["one.md"]))
        self.ui.load()
        self.select("notes")
        self.assertIn("one.md", self.details())
        self.assertNotIn("other.md", self.details())
        self.click("Pause")
        self.refresh("Refresh all")
        self.assertEqual(self.ui.rows["books"]["records"], 1)
        self.assertEqual(self.ui.tree.set("books", "run"), "Refreshed")
        self.assertEqual(self.ui.tree.set("notes", "run"), "Skipped")
        self.assertEqual(self.ui.rows["notes"]["records"], 0)
        self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), digest)

    def test_refresh_shows_active_source_and_retains_previous_data_until_done(self):
        folder = self.base / "input"
        folder.mkdir()
        (folder / "first.txt").touch()
        self.ui.use(lambda s: s.register("sample", "folder", folder))
        self.ui.load()
        self.refresh("Refresh all")
        (folder / "second.txt").touch()
        adapter = STRATEGIES["folder"]
        original = adapter.snapshots
        release = threading.Event()

        def wait_for_ui(row):
            if not release.wait(5):
                raise TimeoutError
            yield from original(row)

        with patch.object(adapter, "snapshots", wait_for_ui):
            self.click("Refresh all")
            try:
                end = time.monotonic() + 3
                while self.ui.tree.set("sample", "run") != "Refreshing" and time.monotonic() < end:
                    self.root.update()
                    time.sleep(0.01)
                self.assertIn("Refreshing sample", self.ui.notice.get())
                self.assertTrue(self.ui.busy)
                self.assertEqual(self.ui.use(lambda s: s.status("sample"))["records"], 1)
            finally:
                release.set()
                end = time.monotonic() + 5
                while self.ui.busy and time.monotonic() < end:
                    self.root.update()
                    time.sleep(0.01)
        self.assertFalse(self.ui.busy)
        self.assertEqual(self.ui.rows["sample"]["records"], 2)
