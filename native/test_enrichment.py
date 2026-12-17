"""Scan and review generated music only, with an isolated catalog per test."""
from contextlib import closing
import hashlib
from io import BytesIO
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

import enrichment
import media_library as lib
from scan_core import Scanner
from test_av_enrichment import id3


def song(title, picture=None, *, duration=True):
    frames = [(b"TIT2", b"\0" + title.encode()), (b"TPE1", b"\0Sonic Test"),
              (b"TALB", b"\0Lunar Suite"), (b"TRCK", b"\x001/4"),
              (b"TCON", b"\0Ambient"), (b"TDRC", b"\x002025")]
    if duration:
        frames.append((b"TLEN", b"\x0012000"))
    if picture:
        frames.append((b"APIC", b"\0image/png\0\3\0" + picture))
    return id3(4, *frames)


class ScanAndTag(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name).resolve()
        self.root = folder/"album"
        self.root.mkdir()
        self.index = str(folder/"fixture.db")
        self.track = self.root/"one.mp3"
        self.stop = threading.Event()

    def picture(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow needed for artwork")
        data = BytesIO()
        Image.new("RGB", (54, 36), "red").save(data, "PNG")
        return data.getvalue()

    def scan(self):
        scanner = Scanner(self.root, db_path=self.index, backend="crawl", incremental=True, enrich=True)
        scanner.run()
        self.assertIsNone(scanner.error)
        self.assertFalse(scanner.enricher.error, scanner.enricher.status)
        self.assertFalse(scanner.enricher.is_alive())
        return scanner.enricher

    def tracks(self, **kwargs):
        with lib.library(self.index) as db:
            return list(lib.Selection(self.index, {}, "Music", **kwargs).rows(db, self.stop))

    def test_auto_tags_art_and_no_reprocessing_complete_music(self):
        self.track.write_bytes(song("Juno", self.picture()))
        before = hashlib.sha256(self.track.read_bytes()).digest()
        self.assertEqual(self.scan().full, 1)
        row, = self.tracks(tag="sonic test", completion="Full")
        with lib.library(self.index) as db:
            item = lib.enrichment(db, row)
            self.assertEqual(item["lap"], 2)
            self.assertEqual(item["fields"]["cover_source"], "ID3 APIC")
            self.assertEqual(item["fields"]["duration"], 12)
            self.assertIn("Lunar Suite", item["fields"]["description"])
            self.assertIn("Ambient", item["tags"])
            self.assertTrue(item["cover"])
            self.assertEqual(lib.details(db, row)[0], "Unreviewed")
        with patch("enrichment.read", side_effect=AssertionError("complete file reread")):
            self.assertEqual(self.scan().cached, 1)
        self.assertEqual(before, hashlib.sha256(self.track.read_bytes()).digest())

    def test_five_large_songs_recover_duration_and_stay_complete_after_rescan(self):
        cover = self.picture()
        frame = b"\xff\xfb\xe0\0" + bytes(1040)
        for i in range(5):
            path = self.root/f"music-{i}.mp3"
            with path.open("wb") as output:
                output.write(song(f"Song {i}", cover, duration=False))
                output.write(frame * (8100+i))
                output.write(b"TAG" + bytes(125))
        with patch("av_enrichment.measure_mp3", return_value=None):
            self.assertEqual(self.scan().partial, 5)
        partial = self.tracks(completion="Partial")
        lib.edit(self.index, partial, "Keep", "personal", self.stop, self.fail)
        job = enrichment.Enricher(self.index, selection=partial)
        job.run()
        self.assertEqual(job.coverage["Full"], 5)
        self.assertEqual(job.coverage["Partial"], 0)
        self.assertEqual(set(self.tracks(completion="Measured MP3")), set(partial))
        from review_panel import depth_label
        with lib.library(self.index) as db:
            for row in partial:
                meta = lib.enrichment(db, row)
                self.assertEqual(depth_label(meta), "100% Full")
                i = int(Path(row.path).stem[-1])
                self.assertAlmostEqual(meta["fields"]["duration"], (8100+i)*1152/44100)
                self.assertIn("MP3 frames", meta["fields"]["duration_source"])
                self.assertFalse(enrichment.missing("Music", meta["fields"],meta["tags"],meta["cover"]))
                self.assertEqual(lib.details(db, row, automatic=False)[:2], ("Keep","personal"))
        with patch("enrichment.read", side_effect=AssertionError("cached music read twice")):
            self.assertEqual(self.scan().cached, 5)

    def test_followup_rescan_adds_missing_art_and_preserves_owner_choices(self):
        self.track.write_bytes(song("Juno"))
        self.assertEqual(self.scan().partial, 1)
        report, lines = enrichment.explain(lib.Selection(self.index, {}, "Music"), self.stop, self.fail)
        self.assertIn("Partial 1", report)
        self.assertIn("Cover · 1", "\n".join(lines))
        row, = self.tracks(completion="Partial")
        lib.edit(self.index, [row], "Keep", "favorite, ambient", self.stop, self.fail)
        (self.root/"cover.png").write_bytes(self.picture())
        worker = self.scan()
        self.assertEqual(worker.coverage["Partial"], 1)  # the image itself is missing fields
        self.assertEqual(worker.coverage["Full"], 1)
        self.assertEqual(worker.pass_progress, (2, 2))
        row, = self.tracks(tag="favorite", completion="Full")
        with lib.library(self.index) as db:
            meta = lib.enrichment(db, row)
            self.assertEqual(meta["lap"], 3)
            self.assertEqual(meta["fields"]["cover_source"], "Indexed folder artwork")
            self.assertEqual(lib.details(db, row, automatic=False)[:2], ("Keep", "favorite, ambient"))
            self.assertEqual(lib.details(db, row)[1].casefold().count("ambient"), 1)
        self.track.write_bytes(song("Replacement track"))
        self.scan()
        self.assertFalse(self.tracks(tag="Juno"))
        row, = self.tracks(tag="Replacement track")
        with lib.library(self.index) as db:
            self.assertEqual(lib.details(db, row, automatic=False)[:2], ("Unreviewed", ""))

    def test_per_file_tags_beyond_page_and_bad_inputs(self):
        for number in range(lib.PAGE+3):
            (self.root/f"file{number}.mp3").write_bytes(song(f"Track {number}"))
        (self.root/"broken.mp3").write_bytes(b"not a song")
        worker = self.scan()
        self.assertEqual((worker.partial,worker.unavailable), (lib.PAGE+3,1))
        row, = self.tracks(tag=f"Track {lib.PAGE+2}")
        self.assertEqual(row.name, f"file{lib.PAGE+2}.mp3")
        self.assertEqual(self.tracks(completion="Unavailable")[0].name, "broken.mp3")

    def test_cancelled_inventory_cannot_publish_provisional_fields(self):
        self.track.write_bytes(song("Old"))
        self.scan()
        self.track.write_bytes(song("New data"))
        class Interrupted(Scanner):
            def _rollup(self, db):
                self.stop()
                self.checkpoint()
        scanner = Interrupted(self.root, db_path=self.index, backend="crawl", enrich=True)
        scanner.run()
        self.assertTrue(scanner.cancelled)
        self.assertEqual(len(self.tracks(tag="Old")), 1)
        self.assertFalse(self.tracks(tag="New data"))
        self.assertFalse(scanner.enricher.is_alive())

    def test_worker_starts_during_scan_and_does_not_block_index_on_reader_error(self):
        self.track.write_bytes(song("Juno"))
        seen = threading.Event()
        class Probed(Scanner):
            def _rollup(self, db):
                if not seen.wait(5):
                    raise RuntimeError("worker missed scan")
                super()._rollup(db)
        def failing(*args):
            seen.set()
            raise ValueError
        with patch("av_enrichment.extract", side_effect=failing):
            scanner = Probed(self.root, db_path=self.index, backend="crawl", enrich=True)
            scanner.run()
            self.assertIsNone(scanner.error)
            self.assertEqual(scanner.enricher.unavailable, 1)
        self.scan()
        self.assertEqual(len(self.tracks(tag="Juno")), 1)

    def test_missing_values_vary_by_route(self):
        self.assertIn("artist", enrichment.missing("Music", {}, "", None))
        self.assertIn("author", enrichment.missing("Books", {}, "", None))
        self.assertIn("width", enrichment.missing("Video", {}, "", None))
        self.assertNotIn("track", enrichment.missing("Pictures", {}, "", None))
        self.assertNotIn("cover", enrichment.missing("Documents", {}, "", None))
        self.assertNotIn("file_count", enrichment.missing("Archives", {"file_count":0}, "", None))

    def test_progress_shows_how_many_partial_tracks_became_full(self):
        self.track.write_bytes(song("Juno"))
        (self.root/"cover.png").write_bytes(self.picture())
        scanner = Scanner(self.root, db_path=self.index, backend="crawl")
        scanner.run()
        with patch.object(enrichment.Enricher, "album_cover", return_value=False):
            first = enrichment.Enricher(self.index, music_only=True)
            first.run()
        self.assertEqual(first.coverage["Partial"], 1)
        retry = enrichment.Enricher(self.index, music_only=True)
        retry.run()
        self.assertIn("Partial 0 (was 1)", retry.status)
        self.assertEqual(retry.pass_progress, (1, 1))
        self.assertEqual(retry.coverage["Full"], 1)
        self.assertEqual(sum(retry.coverage.values()), 1)

    def test_manual_enrichment_of_filtered_music_excludes_other_tracks(self):
        self.track.write_bytes(song("Chosen"))
        (self.root/"other.mp3").write_bytes(song("Not selected"))
        scanner = Scanner(self.root, db_path=self.index, backend="crawl")
        scanner.run()
        selection = lib.Selection(self.index, {"query": "one.mp3"}, "Music")
        worker = enrichment.Enricher(self.index, selection=selection)
        worker.run()
        self.assertFalse(worker.error)
        self.assertEqual(len(self.tracks(tag="Sonic Test")), 1)
        self.assertEqual(self.tracks(completion="Not processed")[0].name, "other.mp3")

    def test_catalog_approval_is_scoped_and_survives_offline_rescan(self):
        import time
        from spacefinder import App
        from tkinter import ttk
        art = self.picture()
        for i in range(6):
            (self.root/f"fixture-{i}.mp3").write_bytes(id3(4, (b"TIT2", b"\0Blue"),
                (b"TPE1", b"\0Demo"), (b"TLEN", b"\x00120000")))

        def match(row, fields, query, protected, stop):
            self.assertEqual(query, ("Demo", "Blue", ""))
            fields.update(album="Moon", date="2023", genre="Ambient", track="1",
                          cover=art, catalog_source="fixture", catalog_note="verified")

        with patch("music_catalog.lookup", side_effect=match) as lookup, \
                patch("media_models.discover_models", return_value=[]):
            self.assertEqual(self.scan().partial, 6)
            lookup.assert_not_called()
            app = App(self.index)
            app.withdraw()
            self.addCleanup(app.thumbs.pool.shutdown, wait=True)
            self.addCleanup(app.close)
            app.open_media_review(music=True)
            pane = app._media_review

            def wait():
                end = time.monotonic()+10
                while time.monotonic() < end:
                    app.update()
                    if pane.idle and pane.models_id is None and app._enrich_timer is None:
                        return
                    time.sleep(.02)
                self.fail("Music lookup did not finish")

            wait()
            pane.tree.selection_set(pane.tree.get_children()[:5])
            pane.lookup_button.invoke()
            app.update()
            dialog = pane.grab_current()
            lookup.assert_not_called()
            button = next(b for child in dialog.winfo_children() for b in child.winfo_children()
                          if isinstance(b, ttk.Button) and b["text"] == "Look up checked songs")
            button.invoke()
            wait()
            self.assertEqual(lookup.call_count, 5)
            self.assertEqual(app.enricher.coverage["Full"], 5)
            self.assertEqual(len(self.tracks(completion="Partial")), 1)
            self.assertEqual(self.scan().cached, 5)
            self.assertEqual(lookup.call_count, 5)
            self.assertEqual(len(self.tracks(completion="Music lookups", tag="Ambient")), 5)
            with lib.library(self.index) as db:
                fields = lib.enrichment(db, self.tracks(completion="Full")[0])["fields"]
                self.assertIn("Moon", fields["description"])
                self.assertEqual(fields["description_source"], "Summary of indexed and catalog fields")
                fields.pop("description_source")
                fields["description"] = "Original comment"
                enrichment.finish_music(fields)
                self.assertEqual(fields["description"], "Original comment")

    def test_provisional_cover_retries_only_when_due_and_stops_at_verified_art(self):
        import music_art
        art = self.picture()
        self.track.write_bytes(song("Juno"))
        self.scan()
        row, = self.tracks()
        def attempt(query=False):
            task = enrichment.Enricher(self.index, selection=[row], repeat_art=True,
                queries={row: ("Sonic Test", "Juno", "")} if query else None)
            task.run()
            self.assertFalse(task.error)
            with lib.library(self.index) as db:
                return lib.enrichment(db, row)
        with patch("music_catalog.lookup") as lookup:
            first = attempt(True)
            self.assertEqual(first["fields"]["cover_source"], music_art.GENERATED)
            self.assertEqual(first["state"], "Partial")
            self.assertTrue(first["cover"])
            self.assertEqual(attempt()["cover"], first["cover"])
            self.assertEqual(lookup.call_count, 1)
            with lib.library(self.index) as db, db:
                db.execute("UPDATE art_checks SET due=0")
            lookup.side_effect = lambda r,f,*_: f.update(cover=art, cover_source="Album")
            self.assertEqual(attempt()["state"], "Full")
            self.assertEqual(attempt()["cover"], art)
            self.assertEqual(lookup.call_count, 2)
            with lib.library(self.index) as db:
                self.assertFalse(db.execute("SELECT 1 FROM art_checks").fetchone())

    @unittest.skipUnless(os.name == "nt", "Windows cover picker")
    def test_manual_cover_wins_over_embedded_art_and_cancels_retry(self):
        import music_art
        self.track.write_bytes(song("Juno", self.picture(), duration=False))
        saved = self.track.read_bytes()
        self.scan()
        row, = self.tracks()
        picture = self.root.parent / "choice.png"
        picture.write_bytes(self.picture())
        with lib.library(self.index) as db, db:
            music_art.schedule(db, row, ("Demo", "Juno", ""), True, {})
        music_art.change(self.index, row, "upload", str(picture), self.stop, self.fail)
        with patch("music_catalog.lookup", side_effect=AssertionError):
            self.scan()
        with lib.library(self.index) as db:
            self.assertFalse(db.execute("SELECT 1 FROM art_checks").fetchone())
            self.assertEqual(lib.enrichment(db, row)["fields"]["cover_source"], music_art.MANUAL)
        self.assertEqual(self.track.read_bytes(), saved)

    def test_music_button_enriches_existing_index_and_shows_art(self):
        import time
        from spacefinder import App
        self.track.write_bytes(song("Music demo", self.picture()))
        (self.root/"other.txt").write_text("Other media")
        scanner = Scanner(self.root, db_path=self.index, backend="crawl")
        scanner.run()
        app = App(self.index)
        app.withdraw()
        self.addCleanup(app.thumbs.pool.shutdown, wait=True)
        self.addCleanup(app.close)
        with patch("media_models.discover_models", return_value=[]):
            app.open_media_review(music=True)
            pane = app._media_review
            def wait():
                end = time.monotonic()+10
                while time.monotonic()<end:
                    app.update()
                    if pane.idle and pane.models_id is None and app._enrich_timer is None:
                        return
                    time.sleep(.02)
                self.fail("Timed out")
            wait()
            self.assertEqual(len(pane.rows), 1)
            self.assertEqual(pane.enrich_button["text"], "Enrich all music")
            pane.enrich_button.invoke()
            wait()
            self.assertFalse(app.enricher.error)
            pane.tree.selection_set("0")
            app.update()
            self.assertIn("Sonic Test", pane.detail.get("1.0","end"))
            self.assertTrue(pane.artwork)
            self.assertEqual(app.enricher.full, 1)
            self.assertIn("Full 1", pane.meta_status["text"])
            self.assertEqual(float(pane.meta_bar["value"]), 1)
            pane.explain_button.invoke()
            wait()
            self.assertIn("Full 1", pane.notice["text"])
            pane.grab_current().destroy()
            with lib.library(self.index) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM enriched").fetchone()[0], 1)
            pane.all_matches.set(True)
            pane.tag_filter.insert(0, "Sonic Test")
            (self.root/"second.mp3").write_bytes(song("Second"))
            app.set_targets([str(self.root)])
            app.backend.set("crawl")
            app.start_scan()
            end = time.monotonic()+10
            while app.scanner and time.monotonic()<end:
                app.update()
                time.sleep(.02)
            self.assertIsNone(app.scanner)
            wait()
            self.assertEqual(len(pane.rows), 2)
            self.assertEqual(pane.route.get(), "Music")
            self.assertEqual(pane.scope_rows.tag, "Sonic Test")
            self.assertFalse(pane.all_matches.get())
            self.assertFalse(pane.tree.selection())

    @unittest.skipUnless(os.name == "nt", "NTFS only")
    def test_after_move_metadata_and_tags_follow_the_track(self):
        self.track.write_bytes(song("Juno", self.picture()))
        shelf = self.root/"shelf"
        shelf.mkdir()
        self.scan()
        row, = self.tracks()
        lib.edit(self.index, [row], "Keep", "owner", self.stop, self.fail)
        progress = []
        rows, plan, _ = lib.prepare(self.index, [row], str(shelf), self.stop, progress.append)
        self.assertIn("Comparing possible copies", progress[-1])
        self.assertFalse(plan[0].warnings)
        _, receipt = lib.migrate(self.index, rows, plan, self.stop, lambda text: None)
        self.assertEqual(receipt["state"], "ready")
        moved, = self.tracks(tag="Juno", completion="Full")
        self.assertEqual(Path(moved.folder), shelf)
        with lib.library(self.index) as db:
            self.assertTrue(lib.enrichment(db, moved)["cover"])
            self.assertEqual(lib.details(db, moved, automatic=False)[:2], ("Keep", "owner"))
            self.assertIsNone(lib.enrichment(db, row))
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    @unittest.skipUnless(os.name == "nt", "Windows migration")
    def test_explicit_copy_preserves_both_index_entries_and_manual_tags(self):
        self.track.write_bytes(song("Two", self.picture()))
        shelf = self.root/"second"
        shelf.mkdir()
        self.scan()
        row, = self.tracks()
        lib.edit(self.index, [row], "Keep", "listened", self.stop, self.fail)
        rows, plan, _ = lib.prepare(self.index, [row], str(shelf), self.stop, lambda _: None, retain=True)
        result, receipt = lib.migrate(self.index, rows, plan, self.stop, lambda _: None)
        self.assertEqual(result[0].status, "duplicated", result[0].reason)
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual((receipt["indexed"], receipt["removed"]), (1,0))
        self.assertEqual((shelf/"one.mp3").read_bytes(), self.track.read_bytes())
        self.assertEqual(len(self.tracks(tag="listened", completion="Full")), 2)
        self.assertIsNone(lib.repair(self.index))

    @unittest.skipUnless(os.name == "nt", "Windows migration")
    def test_nested_duplicate_and_edition_warnings_preserve_existing_names(self):
        self.track.write_bytes(song("Juno"))
        shelf = self.root/"shelf"
        shelf.mkdir()
        (shelf/"one.mp3").write_bytes(b"unrelated")
        (shelf/"renamed.mp3").write_bytes(self.track.read_bytes())
        (self.root/"edition.mp3").write_bytes(song("Juno") + bytes(50))
        self.scan()
        row = next(r for r in self.tracks() if Path(r.path) == self.track)
        lib.edit(self.index, [row], "Keep", "owner", self.stop, self.fail)
        rows, plan, _ = lib.prepare(self.index, [row], str(shelf), self.stop, lambda _: None)
        messages = "\n".join(plan[0].warnings)
        self.assertIn("Exact copy", messages)
        self.assertIn("destination folder", messages)
        self.assertIn("renamed.mp3", messages)
        self.assertIn("Same artist and title", messages)
        self.assertIn("edition.mp3", messages)
        self.assertIn("destination drive", messages)
        self.assertEqual(Path(plan[0].destination).name, "one (2).mp3")
        self.assertTrue(self.track.exists())
        _, receipt = lib.migrate(self.index, rows, plan, self.stop, lambda _: None)
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual((shelf/"one.mp3").read_bytes(), b"unrelated")
        self.assertEqual((shelf/"one (2).mp3").read_bytes(), (shelf/"renamed.mp3").read_bytes())
