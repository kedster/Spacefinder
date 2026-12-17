"""Only disposable NTFS files. Simulate a volume boundary without a second drive."""
import os
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import media_move as moves
from reports import FileRow


def copy_path():
    # Exercise the actual staging, hashing, handle rename and source deletion.
    return patch("media_move._method", return_value="copy")


@unittest.skipUnless(moves.WINDOWS, "Windows NTFS migration")
class MoveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.dest = self.root / "destination"
        self.dest.mkdir()
        self.phases = []

    def row(self, name="sample.epub", contents=b"fixture"):
        file = self.root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(contents)
        data = file.stat()
        return FileRow(str(file), file.name, str(file.parent), 1, file.suffix[1:], "Documents",
                       data.st_size, data.st_mtime, data.st_atime, False)

    def record(self, item, phase):
        self.phases.append(phase)

    def test_preview_is_read_only_atomic_rename_and_no_replay(self):
        row = self.row("test 💾.PDF")
        source = Path(row.path)
        identity = source.stat().st_ino
        plan = moves.plan_moves([row], self.dest)
        self.assertEqual(plan[0].method, "rename", plan[0].reason)
        self.assertTrue(source.exists())
        self.assertEqual(list(self.dest.iterdir()), [])
        with patch("media_move._copy", side_effect=AssertionError("unexpected copy")):
            result, = moves.execute_moves(plan, record=self.record)
        self.assertEqual((result.status, result.reason), ("moved", ""))
        self.assertFalse(source.exists())
        self.assertEqual((self.dest / row.name).stat().st_ino, identity)
        self.assertEqual((self.dest / row.name).read_bytes(), b"fixture")
        again, = moves.execute_moves(plan, record=self.record)
        self.assertEqual(again.status, "failed")
        self.assertEqual(self.phases, ["planned", "moved"])

    def test_reject_duplicates_existing_missing_and_changed_metadata(self):
        a, b = self.row("one/Book.pdf"), self.row("two/book.PDF")
        self.assertTrue(all(item.reason for item in moves.plan_moves([a, b], self.dest)))
        for invalid in (a._replace(size=100), a._replace(modified=a.modified - 1), a._replace(system=True)):
            self.assertTrue(moves.plan_moves([invalid], self.dest)[0].reason)
        for target in (self.dest / "absent", a.folder, a.path):
            self.assertTrue(moves.plan_moves([a], target)[0].reason)
        (self.dest / a.name).write_bytes(b"existing")
        self.assertTrue(moves.plan_moves([a], self.dest)[0].reason)
        Path(b.path).unlink()
        result, = moves.execute_moves(moves.plan_moves([b], self.dest), record=self.record)
        self.assertEqual(result.status, "skipped")
        self.assertEqual(self.phases, [])

    def test_same_size_same_timestamp_replacement_and_destination_swap(self):
        row = self.row()
        source = Path(row.path)
        plan = moves.plan_moves([row], self.dest)
        source.rename(self.root / "prior")
        source.write_bytes(b"another")
        os.utime(source, (row.accessed, row.modified))
        result, = moves.execute_moves(plan, record=self.record)
        self.assertEqual(result.status, "failed")
        self.assertEqual(source.read_bytes(), b"another")
        row = self.row("new.txt")
        plan = moves.plan_moves([row], self.dest)
        self.dest.rename(self.root / "other")
        self.dest.mkdir()
        result, = moves.execute_moves(plan, record=self.record)
        self.assertEqual(result.status, "failed")
        self.assertEqual(self.phases, [])

    def test_hard_links_streams_and_reparse_ancestors(self):
        row = self.row()
        os.link(row.path, self.root / "another")
        self.assertIn("single-link", moves.plan_moves([row], self.dest)[0].reason)
        row = self.row("other.mp4")
        with open(row.path + ":extra", "wb") as stream:
            stream.write(b"extra")
        row = row._replace(modified=Path(row.path).stat().st_mtime)
        self.assertIn("stream", moves.plan_moves([row], self.dest)[0].reason)
        row = self.row("regular.flac")
        # No junction creation privilege or real redirect required.
        original = moves._get

        def reparse(handle, kind, data):
            result = original(handle, kind, data)
            if kind == 0 and result.attributes & 0x10:
                result.attributes |= 0x400
            return result

        with patch("media_move._get", reparse):
            self.assertIn("reparse", moves.plan_moves([row], self.dest)[0].reason)

    def test_blocked_locations_rejected_before_drive_access(self):
        row = self.row()
        with patch("media_move._volume", side_effect=AssertionError("volume access")):
            for path in ("H:\\synthetic", "\\\\?\\H:\\synthetic", "\\\\host\\H$", "\\\\host",
                         "relative", "C:\\Windows\\directory", "C:\\safe\\..\\elsewhere"):
                self.assertTrue(moves.plan_moves([row], path)[0].reason)
                self.assertTrue(moves.plan_moves([row._replace(path=path + "\\x")], self.dest)[0].reason)
            for name in ("index.sqlite", "index.db-wal", "program.dll", "x.mp3:stream"):
                self.assertTrue(moves.plan_moves([row._replace(path=str(self.root / name))], self.dest)[0].reason)

    def test_connected_paths_validate_without_contacting_any_share(self):
        self.assertEqual(moves._path(r"\\fixture\music\album"), r"\\fixture\music\album")
        self.assertEqual(moves._path("X:\\"), "X:\\")
        with patch("media_move._volume", return_value="volume"):
            self.assertEqual(moves._method(r"C:\test\a.wav", r"\\fixture\music\a.wav"), "copy")
            self.assertEqual(moves._method(r"\\host\a\x", r"\\host\b\x"), "copy")
        with patch("media_move.drive_type", return_value=4), patch("media_move._mapped") as mapped:
            def resolve(drive, data, length):
                data.value = r"\\fixture\music"
                return 0
            mapped.side_effect = resolve
            self.assertEqual(moves._volume("X:"), r"\\fixture\music")
        for path in [r"\\.\C:\stuff", r"\\?\UNC\host\share", r"\\host\share\..\folder",
                     r"\\host\share\Windows", r"\\host\H$\private", r"\\host\share\song:stream"]:
            with self.assertRaises(ValueError):
                moves._path(path)

    def test_no_overwrite_if_file_appears_after_validation(self):
        def collision(item, phase):
            self.assertEqual(phase, "planned")
            Path(item.destination).write_bytes(b"other")

        for use_copy in (False, True):
            with self.subTest(use_copy=use_copy):
                row = self.row(f"{use_copy}.iso")
                with copy_path() if use_copy else nullcontext():
                    result, = moves.execute_moves(moves.plan_moves([row], self.dest), record=collision)
                self.assertEqual(result.status, "failed")
                self.assertEqual(Path(row.path).read_bytes(), b"fixture")
                self.assertEqual((self.dest / row.name).read_bytes(), b"other")
                self.assertFalse(list(self.dest.glob("*.partial")))

    def test_cancellation_prevents_following_file(self):
        cancel = threading.Event()
        rows = [self.row("a.mp3"), self.row("b.txt")]

        def stop(item, phase):
            if phase == "moved":
                cancel.set()

        plan = moves.plan_moves(rows, self.dest)
        results = moves.execute_moves(plan, record=stop, cancel=cancel)
        self.assertEqual([r.status for r in results], ["moved", "skipped"])
        self.assertTrue(Path(rows[1].path).exists())
        self.assertEqual(moves.plan_moves(rows, self.dest, cancel=cancel), ())

    def test_copy_verification_and_metadata(self):
        payload = bytes(range(256)) * 4200
        rows = [self.row("large.zip", payload), self.row("empty.txt", b"")]
        with copy_path():
            results = moves.execute_moves(moves.plan_moves(rows, self.dest), record=self.record)
        self.assertEqual(self.phases, ["planned", "copied", "moved"] * 2)
        for result, row, expected in zip(results, rows, (payload, b"")):
            self.assertEqual(result.status, "moved", result.reason)
            self.assertFalse(Path(row.path).exists())
            self.assertFalse(Path(result.item.temporary).exists())
            self.assertEqual(Path(result.item.destination).read_bytes(), expected)
            self.assertEqual(Path(result.item.destination).stat().st_mtime, row.modified)

    def test_failed_verification_leaves_original_and_no_staging_file(self):
        row = self.row()
        digest = moves._digest

        def corrupt(handle, size, output=None):
            return digest(handle, size, output) if output is not None else b"wrong"

        with copy_path(), patch("media_move._digest", corrupt):
            result, = moves.execute_moves(moves.plan_moves([row], self.dest), record=self.record)
        self.assertIn("verification", result.reason)
        self.assertEqual(Path(row.path).read_bytes(), b"fixture")
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual(self.phases, ["planned"])

    def test_unverified_extended_attributes_block_copy(self):
        row = self.row()
        with copy_path(), patch("media_move._query", return_value=-1):
            self.assertIn("extended attributes", moves.plan_moves([row], self.dest)[0].reason)
        self.assertTrue(Path(row.path).exists())
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_source_removal_failure_retains_both_copies(self):
        row = self.row()
        with copy_path(), patch("media_move._remove", side_effect=PermissionError()):
            result, = moves.execute_moves(moves.plan_moves([row], self.dest), record=self.record)
        self.assertEqual(result.status, "copied")
        self.assertTrue(result.reason)
        self.assertEqual(self.phases, ["planned", "copied"])
        self.assertEqual(Path(row.path).read_bytes(), b"fixture")
        self.assertEqual(Path(result.item.destination).read_bytes(), b"fixture")

    def test_recovery_log_failure_preserves_checkpoint_and_stops_batch(self):
        for phase, status in (("planned", "failed"), ("copied", "copied"), ("moved", "moved")):
            with self.subTest(phase=phase), copy_path():
                row = self.row(phase + ".jpg")
                other = self.row("next.txt")

                def fail(item, current):
                    if current == phase:
                        raise RuntimeError("sensitive details")

                first, second = moves.execute_moves(moves.plan_moves([row, other], self.dest), record=fail)
                self.assertEqual(first.status, status)
                self.assertIn("Recovery", first.reason)
                self.assertNotIn("sensitive", first.reason)
                self.assertEqual(second.status, "skipped")
                self.assertEqual(Path(row.path).exists(), phase != "moved")
                self.assertEqual(Path(first.item.destination).exists(), phase != "planned")
                self.assertTrue(Path(other.path).exists())


if __name__ == "__main__":
    unittest.main()
