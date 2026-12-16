import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import index_bundle as bundle
from context_sources import Sources


class BundleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.out = self.base / "outputs"
        self.inputs = []
        self.catalogs = []
        for number in range(2):
            path = self.base / f"index-{number}.sqlite"
            source = Sources(path)
            self.addCleanup(source.close)
            self.catalogs.append(source)
            root = self.base / f"files-{number}"
            root.mkdir()
            for i in range(55):
                (root / f"test-{i}.txt").touch()
            source.register("data", "folder", root)
            self.assertEqual(source.refresh("data")["state"], "current")
            self.inputs.append((path, "data"))
        self.receiver = self.base / "received.sqlite"

    def export(self, **kwargs):
        return bundle.export(self.out, self.inputs, ["name", "size"], **kwargs)

    def test_multiple_catalogs_update_remove_rebuild_and_replay(self):
        path, first = self.export()
        self.assertEqual((first["events"], first["pages"]), (220, 3))
        self.assertEqual(self.export(), (path, first))
        self.assertNotIn(str(self.base).encode(), path.read_bytes())
        bundle.replay_local(path, self.receiver)
        (self.base / "files-0/test-2.txt").write_bytes(b"changed")
        (self.base / "files-1/test-4.txt").unlink()
        for s in self.catalogs:
            self.assertEqual(s.refresh("data")["state"], "current")
        delta, update = self.export(delta=True)
        self.assertEqual(update["base"], first["snapshot"])
        self.assertEqual(update["events"], 3)
        with self.assertRaises(ValueError):
            bundle.replay_local(delta, self.base / "wrong.sqlite")
        full, latest = self.export()
        self.assertEqual(latest["events"], 218)
        clean = bundle.replay_local(full, self.base / "rebuilt.sqlite")
        for _ in range(2):
            result = bundle.replay_local(delta, self.receiver)
            self.assertEqual(result["proof"], clean["proof"])
        with closing(sqlite3.connect(self.receiver)) as db:
            self.assertEqual(bundle.proof(db, "evidence"), latest["proof"])

    def test_incomplete_and_interrupted_exports_preserve_last_good(self):
        path, first = self.export()
        with patch.object(bundle, "write_pages", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.export(delta=True)
        self.catalogs[0].set_paused("data", True)
        with self.assertRaises(ValueError):
            self.export(delta=True)
        self.assertEqual(list(self.out.glob("*.jsonl")), [path])
        self.assertEqual(bundle.replay_local(path, self.receiver)["proof"], first["proof"])
        lines = path.read_bytes().splitlines(keepends=True)
        for bad in (lines[1:], lines[:1]+lines, lines[::-1], lines[:-1]):
            path.write_bytes(b"".join(bad))
            with self.assertRaises(ValueError):
                bundle.replay_local(path, self.receiver)
        with closing(sqlite3.connect(self.receiver)) as db:
            self.assertEqual(bundle.proof(db, "evidence"), first["proof"])

    def test_real_native_index_and_catalog_exclusions(self):
        with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "native"), *sys.path]):
            from scan_core import Scanner
        native = self.base / "stock.db"
        root = self.base / "native"
        root.mkdir()
        (root / "item.bin").write_bytes(b"sample")
        def scan():
            sc = Scanner(root, db_path=native, backend="crawl", incremental=True)
            sc.run()
            self.assertIsNone(sc.error)
        scan()
        self.inputs.append((native, ""))
        self.catalogs[0].catalog.exclude("source:data", "test-0.txt", "Name", "inventory")
        _, first = self.export()
        self.assertEqual(first["events"], 221)
        (root / "item.bin").rename(root / "new.bin")
        scan()
        _, delta = self.export(delta=True)
        self.assertEqual(delta["events"], 1)

    def test_view_excludes_key_and_preserves_null(self):
        view = self.base / "view.sqlite"
        with closing(sqlite3.connect(view)) as db:
            db.executescript("CREATE VIEW sample AS SELECT 'secret-key' AS id, NULL AS note, 3 AS qty")
        self.catalogs[0].register("rows", "relational", view, view="sample", pk=["id"], columns=["note","qty"])
        self.assertEqual(self.catalogs[0].refresh("rows")["state"], "current")
        path, _ = bundle.export(self.out, [(self.inputs[0][0], "rows")], ["row"])
        self.assertNotIn(b"secret-key", path.read_bytes())
        event = json.loads(path.read_bytes().splitlines()[0])["events"][0]
        self.assertEqual(event["value"]["note"], {"type":"null","value":None})
        self.assertEqual(event["value"]["qty"]["value"], 3)

    def test_copied_bundle_is_independent_and_never_overwrites_another_database(self):
        path, receipt = self.export()
        copy = self.base / path.name
        copy.write_bytes(path.read_bytes())
        self.assertEqual(bundle.replay_local(copy, self.receiver)["proof"], receipt["proof"])
        with self.assertRaises(ValueError):
            bundle.replay_local(copy, self.inputs[0][0])
