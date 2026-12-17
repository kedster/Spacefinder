import csv
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree

import spacefinder


class FileOperationValidationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "scanned"
        self.root.mkdir()
        self.source = self.root / "source"
        self.source.mkdir()
        self.file = self.source / "document.txt"
        self.file.write_bytes(b"source contents")
        self.store = self.root / "index-data"
        self.store.mkdir()
        self.index = self.store / "scan.db"
        self.index.write_bytes(b"synthetic index marker")

    def validate(self, source, destination):
        from file_operations import validate_file_operation
        return validate_file_operation(source, destination, scan_roots=[self.root], index_path=self.index)

    def test_valid_file_and_folder_paths_are_returned_without_changing_the_fixture(self):
        destinations = (self.root / "new.txt", self.root / "new folder")
        entries_before = sorted(path.relative_to(self.home) for path in self.home.rglob("*"))
        for source, destination in zip((self.file, self.source), destinations):
            self.assertEqual(self.validate(source, destination), (str(source), str(destination)))
        self.assertEqual(sorted(path.relative_to(self.home) for path in self.home.rglob("*")), entries_before)
        self.assertEqual(self.file.read_bytes(), b"source contents")
        self.assertEqual(self.index.read_bytes(), b"synthetic index marker")

    def test_rejects_scan_root_and_index_artifact_selections(self):
        sidecar = Path(str(self.index) + ".searches.db")
        sidecar.write_bytes(b"synthetic search marker")
        for source in (self.root, self.index, self.store, sidecar):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "protected"):
                self.validate(source, self.home / "new")
        for destination in (self.root, self.index, Path(str(self.index) + "-wal")):
            with self.subTest(destination=destination), self.assertRaisesRegex(ValueError, "protected"):
                self.validate(self.file, destination)

    def test_rejects_destination_inside_source_tree(self):
        subfolder = self.source / "inside"
        subfolder.mkdir()
        with self.assertRaisesRegex(ValueError, "inside the source"):
            self.validate(self.source, subfolder / "new")
        self.assertEqual(self.validate(self.source, self.root / "source-backup"),
                         (str(self.source), str(self.root / "source-backup")))

    def test_rejects_existing_files_and_directories_as_destinations(self):
        existing = self.root / "existing.txt"
        existing.write_bytes(b"keep this file")
        folder = self.root / "existing folder"
        folder.mkdir()
        for destination in (existing, folder, self.file):
            with self.subTest(destination=destination), self.assertRaisesRegex(ValueError, "already exists"):
                self.validate(self.file, destination)
        self.assertEqual(existing.read_bytes(), b"keep this file")

    def test_rejects_source_outside_the_scan_and_missing_destination_parent(self):
        outside = self.home / "outside.txt"
        outside.touch()
        with self.assertRaisesRegex(ValueError, "below a scan root"):
            self.validate(outside, self.root / "new")
        with self.assertRaisesRegex(ValueError, "destination directory"):
            self.validate(self.file, self.root / "missing" / "new")

    @unittest.skipUnless(os.name == "nt", "Windows path rules")
    def test_windows_path_aliases_cannot_hide_protected_paths_or_collisions(self):
        with self.assertRaisesRegex(ValueError, "protected"):
            self.validate("\\\\?\\" + str(self.index), self.root / "new")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.validate(self.file, self.file.with_name(self.file.name.upper()))
        for name in ("scan.db:alternate", "scan.db.", "NUL.txt"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Windows path"):
                self.validate(self.file, self.store / name)

    @unittest.skipUnless(os.name == "nt", "Windows junction")
    def test_rejects_a_destination_junction_into_the_source_tree(self):
        import subprocess
        alias = self.root / "alias"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(self.source)],
                       check=True, capture_output=True)
        self.addCleanup(alias.rmdir)
        with self.assertRaisesRegex(ValueError, "inside the source"):
            self.validate(self.source, alias / "new")


class SearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.index = self.root / "scan.db"

    def test_recent_searches_survive_reopening_and_keep_the_latest_distinct_entries(self):
        from searches import SearchCriteria, SearchStore
        store = SearchStore(self.index)
        for number in range(25):
            store.remember(SearchCriteria(query=f"*.{number}"))
        other = SearchStore(self.index)
        other.remember(SearchCriteria(query="  *.5 "))
        store.remember(SearchCriteria())
        self.assertEqual([criteria.query for criteria in other.recent()],
                         ["*.5"] + [f"*.{number}" for number in range(24, 5, -1)])
        other.clear_history()
        self.assertEqual(store.recent(), [])

    def test_saved_search_restores_all_result_criteria_without_touching_index(self):
        from searches import SearchCriteria, SearchStore
        self.index.write_bytes(b"existing scan index")
        store = SearchStore(self.index)
        criteria = SearchCriteria(r"re:^Café", "Documents", "", spacefinder.ScanFilter(
            include_name=("*é*",), exclude_ext=("txt",), min_size=3, max_size=10,
            modified_after=100, modified_before=200))
        self.assertTrue(store.save("  Café notes  ", criteria))
        other = SearchStore(self.index)
        self.assertFalse(other.save("CAFÉ NOTES", SearchCriteria(query="*.md")))
        other.clear_history()
        self.assertEqual(other.saved(), [("Café notes", criteria)])
        self.assertTrue(other.save("Café notes", SearchCriteria(query="*.md"), replace=True))
        self.assertEqual(store.saved(), [("Café notes", SearchCriteria(query="*.md"))])
        other.remove("Café notes")
        self.assertEqual(store.saved(), [])
        self.assertEqual(self.index.read_bytes(), b"existing scan index")

    def test_scanner_excludes_search_storage_when_index_is_inside_target(self):
        from searches import SearchCriteria, SearchStore
        (self.root / "document.txt").touch()
        SearchStore(self.index).save("Documents", SearchCriteria(category="Documents"))
        scanner = spacefinder.Scanner(self.root, db_path=self.index, backend="crawl")
        scanner.run()
        self.assertIsNone(scanner.error)
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual([row.name for row in spacefinder.file_rows(db)], ["document.txt"])

    def test_desktop_search_menu_replays_full_criteria_after_restart(self):
        import tkinter as tk
        from unittest.mock import patch

        (self.root / "alpha.txt").write_bytes(b"12345")
        (self.root / "alpha.md").write_bytes(b"12345")
        (self.root / "alpha-small.txt").write_bytes(b"1")
        (self.root / "alpha.bin").write_bytes(b"12345")
        scanner = spacefinder.Scanner(self.root, db_path=self.index, backend="crawl")
        scanner.run()
        self.assertIsNone(scanner.error)
        try:
            app = spacefinder.App(self.index)
        except tk.TclError as exc:
            if "display" in str(exc) or "init.tcl" in str(exc):
                self.skipTest(f"Tk desktop unavailable: {exc}")
            raise
        try:
            app.withdraw()
            menus = app.nametowidget(app["menu"])
            self.assertIn("Searches", [menus.entrycget(i, "label") for i in range(menus.index("end") + 1)
                                       if menus.type(i) == "cascade"])
            searches = app.nametowidget(menus.entrycget("Searches", "menu"))
            app.q.set("re:^alpha")
            app.cat.set("Documents")
            app._extension = "txt"
            app.result_filters = spacefinder.ScanFilter(min_size=2)
            app.search()
            self.assertEqual(app.search_store.recent(), [])
            app.run_search()
            self.assertEqual([row.name for row in app._result_rows.values()], ["alpha.txt"])
            with patch("desktop_tools.simpledialog.askstring", return_value="Alpha"):
                searches.invoke("Save current search…")
            app.q.set("re:[")
            app.run_search()
            self.assertEqual([criteria.query for criteria in app.search_store.recent()], ["re:^alpha"])
        finally:
            app.close()

        app = spacefinder.App(self.index)
        try:
            app.withdraw()
            menus = app.nametowidget(app["menu"])
            searches = app.nametowidget(menus.entrycget("Searches", "menu"))
            recent = app.nametowidget(searches.entrycget("Recent searches", "menu"))
            app.tk.call(recent["postcommand"])
            recent.invoke(0)
            self.assertEqual([row.name for row in app._result_rows.values()], ["alpha.txt"])
            searches.invoke("Clear recent searches")
            self.assertEqual(app.search_store.recent(), [])
            app.q.set("unmatched")
            saved = app.nametowidget(searches.entrycget("Saved searches", "menu"))
            app.tk.call(saved["postcommand"])
            saved.invoke("Alpha")
            self.assertEqual([row.name for row in app._result_rows.values()], ["alpha.txt"])
            self.assertEqual(app.q.get(), "re:^alpha")
            self.assertEqual(app.cat.get(), "Documents")
            remove = app.nametowidget(searches.entrycget("Remove saved search", "menu"))
            app.tk.call(remove["postcommand"])
            remove.invoke("Alpha")
            self.assertEqual(app.search_store.saved(), [])
        finally:
            app.close()


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.a = self.home / "first"
        self.b = self.home / "second"
        self.a.mkdir()
        self.b.mkdir()
        self.index = self.home / "scan.db"

    def scan(self, *roots, **options):
        scanner = spacefinder.Scanner(roots, db_path=self.index, **options)
        scanner.run()
        if scanner.error:
            raise scanner.error
        return scanner

    def test_multiple_targets_roll_up_and_find_duplicates(self):
        (self.a / "a.txt").write_bytes(b"hello")
        (self.b / "b.txt").write_bytes(b"hello")
        self.scan(self.a, self.b)
        with sqlite3.connect(self.index) as db:
            self.assertEqual(db.execute("SELECT size, file_count FROM dirs WHERE parent=0").fetchone(), (10, 2))
        groups = spacefinder.features.find_duplicates(
            lambda: sqlite3.connect(self.index), lambda message: None, threading.Event(), min_size=1
        )
        self.assertEqual([group[0] for group in groups], [5])

    def test_full_scan_never_opens_excluded_directories_and_preserves_sibling_rollups(self):
        from unittest.mock import patch
        from windows_disk import crawl

        skipped_by_name = self.a / "Pruned" / "inner"
        skipped_by_path = self.a / "Nested" / "Skip-me"
        included = self.a / "Elsewhere" / "Skip-me"
        for folder in (skipped_by_name, skipped_by_path, included):
            folder.mkdir(parents=True)
        (skipped_by_name / "excluded.txt").write_bytes(b"unwanted")
        (skipped_by_path / "excluded.txt").write_bytes(b"unwanted")
        (included / "kept.txt").write_bytes(b"abc")
        (self.a / "Nested" / "Pruned").write_bytes(b"file!")
        opened = set()

        def tracked_crawl(path, reference):
            opened.add(Path(path))
            yield from crawl(path, reference)

        filters = spacefinder.ScanFilter(exclude_dir=("pruned", r"nested\skip-*", self.a.name))
        with patch("windows_disk.crawl", tracked_crawl):
            self.scan(self.a, backend="crawl", filters=filters)

        self.assertEqual(opened, {self.a, self.a / "Nested", self.a / "Elsewhere", included})
        with closing(sqlite3.connect(self.index)) as db:
            folders = {Path(path): (size, count) for path, size, count in
                       db.execute("SELECT path, size, file_count FROM dirs")}
            self.assertEqual(folders, {self.a: (8, 2), self.a / "Nested": (5, 1),
                                       self.a / "Elsewhere": (3, 1), included: (3, 1)})
            self.assertEqual([row.name for row in spacefinder.file_rows(db)], ["Pruned", "kept.txt"])

    def test_file_only_name_pattern_does_not_prune_a_matching_directory(self):
        archive = self.a / "archive"
        archive.mkdir()
        (archive / "kept.txt").write_bytes(b"keep")
        (archive / "excluded.tmp").write_bytes(b"skip")
        (self.a / "archive.tmp").touch()

        self.scan(self.a, backend="crawl", filters=spacefinder.ScanFilter(exclude_name=("archive", "*.tmp")))
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual([row.name for row in spacefinder.file_rows(db)], ["kept.txt"])
            self.assertEqual(db.execute("SELECT size, file_count FROM dirs WHERE path=?", (str(archive),)).fetchone(),
                             (4, 1))

    def test_cli_full_scan_persists_directory_exclusion_for_each_supplied_pattern(self):
        from contextlib import redirect_stdout
        from io import StringIO

        for folder in ("scratch", "cache", "included"):
            (self.a / folder).mkdir()
            (self.a / folder / f"{folder}.txt").touch()

        with redirect_stdout(StringIO()):
            status = spacefinder.main(["--db", str(self.index), "scan", str(self.a), "--backend", "crawl",
                                       "--exclude-dir", "scratch", "--exclude-dir", "cache"])
        self.assertEqual(status, 0)
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual([row.name for row in spacefinder.file_rows(db)], ["included.txt"])
            config, _, _, _ = spacefinder.scan_details(db)
            self.assertEqual(config["filters"]["exclude_dir"], ["cache", "scratch"])

    def test_incremental_detects_in_place_edits_and_deletions(self):
        target = self.a / "alpha"
        target.write_bytes(b"a")
        (self.a / "beta").touch()
        self.scan(self.a)
        target.write_bytes(b"abc")
        (self.a / "beta").unlink()
        self.scan(self.a, incremental=True)
        with sqlite3.connect(self.index) as db:
            self.assertEqual(db.execute("SELECT name, size FROM files").fetchall(), [("alpha", 3)])

    def test_incremental_scan_accepts_additive_file_column(self):
        (self.a / "existing.txt").write_bytes(b"first")
        self.scan(self.a, backend="crawl")
        with closing(sqlite3.connect(self.index)) as db:
            db.execute("ALTER TABLE files ADD COLUMN availability TEXT NOT NULL DEFAULT 'unknown'")
            db.execute("UPDATE files SET availability='unavailable' WHERE name='existing.txt'")
            db.commit()
        (self.a / "existing.txt").write_bytes(b"changed")
        (self.a / "new.txt").write_bytes(b"new")
        self.scan(self.a, backend="crawl", incremental=True)
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute(
                "SELECT name,availability,size FROM files ORDER BY name"
            ).fetchall(), [("existing.txt", "unavailable", 7), ("new.txt", "unknown", 3)])


    def test_targeted_refresh_preserves_unrelated_cached_folders(self):
        child = self.a / "selected"
        child.mkdir()
        (child / "a").write_bytes(b"a")
        other = self.a / "b"
        other.write_bytes(b"b")
        self.scan(self.a)
        (child / "a").write_bytes(b"aaa")
        other.write_bytes(b"bbbb")
        self.scan(self.a, incremental=True, changed=[child])
        with sqlite3.connect(self.index) as db:
            self.assertEqual(db.execute("SELECT name, size FROM files ORDER BY name").fetchall(), [("a", 3), ("b", 1)])
            self.assertEqual(db.execute("SELECT size FROM dirs WHERE parent=0").fetchone(), (4,))

    def test_cancel_leaves_previous_snapshot_readable(self):
        (self.a / "a").touch()
        self.scan(self.a)
        scanner = spacefinder.Scanner([self.b], db_path=self.index)
        scanner.cancel = True
        scanner.run()
        with sqlite3.connect(self.index) as db:
            self.assertEqual(db.execute("SELECT name FROM files").fetchall(), [("a",)])

    def test_junction_does_not_loop(self):
        if os.name != "nt":
            self.skipTest("Windows junction")
        import subprocess
        link = self.a / "loop"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(self.a)], check=True,
                       capture_output=True)
        self.addCleanup(lambda: link.rmdir() if link.exists() else None)
        (self.a / "a").touch()
        result = self.scan(self.a)
        self.assertEqual((result.dirs, result.files), (1, 1))

    def test_scan_and_report_filters_and_exports(self):
        from reports import export, file_rows
        from scan_core import ScanFilter
        (self.a / "space & data.txt").write_bytes(b"abc")
        (self.a / "other.txt").write_bytes(b"other")
        (self.a / "binary.bin").touch()
        self.scan(self.a, filters=ScanFilter(include_ext=("txt",), exclude_name=("other*",), min_size=2))
        with sqlite3.connect(self.index) as db:
            self.assertEqual([row.name for row in file_rows(db, query="*.txt")], ["space & data.txt"])
            self.assertEqual(list(file_rows(db, query="other")), [])
            for suffix in ("csv", "html", "xml"):
                dest = self.home / ("report." + suffix)
                export(db, dest)
                if suffix == "csv":
                    with dest.open(encoding="utf-8-sig", newline="") as source:
                        self.assertEqual(next(csv.DictReader(source))["name"], "space & data.txt")
                elif suffix == "html":
                    self.assertIn("space &amp; data.txt", dest.read_text(encoding="utf-8"))
                else:
                    self.assertEqual(ElementTree.parse(dest).findtext(".//name"), "space & data.txt")

    def test_snapshot_comparison_recognizes_additions_changes_and_removals(self):
        from contextlib import closing
        from reports import changes, save_snapshot
        (self.a / "edit").write_bytes(b"a")
        (self.a / "remove").touch()
        self.scan(self.a)
        old = self.home / "saved.db"
        with closing(sqlite3.connect(self.index)) as db:
            save_snapshot(db, old)
        (self.a / "edit").write_bytes(b"abc")
        (self.a / "remove").unlink()
        (self.a / "new").touch()
        self.scan(self.a, incremental=True)
        with closing(sqlite3.connect(old)) as before, closing(sqlite3.connect(self.index)) as after:
            result = {Path(row.path).name: row.status for row in changes(before, after)}
        self.assertEqual(result, {"edit": "Modified", "new": "Added", "remove": "Removed"})

    def test_legacy_index_can_still_be_searched(self):
        from contextlib import closing
        from reports import file_rows
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE dirs(id INTEGER PRIMARY KEY, parent INTEGER, name TEXT, size INTEGER);
                CREATE TABLE files(dir INTEGER, name TEXT, lname TEXT, ext TEXT, cat TEXT, size INTEGER, mtime REAL);
                INSERT INTO dirs VALUES(1,0,'root',10),(2,1,'sub',10);
                INSERT INTO files VALUES(2,'example.txt','example.txt','txt','Documents',10,1);
            """)
            result = list(file_rows(db, query="sub/example"))
        self.assertEqual([row.path for row in result], [os.path.join("root", "sub", "example.txt")])

    def test_literal_brackets_in_path_are_searchable(self):
        from contextlib import closing
        from reports import file_rows
        target = self.a / "report[final].txt"
        target.touch()
        self.scan(self.a)
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual([row.path for row in file_rows(db, query=str(target))], [str(target)])

    def test_duplicate_reclaimable_bytes_exclude_hardlink_aliases(self):
        from contextlib import closing
        original = self.a / "original"
        original.write_bytes(b"data")
        os.link(original, self.a / "alias")
        (self.b / "copy").write_bytes(b"data")
        self.scan(self.a, self.b)
        def open_index():
            return sqlite3.connect(self.index)
        groups = spacefinder.features.find_duplicates(open_index, lambda message: None, threading.Event())
        self.assertEqual([group[0] for group in groups], [4])

    def test_watch_reuses_targets_from_completed_index(self):
        from contextlib import redirect_stdout
        from io import StringIO
        self.scan(self.a)
        with redirect_stdout(StringIO()):
            result = spacefinder.main(["--db", str(self.index), "watch", "--interval", "1", "--runs", "1"])
        self.assertEqual(result, 0)

    def test_cancel_during_paused_scan_keeps_previous_index(self):
        from contextlib import closing
        (self.a / "stable").touch()
        (self.b / "pending").touch()
        self.scan(self.a)
        paused = threading.Event()

        class PausingScanner(spacefinder.Scanner):
            def checkpoint(self):
                if self.files == 1 and not paused.is_set():
                    self.pause()
                    paused.set()
                super().checkpoint()

        scanner = PausingScanner([self.b], db_path=self.index)
        worker = threading.Thread(target=scanner.run)
        worker.start()
        try:
            self.assertTrue(paused.wait(4))
            self.assertFalse(scanner.done)
            with closing(sqlite3.connect(self.index)) as db:
                self.assertEqual(db.execute("SELECT name FROM files").fetchall(), [("stable",)])
        finally:
            scanner.stop()
            worker.join(4)
        self.assertTrue(scanner.cancelled)
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute("SELECT name FROM files").fetchall(), [("stable",)])

    def test_windows_long_paths_are_indexed(self):
        if os.name != "nt":
            self.skipTest("Windows extended path syntax")
        from contextlib import closing
        from windows_disk import io_path
        parent = self.a
        created = []
        try:
            for i in range(5):
                parent = parent / (str(i) + "p" * 55)
                os.mkdir(io_path(parent))
                created.append(parent)
            target = parent / "deep.txt"
            self.assertGreater(len(str(target)), 260)
            with open(io_path(target), "wb") as data:
                data.write(b"deep")
            try:
                self.scan(self.a)
                with closing(sqlite3.connect(self.index)) as db:
                    from reports import file_rows
                    self.assertEqual([row.path for row in file_rows(db)], [str(target)])
            finally:
                os.unlink(io_path(target))
        finally:
            for path in reversed(created):
                os.rmdir(io_path(path))

    def test_two_snapshot_comparison_does_not_create_live_index(self):
        from contextlib import closing, redirect_stdout
        from io import StringIO
        from reports import save_snapshot
        self.scan(self.a)
        original = self.home / "original.db"
        absent = self.home / "never-created.db"
        with closing(sqlite3.connect(self.index)) as db:
            save_snapshot(db, original)
        with redirect_stdout(StringIO()):
            result = spacefinder.main(["--db", str(absent), "compare", str(original), str(original)])
        self.assertEqual(result, 0)
        self.assertFalse(absent.exists())

    def test_existing_unrelated_database_is_preserved(self):
        from contextlib import closing
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("CREATE TABLE files(custom_data TEXT)")
            db.execute("INSERT INTO files VALUES('keep me')")
        scanner = spacefinder.Scanner([self.a], db_path=self.index)
        scanner.run()
        self.assertIsInstance(scanner.error, ValueError)
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute("SELECT custom_data FROM files").fetchall(), [("keep me",)])

    def test_ntfs_enumeration_preserves_file_sequence(self):
        import struct
        from windows_disk import parse_usn_buffer
        ref, parent = (42 << 48) | 100, (5 << 48) | 5
        name = "disk.txt".encode("utf-16-le")
        record = struct.pack("<IHHQQqqIIIIHH", 80, 2, 0, ref, parent, 0, 0, 0, 0, 0, 32, len(name), 60)
        cursor, rows = parse_usn_buffer(struct.pack("<Q", 101) + record + name + b"\0" * 4)
        self.assertEqual(cursor, 101)
        self.assertEqual(rows, [(ref, parent, "disk.txt", 32)])
        with self.assertRaises(ValueError):
            parse_usn_buffer(struct.pack("<Q", 101) + record)

    def test_task_action_preserves_target_and_filter_arguments(self):
        from scheduling import task_xml
        target = str(self.a / "folder & names")
        config = {"roots": [target], "filters": {"include_name": ["x & *.txt"]}, "backend": "crawl"}
        xml = task_xml(self.index, 30, user=r"PC\Example", config=config)
        parsed = ElementTree.fromstring(ElementTree.tostring(xml, encoding="utf-8"))
        namespace = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(parsed.findtext(".//t:Interval", namespaces=namespace), "PT30M")
        arguments = parsed.findtext(".//t:Arguments", namespaces=namespace)
        self.assertIn(f'"{target}"', arguments)
        self.assertIn('"--include-name=x & *.txt"', arguments)

    def test_usn_delta_only_scans_folders_named_in_the_journal(self):
        from contextlib import closing
        from unittest.mock import patch
        dirty, untouched = self.a / "dirty", self.a / "untouched"
        dirty.mkdir()
        untouched.mkdir()
        (dirty / "edit").write_bytes(b"a")
        (untouched / "other").write_bytes(b"b")
        self.scan(self.a)
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("INSERT INTO ntfs_checkpoints VALUES(?,?,?)", (str(self.a), "321", 100))
            db.execute("INSERT INTO ntfs_folders SELECT id,?,43 FROM dirs WHERE path=?", (str(self.a), str(dirty)))
        (dirty / "edit").write_bytes(b"abc")
        with patch("scan_core.read_journal", return_value=(("321", 500), {43})):
            scanner = self.scan(self.a, incremental=True)
        self.assertEqual(scanner.dirs, 1)
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute("SELECT size FROM dirs WHERE parent=0").fetchone(), (4,))
            self.assertEqual(db.execute("SELECT last_usn FROM ntfs_checkpoints").fetchone(), (500,))

    def test_background_journal_pass_updates_only_journal_backed_targets(self):
        from contextlib import closing
        from unittest.mock import patch

        dirty = self.a / "dirty"
        dirty.mkdir()
        (dirty / "edit").write_bytes(b"a")
        (self.b / "other").write_bytes(b"b")
        self.scan(self.a, self.b)
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("INSERT INTO ntfs_checkpoints VALUES(?,?,?)", (str(self.a), "321", 100))
            db.execute("INSERT INTO ntfs_folders SELECT id,?,43 FROM dirs WHERE path=?", (str(self.a), str(dirty)))
        (dirty / "edit").write_bytes(b"abc")
        (self.b / "other").write_bytes(b"not checked by the journal")
        with patch("scan_core.read_journal", return_value=(("321", 500), {43})):
            self.scan(self.a, self.b, journal_only=True)
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute("SELECT name,size FROM files ORDER BY name").fetchall(),
                             [("edit", 3), ("other", 1)])
            self.assertEqual(db.execute("SELECT last_usn FROM ntfs_checkpoints").fetchone(), (500,))

    def test_idle_background_journal_pass_preserves_scan_timestamp(self):
        from contextlib import closing
        from unittest.mock import patch

        self.scan(self.a)
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("UPDATE meta SET scanned=123")
            db.execute("INSERT INTO ntfs_checkpoints VALUES(?,?,?)", (str(self.a), "321", 100))
        with patch("scan_core.read_journal", return_value=(("321", 200), set())):
            scanner = self.scan(self.a, journal_only=True)
        self.assertEqual(scanner.dirs, 0)
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute("SELECT scanned FROM meta").fetchone(), (123,))

    def test_journal_decode_uses_parent_references_and_the_checkpoint_boundary(self):
        import struct
        from windows_disk import journal_parents
        root, parent = (5 << 48) | 5, (12 << 48) | 300
        name = "new.txt".encode("utf-16-le")
        def record(ref, container, usn, reason):
            count = (60 + len(name) + 7) & ~7
            header = struct.pack("<IHHQQqqIIIIHH", count, 2, 0, ref, container, usn, 0,
                                 reason, 0, 0, 32, len(name), 60)
            return (header + name).ljust(count, b"\0")
        data = (struct.pack("<q", 300) + record(77, parent, 150, 0x102)
                + record(2, root, 180, 1) + record(78, root, 220, 1))
        self.assertEqual(journal_parents(data, 200), (300, {parent}))

    def test_journal_ignores_index_writes_only_in_the_index_folder(self):
        import struct
        from windows_disk import journal_parents

        name = "scan.db-wal".encode("utf-16-le")

        def record(parent, usn):
            length = (60 + len(name) + 7) & ~7
            header = struct.pack("<IHHQQqqIIIIHH", length, 2, 0, 55, parent, usn, 0,
                                 1, 0, 0, 32, len(name), 60)
            return (header + name).ljust(length, b"\0")

        data = struct.pack("<q", 300) + record(42, 100) + record(43, 150)
        self.assertEqual(journal_parents(data, 250, ignored_parent=42, ignored_names={"scan.db-wal"}),
                         (300, {43}))

    def test_missing_journal_checkpoint_falls_back_to_full_refresh(self):
        from contextlib import closing
        from unittest.mock import patch
        child = self.a / "child"
        child.mkdir()
        target = child / "edit"
        target.write_bytes(b"a")
        self.scan(self.a)
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute("INSERT INTO ntfs_checkpoints VALUES(?,?,?)", (str(self.a), "321", 100))
        target.write_bytes(b"abc")
        with patch("scan_core.read_journal", return_value=None):
            result = self.scan(self.a, incremental=True)
        self.assertEqual(result.dirs, 2)
        with closing(sqlite3.connect(self.index)) as db:
            self.assertEqual(db.execute("SELECT size FROM dirs WHERE parent=0").fetchone(), (3,))
            self.assertIsNone(db.execute("SELECT 1 FROM ntfs_checkpoints").fetchone())
