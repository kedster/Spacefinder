from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from media_reindex import reindex_moves
from reports import file_rows
from scan_core import Scanner, ScanFilter


class ReindexMovesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.index = self.base / "test.sqlite"
        self.a, self.b = self.base / "input", self.base / "library"
        self.a.mkdir()
        self.b.mkdir()
        (self.a / "movie.mp4").write_bytes(b"content")
        (self.a / "second.mp4").touch()
        (self.b / "independent.txt").write_bytes(b"123")

    def scan(self, **filters):
        scan = Scanner([self.a, self.b], db_path=self.index, backend="crawl", filters=ScanFilter(**filters))
        scan.run()
        self.assertIsNone(scan.error)
        with closing(sqlite3.connect(self.index)) as db, db:
            db.executemany("INSERT INTO ntfs_checkpoints VALUES(?, 'mock', 1)",
                           [(str(r),) for r in (self.a, self.b)])
            self.before = db.execute("SELECT * FROM inventory_receipt").fetchone()
        return self.rows()

    def rows(self):
        with closing(sqlite3.connect(self.index)) as db:
            return {r.name:r for r in file_rows(db)}

    def test_moved_files_roll_up_to_both_roots_preserve_scan_and_replay(self):
        rows = self.scan()
        folder = self.b / "movies" / "new"
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(self.index)) as db:
            key = db.execute("SELECT identity FROM inventory_keys WHERE name='movie.mp4'").fetchone()
        moves = [(rows[n], (self.a / n).rename(folder / target))
                 for n, target in (("movie.mp4","renamed.mkv"), ("second.mp4","empty.txt"))]
        with patch.object(Scanner, "run", side_effect=AssertionError("unexpected scan")):
            receipt = reindex_moves(self.index, moves)
        self.assertEqual(receipt["state"], "ready", receipt)
        self.assertEqual((receipt["removed"],receipt["indexed"]), (2,2))
        self.assertEqual(self.rows()["renamed.mkv"].category, "Videos")
        self.assertEqual(self.rows()["empty.txt"].category, "Documents")
        self.assertEqual(self.rows()["independent.txt"], rows["independent.txt"])
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute("SELECT size,file_count FROM dirs WHERE parent=0").fetchone(), (10,3))
            self.assertEqual(db.execute("SELECT size,file_count,empty FROM dirs WHERE path=?",
                                        (str(self.a),)).fetchone(), (0,0,1))
            self.assertEqual(db.execute("SELECT size,file_count,own_size FROM dirs WHERE path=?",
                                        (str(self.b),)).fetchone(), (10,3,3))
            self.assertEqual(db.execute("SELECT identity FROM inventory_keys WHERE name='renamed.mkv'").fetchone(), key)
            self.assertEqual(db.execute("SELECT count(*) FROM inventory_keys").fetchone()[0], 3)
            self.assertFalse(db.execute("SELECT * FROM ntfs_checkpoints").fetchall())
            self.assertEqual(db.execute("SELECT scanned FROM meta").fetchone()[0], self.before[3])
            after = db.execute("SELECT * FROM inventory_receipt").fetchone()
            self.assertEqual(after[0], self.before[0])
            self.assertEqual(after[1], self.before[1]+1)
            self.assertNotEqual(after[2], self.before[2])
            self.assertEqual(after[3], self.before[3])
        replay = reindex_moves(self.index, moves)
        self.assertEqual((replay["generation"], replay["replayed"], replay["removed"]), (after[1], 2, 0))

    def test_outside_and_excluded_do_not_read_or_add_files(self):
        rows = self.scan(exclude_dir=["private"])
        hidden = self.b / "private"
        hidden.mkdir()
        moved = (self.a / "movie.mp4").rename(hidden / "movie.mp4")
        outside = (self.a / "second.mp4").rename(self.base / "outside.mp4")
        original = os.lstat
        def safe_stat(path, *args, **kwargs):
            self.assertNotIn("private", str(path))
            self.assertNotIn("outside.mp4", str(path))
            return original(path, *args, **kwargs)
        with patch("media_reindex.os.lstat", side_effect=safe_stat):
            receipt = reindex_moves(self.index, [(rows["movie.mp4"], moved), (rows["second.mp4"], outside)])
        self.assertEqual((receipt["removed"],receipt["excluded"],receipt["outside"]), (2,1,1))
        self.assertEqual(set(self.rows()), {"independent.txt"})

    def test_older_index_preserves_existing_gaps_and_lack_of_stable_ids(self):
        rows = self.scan(exclude_ext=["tmp"])
        with closing(sqlite3.connect(self.index)) as db, db:
            db.executescript("""DROP TABLE inventory_keys; DROP TABLE inventory_receipt;
                DROP TABLE ntfs_checkpoints; DROP TABLE ntfs_folders;
                UPDATE scan_info SET skipped=4;""")
        moves = [(rows[n], (self.a / n).rename(self.b / target))
                 for n, target in (("movie.mp4","copy.tmp"), ("second.mp4","second.mp4"))]
        receipt = reindex_moves(self.index, moves)
        self.assertEqual(receipt["state"], "ready", receipt)
        self.assertEqual((receipt["generation"], receipt["skipped"], receipt["excluded"]), (None,4,1))
        self.assertEqual(self.rows()["second.mp4"].folder, str(self.b))
        with closing(sqlite3.connect(self.index)) as db:
            self.assertFalse(db.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'inventory_%'").fetchall())
            self.assertEqual(db.execute("SELECT skipped FROM scan_info").fetchone()[0], 4)

    def test_transaction_rolls_back_unknown_or_incomplete_moves_and_resumes(self):
        rows = self.scan()
        new = self.b / "untracked"
        new.mkdir()
        extra = new / "unexpected.txt"
        extra.touch()
        one = (self.a / "movie.mp4").rename(new / "movie.mp4")
        two = self.b / "second.mp4"
        moves = [(rows["movie.mp4"], one), (rows["second.mp4"], two)]
        def unchanged(reason):
            receipt = reindex_moves(self.index, moves)
            self.assertEqual(receipt["state"], "rescan_required")
            self.assertIn(reason, receipt["gaps"])
            self.assertEqual(self.rows(), rows)
            with closing(sqlite3.connect(self.index)) as db:
                self.assertEqual(db.execute("SELECT * FROM inventory_receipt").fetchone(), self.before)
                self.assertEqual(db.execute("SELECT count(*) FROM ntfs_checkpoints").fetchone()[0], 2)
        unchanged("source_still_present")
        (self.a / "second.mp4").rename(two)
        unchanged("destination_coverage_unknown")
        extra.unlink()
        two.write_bytes(b"changed")
        unchanged("destination_changed")
        two.write_bytes(b"")
        os.utime(two, (rows["second.mp4"].accessed, rows["second.mp4"].modified))
        self.assertEqual(reindex_moves(self.index, moves)["indexed"], 2)

    def test_repair_after_a_fresh_rescan_is_idempotent(self):
        rows = self.scan()
        old = rows["movie.mp4"]
        target = (self.a / old.name).rename(self.b / old.name)
        scan = Scanner([self.a, self.b], db_path=self.index, backend="crawl")
        scan.run()
        self.assertIsNone(scan.error)
        # A new index can assign a different parent ID to the old location.
        receipt = reindex_moves(self.index, [(old._replace(directory=999), target)])
        self.assertEqual((receipt["replayed"], receipt["removed"]), (1, 0))
        self.assertEqual(self.rows()[old.name].path, str(target))

    def test_no_index_creation_or_modification_on_stale_row(self):
        missing = self.base / "missing.db"
        self.assertEqual(reindex_moves(missing, [])["state"], "rescan_required")
        self.assertFalse(missing.exists())
        rows = self.scan()
        target = (self.a / "movie.mp4").rename(self.b / "movie.mp4")
        receipt = reindex_moves(self.index, [(rows["movie.mp4"]._replace(size=0), target)])
        self.assertEqual(receipt["gaps"], ["source_row_changed"])
        self.assertEqual(self.rows(), rows)

    def test_only_touched_journal_volume_is_invalidated(self):
        rows = self.scan()
        old = rows["movie.mp4"]
        target = (self.a / old.name).rename(self.base / old.name)
        receipt = reindex_moves(self.index, [(old, target)])
        self.assertEqual((receipt["outside"], receipt["removed"], receipt["indexed"]), (1, 1, 0))
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute("SELECT volume FROM ntfs_checkpoints").fetchall(), [(str(self.b),)])
            self.assertEqual(db.execute("SELECT size,file_count FROM dirs WHERE parent=0").fetchone(), (3, 2))

    def test_busy_writer_does_not_publish_a_partial_batch(self):
        rows = self.scan()
        old = rows["movie.mp4"]
        target = (self.a / old.name).rename(self.b / old.name)
        connect = sqlite3.connect
        def short_wait(*args, **kwargs):
            kwargs["timeout"] = 0
            return connect(*args, **kwargs)
        with closing(connect(self.index)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with patch("media_reindex.sqlite3.connect", side_effect=short_wait):
                receipt = reindex_moves(self.index, [(old, target)])
            self.assertEqual(receipt["state"], "rescan_required")
            self.assertEqual(self.rows(), rows)
        self.assertEqual(reindex_moves(self.index, [(old, target)])["indexed"], 1)


if __name__ == "__main__":
    unittest.main()
