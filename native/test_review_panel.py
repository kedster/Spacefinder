"""Review and move generated files only. No live model, index or personal path."""
from contextlib import closing
import gc
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import media_library as lib
from scan_core import Scanner
from spacefinder import App


class MediaWorkflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.src = self.base / "library"
        self.dest = self.src / "shelf"
        self.dest.mkdir(parents=True)
        self.index = str(self.base / "fixture.db")
        for name in ["atlas.pdf", "beach.JPG", "concert.flac", "sunset.mkv", "log.txt", "tale.mobi"]:
            (self.src / name).write_text(name, encoding="utf8")
        self.scan()
        self.cancel = threading.Event()
        self.query = lib.Selection(self.index, {})

    def scan(self):
        scan = Scanner(str(self.src), db_path=self.index, backend="crawl")
        scan.run()
        self.assertIsNone(scan.error)

    def all_rows(self):
        with lib.library(self.index) as db:
            return list(self.query.rows(db, self.cancel))

    def mark(self, selection, state):
        return lib.edit(self.index, selection, state, None, self.cancel, lambda msg: None)

    def test_review_scopes_and_uncapped_bulk_selection(self):
        for i in range(1011):
            (self.src / f"photo-{i}.jpg").touch()
        self.scan()
        with lib.library(self.index) as db:
            books = lib.Selection(self.index, {}, "Books & PDFs")
            self.assertEqual({r.name for r in books.rows(db, self.cancel)}, {"atlas.pdf", "tale.mobi"})
            pictures = lib.Selection(self.index, {"query": "photo-"}, "Pictures")
            self.assertEqual(self.mark(pictures, "Keep"), "Updated 1,011 files in SpaceFinder.")
            keep = lib.Selection(self.index, {}, decision="Keep")
            self.assertEqual(len(list(keep.rows(db, self.cancel))), 1011)
            rows, more = lib.get_page(keep, 900, self.cancel)
            self.assertFalse(more)
            self.assertEqual(len(rows), 111)
            self.cancel.set()
            self.mark(pictures, "Skip")
            self.cancel.clear()
            self.assertEqual(len(list(keep.rows(db, self.cancel))), 1011)

    def test_decisions_invalidate_on_indexed_change(self):
        self.mark(self.query, "Keep")
        lib.edit(self.index, self.query, None, "Trip, travel, TRIP", self.cancel, lambda msg: None)
        (self.src / "atlas.pdf").write_text("a replacement")
        self.scan()
        with lib.library(self.index) as db:
            by_name = {r.name: lib.details(db, r)[:2] for r in self.query.rows(db, self.cancel)}
            self.assertEqual(by_name["atlas.pdf"], ("Unreviewed", ""))
            self.assertEqual(by_name["log.txt"], ("Keep", "Trip, travel"))

    def test_bulk_move_protects_running_app(self):
        self.mark(self.query, "Keep")
        with patch.object(lib, "__file__", str(self.src / "media_library.py")):
            _, plan, _ = lib.prepare(self.index, self.query, str(self.dest), self.cancel, print)
            self.assertEqual(len(plan), 6)
            self.assertTrue(all("application folder" in item.reason for item in plan))

    @unittest.skipUnless(os.name == "nt", "Windows NTFS move")
    def test_move_requires_current_keep_and_replays_index_without_moving_twice(self):
        book = next(row for row in self.all_rows() if row.name=="atlas.pdf")
        with self.assertRaises(lib.ReviewError):
            lib.prepare(self.index, self.query, str(self.dest), self.cancel, print)
        self.mark([book], "Keep")
        rows, plan, ignored = lib.prepare(self.index, self.query, str(self.dest), self.cancel, print)
        self.assertEqual(ignored, 5)
        self.mark([book], "Skip")
        results, receipt = lib.migrate(self.index, rows, plan, self.cancel, lambda msg: None)
        self.assertNotEqual(results[0].status, "moved")
        self.assertTrue(Path(book.path).exists())
        self.mark([book], "Keep")
        rows, plan, _ = lib.prepare(self.index, self.query, str(self.dest), self.cancel, print)
        with patch("media_reindex.reindex_moves", return_value={"state": "rescan_required"}):
            results, receipt = lib.migrate(self.index, rows, plan, self.cancel, lambda msg: None)
        self.assertEqual(results[0].status, "moved", results[0].reason)
        self.assertEqual(receipt["state"], "rescan_required")
        self.assertEqual(lib.repair(self.index)["state"], "ready")
        self.assertIsNone(lib.repair(self.index))
        self.assertFalse(Path(book.path).exists())
        self.assertEqual((self.dest / book.name).read_text(), "atlas.pdf")
        self.assertEqual(lib.history(self.index, 0)[0][0], "indexed")

    def open_panel(self):
        models = patch("media_models.discover_models", return_value=["first", "second"])
        models.start()
        self.addCleanup(models.stop)
        self.app = App(self.index)
        self.app.withdraw()
        self.addCleanup(self.shutdown)
        self.app.open_media_review()
        self.pane = self.app._media_review
        self.wait()

    def shutdown(self):
        for job in self.app.tk.splitlist(self.app.tk.call("after", "info")):
            self.app.after_cancel(job)
        self.app.close()
        self.app.thumbs.pool.shutdown(wait=True)
        gc.collect()

    def wait(self):
        end = time.monotonic()+8
        while time.monotonic()<end:
            self.app.update()
            if self.pane.idle and self.pane.models_id is None:
                self.app.update()
                return
            time.sleep(.01)
        self.fail("Review worker timed out")

    def test_model_answers_do_not_keep_or_skip_files(self):
        self.open_panel()
        w = self.pane
        self.assertEqual(len(w.rows), 6, w.notice["text"])
        key = next(i for i,(r,_) in w.rows.items() if r.name=="sunset.mkv")
        w.tree.selection_set(key)
        w.goal.insert(0, "A sunset video")
        w.models.selection_set(0, "end")
        answers = [dict(model=m, verdict=vote, tags=["sunset"], reason="Fixture", evidence="indexed metadata")
                   for m,vote in [("first","match"),("second","uncertain")]]
        with patch("media_models.review_file", return_value=answers) as review, \
                patch("review_panel.messagebox.askyesno", return_value=True):
            w.compare.invoke()
            self.wait()
            self.assertEqual(review.call_args.args[2], ["first","second"])
            self.assertFalse(review.call_args.kwargs["include_content"])
            self.assertEqual(w.rows[key][1][0], "Unreviewed")
            self.assertIn("uncertain", w.detail.get("1.0", "end"))
            self.assertIn("1/1 files", w.ai_status["text"])
            self.assertEqual(w.tree.set(key,"ai"), "Mixed")
            w.suggest()
            w.edit(None)
            self.wait()
            self.assertEqual(w.rows[key][1][1], "sunset")
        self.assertTrue((self.src / "sunset.mkv").is_file())

    def test_start_review_default_goal_all_scope_confirmation_and_live_stop(self):
        self.open_panel()
        w = self.pane
        self.assertEqual(w.compare["text"], "Start AI review")
        def blocked(*args, **kwargs):
            kwargs["on_model"](2, "second")
            kwargs["cancel"].wait(4)
            return []
        w.models.selection_set(0, "end")
        with patch("media_models.review_file", side_effect=blocked) as model, \
                patch("review_panel.messagebox.askyesno", return_value=False) as confirm:
            w.compare.invoke()
            self.assertIn("all matching files", confirm.call_args.args[1])
            model.assert_not_called()
            confirm.return_value = True
            w.compare.invoke()
            end = time.monotonic()+3
            while "Model 2/2" not in w.ai_status["text"] and time.monotonic() < end:
                self.app.update()
                time.sleep(.02)
            self.assertIn("File 1/6",w.ai_status["text"])
            self.assertIn("Model 2/2",w.ai_status["text"])
            self.assertEqual(float(w.ai_bar["maximum"]), 6)
            w.stop_button.invoke()
            self.wait()
        self.assertIn("Stopped", w.ai_status["text"])
        self.assertEqual(model.call_count, 1)
        self.assertTrue(all(not data[3] for row,data in w.rows.values()))

    def test_progress_visible_and_stoppable_from_review_during_metadata_job(self):
        self.open_panel()
        w = self.pane
        release = threading.Event()
        def slow_reader(*args):
            release.wait(5)
            return {"title":"Demo"}
        with patch("enrichment.read",side_effect=slow_reader):
            try:
                w.enrich_button.invoke()
                end = time.monotonic()+3
                while "Pass 1" not in w.meta_status["text"] and time.monotonic()<end:
                    self.app.update()
                    time.sleep(.025)
                self.assertIn("Pass 1",w.meta_status["text"])
                self.assertGreater(float(w.meta_bar["maximum"]),0)
                w.stop_metadata.invoke()
                self.assertTrue(self.app.enricher.stop.is_set())
            finally:
                release.set()
                self.app.enricher.join(5)
        self.assertFalse(self.app.enricher.is_alive())

    @unittest.skipUnless(os.name == "nt", "Windows copy")
    def test_ui_copy_requires_explicit_duplicate_override(self):
        from tkinter import ttk
        (self.dest/"concert.flac").write_text("concert.flac")
        self.scan()
        self.open_panel()
        pane = self.pane
        key = next(i for i, (r, _) in pane.rows.items() if Path(r.path) == self.src/"concert.flac")
        pane.tree.selection_set(key)
        with patch("review_panel.messagebox.askyesno", return_value=True):
            pane.keep.invoke()
            self.wait()
        with patch("review_panel.filedialog.askdirectory", return_value=str(self.dest)):
            pane.copy_files.invoke()
            self.wait()
        preview = pane.grab_current()
        self.assertIsNotNone(preview, pane.notice["text"])
        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)
        include = next(b for b in children(preview) if isinstance(b, ttk.Checkbutton))
        button = next(b for b in children(preview) if isinstance(b, ttk.Button) and b["text"].startswith("Copy "))
        self.assertTrue(button.instate(["disabled"]))
        include.invoke()
        self.assertFalse(button.instate(["disabled"]))
        with patch("review_panel.messagebox.askyesno", return_value=True) as confirm:
            button.invoke()
            self.wait()
            self.assertIn("Originals will stay", confirm.call_args.args[1])
        for file in (self.src/"concert.flac", self.dest/"concert.flac", self.dest/"concert (2).flac"):
            self.assertEqual(file.read_text(), "concert.flac")

    @unittest.skipUnless(os.name == "nt", "Windows NTFS move")
    def test_ui_verified_move_tag_and_refresh(self):
        from tkinter import ttk
        self.open_panel()
        w = self.pane
        key = next(i for i,(r,_) in w.rows.items() if r.name=="tale.mobi")
        w.tree.selection_set(key)
        with patch("review_panel.messagebox.askyesno", return_value=True):
            w.keep.invoke()
            self.wait()
            w.tags.insert(0, "fantasy")
            w.edit(None)
            self.wait()
        with patch("review_panel.filedialog.askdirectory", return_value=str(self.dest)):
            w.move.invoke()
            self.wait()
        self.assertTrue((self.src/"tale.mobi").exists())
        preview = w.grab_current()
        self.assertIsNotNone(preview, w.notice["text"])
        def buttons(widget):
            for child in widget.winfo_children():
                if isinstance(child, ttk.Button):
                    yield child
                yield from buttons(child)
        approve = next(btn for btn in buttons(preview) if btn["text"].startswith("Move "))
        with patch("review_panel.messagebox.askyesno", return_value=False):
            approve.invoke()
            self.assertTrue((self.src/"tale.mobi").exists())
        with patch("review_panel.messagebox.askyesno", return_value=True):
            approve.invoke()
            self.wait()
        self.assertFalse((self.src/"tale.mobi").exists(), w.notice["text"])
        dest = self.dest/"tale.mobi"
        self.assertEqual(dest.read_text(), "tale.mobi")
        self.assertTrue(any(row.path == str(dest) for row in self.app._result_rows.values()))
        with lib.library(self.index) as db:
            row, = lib.Selection(self.index, {}, tag="fantasy").rows(db, self.cancel)
            self.assertEqual(row.path, str(dest))
            self.assertEqual(lib.details(db,row)[:2], ("Keep","fantasy"))
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
