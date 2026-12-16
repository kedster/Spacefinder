"""Evidence UI and privacy checks. All catalogs and source files are disposable."""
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

from context_catalog import Observation
from context_sources import Sources
from context_sources_gui import SourcesWindow
from source_preview import LIMIT, Unavailable, preview, reader, search


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.db = self.base / "catalog.sqlite"
        self.folder = self.base / "books"
        self.folder.mkdir()
        self.sources = Sources(self.db)
        self.addCleanup(self.sources.close)

    def enroll(self, **kwargs):
        self.sources.register("books", "folder", self.folder, **kwargs)
        self.assertEqual(self.sources.refresh("books")["state"], "current")

    def query(self, text):
        return search(self.db, "books", text)[0]

    def test_inventory_never_opens_files_or_reveals_hidden_fields(self):
        book = self.folder / "Garden.txt"
        book.write_text("private body")
        self.enroll()
        before = hashlib.sha256(self.db.read_bytes()).digest()
        with closing(reader(self.db)) as db, self.assertRaises(sqlite3.OperationalError):
            db.execute("DELETE FROM raw")
        with patch.object(Path, "open", side_effect=AssertionError("must use the index")):
            hit, = self.query("garden")
            detail = preview(self.db, hit, "garden")
            self.assertIn(hit.record, detail)
            self.assertIn("Garden.txt", detail)
            self.assertIn("File contents were not indexed", detail)
            self.assertNotIn(str(self.folder), detail)
            for text in ("private body", "file:", "Source URI"):
                self.assertFalse(self.query(text))
        self.assertEqual(before, hashlib.sha256(self.db.read_bytes()).digest())
        catalog = self.sources.catalog
        catalog.exclude("source:books", book.name, "Path")
        self.assertIn("Relative path withheld", preview(self.db, hit, "garden"))
        catalog.exclude("source:books", book.name, "Name")
        self.assertFalse(self.query("garden"))
        with self.assertRaises(Unavailable):
            preview(self.db, hit, "garden")

    def test_vault_excerpt_correction_inference_and_tree_exclusion(self):
        shelf = self.folder / "selected"
        shelf.mkdir()
        text = "x" * 950 + "MATCH" + "y" * 950
        (shelf / "page.md").write_text(text)
        (self.folder / "other.md").write_text("unapproved")
        self.sources.register("books", "vault", self.folder, body=True, include=["selected"])
        self.assertEqual(self.sources.refresh("books")["state"], "current")
        self.assertFalse(self.query("unapproved"))
        hit, = self.query("match")
        detail = preview(self.db, hit, "match")
        self.assertIn("MATCH", detail)
        self.assertNotIn(text, detail)
        self.assertIn("Excerpt omits", detail)
        self.assertIn("selected/page.md", detail)
        self.assertIn("Extracted observation", detail)
        with self.sources.db as db:
            db.execute("UPDATE raw SET value='partial' WHERE field='Extraction status'")
            db.execute("INSERT INTO raw VALUES(?,?,?,?,?)",
                       (hit.record, "Topic", "classifier", "guessed", "inferred"))
        self.assertIn("Inference", preview(self.db, self.query("guessed")[0], "guessed"))
        self.assertIn("incomplete", preview(self.db, hit, "match"))
        origin = self.sources.db.execute("SELECT source FROM raw WHERE field=?", (hit.field,)).fetchone()[0]
        catalog = self.sources.catalog
        catalog.correct("source:books", "selected/page.md", Observation(hit.field, "amended", origin))
        with self.assertRaises(Unavailable):
            preview(self.db, hit, "match")
        edited, = self.query("amended")
        detail = preview(self.db, edited, "amended")
        self.assertIn("Manual correction", detail)
        self.assertNotIn("MATCH", detail)
        catalog.exclude("source:books", "selected", tree=True)
        self.assertFalse(self.query("amended"))
        with self.assertRaises(Unavailable):
            preview(self.db, edited, "amended")

    def test_view_omits_key_unselected_columns_and_connection(self):
        source = self.base / "data.sqlite"
        with closing(sqlite3.connect(source)) as db:
            db.executescript("""CREATE VIEW shelf AS SELECT 'key-secret' AS id,
                               'Arboretum' AS title, 'hidden' AS extra""")
        self.sources.register("books", "relational", source, view="shelf", pk=["id"], columns=["title"])
        self.assertEqual(self.sources.refresh("books")["state"], "current")
        for needle in ("key-secret", "hidden", "data.sqlite", "id"):
            self.assertFalse(self.query(needle))
        hit, = self.query("arboretum")
        detail = preview(self.db, hit, "arboretum")
        self.assertIn("View shelf", detail)
        self.assertIn("title", detail)
        self.assertNotIn("key-secret", detail)
        self.assertNotIn("data.sqlite", detail)

    def test_stale_paused_removed_and_superseded_results_are_unavailable(self):
        (self.folder / "alpha.txt").touch()
        self.enroll()
        hit, = self.query("alpha")
        def denied():
            with self.assertRaises(Unavailable):
                self.query("alpha")
            with self.assertRaises(Unavailable):
                preview(self.db, hit, "alpha")
        self.sources.set_paused("books", True)
        denied()
        self.sources.set_paused("books", False)
        denied()
        self.sources.refresh("books")
        with self.assertRaises(Unavailable):
            preview(self.db, hit, "alpha")
        with self.sources.db as db:
            db.execute("UPDATE context_sources SET attempt='refreshing'")
        denied()
        self.folder.rename(self.base / "offline")
        self.assertEqual(self.sources.refresh("books")["state"], "stale")
        denied()
        self.sources.remove("books")
        denied()

    def test_search_limit_and_cancellation(self):
        for i in range(LIMIT + 1):
            (self.folder / f"story-{i}.txt").touch()
        self.enroll()
        rows, more = search(self.db, "books", "story")
        self.assertEqual(len(rows), LIMIT)
        self.assertTrue(more)
        stop = threading.Event()
        stop.set()
        with self.assertRaises((Unavailable, sqlite3.OperationalError)):
            search(self.db, "books", "story", stop)

    def test_ui_selection_is_read_only_and_clears_on_exclusion(self):
        for name in ("story-a.txt", "story-b.txt"):
            (self.folder / name).touch()
        self.enroll()
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        ui = SourcesWindow(root, self.db)
        ui.tree.selection_set("books")
        next(b for b in ui.buttons if b["text"] == "Search evidence…").invoke()
        window = ui.preview_window
        window.entry.insert(0, "story")
        window.submit.invoke()
        def wait(predicate):
            deadline = time.monotonic()+4
            while not predicate() and time.monotonic()<deadline:
                root.update()
                time.sleep(.01)
            self.assertTrue(predicate())
        wait(lambda: len(window.hits) == 2)
        window.results.selection_set("1")
        root.update()
        text = lambda: window.detail.get("1.0", "end").strip()
        self.assertIn(window.hits[1].sample, text())
        self.assertEqual(str(window.detail["state"]), "disabled")
        self.sources.catalog.exclude("source:books", window.hits[1].sample)
        wait(lambda: not window.hits)
        self.assertFalse(text())
        self.assertFalse(window.results.get_children())
        window.destroy()
